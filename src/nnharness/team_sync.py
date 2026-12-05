"""Serverless 2-20 Engineer Team Sync with Signed Merkle-DAG, CRDT Merge & Trace-Scoped Redaction (`nnharness.team_sync`).

Pure Python 3.8+ standard library (`dependencies = []`).
Solves team collaboration with $0 server ops across shared filesystems, Git orphan branches (`refs/nn-exp/*`),
and SSH/rsync/S3/HF Hub CLI remotes:
  - Per-node append-only content-addressed Run Packs (`pack_id`, `node_id`, `run_id`, `manifest_sha256`).
  - Optional OpenSSH Ed25519 pack signing & fail-closed verification (`nnharness.team_pack/v1`).
  - Replay-idempotent merge: identical re-submissions count once; genuine amendments keep lineage;
    existing local runs are NEVER overwritten; divergent concurrent edits surface explicit CRDT conflicts.
  - Strict trace-scoped access redaction (`--scope metrics-only|full`) + pre-push secret/PII scan gate.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import _scrub, compliance, signing
from ._common import atomic_write_json, is_reparse_or_symlink, iso_now, load_config_fast, safe_resolve_under

SCHEMA_TEAM_PACK = "nnharness.team_pack/v1"
SCHEMA_TEAM_SYNC_REPORT = "nnharness.team_sync_report/v1"
TEAM_PACK_NAMESPACE = SCHEMA_TEAM_PACK

MAX_REMOTE_PACK_BYTES = 4 * 1024 * 1024  # 4 MiB ceiling per remote pack

_ALLOWED_PACK_FILES = frozenset({
    "manifest.json",
    "result.json",
    "score.json",
    "metrics.jsonl",
    "config.json",
})
_METRICS_ONLY_MANIFEST_ALLOWLIST = frozenset({
    "run_id",
    "name",
    "state",
    "seed",
    "created_at",
    "created_ts",
    "team_node_id",
    "commit",
    "git_commit",
})
_SENSITIVE_FIELDS = (
    "prompt",
    "prompts",
    "raw_prompt",
    "trace",
    "traces",
    "inputs",
    "outputs",
    "sealed_label",
    "expected_label",
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_WIN_RESERVED_NAMES = frozenset({
    "CON",
    "PRN",
    "AUX",
    "NUL",
    "COM1",
    "COM2",
    "COM3",
    "COM4",
    "COM5",
    "COM6",
    "COM7",
    "COM8",
    "COM9",
    "LPT1",
    "LPT2",
    "LPT3",
    "LPT4",
    "LPT5",
    "LPT6",
    "LPT7",
    "LPT8",
    "LPT9",
})
_SAFE_GIT_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,199}$")
_SAFE_GIT_REF_RE = re.compile(r"^refs/[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_GIT_HARDENED_PREFIX = [
    "git",
    "-c",
    "core.fsmonitor=",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "protocol.ext.allow=never",
]


def _validate_safe_id(val: Any, label: str) -> str:
    """Strictly validate `run_id` / `node_id` against traversal, path separators, NULs, and Windows reserved names."""
    if not isinstance(val, str):
        raise ValueError(f"invalid {label}: must be a non-empty string")
    s = val.strip()
    if (
        not s
        or s != val
        or "\x00" in s
        or "/" in s
        or "\\" in s
        or ":" in s
        or ".." in s
        or s.endswith(".")
        or not _SAFE_ID_RE.fullmatch(s)
    ):
        raise ValueError(f"invalid {label}: {val!r}")
    stem = s.split(".", 1)[0].upper()
    if stem in _WIN_RESERVED_NAMES:
        raise ValueError(f"invalid {label} (Windows reserved device name): {val!r}")
    return s


def _validate_git_remote(remote: str) -> str:
    s = str(remote or "").strip()
    if not s or s.startswith("-") or "\x00" in s or ".." in s or not _SAFE_GIT_REMOTE_RE.fullmatch(s):
        raise ValueError(f"invalid git remote: {remote!r}")
    return s


def _validate_git_ref(ref_name: str) -> str:
    s = str(ref_name or "").strip()
    if (
        not s
        or s.startswith("-")
        or "\x00" in s
        or ".." in s
        or "//" in s
        or s.endswith("/")
        or s.endswith(".lock")
        or not _SAFE_GIT_REF_RE.fullmatch(s)
    ):
        raise ValueError(f"invalid git ref_name: {ref_name!r}")
    return s


def _default_node_id() -> str:
    raw = f"{platform.node()}-{os.environ.get('USER') or os.environ.get('USERNAME') or 'dev'}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _redact_for_scope(obj: Any, scope: str, *, cfg: Optional[Dict[str, Any]] = None) -> Any:
    cleaned = compliance.scrub_pii_and_secrets_obj(obj, cfg=cfg, redact_paths=True)
    if scope != "metrics-only":
        return cleaned
    return _strip_sensitive_fields_metrics_only(cleaned)


def _strip_sensitive_fields_metrics_only(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(sf in kl for sf in _SENSITIVE_FIELDS):
                out[k] = "[REDACTED:metrics-only]"
            else:
                out[k] = _strip_sensitive_fields_metrics_only(v)
        return out
    if isinstance(obj, list):
        return [_strip_sensitive_fields_metrics_only(x) for x in obj]
    return obj


def _filter_manifest_metrics_only(manifest_obj: Dict[str, Any], *, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Strict allowlist for `manifest.json` under `--scope metrics-only`."""
    filtered: Dict[str, Any] = {}
    for k in sorted(_METRICS_ONLY_MANIFEST_ALLOWLIST):
        if k in manifest_obj:
            filtered[k] = manifest_obj[k]
    return compliance.scrub_pii_and_secrets_obj(filtered, cfg=cfg, redact_paths=True)


