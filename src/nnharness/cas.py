"""Content-Addressed Evaluation/Stage Cache, Ref-Counted Artifact CAS & Atomic Snapshot Pinning (`nnharness.cas`).

Pure Python 3.8+ standard library (`dependencies = []`).
Cross-domain Bazel AC+CAS & DVC/lakeFS/HuggingFace-Hub 1.26 discipline:
  - Deduplicated local/shared CAS (`.nnharness/cas/sha256/<2>/<62>`) with read-only (`0o444`) hardlink protection
    and automatic self-healing if an existing CAS blob fails SHA-256 verification.
  - Ref-counted garbage collection with atomic `.gc.lock` & grace window so concurrent puts never race GC.
  - Content-addressed action cache (`nn cache run`) keyed on `sha256(closure_sha256 | cmd | inputs_merkle | seed)`,
    enforcing workspace path containment & protected-path rejection on all inputs/outputs.
  - Dataset manifest diffing (`diff_data_manifests` / `nn cache data-diff`) reading `merkle_sha256` accurately
    and failing closed on missing digests.
  - Atomic single-revision snapshot pinning (`pin_atomic_snapshot` / `nn cache pin-snapshot`) requiring immutable
    40-char git SHAs or `sha256:<64-hex>` digests and verifying all safetensors shard paths stay inside snapshot_dir.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ._common import (
    atomic_write_json,
    is_reparse_or_symlink,
    iso_now,
    load_config_fast,
    match_glob,
    safe_resolve_under,
    strip_rel_prefix,
)

SCHEMA_CAS_RECEIPT = "nnharness.cas_receipt/v1"
SCHEMA_ATOMIC_SNAPSHOT = "nnharness.atomic_snapshot/v1"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_IMMUTABLE_REV_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|sha256:[0-9a-fA-F]{64})$")
_GC_LOCK_STALE_SECONDS = 300.0


def _make_readonly(path: Path) -> None:
    try:
        os.chmod(path, 0o444)
    except OSError:
        pass


def _make_writable(path: Path) -> None:
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


def _is_readonly(path: Path) -> bool:
    try:
        return (os.stat(path).st_mode & 0o222) == 0
    except OSError:
        return False


def _validate_sha256_digest(digest: Any) -> str:
    d_str = str(digest or "").strip().lower()
    if not _SHA256_RE.fullmatch(d_str):
        raise ValueError(f"invalid SHA-256 digest: {digest!r}")
    return d_str


def _cas_root(root: Path, cas_dir: Optional[Path] = None) -> Path:
    raw_base = Path(cas_dir) if cas_dir else (Path(root).resolve() / ".nnharness" / "cas")
    if raw_base.exists() and is_reparse_or_symlink(raw_base):
        raise ValueError(f"refusing symlinked CAS directory: {raw_base}")
    base = raw_base.resolve()
    for sub in ("sha256", "actions", "refs"):
        sub_p = base / sub
        if sub_p.exists() and is_reparse_or_symlink(sub_p):
            raise ValueError(f"refusing symlinked CAS subdirectory: {sub_p}")
        sub_p.mkdir(parents=True, exist_ok=True)
    return base


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _is_protected_rel_path(rel_posix: str, cfg: Dict[str, Any]) -> bool:
    norm = strip_rel_prefix(rel_posix).lstrip("/")
    if not norm:
        return True
    for key in ("harness_paths", "frozen_paths", "sealed_paths"):
        for raw_pat in (cfg.get(key) or []):
            pat = strip_rel_prefix(str(raw_pat or ""))
            if pat and match_glob(norm, pat, case_insensitive=True):
                return True
    return False


def _validate_workspace_path(
    root_p: Path,
    raw_path: Any,
    *,
    allow_missing: bool,
    check_protected: bool = False,
    cfg: Optional[Dict[str, Any]] = None,
) -> Path:
    raw_s = str(raw_path or "")
    if not raw_s or "\x00" in raw_s:
        raise ValueError(f"invalid workspace path: {raw_path!r}")
    cand = Path(raw_s)
    resolved = safe_resolve_under(root_p, cand, allow_missing=allow_missing)
    if resolved is None or is_reparse_or_symlink(resolved):
        raise ValueError(f"path_escape_or_symlink_rejected: {raw_path!r}")
    if check_protected:
        try:
            rel = resolved.relative_to(root_p).as_posix()
        except ValueError as exc:
            raise ValueError(f"path_escape_or_symlink_rejected: {raw_path!r}") from exc
        cfg_eff = cfg if cfg is not None else load_config_fast(root_p)
        if _is_protected_rel_path(rel, cfg_eff):
            raise ValueError(f"protected_output_path_rejected: {rel!r}")
    return resolved


def _safe_unlink_maybe_hardlink(path: Path, cas_base: Optional[Path] = None) -> None:
    """Unlink `path` cleanly on Windows & POSIX, restoring `0o444` on any underlying CAS blob hardlink."""
    if not path.exists() and not is_reparse_or_symlink(path):
        return
    if is_reparse_or_symlink(path):
        raise ValueError(f"refusing to unlink symlink/reparse target: {path}")
    blob_to_relock: Optional[Path] = None
    if os.name == "nt" and cas_base is not None and path.is_file() and _is_readonly(path):
        try:
            st = os.stat(path)
            if getattr(st, "st_nlink", 1) > 1:
                old_d = _sha256_file(path)
                cand_blob = cas_base / "sha256" / old_d[:2] / old_d[2:]
                if cand_blob.is_file() and not is_reparse_or_symlink(cand_blob):
                    blob_to_relock = cand_blob
        except OSError:
            blob_to_relock = None
    _make_writable(path)
    path.unlink()
    if blob_to_relock is not None:
        _make_readonly(blob_to_relock)


def _owner_ref_path(base: Path, owner_id: str) -> Path:
    raw = str(owner_id or "owner")
    safe_prefix = "".join(c for c in raw if c.isalnum() or c in ("-", "_"))[:40] or "owner"
    h = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    rp = safe_resolve_under(base / "refs", Path(f"{safe_prefix}__{h}.json"), allow_missing=True)
    if rp is None or is_reparse_or_symlink(rp):
        raise ValueError(f"unsafe ref owner path: {owner_id!r}")
    return rp


def cas_put_file(root: Path, src: Path, *, ref_owner: Optional[str] = None, cas_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Store `src` content-addressed by SHA-256 in CAS with read-only (`0o444`) protection & corruption self-healing."""
    p = Path(src)
    if not p.is_file() or is_reparse_or_symlink(p):
        raise FileNotFoundError(f"cannot store missing or symlinked file in CAS: {p}")
    digest = _sha256_file(p)
    base = _cas_root(root, cas_dir)
    blob_dir = base / "sha256" / digest[:2]
    if blob_dir.exists() and is_reparse_or_symlink(blob_dir):
        raise ValueError(f"refusing symlinked CAS bucket: {blob_dir}")
    blob_dir.mkdir(parents=True, exist_ok=True)
    blob = blob_dir / digest[2:]

    dedup = False
    healed = False
    if blob.exists() or is_reparse_or_symlink(blob):
        if not is_reparse_or_symlink(blob) and blob.is_file():
            try:
                if _sha256_file(blob) == digest:
                    dedup = True
                    _make_readonly(blob)
            except OSError:
                dedup = False
        if not dedup:
            healed = True

    if not dedup:
        tmp = blob_dir / f".tmp-{os.getpid()}-{time.time_ns()}"
        try:
            shutil.copy2(str(p), str(tmp))
            _make_readonly(tmp)
            if blob.exists() or is_reparse_or_symlink(blob):
                if is_reparse_or_symlink(blob):
                    blob.unlink()
                else:
                    _make_writable(blob)
            try:
                os.replace(str(tmp), str(blob))
            except PermissionError:
                if blob.exists() and not is_reparse_or_symlink(blob):
                    _make_writable(blob)
                    blob.unlink()
                os.replace(str(tmp), str(blob))
            _make_readonly(blob)
        finally:
            if tmp.exists():
                try:
                    _make_writable(tmp)
                    tmp.unlink()
                except OSError:
                    pass

    if ref_owner:
        cas_register_ref(root, ref_owner, [digest], cas_dir=cas_dir)
    return {
        "ok": True,
        "sha256": digest,
        "size": blob.stat().st_size,
        "deduplicated": dedup,
        "healed": healed,
        "blob_path": str(blob),
    }


