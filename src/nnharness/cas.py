"""Content-Addressed Evaluation/Stage Cache, Ref-Counted Artifact CAS & Atomic Snapshot Pinning (`nnharness.cas`).

Pure Python 3.8+ standard library (`dependencies = []`).
Cross-domain Bazel AC+CAS & DVC/lakeFS/HuggingFace-Hub 1.26 discipline:
  - Deduplicated local/shared CAS (`.nnharness/cas/sha256/<2>/<62>`) with hardlink/copy materialization.
  - Ref-counted garbage collection: deleting Run A never removes blobs still referenced by Run B.
  - Content-addressed action cache (`nn cache run`) keyed on `sha256(closure_sha256 | cmd | inputs_merkle | seed)`.
  - Dataset manifest diffing (`diff_data_manifests` / `nn data diff`) showing exact split/file deltas.
  - Atomic single-revision snapshot pinning (`pin_atomic_snapshot`) catching split-branch/missing-shard artifacts.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ._common import atomic_write_json, is_reparse_or_symlink, iso_now

SCHEMA_CAS_RECEIPT = "nnharness.cas_receipt/v1"
SCHEMA_ATOMIC_SNAPSHOT = "nnharness.atomic_snapshot/v1"


def _cas_root(root: Path, cas_dir: Optional[Path] = None) -> Path:
    base = Path(cas_dir).resolve() if cas_dir else (Path(root).resolve() / ".nnharness" / "cas")
    (base / "sha256").mkdir(parents=True, exist_ok=True)
    (base / "actions").mkdir(parents=True, exist_ok=True)
    (base / "refs").mkdir(parents=True, exist_ok=True)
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


def cas_put_file(root: Path, src: Path, *, ref_owner: Optional[str] = None, cas_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Store `src` content-addressed by SHA-256 in CAS and optionally register a ref-count owner."""
    p = Path(src)
    if not p.is_file() or is_reparse_or_symlink(p):
        raise FileNotFoundError(f"cannot store missing or symlinked file in CAS: {p}")
    digest = _sha256_file(p)
    base = _cas_root(root, cas_dir)
    blob_dir = base / "sha256" / digest[:2]
    blob_dir.mkdir(parents=True, exist_ok=True)
    blob = blob_dir / digest[2:]
    dedup = blob.is_file()
    if not dedup:
        tmp = blob_dir / f".tmp-{os.getpid()}-{time.time_ns()}"
        shutil.copy2(str(p), str(tmp))
        os.replace(str(tmp), str(blob))
    if ref_owner:
        cas_register_ref(root, ref_owner, [digest], cas_dir=cas_dir)
    return {
        "ok": True,
        "sha256": digest,
        "size": blob.stat().st_size,
        "deduplicated": dedup,
        "blob_path": str(blob),
    }


def cas_get_file(root: Path, digest: str, dest: Path, *, hardlink: bool = True, cas_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Materialize blob `digest` to `dest` via hardlink (fallback copy) with integrity verification."""
    d_str = str(digest or "").strip().lower()
    if len(d_str) != 64:
        raise ValueError(f"invalid SHA-256 digest: {digest!r}")
    base = _cas_root(root, cas_dir)
    blob = base / "sha256" / d_str[:2] / d_str[2:]
    if not blob.is_file():
        raise FileNotFoundError(f"CAS blob missing: {d_str}")
    if _sha256_file(blob) != d_str:
        raise ValueError(f"CAS blob integrity mismatch for {d_str}")
    dest_p = Path(dest)
    dest_p.parent.mkdir(parents=True, exist_ok=True)
    if dest_p.exists():
        dest_p.unlink()
    linked = False
    if hardlink:
        try:
            os.link(str(blob), str(dest_p))
            linked = True
        except OSError:
            linked = False
    if not linked:
        shutil.copy2(str(blob), str(dest_p))
    return {"ok": True, "sha256": d_str, "dest": str(dest_p), "hardlinked": linked}


def cas_register_ref(root: Path, owner_id: str, digests: Sequence[str], *, cas_dir: Optional[Path] = None) -> Path:
    base = _cas_root(root, cas_dir)
    safe_owner = "".join(c for c in str(owner_id) if c.isalnum() or c in ("-", "_", "."))[:80] or "owner"
    rp = base / "refs" / f"{safe_owner}.json"
    existing: List[str] = []
    if rp.is_file():
        try:
            existing = list((json.loads(rp.read_text(encoding="utf-8")) or {}).get("digests") or [])
        except (OSError, ValueError):
            existing = []
    merged = sorted(set(existing) | {str(d).lower() for d in digests if len(str(d)) == 64})
    atomic_write_json(rp, {"owner": safe_owner, "digests": merged, "updated_at": iso_now()})
    return rp


def cas_release_ref(root: Path, owner_id: str, *, cas_dir: Optional[Path] = None) -> bool:
    base = _cas_root(root, cas_dir)
    safe_owner = "".join(c for c in str(owner_id) if c.isalnum() or c in ("-", "_", "."))[:80]
    rp = base / "refs" / f"{safe_owner}.json"
    if rp.is_file():
        rp.unlink()
        return True
    return False


def cas_gc(root: Path, *, dry_run: bool = True, cas_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Ref-counted CAS garbage collection: never deletes any blob referenced by any active owner or action receipt."""
    base = _cas_root(root, cas_dir)
    referenced: set = set()
    for rp in (base / "refs").glob("*.json"):
        try:
            obj = json.loads(rp.read_text(encoding="utf-8"))
            for d in (obj.get("digests") or []):
                referenced.add(str(d).lower())
        except (OSError, ValueError):
            continue
    for ap in (base / "actions").glob("*.json"):
        try:
            obj = json.loads(ap.read_text(encoding="utf-8"))
            for out_rec in (obj.get("outputs") or {}).values():
                if isinstance(out_rec, dict) and out_rec.get("sha256"):
                    referenced.add(str(out_rec["sha256"]).lower())
        except (OSError, ValueError):
            continue
    reclaimed: List[Dict[str, Any]] = []
    reclaimed_bytes = 0
    kept = 0
    for prefix_dir in (base / "sha256").iterdir():
        if not prefix_dir.is_dir():
            continue
        for blob in prefix_dir.iterdir():
            if not blob.is_file() or blob.name.startswith("."):
                continue
            digest = (prefix_dir.name + blob.name).lower()
            if digest in referenced:
                kept += 1
            else:
                sz = blob.stat().st_size
                reclaimed.append({"sha256": digest, "size": sz})
                reclaimed_bytes += sz
                if not dry_run:
                    try:
                        blob.unlink()
                    except OSError:
                        pass
    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "kept_blobs": kept,
        "unreferenced_blobs": len(reclaimed),
        "reclaimed_bytes": reclaimed_bytes,
    }