def scan_pack_for_secrets(pack: Dict[str, Any], *, cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """Pre-push secret & PII scan gate over a Team Run Pack (excluding armored SSH signature metadata)."""
    if not isinstance(pack, dict):
        return ["invalid_pack_object"]
    body_for_scan = {k: v for k, v in pack.items() if k != "signature"}
    serialized = json.dumps(body_for_scan, sort_keys=True, ensure_ascii=False)
    findings = list(compliance.detect_pii_or_secrets(serialized))
    if _scrub.scrub_text(serialized, cfg, redact_paths=True) != serialized:
        if "sealed_token_or_path" not in findings:
            findings.append("sealed_token_or_path")
    return sorted(set(findings))


def _canonical_pack_bytes(body: Dict[str, Any]) -> bytes:
    verify_body = {k: v for k, v in body.items() if k not in ("pack_sha256", "created_at", "signature")}
    return json.dumps(verify_body, sort_keys=True).encode("utf-8")


def _parse_allowed_signers_principals(signers_path: Path) -> List[str]:
    principals: List[str] = []
    try:
        for raw_ln in signers_path.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = raw_ln.strip()
            if not ln or ln.startswith("#"):
                continue
            first_tok = ln.split()[0]
            for part in first_tok.split(","):
                p = part.strip()
                if p and not any(ch in p for ch in ("*", "?", "!")) and signing._valid_identity(p):
                    if p not in principals:
                        principals.append(p)
    except OSError:
        return []
    return principals


def _sign_pack_payload(
    payload_bytes: bytes,
    sign_key: Path,
    *,
    identity: str = signing.DEFAULT_IDENTITY,
) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="nn-team-sign-") as td:
        tmp_p = Path(td) / "pack_payload.json"
        tmp_p.write_bytes(payload_bytes)
        sig_res = signing.sign_file(
            tmp_p,
            Path(sign_key),
            namespace=TEAM_PACK_NAMESPACE,
            identity=identity,
        )
        if not sig_res.get("ok") or not sig_res.get("signature"):
            raise ValueError(f"team pack signing failed: {sig_res.get('error')}")
        sig_text = Path(str(sig_res["signature"])).read_text(encoding="utf-8")
        return {
            "namespace": TEAM_PACK_NAMESPACE,
            "identity": identity,
            "payload_sha256": hashlib.sha256(payload_bytes).hexdigest(),
            "ssh_signature": sig_text,
        }


def _verify_pack_signature(
    payload_bytes: bytes,
    sig_obj: Any,
    allowed_signers: Path,
    *,
    expected_identity: Optional[str] = None,
) -> Dict[str, Any]:
    if not isinstance(sig_obj, dict):
        raise ValueError("invalid_pack_signature: signature field must be an object")
    ns = str(sig_obj.get("namespace") or "").strip()
    if ns != TEAM_PACK_NAMESPACE:
        raise ValueError(f"invalid_pack_signature: wrong namespace {ns!r} (expected {TEAM_PACK_NAMESPACE!r})")
    sig_text = sig_obj.get("ssh_signature")
    if not isinstance(sig_text, str) or "BEGIN SSH SIGNATURE" not in sig_text:
        raise ValueError("invalid_pack_signature: missing or malformed ssh_signature")
    signers_p = Path(allowed_signers).resolve()
    if is_reparse_or_symlink(Path(allowed_signers)) or not signers_p.is_file():
        raise ValueError(f"invalid_pack_signature: allowed_signers unavailable: {allowed_signers}")
    authorized = _parse_allowed_signers_principals(signers_p)
    if not authorized:
        raise ValueError("invalid_pack_signature: no authorized concrete principals in allowed_signers")
    claimed_id = str(sig_obj.get("identity") or "").strip()
    if expected_identity is not None and str(expected_identity).strip():
        eff_id = str(expected_identity).strip()
        if claimed_id and claimed_id != eff_id:
            raise ValueError(f"invalid_pack_signature: claimed identity {claimed_id!r} != expected {eff_id!r}")
    elif claimed_id:
        if claimed_id not in authorized:
            raise ValueError(f"invalid_pack_signature: identity {claimed_id!r} is not authorized in allowed_signers")
        eff_id = claimed_id
    elif signing.DEFAULT_IDENTITY in authorized:
        eff_id = signing.DEFAULT_IDENTITY
    elif len(authorized) == 1:
        eff_id = authorized[0]
    else:
        raise ValueError("invalid_pack_signature: ambiguous signer identity; specify expected identity")

    if not signing._valid_identity(eff_id):
        raise ValueError(f"invalid_pack_signature: invalid identity {eff_id!r}")

    with tempfile.TemporaryDirectory(prefix="nn-team-verify-") as td:
        tmp_p = Path(td) / "pack_payload.json"
        tmp_sig = Path(td) / "pack_payload.json.sig"
        tmp_p.write_bytes(payload_bytes)
        tmp_sig.write_text(sig_text, encoding="utf-8")
        ver = signing.verify_signature(
            tmp_p,
            tmp_sig,
            signers_p,
            identity=eff_id,
            namespace=TEAM_PACK_NAMESPACE,
        )
    if not ver.get("ok") or not ver.get("verified"):
        raise ValueError(f"invalid_pack_signature: {ver.get('error') or 'Ed25519 verification failed'}")
    return ver