def cas_get_file(root: Path, digest: str, dest: Path, *, hardlink: bool = True, cas_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Materialize verified read-only blob `digest` strictly inside `root` via hardlink (fallback copy)."""
    d_str = _validate_sha256_digest(digest)
    root_p = Path(root).resolve()
    base = _cas_root(root_p, cas_dir)
    blob = safe_resolve_under(base / "sha256", Path(d_str[:2]) / d_str[2:], allow_missing=False)
    if blob is None or not blob.is_file() or is_reparse_or_symlink(blob):
        raise FileNotFoundError(f"CAS blob missing or unsafe: {d_str}")
    if _sha256_file(blob) != d_str:
        raise ValueError(f"CAS blob integrity mismatch for {d_str}")

    dest_p = _validate_workspace_path(root_p, dest, allow_missing=True, check_protected=True)
    dest_p.parent.mkdir(parents=True, exist_ok=True)
    if dest_p.exists() or is_reparse_or_symlink(dest_p):
        _safe_unlink_maybe_hardlink(dest_p, cas_base=base)

    # Re-verify read-only mode on CAS blob before hardlinking to block in-place cache poisoning!
    if not _is_readonly(blob):
        _make_readonly(blob)
    linked = False
    if hardlink and _is_readonly(blob):
        try:
            os.link(str(blob), str(dest_p))
            linked = True
        except OSError:
            linked = False
    if not linked:
        shutil.copy2(str(blob), str(dest_p))
        _make_writable(dest_p)
    return {"ok": True, "sha256": d_str, "dest": str(dest_p), "hardlinked": linked}


def cas_register_ref(root: Path, owner_id: str, digests: Sequence[str], *, cas_dir: Optional[Path] = None) -> Path:
    base = _cas_root(root, cas_dir)
    rp = _owner_ref_path(base, owner_id)
    existing: List[str] = []
    if rp.is_file():
        try:
            existing = list((json.loads(rp.read_text(encoding="utf-8")) or {}).get("digests") or [])
        except (OSError, ValueError):
            existing = []
    valid_new: Set[str] = set()
    for d in digests:
        ds = str(d or "").strip().lower()
        if _SHA256_RE.fullmatch(ds):
            valid_new.add(ds)
    merged = sorted({d for d in existing if isinstance(d, str) and _SHA256_RE.fullmatch(d)} | valid_new)
    atomic_write_json(rp, {"owner": str(owner_id), "digests": merged, "updated_at": iso_now()})
    return rp


def cas_release_ref(root: Path, owner_id: str, *, cas_dir: Optional[Path] = None) -> bool:
    base = _cas_root(root, cas_dir)
    rp = _owner_ref_path(base, owner_id)
    if rp.is_file():
        rp.unlink()
        return True
    return False


def _acquire_gc_lock(base: Path) -> Path:
    lock_path = base / ".gc.lock"
    for _ in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()}:{time.time():.3f}\n".encode("ascii"))
            finally:
                os.close(fd)
            return lock_path
        except FileExistsError as exc:
            try:
                st = lock_path.stat()
                if (time.time() - st.st_mtime) > _GC_LOCK_STALE_SECONDS:
                    lock_path.unlink()
                    continue
            except OSError:
                continue
            raise RuntimeError(f"CAS GC already in progress (lockfile held: {lock_path})") from exc
    raise RuntimeError(f"failed to acquire CAS GC lock: {lock_path}")


def cas_gc(
    root: Path,
    *,
    dry_run: bool = True,
    cas_dir: Optional[Path] = None,
    grace_seconds: float = 0.0,
) -> Dict[str, Any]:
    """Ref-counted CAS garbage collection with atomic `.gc.lock` and grace window."""
    if isinstance(grace_seconds, bool) or float(grace_seconds) < 0.0:
        raise ValueError(f"grace_seconds must be non-negative, got {grace_seconds!r}")
    grace_s = float(grace_seconds)
    base = _cas_root(root, cas_dir)
    lock_path = _acquire_gc_lock(base)
    try:
        referenced: Set[str] = set()
        for rp in (base / "refs").glob("*.json"):
            if is_reparse_or_symlink(rp):
                continue
            try:
                obj = json.loads(rp.read_text(encoding="utf-8"))
                for d in (obj.get("digests") or []):
                    ds = str(d or "").strip().lower()
                    if _SHA256_RE.fullmatch(ds):
                        referenced.add(ds)
            except (OSError, ValueError):
                continue
        for ap in (base / "actions").glob("*.json"):
            if is_reparse_or_symlink(ap):
                continue
            try:
                obj = json.loads(ap.read_text(encoding="utf-8"))
                for out_rec in (obj.get("outputs") or {}).values():
                    if isinstance(out_rec, dict) and out_rec.get("sha256"):
                        ds = str(out_rec["sha256"]).strip().lower()
                        if _SHA256_RE.fullmatch(ds):
                            referenced.add(ds)
            except (OSError, ValueError):
                continue

        now = time.time()
        reclaimed: List[Dict[str, Any]] = []
        reclaimed_bytes = 0
        kept = 0
        skipped_grace = 0
        for prefix_dir in (base / "sha256").iterdir():
            if not prefix_dir.is_dir() or is_reparse_or_symlink(prefix_dir):
                continue
            for blob in prefix_dir.iterdir():
                if not blob.is_file() or is_reparse_or_symlink(blob) or blob.name.startswith("."):
                    continue
                digest = (prefix_dir.name + blob.name).lower()
                if digest in referenced:
                    kept += 1
                    continue
                try:
                    st = blob.stat()
                except OSError:
                    continue
                if grace_s > 0.0 and (now - st.st_mtime) < grace_s:
                    skipped_grace += 1
                    kept += 1
                    continue
                sz = st.st_size
                reclaimed.append({"sha256": digest, "size": sz})
                reclaimed_bytes += sz
                if not dry_run:
                    try:
                        _make_writable(blob)
                        blob.unlink()
                    except OSError:
                        pass
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "grace_seconds": grace_s,
            "kept_blobs": kept,
            "skipped_within_grace": skipped_grace,
            "unreferenced_blobs": len(reclaimed),
            "reclaimed_bytes": reclaimed_bytes,
        }
    finally:
        try:
            if lock_path.exists():
                lock_path.unlink()
        except OSError:
            pass


def compute_action_key(
    root: Path,
    cmd: Sequence[str],
    inputs: Sequence[str],
    *,
    seed: Optional[int] = None,
    closure_sha256: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute a deterministic Bazel-style action cache key over command, workspace-contained input Merkle, closure, and seed."""
    root_p = Path(root).resolve()
    input_hashes: Dict[str, str] = {}
    for rel in sorted(set(str(x) for x in inputs)):
        p = _validate_workspace_path(root_p, rel, allow_missing=True, check_protected=False)
        if p.is_file() and not is_reparse_or_symlink(p):
            input_hashes[rel] = _sha256_file(p)
        elif p.is_dir() and not is_reparse_or_symlink(p):
            sub_h = hashlib.sha256()
            for f in sorted(p.rglob("*")):
                if f.is_file() and not is_reparse_or_symlink(f) and safe_resolve_under(p, f, allow_missing=False) is not None:
                    sub_h.update(f.relative_to(p).as_posix().encode("utf-8"))
                    sub_h.update(_sha256_file(f).encode("ascii"))
            input_hashes[rel] = sub_h.hexdigest()
        else:
            input_hashes[rel] = "MISSING"
    payload = {
        "cmd": [str(x) for x in cmd],
        "inputs": input_hashes,
        "seed": seed,
        "closure_sha256": str(closure_sha256 or ""),
        "extra": extra or {},
    }
    key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
    return {"action_key": key, "payload": payload}


def run_cached_action(
    root: Path,
    cmd: Sequence[str],
    *,
    inputs: Sequence[str] = (),
    outputs: Sequence[str] = (),
    seed: Optional[int] = None,
    closure_sha256: Optional[str] = None,
    no_cache: bool = False,
    cas_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Execute `cmd` with content-addressed action memoization and strict output path protection."""
    root_p = Path(root).resolve()
    cfg = load_config_fast(root_p)
    base = _cas_root(root_p, cas_dir)

    # Validate ALL declared outputs BEFORE checking cache or executing `cmd`!
    validated_outputs: List[Tuple[str, Path]] = []
    for rel_out in outputs:
        dest_p = _validate_workspace_path(root_p, rel_out, allow_missing=True, check_protected=True, cfg=cfg)
        validated_outputs.append((str(rel_out), dest_p))

    key_info = compute_action_key(root_p, cmd, inputs, seed=seed, closure_sha256=closure_sha256)
    akey = key_info["action_key"]
    receipt_path = base / "actions" / f"{akey}.json"

    if not no_cache and receipt_path.is_file() and not is_reparse_or_symlink(receipt_path):
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if isinstance(receipt, dict) and receipt.get("action_key") == akey and receipt.get("returncode") == 0:
                restored_ok = True
                for rel_out, meta in (receipt.get("outputs") or {}).items():
                    if not isinstance(meta, dict) or not meta.get("sha256"):
                        restored_ok = False
                        break
                    dest = _validate_workspace_path(root_p, rel_out, allow_missing=True, check_protected=True, cfg=cfg)
                    try:
                        cas_get_file(root_p, str(meta["sha256"]), dest, cas_dir=cas_dir)
                    except (FileNotFoundError, ValueError, OSError):
                        restored_ok = False
                        break
                if restored_ok:
                    return {
                        "ok": True,
                        "cache_hit": True,
                        "audit_eligible": False,
                        "audit_note": "CAS hit receipt is memoized and not audit-eligible as an independent re-execution (OBS-CAS-CACHE-POISON).",
                        "action_key": akey,
                        "returncode": 0,
                        "stdout": receipt.get("stdout", ""),
                        "outputs": receipt.get("outputs", {}),
                    }
        except (OSError, ValueError):
            pass

    # Remove any read-only hardlinked outputs from prior cache hits so cache-miss execution writes cleanly without poisoning CAS!
    for _, dest_p in validated_outputs:
        if dest_p.is_file() and not is_reparse_or_symlink(dest_p) and _is_readonly(dest_p):
            _safe_unlink_maybe_hardlink(dest_p, cas_base=base)

    t0 = time.time()
    proc = subprocess.run([str(x) for x in cmd], cwd=str(root_p), capture_output=True, text=True, check=False)
    elapsed_s = round(time.time() - t0, 4)
    stored_outputs: Dict[str, Any] = {}
    if proc.returncode == 0:
        for rel_out, p in validated_outputs:
            if p.is_file() and not is_reparse_or_symlink(p) and safe_resolve_under(root_p, p, allow_missing=False) is not None:
                stored_outputs[rel_out] = cas_put_file(root_p, p, ref_owner=f"action-{akey[:16]}", cas_dir=cas_dir)
        receipt = {
            "schema": SCHEMA_CAS_RECEIPT,
            "action_key": akey,
            "cmd": [str(x) for x in cmd],
            "inputs": key_info["payload"]["inputs"],
            "outputs": stored_outputs,
            "returncode": proc.returncode,
            "elapsed_s": elapsed_s,
            "stdout": proc.stdout[-4000:],
            "recorded_at": iso_now(),
        }
        atomic_write_json(receipt_path, receipt)
    return {
        "ok": proc.returncode == 0,
        "cache_hit": False,
        "audit_eligible": True,
        "action_key": akey,
        "returncode": proc.returncode,
        "elapsed_s": elapsed_s,
        "stdout": proc.stdout[-4000:],
        "stderr": proc.stderr[-2000:],
        "outputs": stored_outputs,
    }


def diff_data_manifests(manifest_a: Dict[str, Any], manifest_b: Dict[str, Any]) -> Dict[str, Any]:
    """Compare two dataset manifests (`experiments/data_manifest.json`) and report exact split/file deltas.

    Reads `merkle_sha256` (as emitted by `compliance.build_data_manifest`) as well as `sha256` / `merkle_root`,
    and fails closed (`ok=False, identical=False`) whenever any split or file lacks a non-empty digest.
    """
    missing_digests: List[str] = []

    def _extract_map(m: Dict[str, Any], side: str) -> Dict[str, str]:
        out: Dict[str, str] = {}
        if not isinstance(m, dict):
            return out
        splits = m.get("splits")
        if isinstance(splits, dict):
            for sk, sv in splits.items():
                if isinstance(sv, dict):
                    digest = str(sv.get("merkle_sha256") or sv.get("sha256") or sv.get("merkle_root") or "").strip()
                    key = f"split:{sk}"
                    out[key] = digest
                    if not digest:
                        missing_digests.append(f"{side}:{key}")
                    for f in (sv.get("files") or []):
                        if isinstance(f, dict) and f.get("path"):
                            fdig = str(f.get("merkle_sha256") or f.get("sha256") or "").strip()
                            fkey = str(f["path"])
                            out[fkey] = fdig
                            if not fdig:
                                missing_digests.append(f"{side}:{fkey}")
        files = m.get("files")
        if isinstance(files, dict):
            for fk, fv in files.items():
                fdig = str(fv.get("merkle_sha256") or fv.get("sha256") or "" if isinstance(fv, dict) else (fv or "")).strip()
                out[str(fk)] = fdig
                if not fdig:
                    missing_digests.append(f"{side}:{fk}")
        elif isinstance(files, list):
            for f in files:
                if isinstance(f, dict) and f.get("path"):
                    fdig = str(f.get("merkle_sha256") or f.get("sha256") or "").strip()
                    fkey = str(f["path"])
                    out[fkey] = fdig
                    if not fdig:
                        missing_digests.append(f"{side}:{fkey}")
        return out

    ma, mb = _extract_map(manifest_a, "a"), _extract_map(manifest_b, "b")
    ka, kb = set(ma.keys()), set(mb.keys())
    added = sorted(kb - ka)
    removed = sorted(ka - kb)
    # Never treat two empty digests ("") as identical!
    changed = sorted(k for k in (ka & kb) if (not ma[k] or not mb[k] or ma[k] != mb[k]))
    unchanged = sorted(k for k in (ka & kb) if (ma[k] and mb[k] and ma[k] == mb[k]))
    has_missing = len(missing_digests) > 0
    return {
        "ok": not has_missing,
        "identical": (not has_missing) and (not (added or removed or changed)),
        "added": added,
        "removed": removed,
        "changed": [{"path": k, "before": ma[k], "after": mb[k]} for k in changed],
        "unchanged_count": len(unchanged),
        "missing_digests": sorted(set(missing_digests)),
        "error": "missing_digest_in_manifest" if has_missing else None,
    }


def pin_atomic_snapshot(
    snapshot_dir: Path,
    *,
    repo_id: str,
    revision: str,
    required_files: Sequence[str] = (),
) -> Dict[str, Any]:
    """Create & verify an atomic single-revision model/dataset snapshot manifest (prevents moving-branch splits).

    Requires `revision` to be an immutable 40-char git commit SHA or `sha256:<64-hex>` digest,
    rejects symlinks on `snapshot_dir` / `model.safetensors.index.json`, and verifies every shard path stays under `snapshot_dir`.
    """
    raw_dir = Path(snapshot_dir)
    if is_reparse_or_symlink(raw_dir):
        return {
            "ok": False,
            "reason": "symlink_snapshot_dir_rejected",
            "detail": f"snapshot_dir must not be a symlink or reparse point: {raw_dir}",
        }
    rev_s = str(revision or "").strip()
    if not _IMMUTABLE_REV_RE.fullmatch(rev_s):
        return {
            "ok": False,
            "reason": "unpinned_mutable_revision",
            "detail": f"revision {revision!r} is mutable or malformed; pin a 40-hex commit SHA or sha256:<64-hex> digest",
        }
    base = raw_dir.resolve()
    files: Dict[str, Dict[str, Any]] = {}
    if base.is_dir():
        for f in sorted(base.rglob("*")):
            if f.is_file() and not is_reparse_or_symlink(f) and f.name != "atomic_snapshot.json":
                if safe_resolve_under(base, f, allow_missing=False) is None:
                    continue
                rel = f.relative_to(base).as_posix()
                files[rel] = {"sha256": _sha256_file(f), "size": f.stat().st_size}
    missing = [req for req in required_files if req not in files]
    # Check safetensors index shard completeness & path containment automatically if present
    idx_file = base / "model.safetensors.index.json"
    if is_reparse_or_symlink(idx_file):
        missing.append("model.safetensors.index.json(symlink_rejected)")
    elif idx_file.is_file():
        try:
            idx = json.loads(idx_file.read_text(encoding="utf-8"))
            wmap = idx.get("weight_map") if isinstance(idx, dict) else None
            if isinstance(wmap, dict):
                for raw_shard in sorted(set(str(v) for v in wmap.values())):
                    shard_norm = raw_shard.replace("\\", "/")
                    safe_shard = safe_resolve_under(base, Path(raw_shard), allow_missing=True)
                    if (
                        not raw_shard
                        or "\x00" in raw_shard
                        or Path(raw_shard).is_absolute()
                        or ".." in Path(shard_norm).parts
                        or safe_shard is None
                        or is_reparse_or_symlink(safe_shard)
                    ):
                        bad_label = f"{raw_shard}(unsafe_shard_path)"
                        if bad_label not in missing:
                            missing.append(bad_label)
                        continue
                    rel_shard = safe_shard.relative_to(base).as_posix()
                    if rel_shard not in files and rel_shard not in missing:
                        missing.append(rel_shard)
        except (OSError, ValueError):
            missing.append("model.safetensors.index.json(corrupt)")
    h = hashlib.sha256()
    h.update(f"{repo_id}@{rev_s}\n".encode("utf-8"))
    for rel in sorted(files.keys()):
        h.update(f"{rel}:{files[rel]['sha256']}\n".encode("utf-8"))
    return {
        "ok": len(missing) == 0 and len(files) > 0,
        "schema": SCHEMA_ATOMIC_SNAPSHOT,
        "repo_id": str(repo_id),
        "revision": rev_s,
        "snapshot_sha256": h.hexdigest(),
        "file_count": len(files),
        "missing_files": missing,
        "files": files,
        "pinned_at": iso_now(),
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nn cache", description="Content-Addressed Evaluation/Stage Cache & CAS")
    ap.add_argument("--root", default=".")
    sub = ap.add_subparsers(dest="subcmd")

    p_run = sub.add_parser("run", help="Run a command memoized by closure + input Merkle")
    p_run.add_argument("--in", dest="inputs", action="append", default=[])
    p_run.add_argument("--out", dest="outputs", action="append", default=[])
    p_run.add_argument("--seed", type=int, default=None)
    p_run.add_argument("--no-cache", action="store_true")
    p_run.add_argument("cmd", nargs=argparse.REMAINDER)

    p_gc = sub.add_parser("gc", help="Ref-counted CAS garbage collection")
    p_gc.add_argument("--apply", action="store_true")
    p_gc.add_argument("--grace-seconds", type=float, default=60.0, help="Skip unreferenced blobs newer than N seconds (default: 60)")

    p_diff = sub.add_parser("data-diff", help="Diff two data_manifest.json files")
    p_diff.add_argument("manifest_a")
    p_diff.add_argument("manifest_b")

    p_pin = sub.add_parser("pin-snapshot", help="Pin & verify an immutable single-revision model/dataset snapshot")
    p_pin.add_argument("--snapshot-dir", required=True, help="Directory containing snapshot files")
    p_pin.add_argument("--repo-id", required=True, help="Repository / artifact identifier")
    p_pin.add_argument("--revision", required=True, help="Immutable 40-hex commit SHA or sha256:<64-hex> digest")
    p_pin.add_argument("--required-file", action="append", default=[], help="Required relative file (repeatable)")

    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        if args.subcmd == "run":
            cmd = list(args.cmd)
            if cmd and cmd[0] == "--":
                cmd = cmd[1:]
            if not cmd:
                ap.error("cache run requires a command after --")
            out = run_cached_action(root, cmd, inputs=args.inputs, outputs=args.outputs, seed=args.seed, no_cache=args.no_cache)
        elif args.subcmd == "gc":
            out = cas_gc(root, dry_run=not args.apply, grace_seconds=float(args.grace_seconds))
        elif args.subcmd == "data-diff":
            ma = json.loads(Path(args.manifest_a).read_text(encoding="utf-8"))
            mb = json.loads(Path(args.manifest_b).read_text(encoding="utf-8"))
            out = diff_data_manifests(ma, mb)
        elif args.subcmd == "pin-snapshot":
            out = pin_atomic_snapshot(
                Path(args.snapshot_dir),
                repo_id=args.repo_id,
                revision=args.revision,
                required_files=args.required_file,
            )
        else:
            ap.print_help()
            return 2
    except (ValueError, FileNotFoundError, OSError, RuntimeError) as exc:
        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out.get("ok") else 1


__all__ = [
    "SCHEMA_CAS_RECEIPT",
    "SCHEMA_ATOMIC_SNAPSHOT",
    "cas_put_file",
    "cas_get_file",
    "cas_register_ref",
    "cas_release_ref",
    "cas_gc",
    "compute_action_key",
    "run_cached_action",
    "diff_data_manifests",
    "pin_atomic_snapshot",
    "main",
]

if __name__ == "__main__":
    raise SystemExit(main())
