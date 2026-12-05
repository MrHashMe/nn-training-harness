"""Zero-dependency OpenSSH Ed25519 attestation signing & verification (`ssh-keygen -Y sign` / `verify`).

Works across native Windows (OpenSSH `C:\\Windows\\System32\\OpenSSH\\ssh-keygen.exe`),
Linux, and macOS using pure Python 3.8+ standard library subprocess calls.

Security model (zero-trust attestation):
  - The human or external verifier generates and holds the Ed25519 private key outside the
    coding agent's reach (guarded by `G-SIGNING-KEY`).
  - `sign_file()` signs an artifact (e.g. `attestation.json`) under namespace
    `nnharness.attestation/v1`, producing `<file>.sig`.
  - `verify_signature()` pipes raw file bytes over stdin to `ssh-keygen -Y verify` (avoiding
    CRLF translation on Windows) and fails closed on any tampered byte, wrong identity,
    wrong namespace, invalid signature, or missing `ssh-keygen`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_NAMESPACE = "nnharness.attestation/v1"
VACCINE_NAMESPACE = "nnharness.vaccine/v1"
DEFAULT_IDENTITY = "verifier@nnharness"
DEFAULT_KEY_NAME = "nnharness_verifier_ed25519"

# Reject whitespace, wildcards (*, ?), OpenSSH principal list/negation chars (,, !, [, ]), and quotes
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._+@:/-]+$")
_SAFE_KEY_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _find_ssh_keygen() -> Optional[str]:
    """Locate the `ssh-keygen` binary on PATH or standard Windows OpenSSH location."""
    found = shutil.which("ssh-keygen")
    if found:
        return found
    if os.name == "nt":
        for cand in (
            Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "OpenSSH" / "ssh-keygen.exe",
            Path(r"C:\Program Files\Git\usr\bin\ssh-keygen.exe"),
        ):
            if cand.is_file():
                return str(cand)
    return None


def _find_ssh() -> Optional[str]:
    """Locate the `ssh` binary on PATH or standard Windows OpenSSH location."""
    found = shutil.which("ssh")
    if found:
        return found
    if os.name == "nt":
        for cand in (
            Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "OpenSSH" / "ssh.exe",
            Path(r"C:\Program Files\Git\usr\bin\ssh.exe"),
        ):
            if cand.is_file():
                return str(cand)
    return None


def detect_openssh_version() -> Optional[Tuple[int, int]]:
    """Detect installed OpenSSH `(major, minor)` version via `ssh -V`, or None if unavailable."""
    exe = _find_ssh()
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "-V"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            **_subprocess_flags(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = ((proc.stderr or b"") + b"\n" + (proc.stdout or b"")).decode("utf-8", "replace")
    m = re.search(r"OpenSSH(?:_for_Windows)?_(\d+)\.(\d+)", text, re.I)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def ssh_keygen_available() -> bool:
    """Return True if an `ssh-keygen` executable is available on this host."""
    return _find_ssh_keygen() is not None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _valid_identity(identity: str) -> bool:
    return (
        isinstance(identity, str)
        and bool(identity)
        and not identity.startswith("-")
        and bool(_SAFE_TOKEN_RE.match(identity))
    )


def _valid_namespace(namespace: str) -> bool:
    return (
        isinstance(namespace, str)
        and bool(namespace)
        and not namespace.startswith("-")
        and bool(_SAFE_TOKEN_RE.match(namespace))
    )


def _restrict_private_key_acl(priv: Path) -> None:
    """Restrict private key permissions to current user (0600 on POSIX; best-effort icacls on Windows)."""
    if os.name != "nt":
        try:
            os.chmod(priv, 0o600)
        except OSError:
            pass
        return
    icacls = shutil.which("icacls")
    user = os.environ.get("USERNAME")
    if not icacls or not user:
        return
    dom = os.environ.get("USERDOMAIN")
    principal = f"{dom}\\{user}" if dom else user
    try:
        subprocess.run(
            [icacls, str(priv), "/inheritance:r", "/grant:r", f"{principal}:(R,W)"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            **_subprocess_flags(),
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _subprocess_flags() -> Dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def generate_keypair(
    out_dir: Path,
    *,
    identity: str = DEFAULT_IDENTITY,
    key_name: str = DEFAULT_KEY_NAME,
    overwrite: bool = False,
) -> Dict[str, Any]:
    """Generate an Ed25519 signing keypair and `allowed_signers` file in `out_dir`."""
    exe = _find_ssh_keygen()
    if not exe:
        return {
            "ok": False,
            "private_key": None,
            "public_key": None,
            "allowed_signers": None,
            "identity": identity,
            "fingerprint": None,
            "error": "ssh-keygen executable not found in PATH",
        }
    if not _valid_identity(identity):
        return {
            "ok": False,
            "private_key": None,
            "public_key": None,
            "allowed_signers": None,
            "identity": identity,
            "fingerprint": None,
            "error": f"invalid signer identity (must be non-empty without whitespace): {identity!r}",
        }
    if not isinstance(key_name, str) or not _SAFE_KEY_NAME_RE.match(key_name) or key_name in (".", ".."):
        return {
            "ok": False,
            "private_key": None,
            "public_key": None,
            "allowed_signers": None,
            "identity": identity,
            "fingerprint": None,
            "error": f"invalid key_name (must be a safe filename): {key_name!r}",
        }

    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    priv = out / key_name
    pub = Path(str(priv) + ".pub")
    allowed = out / "allowed_signers"

    if priv.exists() or pub.exists():
        if not overwrite:
            return {
                "ok": False,
                "private_key": str(priv),
                "public_key": str(pub),
                "allowed_signers": str(allowed),
                "identity": identity,
                "fingerprint": None,
                "error": f"key already exists at {priv} (pass overwrite=True to replace)",
            }
        for existing in (priv, pub):
            if existing.exists():
                existing.unlink()

    try:
        proc = subprocess.run(
            [exe, "-q", "-t", "ed25519", "-N", "", "-C", identity, "-f", str(priv)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            **_subprocess_flags(),
        )
    except (OSError, subprocess.SubprocessError) as e:
        return {
            "ok": False,
            "private_key": None,
            "public_key": None,
            "allowed_signers": None,
            "identity": identity,
            "fingerprint": None,
            "error": f"failed to invoke ssh-keygen: {e}",
        }

    if proc.returncode != 0 or not priv.is_file() or not pub.is_file():
        err = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip()
        return {
            "ok": False,
            "private_key": None,
            "public_key": None,
            "allowed_signers": None,
            "identity": identity,
            "fingerprint": None,
            "error": err or f"ssh-keygen exited with code {proc.returncode}",
        }

    _restrict_private_key_acl(priv)

    pub_text = pub.read_text(encoding="utf-8").strip()
    parts = pub_text.split()
    if len(parts) < 2:
        return {
            "ok": False,
            "private_key": str(priv),
            "public_key": str(pub),
            "allowed_signers": None,
            "identity": identity,
            "fingerprint": None,
            "error": f"unexpected public key format in {pub}",
        }
    signer_line = f"{identity} {parts[0]} {parts[1]}"
    existing_lines: List[str] = []
    if allowed.is_file() and not overwrite:
        existing_lines = [ln.strip() for ln in allowed.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if signer_line not in existing_lines:
        existing_lines.append(signer_line)
    with open(allowed, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(existing_lines) + "\n")

    fingerprint = ""
    try:
        fp_proc = subprocess.run(
            [exe, "-l", "-E", "sha256", "-f", str(pub)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            **_subprocess_flags(),
        )
        if fp_proc.returncode == 0:
            fp_out = fp_proc.stdout.decode("utf-8", "replace").strip()
            m = re.search(r"SHA256:[A-Za-z0-9+/=_-]+", fp_out)
            fingerprint = m.group(0) if m else fp_out
    except (OSError, subprocess.SubprocessError):
        fingerprint = ""

    return {
        "ok": True,
        "private_key": str(priv),
        "public_key": str(pub),
        "allowed_signers": str(allowed),
        "identity": identity,
        "fingerprint": fingerprint,
        "error": None,
    }


def sign_file(
    path: Path,
    key_path: Path,
    *,
    namespace: str = DEFAULT_NAMESPACE,
    identity: str = DEFAULT_IDENTITY,
) -> Dict[str, Any]:
    """Sign `path` with Ed25519 private key `key_path` using `ssh-keygen -Y sign`, writing `<path>.sig`."""
    target = Path(path).resolve()
    key = Path(key_path).resolve()

    def _fail(msg: str, file_sha: Optional[str] = None) -> Dict[str, Any]:
        return {
            "ok": False,
            "file": str(target),
            "signature": None,
            "namespace": namespace,
            "identity": identity,
            "file_sha256": file_sha,
            "sig_sha256": None,
            "error": msg,
        }

    exe = _find_ssh_keygen()
    if not exe:
        return _fail("ssh-keygen executable not found in PATH")
    if not _valid_namespace(namespace):
        return _fail(f"invalid signing namespace: {namespace!r}")
    if not _valid_identity(identity):
        return _fail(f"invalid signing identity: {identity!r}")
    if not target.is_file():
        return _fail(f"file to sign not found: {target}")
    if not key.is_file():
        return _fail(f"signing key not found: {key}")

    file_sha = _sha256_file(target)
    sig_path = Path(str(target) + ".sig")

    # Sign via an isolated temp copy in `target.parent` and atomically `os.replace()` onto
    # `sig_path` ONLY on success, so failed signing NEVER destroys a pre-existing valid `.sig`!
    try:
        with tempfile.TemporaryDirectory(prefix=".nn-sign-", dir=str(target.parent)) as tmp_dir:
            tmp_target = Path(tmp_dir) / target.name
            shutil.copyfile(target, tmp_target)
            tmp_sig = Path(str(tmp_target) + ".sig")
            try:
                proc = subprocess.run(
                    [exe, "-Y", "sign", "-f", str(key), "-n", namespace, str(tmp_target)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=30,
                    **_subprocess_flags(),
                )
            except (OSError, subprocess.SubprocessError) as e:
                return _fail(f"failed to invoke ssh-keygen -Y sign: {e}", file_sha)

            if proc.returncode != 0 or not tmp_sig.is_file():
                err = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip()
                return _fail(err or f"ssh-keygen -Y sign exited with code {proc.returncode}", file_sha)

            sig_sha = _sha256_file(tmp_sig)
            for attempt in range(20):
                try:
                    os.replace(tmp_sig, sig_path)
                    break
                except PermissionError:
                    if attempt >= 19:
                        raise
                    time.sleep(0.025)
    except OSError as e:
        return _fail(f"failed to write signature file {sig_path}: {e}", file_sha)

    return {
        "ok": True,
        "file": str(target),
        "signature": str(sig_path),
        "namespace": namespace,
        "identity": identity,
        "file_sha256": file_sha,
        "sig_sha256": sig_sha,
        "error": None,
    }


_VERIFY_TIME_RE = re.compile(r"^\d{8}(?:\d{4}(?:\d{2})?)?$")


def verify_bytes(
    payload: bytes,
    sig_path: Path,
    allowed_signers: Path,
    *,
    identity: str = DEFAULT_IDENTITY,
    namespace: str = DEFAULT_NAMESPACE,
    krl_path: Optional[Path] = None,
    verify_time: Optional[str] = None,
    anchored_timestamp: bool = False,
) -> Dict[str, Any]:
    """Verify `<sig_path>` over raw `payload` bytes against `<allowed_signers>` via `ssh-keygen -Y verify`.

    Optional `krl_path` enforces OpenSSH Key Revocation List checking (`-r <krl_path>`, failing closed if missing).
    Optional `verify_time` (`YYYYMMDD[HHMM[SS]]`) requires BOTH `anchored_timestamp=True` (prevents clock-forgery
    attacks) AND OpenSSH >= 8.8 (`detect_openssh_version()`).
    """
    sig = Path(sig_path).resolve()
    allowed = Path(allowed_signers).resolve()
    file_sha = hashlib.sha256(payload).hexdigest()

    def _fail(msg: str) -> Dict[str, Any]:
        return {
            "ok": False,
            "verified": False,
            "identity": identity,
            "namespace": namespace,
            "file_sha256": file_sha,
            "error": msg,
        }

    exe = _find_ssh_keygen()
    if not exe:
        return _fail("ssh-keygen executable not found in PATH")
    if not _valid_identity(identity):
        return _fail(f"invalid signer identity: {identity!r}")
    if not _valid_namespace(namespace):
        return _fail(f"invalid signing namespace: {namespace!r}")
    if not sig.is_file():
        return _fail(f"signature file not found: {sig}")
    if not allowed.is_file():
        return _fail(f"allowed_signers file not found: {allowed}")

    cmd = [exe, "-Y", "verify", "-f", str(allowed), "-I", identity, "-n", namespace, "-s", str(sig)]
    if krl_path is not None:
        krl = Path(krl_path).resolve()
        if not krl.is_file():
            return _fail(f"KRL revocation list not found: {krl}")
        cmd.extend(["-r", str(krl)])

    if verify_time is not None:
        vt = str(verify_time).strip()
        if not _VERIFY_TIME_RE.match(vt):
            return _fail(f"invalid verify_time format (expected YYYYMMDD[HHMM[SS]]): {verify_time!r}")
        if not anchored_timestamp:
            return _fail(
                "refusing -O verify-time with unanchored timestamp: pass anchored_timestamp=True "
                "only when verify_time is backed by a cryptographically anchored time source"
            )
        ssh_ver = detect_openssh_version()
        if ssh_ver is None or ssh_ver < (8, 8):
            return _fail(
                f"refusing -O verify-time: OpenSSH >= 8.8 is required (detected: {ssh_ver})"
            )
        cmd.extend(["-O", f"verify-time={vt}"])

    try:
        proc = subprocess.run(
            cmd,
            input=payload,
            capture_output=True,
            timeout=30,
            **_subprocess_flags(),
        )
    except (OSError, subprocess.SubprocessError) as e:
        return _fail(f"failed to invoke ssh-keygen -Y verify: {e}")

    out_s = (proc.stdout or b"").decode("utf-8", "replace").strip()
    err_s = (proc.stderr or b"").decode("utf-8", "replace").strip()
    verified = proc.returncode == 0 and "good " in out_s.lower()
    if not verified:
        return _fail(err_s or out_s or f"signature verification failed (exit {proc.returncode})")

    return {
        "ok": True,
        "verified": True,
        "identity": identity,
        "namespace": namespace,
        "file_sha256": file_sha,
        "error": None,
    }


def verify_signature(
    path: Path,
    sig_path: Path,
    allowed_signers: Path,
    *,
    identity: str = DEFAULT_IDENTITY,
    namespace: str = DEFAULT_NAMESPACE,
    krl_path: Optional[Path] = None,
    verify_time: Optional[str] = None,
    anchored_timestamp: bool = False,
) -> Dict[str, Any]:
    """Verify `<sig_path>` over raw bytes of `<path>` against `<allowed_signers>` via `ssh-keygen -Y verify`.

    Fails closed on tampered content, wrong signer identity, wrong namespace, revoked key (when `krl_path`
    is supplied), missing files, or missing `ssh-keygen`.
    """
    target = Path(path).resolve()

    def _fail(msg: str, file_sha: Optional[str] = None) -> Dict[str, Any]:
        return {
            "ok": False,
            "verified": False,
            "identity": identity,
            "namespace": namespace,
            "file_sha256": file_sha,
            "error": msg,
        }

    if not _find_ssh_keygen():
        return _fail("ssh-keygen executable not found in PATH")
    if not _valid_identity(identity):
        return _fail(f"invalid signer identity: {identity!r}")
    if not _valid_namespace(namespace):
        return _fail(f"invalid signing namespace: {namespace!r}")
    if not target.is_file():
        return _fail(f"signed file not found: {target}")

    try:
        payload = target.read_bytes()
    except OSError as e:
        return _fail(f"could not read file {target}: {e}")

    return verify_bytes(
        payload,
        sig_path,
        allowed_signers,
        identity=identity,
        namespace=namespace,
        krl_path=krl_path,
        verify_time=verify_time,
        anchored_timestamp=anchored_timestamp,
    )


def verify_file(
    path: Path,
    sig_path: Path,
    allowed_signers: Path,
    *,
    identity: str = DEFAULT_IDENTITY,
    namespace: str = DEFAULT_NAMESPACE,
    krl_path: Optional[Path] = None,
    verify_time: Optional[str] = None,
    anchored_timestamp: bool = False,
) -> Dict[str, Any]:
    """Alias for `verify_signature()` with KRL (`krl_path`) and anchored `verify_time` support."""
    return verify_signature(
        path,
        sig_path,
        allowed_signers,
        identity=identity,
        namespace=namespace,
        krl_path=krl_path,
        verify_time=verify_time,
        anchored_timestamp=anchored_timestamp,
    )


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="nn sign",
        description="Zero-dependency OpenSSH Ed25519 attestation signing and verification.",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_kg = sub.add_parser("keygen", help="Generate an Ed25519 verifier keypair and allowed_signers file.")
    p_kg.add_argument("--out-dir", required=True, help="Directory where keypair and allowed_signers are written.")
    p_kg.add_argument("--identity", default=DEFAULT_IDENTITY, help="Signer principal identity.")
    p_kg.add_argument("--key-name", default=DEFAULT_KEY_NAME, help="Base filename for generated keypair.")
    p_kg.add_argument("--overwrite", action="store_true", help="Overwrite existing keypair if present.")
    p_kg.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_s = sub.add_parser("sign", help="Sign a file with an Ed25519 private key (creates <file>.sig).")
    p_s.add_argument("file", help="Path to the file to sign.")
    p_s.add_argument("--key", required=True, help="Path to the Ed25519 private key.")
    p_s.add_argument("--namespace", default=DEFAULT_NAMESPACE, help="OpenSSH signing namespace.")
    p_s.add_argument("--identity", default=DEFAULT_IDENTITY, help="Signer identity metadata.")
    p_s.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_v = sub.add_parser("verify", help="Verify an OpenSSH .sig signature against allowed_signers.")
    p_v.add_argument("file", help="Path to the signed file.")
    p_v.add_argument("--signature", "-s", required=True, help="Path to the .sig signature file.")
    p_v.add_argument("--allowed-signers", required=True, help="Path to the allowed_signers file.")
    p_v.add_argument("--identity", default=DEFAULT_IDENTITY, help="Expected signer principal identity.")
    p_v.add_argument("--namespace", default=DEFAULT_NAMESPACE, help="Expected OpenSSH signing namespace.")
    p_v.add_argument("--krl", default=None, help="Optional OpenSSH KRL revocation list path (`ssh-keygen -r`).")
    p_v.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)
    if args.cmd == "keygen":
        res = generate_keypair(
            Path(args.out_dir),
            identity=args.identity,
            key_name=args.key_name,
            overwrite=bool(args.overwrite),
        )
    elif args.cmd == "sign":
        res = sign_file(
            Path(args.file),
            Path(args.key),
            namespace=args.namespace,
            identity=args.identity,
        )
    elif args.cmd == "verify":
        res = verify_signature(
            Path(args.file),
            Path(args.signature),
            Path(args.allowed_signers),
            identity=args.identity,
            namespace=args.namespace,
            krl_path=Path(args.krl) if args.krl else None,
        )
    else:
        ap.error(f"unknown subcommand: {args.cmd}")
        return 2

    if args.as_json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        if res.get("ok"):
            print(json.dumps(res, sort_keys=True))
        else:
            sys.stderr.write(f"error: {res.get('error')}\n")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