def build_run_pack(
    root: Path,
    run_id: str,
    *,
    scope: str = "metrics-only",
    node_id: Optional[str] = None,
    annotations: Optional[Dict[str, Any]] = None,
    sign_key: Optional[Path] = None,
    identity: str = signing.DEFAULT_IDENTITY,
) -> Dict[str, Any]:
    """Package one run into a deterministic, scope-redacted, content-addressed (and optionally signed) Team Run Pack."""
    if scope not in ("metrics-only", "full"):
        raise ValueError(f"invalid sharing scope: {scope!r} (expected metrics-only|full)")
    rid = _validate_safe_id(run_id, "run_id")
    nid = _validate_safe_id(str(node_id or _default_node_id()), "node_id")

    root_p = Path(root).resolve()
    cfg = load_config_fast(root_p)
    runs_dir = root_p / "runs"
    if is_reparse_or_symlink(runs_dir):
        raise ValueError(f"refusing symlinked runs directory: {runs_dir}")
    rdir = safe_resolve_under(runs_dir, Path(rid), allow_missing=False)
    if rdir is None or not rdir.is_dir() or is_reparse_or_symlink(rdir):
        raise FileNotFoundError(f"run directory not found or unsafe: {runs_dir / rid}")

    files_payload: Dict[str, Any] = {}
    for child in sorted(rdir.iterdir()):
        if child.name not in _ALLOWED_PACK_FILES:
            continue
        if not child.is_file() or is_reparse_or_symlink(child):
            continue
        if safe_resolve_under(rdir, child, allow_missing=False) is None:
            continue
        try:
            if child.stat().st_size > MAX_REMOTE_PACK_BYTES:
                continue
        except OSError:
            continue
        if child.suffix == ".json":
            try:
                parsed = json.loads(child.read_text(encoding="utf-8"))
                if child.name == "manifest.json" and scope == "metrics-only" and isinstance(parsed, dict):
                    files_payload[child.name] = _filter_manifest_metrics_only(parsed, cfg=cfg)
                else:
                    files_payload[child.name] = _redact_for_scope(parsed, scope, cfg=cfg)
            except (OSError, ValueError):
                continue
        elif child.suffix == ".jsonl":
            rows = []
            try:
                for line in child.read_text(encoding="utf-8", errors="replace").splitlines()[:5000]:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        rows.append(_redact_for_scope(json.loads(s), scope, cfg=cfg))
                    except ValueError:
                        continue
            except OSError:
                continue
            files_payload[child.name] = rows

    ann = _redact_for_scope(dict(annotations or {}), scope, cfg=cfg)
    body: Dict[str, Any] = {
        "schema": SCHEMA_TEAM_PACK,
        "run_id": rid,
        "node_id": nid,
        "scope": scope,
        "files": files_payload,
        "annotations": ann,
    }
    payload_bytes = _canonical_pack_bytes(body)
    content_sha = hashlib.sha256(payload_bytes).hexdigest()
    body["pack_sha256"] = content_sha
    body["created_at"] = iso_now()
    if sign_key is not None:
        body["signature"] = _sign_pack_payload(payload_bytes, Path(sign_key), identity=identity)
    return body


def _merge_annotations_crdt(
    existing_state: Dict[str, Any],
    incoming_ann: Dict[str, Any],
    *,
    node_id: str,
    pack_sha: str,
) -> Dict[str, Any]:
    """Order-independent CRDT merge: identical values converge; divergent values surface explicit conflicts."""
    values = dict(existing_state.get("values") or {})
    conflicts = dict(existing_state.get("conflicts") or {})
    provenance = dict(existing_state.get("provenance") or {})
    for k, v in (incoming_ann or {}).items():
        ks = str(k)
        v_canon = json.dumps(v, sort_keys=True)
        if ks not in values:
            values[ks] = v
            provenance[ks] = [{"node_id": node_id, "pack_sha256": pack_sha, "value": v}]
        else:
            entries = list(provenance.get(ks) or [])
            if not any(e.get("node_id") == node_id and json.dumps(e.get("value"), sort_keys=True) == v_canon for e in entries):
                entries.append({"node_id": node_id, "pack_sha256": pack_sha, "value": v})
            provenance[ks] = entries
            distinct = {json.dumps(e.get("value"), sort_keys=True): e for e in entries}
            if len(distinct) > 1:
                conflicts[ks] = sorted(
                    [{"node_id": e["node_id"], "pack_sha256": e["pack_sha256"], "value": e["value"]} for e in distinct.values()],
                    key=lambda e: (str(e["node_id"]), str(e["pack_sha256"])),
                )
                # Deterministic tie-breaker on canonical value so arrival order never changes final view
                winner_key = sorted(distinct.keys())[0]
                values[ks] = distinct[winner_key]["value"]
            else:
                values[ks] = v
    return {"values": values, "conflicts": conflicts, "provenance": provenance}