def compute_action_key(
    root: Path,
    cmd: Sequence[str],
    inputs: Sequence[str],
    *,
    seed: Optional[int] = None,
    closure_sha256: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute a deterministic Bazel-style action cache key over command, input Merkle, closure, and seed."""
    root_p = Path(root).resolve()
    input_hashes: Dict[str, str] = {}
    for rel in sorted(set(str(x) for x in inputs)):
        p = (root_p / rel).resolve() if not Path(rel).is_absolute() else Path(rel).resolve()
        if p.is_file() and not is_reparse_or_symlink(p):
            input_hashes[rel] = _sha256_file(p)
        elif p.is_dir() and not is_reparse_or_symlink(p):
            sub_h = hashlib.sha256()
            for f in sorted(p.rglob("*")):
                if f.is_file() and not is_reparse_or_symlink(f):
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
    """Execute `cmd` with content-addressed action memoization (zero re-execution on verified hit)."""
    root_p = Path(root).resolve()
    base = _cas_root(root_p, cas_dir)
    key_info = compute_action_key(root_p, cmd, inputs, seed=seed, closure_sha256=closure_sha256)
    akey = key_info["action_key"]
    receipt_path = base / "actions" / f"{akey}.json"

    if not no_cache and receipt_path.is_file():
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if isinstance(receipt, dict) and receipt.get("action_key") == akey and receipt.get("returncode") == 0:
                restored_ok = True
                for rel_out, meta in (receipt.get("outputs") or {}).items():
                    dest = (root_p / rel_out).resolve() if not Path(rel_out).is_absolute() else Path(rel_out).resolve()
                    try:
                        cas_get_file(root_p, str(meta["sha256"]), dest, cas_dir=cas_dir)
                    except (FileNotFoundError, ValueError, OSError):
                        restored_ok = False
                        break
                if restored_ok:
                    return {
                        "ok": True,
                        "cache_hit": True,
                        "action_key": akey,
                        "returncode": 0,
                        "stdout": receipt.get("stdout", ""),
                        "outputs": receipt.get("outputs", {}),
                    }
        except (OSError, ValueError):
            pass

    t0 = time.time()
    proc = subprocess.run([str(x) for x in cmd], cwd=str(root_p), capture_output=True, text=True, check=False)
    elapsed_s = round(time.time() - t0, 4)
    stored_outputs: Dict[str, Any] = {}
    if proc.returncode == 0:
        for rel_out in outputs:
            p = (root_p / rel_out).resolve() if not Path(rel_out).is_absolute() else Path(rel_out).resolve()
            if p.is_file() and not is_reparse_or_symlink(p):
                stored_outputs[str(rel_out)] = cas_put_file(root_p, p, ref_owner=f"action-{akey[:16]}", cas_dir=cas_dir)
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
        "action_key": akey,
        "returncode": proc.returncode,
        "elapsed_s": elapsed_s,
        "stdout": proc.stdout[-4000:],
        "stderr": proc.stderr[-2000:],
        "outputs": stored_outputs,
    }


def diff_data_manifests(manifest_a: Dict[str, Any], manifest_b: Dict[str, Any]) -> Dict[str, Any]:
    """Compare two dataset manifests (`experiments/data_manifest.json`) and report exact split/file deltas."""
    def _extract_map(m: Dict[str, Any]) -> Dict[str, str]:
        out: Dict[str, str] = {}
        splits = m.get("splits")
        if isinstance(splits, dict):
            for sk, sv in splits.items():
                if isinstance(sv, dict):
                    out[f"split:{sk}"] = str(sv.get("sha256") or sv.get("merkle_root") or "")
                    for f in (sv.get("files") or []):
                        if isinstance(f, dict) and f.get("path"):
                            out[str(f["path"])] = str(f.get("sha256") or "")
        files = m.get("files")
        if isinstance(files, dict):
            for fk, fv in files.items():
                out[str(fk)] = str(fv.get("sha256") if isinstance(fv, dict) else fv)
        elif isinstance(files, list):
            for f in files:
                if isinstance(f, dict) and f.get("path"):
                    out[str(f["path"])] = str(f.get("sha256") or "")
        return out

    ma, mb = _extract_map(manifest_a), _extract_map(manifest_b)
    ka, kb = set(ma.keys()), set(mb.keys())
    added = sorted(kb - ka)
    removed = sorted(ka - kb)
    changed = sorted(k for k in (ka & kb) if ma[k] != mb[k])
    unchanged = sorted(k for k in (ka & kb) if ma[k] == mb[k])
    return {
        "ok": True,
        "identical": not (added or removed or changed),
        "added": added,
        "removed": removed,
        "changed": [{"path": k, "before": ma[k], "after": mb[k]} for k in changed],
        "unchanged_count": len(unchanged),
    }


def pin_atomic_snapshot(
    snapshot_dir: Path,
    *,
    repo_id: str,
    revision: str,
    required_files: Sequence[str] = (),
) -> Dict[str, Any]:
    """Create & verify an atomic single-revision model/dataset snapshot manifest (prevents moving-branch splits).

    Verifies every required file/shard is present under one pinned revision and computes a single Merkle digest.
    """
    base = Path(snapshot_dir).resolve()
    if not revision or str(revision).lower() in ("main", "master", "latest", "head"):
        return {
            "ok": False,
            "reason": "unpinned_mutable_revision",
            "detail": f"revision {revision!r} is mutable; pin an immutable commit SHA/digest",
        }
    files: Dict[str, Dict[str, Any]] = {}
    if base.is_dir():
        for f in sorted(base.rglob("*")):
            if f.is_file() and not is_reparse_or_symlink(f) and f.name != "atomic_snapshot.json":
                rel = f.relative_to(base).as_posix()
                files[rel] = {"sha256": _sha256_file(f), "size": f.stat().st_size}
    missing = [req for req in required_files if req not in files]
    # Check safetensors index shard completeness automatically if present
    idx_file = base / "model.safetensors.index.json"
    if idx_file.is_file():
        try:
            idx = json.loads(idx_file.read_text(encoding="utf-8"))
            wmap = idx.get("weight_map") if isinstance(idx, dict) else None
            if isinstance(wmap, dict):
                for shard in sorted(set(str(v) for v in wmap.values())):
                    if shard not in files and shard not in missing:
                        missing.append(shard)
        except (OSError, ValueError):
            missing.append("model.safetensors.index.json(corrupt)")
    h = hashlib.sha256()
    h.update(f"{repo_id}@{revision}\n".encode("utf-8"))
    for rel in sorted(files.keys()):
        h.update(f"{rel}:{files[rel]['sha256']}\n".encode("utf-8"))
    return {
        "ok": len(missing) == 0 and len(files) > 0,
        "schema": SCHEMA_ATOMIC_SNAPSHOT,
        "repo_id": str(repo_id),
        "revision": str(revision),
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

    p_diff = sub.add_parser("data-diff", help="Diff two data_manifest.json files")
    p_diff.add_argument("manifest_a")
    p_diff.add_argument("manifest_b")

    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    if args.subcmd == "run":
        cmd = list(args.cmd)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            ap.error("cache run requires a command after --")
        out = run_cached_action(root, cmd, inputs=args.inputs, outputs=args.outputs, seed=args.seed, no_cache=args.no_cache)
    elif args.subcmd == "gc":
        out = cas_gc(root, dry_run=not args.apply)
    elif args.subcmd == "data-diff":
        ma = json.loads(Path(args.manifest_a).read_text(encoding="utf-8"))
        mb = json.loads(Path(args.manifest_b).read_text(encoding="utf-8"))
        out = diff_data_manifests(ma, mb)
    else:
        ap.print_help()
        return 2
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