def merge_run_pack(
    root: Path,
    pack: Dict[str, Any],
    *,
    allowed_signers: Optional[Path] = None,
    identity: Optional[str] = None,
    require_signature: bool = False,
    allow_unsigned: bool = False,
) -> Dict[str, Any]:
    """Idempotently ingest a Team Run Pack into local `runs/` and CRDT state (zero silent overwrites)."""
    if not isinstance(pack, dict) or pack.get("schema") != SCHEMA_TEAM_PACK:
        raise ValueError("invalid Team Run Pack schema")

    rid = _validate_safe_id(pack.get("run_id"), "run_id")
    nid = _validate_safe_id(pack.get("node_id"), "node_id")

    raw_files = pack.get("files")
    if raw_files is None:
        raw_files = {}
    if not isinstance(raw_files, dict):
        raise ValueError("invalid Team Run Pack: 'files' must be an object")
    for fname in raw_files.keys():
        if not isinstance(fname, str) or fname not in _ALLOWED_PACK_FILES:
            raise ValueError(f"disallowed file in Team Run Pack: {fname!r}")

    payload_bytes = _canonical_pack_bytes(pack)
    expected_sha = hashlib.sha256(payload_bytes).hexdigest()
    if pack.get("pack_sha256") != expected_sha:
        raise ValueError(f"pack_sha256 integrity mismatch (expected {expected_sha}, got {pack.get('pack_sha256')})")

    root_p = Path(root).resolve()
    eff_signers: Optional[Path] = None
    if allowed_signers is not None:
        eff_signers = Path(allowed_signers)
    else:
        default_signers = root_p / ".claude" / "state" / "allowed_signers"
        if default_signers.is_file() and not is_reparse_or_symlink(default_signers):
            eff_signers = default_signers

    has_sig = pack.get("signature") is not None
    has_signers = eff_signers is not None and eff_signers.is_file()
    signature_verified = False
    if has_sig:
        if not has_signers or eff_signers is None:
            raise ValueError("invalid_pack_signature: signature present but no allowed_signers configured")
        _verify_pack_signature(payload_bytes, pack["signature"], eff_signers, expected_identity=identity)
        signature_verified = True
    else:
        if require_signature:
            raise ValueError("unsigned_pack_rejected: require_signature=True")
        if has_signers and not allow_unsigned:
            raise ValueError(
                "unsigned_pack_rejected: allowed_signers is configured (pass allow_unsigned=True to override)"
            )

    sync_state_dir = root_p / ".claude" / "state" / "team_sync"
    if sync_state_dir.exists() and is_reparse_or_symlink(sync_state_dir):
        raise ValueError(f"refusing symlinked team_sync state dir: {sync_state_dir}")
    sync_state_dir.mkdir(parents=True, exist_ok=True)
    if safe_resolve_under(root_p, sync_state_dir, allow_missing=False) is None:
        raise ValueError(f"team_sync state dir escapes root: {sync_state_dir}")

    seen_path = safe_resolve_under(sync_state_dir, Path("ingested_packs.json"), allow_missing=True)
    if seen_path is None or is_reparse_or_symlink(seen_path):
        raise ValueError("unsafe ingested_packs.json path")
    seen: Dict[str, Any] = {}
    if seen_path.is_file():
        try:
            seen = json.loads(seen_path.read_text(encoding="utf-8"))
            if not isinstance(seen, dict):
                seen = {}
        except (OSError, ValueError):
            seen = {}

    psha = str(pack["pack_sha256"])
    if psha in seen:
        return {
            "ok": True,
            "status": "duplicate_skipped",
            "run_id": rid,
            "pack_sha256": psha,
            "signature_verified": signature_verified,
        }

    runs_dir = root_p / "runs"
    if runs_dir.exists() and is_reparse_or_symlink(runs_dir):
        raise ValueError(f"refusing symlinked runs directory: {runs_dir}")
    runs_dir.mkdir(parents=True, exist_ok=True)
    if safe_resolve_under(root_p, runs_dir, allow_missing=False) is None:
        raise ValueError(f"runs directory escapes root: {runs_dir}")

    # Materialize run directory under runs/<run_id> (or runs/<run_id>__<node_id> if colliding with local or another node)
    rdir = safe_resolve_under(runs_dir, Path(rid), allow_missing=True)
    if rdir is None or is_reparse_or_symlink(rdir):
        raise ValueError(f"unsafe run target directory: {rid!r}")
    amended = False
    conflict = False
    if rdir.exists():
        if not rdir.is_dir() or is_reparse_or_symlink(rdir):
            raise ValueError(f"unsafe existing run entry: {rdir}")
        mp = rdir / "manifest.json"
        local_node = None
        if mp.is_file() and not is_reparse_or_symlink(mp):
            try:
                local_node = json.loads(mp.read_text(encoding="utf-8")).get("team_node_id")
            except (OSError, ValueError):
                local_node = None
        if local_node is None or str(local_node) != nid:
            # NEVER overwrite an existing local run or another node's run!
            conflict = True
            alt_name = f"{rid}__{nid}"
            rdir_alt = safe_resolve_under(runs_dir, Path(alt_name), allow_missing=True)
            if rdir_alt is None or is_reparse_or_symlink(rdir_alt):
                raise ValueError(f"unsafe conflict run directory: {alt_name!r}")
            rdir = rdir_alt
        else:
            amended = True

    rdir.mkdir(parents=True, exist_ok=True)
    if safe_resolve_under(runs_dir, rdir, allow_missing=False) is None or is_reparse_or_symlink(rdir):
        raise ValueError(f"run target directory escaped runs root: {rdir}")

    wrote_manifest = False
    for fname, content in raw_files.items():
        if fname not in _ALLOWED_PACK_FILES:
            raise ValueError(f"disallowed file in Team Run Pack: {fname!r}")
        dest = safe_resolve_under(rdir, Path(fname), allow_missing=True)
        if dest is None or is_reparse_or_symlink(dest):
            raise ValueError(f"unsafe file destination in pack: {fname!r}")
        if fname.endswith(".json") and isinstance(content, dict):
            if fname == "manifest.json":
                content = dict(
                    content,
                    run_id=content.get("run_id") or rid,
                    team_node_id=nid,
                    team_pack_sha256=psha,
                    team_sync_remote=True,
                )
                wrote_manifest = True
            atomic_write_json(dest, content)
        elif fname.endswith(".jsonl") and isinstance(content, list):
            with open(dest, "w", encoding="utf-8", newline="\n") as fh:
                for row in content:
                    fh.write(json.dumps(row, sort_keys=True) + "\n")

    # Ensure remote runs (especially those with score.json) ALWAYS carry team_sync_remote=True in manifest.json
    if not wrote_manifest:
        man_dest = safe_resolve_under(rdir, Path("manifest.json"), allow_missing=True)
        if man_dest is None or is_reparse_or_symlink(man_dest):
            raise ValueError("unsafe manifest.json destination")
        existing_man: Dict[str, Any] = {}
        if man_dest.is_file():
            try:
                loaded_m = json.loads(man_dest.read_text(encoding="utf-8"))
                if isinstance(loaded_m, dict):
                    existing_man = loaded_m
            except (OSError, ValueError):
                existing_man = {}
        existing_man.update({
            "run_id": existing_man.get("run_id") or rid,
            "team_node_id": nid,
            "team_pack_sha256": psha,
            "team_sync_remote": True,
        })
        atomic_write_json(man_dest, existing_man)

    # CRDT merge annotations cleanly (order-independent)
    crdt_path = safe_resolve_under(sync_state_dir, Path(f"annotations_{rid}.json"), allow_missing=True)
    if crdt_path is None or is_reparse_or_symlink(crdt_path):
        raise ValueError(f"unsafe CRDT state path for run_id {rid!r}")
    prev_crdt: Dict[str, Any] = {}
    if crdt_path.is_file():
        try:
            loaded_c = json.loads(crdt_path.read_text(encoding="utf-8"))
            if isinstance(loaded_c, dict):
                prev_crdt = loaded_c
        except (OSError, ValueError):
            prev_crdt = {}
    merged_crdt = _merge_annotations_crdt(prev_crdt, pack.get("annotations") or {}, node_id=nid, pack_sha=psha)
    atomic_write_json(crdt_path, merged_crdt)

    seen[psha] = {
        "run_id": rid,
        "materialized_run_id": rdir.name,
        "node_id": nid,
        "ingested_at": iso_now(),
        "amended": amended,
        "conflict": conflict,
        "signature_verified": signature_verified,
    }
    atomic_write_json(seen_path, seen)
    return {
        "ok": True,
        "status": "amended" if amended else "ingested",
        "run_id": rdir.name,
        "conflict": conflict,
        "pack_sha256": psha,
        "signature_verified": signature_verified,
        "conflicts": merged_crdt["conflicts"],
    }


def push_to_dir_remote(
    root: Path,
    remote_dir: Path,
    *,
    run_ids: Optional[Sequence[str]] = None,
    scope: str = "metrics-only",
    node_id: Optional[str] = None,
    annotations_by_run: Optional[Dict[str, Dict[str, Any]]] = None,
    sign_key: Optional[Path] = None,
    identity: str = signing.DEFAULT_IDENTITY,
) -> Dict[str, Any]:
    """Push Team Run Packs to a shared directory / mounted volume / local staging repo."""
    root_p = Path(root).resolve()
    cfg = load_config_fast(root_p)
    rem_raw = Path(remote_dir)
    if rem_raw.exists() and is_reparse_or_symlink(rem_raw):
        raise ValueError(f"refusing symlinked remote_dir: {rem_raw}")
    rem = rem_raw.resolve()
    packs_dir = rem / "packs"
    if packs_dir.exists() and is_reparse_or_symlink(packs_dir):
        raise ValueError(f"refusing symlinked remote packs dir: {packs_dir}")
    packs_dir.mkdir(parents=True, exist_ok=True)
    runs_dir = root_p / "runs"
    if runs_dir.exists() and is_reparse_or_symlink(runs_dir):
        raise ValueError(f"refusing symlinked runs dir: {runs_dir}")
    targets = list(run_ids) if run_ids is not None else sorted(
        d.name for d in runs_dir.iterdir()
        if d.is_dir() and not is_reparse_or_symlink(d) and not d.name.startswith(("_", "."))
    ) if runs_dir.is_dir() else []

    pushed: List[str] = []
    skipped: List[str] = []
    blocked_secrets: Dict[str, List[str]] = {}
    for rid in targets:
        ann = (annotations_by_run or {}).get(rid)
        pack = build_run_pack(
            root_p,
            rid,
            scope=scope,
            node_id=node_id,
            annotations=ann,
            sign_key=sign_key,
            identity=identity,
        )
        secret_hits = scan_pack_for_secrets(pack, cfg=cfg)
        if secret_hits:
            blocked_secrets[rid] = secret_hits
            continue
        out_name = f"{pack['node_id']}__{pack['run_id']}__{pack['pack_sha256'][:12]}.json"
        out_p = safe_resolve_under(packs_dir, Path(out_name), allow_missing=True)
        if out_p is None or is_reparse_or_symlink(out_p):
            raise ValueError(f"unsafe remote pack path: {out_name!r}")
        if out_p.is_file():
            skipped.append(rid)
        else:
            atomic_write_json(out_p, pack)
            pushed.append(rid)
    return {
        "ok": len(blocked_secrets) == 0,
        "schema": SCHEMA_TEAM_SYNC_REPORT,
        "direction": "push",
        "remote": str(rem),
        "scope": scope,
        "pushed": pushed,
        "skipped": skipped,
        "blocked_secrets": blocked_secrets,
        "signed": sign_key is not None,
        "at": iso_now(),
    }


def pull_from_dir_remote(
    root: Path,
    remote_dir: Path,
    *,
    allowed_signers: Optional[Path] = None,
    identity: Optional[str] = None,
    require_signature: bool = False,
    allow_unsigned: bool = False,
) -> Dict[str, Any]:
    """Pull & idempotently CRDT-merge all Team Run Packs from a shared directory remote."""
    rem_raw = Path(remote_dir)
    if rem_raw.exists() and is_reparse_or_symlink(rem_raw):
        raise ValueError(f"refusing symlinked remote_dir: {rem_raw}")
    rem = rem_raw.resolve()
    packs_dir = rem / "packs"
    if packs_dir.exists() and is_reparse_or_symlink(packs_dir):
        raise ValueError(f"refusing symlinked remote packs dir: {packs_dir}")
    if not packs_dir.is_dir():
        return {
            "ok": True,
            "schema": SCHEMA_TEAM_SYNC_REPORT,
            "direction": "pull",
            "remote": str(rem),
            "ingested": [],
            "amended": [],
            "duplicates": [],
            "conflicts": {},
            "at": iso_now(),
        }
    ingested: List[str] = []
    amended: List[str] = []
    duplicates: List[str] = []
    all_conflicts: Dict[str, Any] = {}
    for pf in sorted(packs_dir.glob("*.json")):
        if is_reparse_or_symlink(pf) or safe_resolve_under(packs_dir, pf, allow_missing=False) is None:
            raise ValueError(f"refusing symlinked or escaping remote pack: {pf}")
        sz = pf.stat().st_size
        if sz > MAX_REMOTE_PACK_BYTES:
            raise ValueError(f"remote pack exceeds 4 MiB cap ({sz} > {MAX_REMOTE_PACK_BYTES}): {pf.name}")
        pack = json.loads(pf.read_text(encoding="utf-8"))
        res = merge_run_pack(
            root,
            pack,
            allowed_signers=allowed_signers,
            identity=identity,
            require_signature=require_signature,
            allow_unsigned=allow_unsigned,
        )
        st = res["status"]
        if st == "ingested":
            ingested.append(res["run_id"])
        elif st == "amended":
            amended.append(res["run_id"])
        else:
            duplicates.append(res["run_id"])
        if res.get("conflicts"):
            all_conflicts[res["run_id"]] = res["conflicts"]
    return {
        "ok": True,
        "schema": SCHEMA_TEAM_SYNC_REPORT,
        "direction": "pull",
        "remote": str(rem),
        "ingested": ingested,
        "amended": amended,
        "duplicates": duplicates,
        "conflicts": all_conflicts,
        "at": iso_now(),
    }


def push_to_git_ref(
    root: Path,
    remote: str = "origin",
    *,
    ref_name: str = "refs/nn-exp/team-sync",
    scope: str = "metrics-only",
    node_id: Optional[str] = None,
    sign_key: Optional[Path] = None,
    identity: str = signing.DEFAULT_IDENTITY,
) -> Dict[str, Any]:
    """Serverless Git-native sync: pack runs into a clean per-node orphan Git ref without polluting working tree."""
    root_p = Path(root).resolve()
    rem_name = _validate_git_remote(remote) if remote else "local"
    base_ref = _validate_git_ref(ref_name)
    nid = _validate_safe_id(str(node_id or _default_node_id()), "node_id")
    # Shard default ref by node_id so multiple engineers never clobber each other's ref!
    eff_ref = _validate_git_ref(f"{base_ref}/{nid}" if base_ref == "refs/nn-exp/team-sync" else base_ref)

    with tempfile.TemporaryDirectory(prefix="nn-git-sync-") as td:
        stage = Path(td)
        rep = push_to_dir_remote(
            root_p,
            stage,
            scope=scope,
            node_id=nid,
            sign_key=sign_key,
            identity=identity,
        )
        if not rep.get("ok"):
            return {
                **rep,
                "ok": False,
                "git_ref": eff_ref,
                "commit": None,
                "pushed_remote": False,
                "error": "pre_push_secret_scan_blocked",
            }
        # Build standalone git tree/commit using hardened pure git plumbing
        env = dict(os.environ, GIT_INDEX_FILE=str(stage / "index"))
        for pf in sorted((stage / "packs").glob("*.json")):
            blob = subprocess.check_output(
                [*_GIT_HARDENED_PREFIX, "hash-object", "-w", "--", str(pf)],
                cwd=str(root_p),
                text=True,
            ).strip()
            subprocess.run(
                [*_GIT_HARDENED_PREFIX, "update-index", "--add", "--cacheinfo", "100644", blob, f"packs/{pf.name}"],
                cwd=str(root_p),
                env=env,
                check=True,
                capture_output=True,
            )
        tree = subprocess.check_output(
            [*_GIT_HARDENED_PREFIX, "write-tree"],
            cwd=str(root_p),
            env=env,
            text=True,
        ).strip()
        parent_args: List[str] = []
        prev = subprocess.run(
            [*_GIT_HARDENED_PREFIX, "rev-parse", "--verify", "-q", eff_ref],
            cwd=str(root_p),
            capture_output=True,
            text=True,
        )
        if prev.returncode == 0 and prev.stdout.strip():
            parent_args = ["-p", prev.stdout.strip()]
        commit = subprocess.check_output(
            [
                *_GIT_HARDENED_PREFIX,
                "commit-tree",
                tree,
                *parent_args,
                "-m",
                f"nnharness team sync ({scope}, node={nid}) {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}",
            ],
            cwd=str(root_p),
            text=True,
        ).strip()
        subprocess.run(
            [*_GIT_HARDENED_PREFIX, "update-ref", "--", eff_ref, commit],
            cwd=str(root_p),
            check=True,
            capture_output=True,
        )
        pushed_remote = False
        push_err: Optional[str] = None
        if rem_name != "local":
            r_push = subprocess.run(
                [*_GIT_HARDENED_PREFIX, "push", "--", rem_name, f"{eff_ref}:{eff_ref}"],
                cwd=str(root_p),
                capture_output=True,
                text=True,
            )
            pushed_remote = r_push.returncode == 0
            if not pushed_remote:
                push_err = (r_push.stderr or r_push.stdout or "").strip() or f"git push failed (exit {r_push.returncode})"
                return {
                    **rep,
                    "ok": False,
                    "git_ref": eff_ref,
                    "commit": commit,
                    "pushed_remote": False,
                    "error": push_err,
                }
        return {**rep, "ok": True, "git_ref": eff_ref, "commit": commit, "pushed_remote": pushed_remote}


def pull_from_git_ref(
    root: Path,
    remote: str = "origin",
    *,
    ref_name: str = "refs/nn-exp/team-sync",
    allowed_signers: Optional[Path] = None,
    identity: Optional[str] = None,
    require_signature: bool = False,
    allow_unsigned: bool = False,
) -> Dict[str, Any]:
    """Pull & CRDT-merge Team Run Packs from an orphan Git ref (including per-node shards `refs/nn-exp/team-sync/*`)."""
    root_p = Path(root).resolve()
    rem_name = _validate_git_remote(remote) if remote else "local"
    base_ref = _validate_git_ref(ref_name)

    if rem_name != "local":
        r_fetch_sharded = subprocess.run(
            [*_GIT_HARDENED_PREFIX, "fetch", "--no-tags", "--", rem_name, f"+{base_ref}/*:{base_ref}/*"],
            cwd=str(root_p),
            capture_output=True,
            text=True,
        )
        r_fetch_exact = subprocess.run(
            [*_GIT_HARDENED_PREFIX, "fetch", "--no-tags", "--", rem_name, f"+{base_ref}:{base_ref}"],
            cwd=str(root_p),
            capture_output=True,
            text=True,
        )
        if r_fetch_sharded.returncode != 0 and r_fetch_exact.returncode != 0:
            err_msg = (
                (r_fetch_sharded.stderr or r_fetch_exact.stderr or "").strip()
                or f"git fetch failed for {rem_name} ({base_ref})"
            )
            return {
                "ok": False,
                "schema": SCHEMA_TEAM_SYNC_REPORT,
                "direction": "pull",
                "remote": f"git:{rem_name}",
                "git_refs": [],
                "ingested": [],
                "amended": [],
                "duplicates": [],
                "conflicts": {},
                "error": err_msg,
                "at": iso_now(),
            }

    r_refs = subprocess.run(
        [*_GIT_HARDENED_PREFIX, "for-each-ref", "--format=%(refname)", base_ref, f"{base_ref}/*"],
        cwd=str(root_p),
        capture_output=True,
        text=True,
    )
    refs = sorted({ln.strip() for ln in (r_refs.stdout or "").splitlines() if ln.strip()})
    ingested: List[str] = []
    amended: List[str] = []
    duplicates: List[str] = []
    all_conflicts: Dict[str, Any] = {}

    for ref in refs:
        r_tree = subprocess.run(
            [*_GIT_HARDENED_PREFIX, "ls-tree", "-r", "--full-tree", ref, "packs"],
            cwd=str(root_p),
            capture_output=True,
            text=True,
        )
        if r_tree.returncode != 0:
            continue
        for ln in (r_tree.stdout or "").splitlines():
            # Format: <mode> <type> <sha>\t<path>
            if "\t" not in ln:
                continue
            meta_part, path_part = ln.split("\t", 1)
            parts = meta_part.split()
            if len(parts) < 3 or parts[1] != "blob" or not path_part.endswith(".json"):
                continue
            blob_sha = parts[2]
            r_sz = subprocess.run(
                [*_GIT_HARDENED_PREFIX, "cat-file", "-s", blob_sha],
                cwd=str(root_p),
                capture_output=True,
                text=True,
            )
            if r_sz.returncode != 0:
                raise ValueError(f"failed to inspect git blob size: {blob_sha}")
            sz = int((r_sz.stdout or "0").strip())
            if sz > MAX_REMOTE_PACK_BYTES:
                raise ValueError(f"remote git pack exceeds 4 MiB cap ({sz} > {MAX_REMOTE_PACK_BYTES}): {path_part}")
            r_cat = subprocess.run(
                [*_GIT_HARDENED_PREFIX, "cat-file", "-p", blob_sha],
                cwd=str(root_p),
                capture_output=True,
            )
            if r_cat.returncode != 0:
                raise ValueError(f"failed to read git blob {blob_sha}")
            pack = json.loads(r_cat.stdout.decode("utf-8"))
            res = merge_run_pack(
                root_p,
                pack,
                allowed_signers=allowed_signers,
                identity=identity,
                require_signature=require_signature,
                allow_unsigned=allow_unsigned,
            )
            st = res["status"]
            if st == "ingested":
                ingested.append(res["run_id"])
            elif st == "amended":
                amended.append(res["run_id"])
            else:
                duplicates.append(res["run_id"])
            if res.get("conflicts"):
                all_conflicts[res["run_id"]] = res["conflicts"]

    return {
        "ok": True,
        "schema": SCHEMA_TEAM_SYNC_REPORT,
        "direction": "pull",
        "remote": f"git:{rem_name}",
        "git_refs": refs,
        "ingested": ingested,
        "amended": amended,
        "duplicates": duplicates,
        "conflicts": all_conflicts,
        "at": iso_now(),
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nn team-sync", description="Serverless 2-20 Dev Team Run Pack Sync")
    ap.add_argument("--root", default=".")
    sub = ap.add_subparsers(dest="subcmd")

    p_push = sub.add_parser("push", help="Push local runs as signed/redacted Team Run Packs")
    p_push.add_argument("--remote", required=True, help="Directory path or git:<remote_name>")
    p_push.add_argument("--scope", choices=("metrics-only", "full"), default="metrics-only")
    p_push.add_argument("--node-id", default=None)
    p_push.add_argument("--sign-key", default=None, help="Optional Ed25519 private key (nnharness.team_pack/v1)")
    p_push.add_argument("--identity", default=signing.DEFAULT_IDENTITY, help="Signer identity")
    p_push.add_argument("--ref", default="refs/nn-exp/team-sync", help="Git ref prefix for git:<remote>")

    p_pull = sub.add_parser("pull", help="Pull & CRDT-merge Team Run Packs from remote")
    p_pull.add_argument("--remote", required=True, help="Directory path or git:<remote_name>")
    p_pull.add_argument("--allowed-signers", default=None, help="OpenSSH allowed_signers file")
    p_pull.add_argument("--identity", default=None, help="Expected signer identity")
    p_pull.add_argument("--require-signature", action="store_true", help="Fail closed on unsigned packs")
    p_pull.add_argument("--allow-unsigned", action="store_true", help="Explicitly allow unsigned packs even if allowed_signers exists")
    p_pull.add_argument("--ref", default="refs/nn-exp/team-sync", help="Git ref prefix for git:<remote>")

    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        if args.subcmd == "push":
            sk = Path(args.sign_key) if args.sign_key else None
            if str(args.remote).startswith("git:"):
                out = push_to_git_ref(
                    root,
                    str(args.remote).split(":", 1)[1] or "local",
                    ref_name=args.ref,
                    scope=args.scope,
                    node_id=args.node_id,
                    sign_key=sk,
                    identity=args.identity,
                )
            else:
                out = push_to_dir_remote(
                    root,
                    Path(args.remote),
                    scope=args.scope,
                    node_id=args.node_id,
                    sign_key=sk,
                    identity=args.identity,
                )
        elif args.subcmd == "pull":
            asig = Path(args.allowed_signers) if args.allowed_signers else None
            if str(args.remote).startswith("git:"):
                out = pull_from_git_ref(
                    root,
                    str(args.remote).split(":", 1)[1] or "local",
                    ref_name=args.ref,
                    allowed_signers=asig,
                    identity=args.identity,
                    require_signature=bool(args.require_signature),
                    allow_unsigned=bool(args.allow_unsigned),
                )
            else:
                out = pull_from_dir_remote(
                    root,
                    Path(args.remote),
                    allowed_signers=asig,
                    identity=args.identity,
                    require_signature=bool(args.require_signature),
                    allow_unsigned=bool(args.allow_unsigned),
                )
        else:
            ap.print_help()
            return 2
    except (ValueError, FileNotFoundError, OSError, subprocess.SubprocessError) as exc:
        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out.get("ok") else 1


__all__ = [
    "SCHEMA_TEAM_PACK",
    "SCHEMA_TEAM_SYNC_REPORT",
    "TEAM_PACK_NAMESPACE",
    "MAX_REMOTE_PACK_BYTES",
    "scan_pack_for_secrets",
    "build_run_pack",
    "merge_run_pack",
    "push_to_dir_remote",
    "pull_from_dir_remote",
    "push_to_git_ref",
    "pull_from_git_ref",
    "main",
]

if __name__ == "__main__":
    raise SystemExit(main())
