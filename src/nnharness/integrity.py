"""Hash-chained integrity ledger, PostToolUse tripwire, claim files, and `expctl verify`.

Every critical lifecycle event (`freeze`, `launch`, `score`, `compare`, `claim`, `tamper`,
`final_eval`, `export_check`) appends a hash-chained JSONL entry to
`.claude/state/integrity.jsonl` under a fail-closed lock with fsync.

The PostToolUse tripwire compares every tracked frozen file, kit file, and hook settings
file against `.claude/state/frozen-hashes.json` in <20 ms (stat fast-path + SHA-256).
Any unauthorized change sets `.claude/state/tamper.json`, causing `compare`, `final-eval`,
and `nnloop` to refuse until the user inspects and re-freezes (`expctl freeze`).
"""
from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .version import VERSION, check_schema

SCHEMA_INTEGRITY = "expctl.integrity/v1"
SCHEMA_CLAIM = "expctl.claim/v1"
SCHEMA_FREEZE = "expctl.freeze/v1"

INTEGRITY_REL = ".claude/state/integrity.jsonl"
FREEZE_REL = ".claude/state/frozen-hashes.json"
TAMPER_REL = ".claude/state/tamper.json"
CLAIMS_DIR_REL = "_claims"

# Kit & hook files always protected by the PostToolUse tripwire once frozen.
ALWAYS_TRIPWIRE_FILES = (
    ".claude/nn-training.json",
    ".claude/settings.json",
    ".claude/hooks/nn_guard.py",
    ".claude/hooks/nn_readonly.py",
    ".claude/hooks/nn_posttool.py",
    ".claude/hooks/nn_session_status.py",
    ".claude/hooks/nn_statusline.py",
    ".claude/skills/nn-training/scripts/expctl.py",
    ".claude/skills/nn-training/scripts/nnloop.py",
    ".claude/skills/nn-training/scripts/nnremote.py",
    ".claude/skills/nn-training/scripts/runlog.py",
    ".claude/sandbox/Dockerfile.verifier",
    ".claude/sandbox/run_verifier.sh",
    ".codex/hooks.json",
    ".cursor/hooks.json",
)


def _iso(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() if ts is None else ts))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _resolve_recorded_path(rel: str, root: Path) -> Path:
    p = Path(rel)
    return (p if p.is_absolute() else (root / p)).resolve()


def _atomic_write_json(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp, path)


def _match_glob(rel: str, pattern: str) -> bool:
    rel = rel.replace("\\", "/").lstrip("./")
    pat = pattern.replace("\\", "/").lstrip("./")
    if pat.endswith("/**"):
        base = pat[:-3].rstrip("/")
        return rel == base or rel.startswith(base + "/")
    if "**/" in pat:
        tail = pat.split("**/", 1)[1]
        if fnmatch.fnmatch(rel, tail):
            return True
    return fnmatch.fnmatch(rel, pat)


def collect_tracked_files(root: Path, cfg: Dict[str, Any]) -> List[str]:
    """Return sorted relative POSIX paths of all frozen files + kit/hook/nnharness files present on disk."""
    root = Path(root).resolve()
    patterns = list(cfg.get("frozen_paths") or [])
    found = set()
    for rel in ALWAYS_TRIPWIRE_FILES:
        p = root / rel
        if p.is_file():
            found.add(rel)
    # Also protect all vendored core library modules in `.claude/nnharness/`
    vendored = root / ".claude" / "nnharness"
    if vendored.is_dir():
        for pyf in vendored.rglob("*.py"):
            if "__pycache__" not in pyf.parts and pyf.is_file():
                found.add(pyf.relative_to(root).as_posix())
    if patterns:
        skip = {".git", "__pycache__", ".venv", "venv", "node_modules", ".claude"}
        runs_dir = str(cfg.get("runs_dir") or "runs").strip("/").split("/")[0]
        if runs_dir:
            skip.add(runs_dir)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in skip]
            for fn in filenames:
                p = Path(dirpath) / fn
                try:
                    rel = p.relative_to(root).as_posix()
                except ValueError:
                    continue
                if any(_match_glob(rel, pat) for pat in patterns):
                    found.add(rel)
    return sorted(found)


def _compute_bundle_hash(rel_to_sha: Dict[str, str]) -> str:
    h_all = hashlib.sha256()
    for rel in sorted(rel_to_sha.keys()):
        h_all.update(f"{rel}\0{rel_to_sha[rel]}\n".encode("utf-8"))
    return h_all.hexdigest()


@contextlib.contextmanager
def _builtin_lock(path: Path, wait: float = 10.0):
    """Fail-closed cross-platform advisory file lock fallback when caller provides no lock_fn."""
    lp = path.with_name(path.name + ".lock")
    lp.parent.mkdir(parents=True, exist_ok=True)
    f = open(lp, "a+", encoding="utf-8")
    acquired = False
    deadline = time.monotonic() + float(wait)
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"could not acquire lock on {lp} within {wait}s")
                time.sleep(0.02)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        f.close()


def _latest_freeze_event(root: Path) -> Optional[Dict[str, Any]]:
    """Return the latest `freeze` event dict from `.claude/state/integrity.jsonl`, or None."""
    chain_path = Path(root).resolve() / INTEGRITY_REL
    if not chain_path.is_file():
        return None
    latest = None
    try:
        for ln in chain_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                row = json.loads(s)
                if isinstance(row, dict) and row.get("event") == "freeze":
                    latest = row
            except ValueError:
                pass
    except OSError:
        return None
    return latest


def _row_hash(row: Dict[str, Any]) -> str:
    payload = json.dumps({k: v for k, v in row.items() if k != "hash"}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def append_integrity_event(root: Path, event: str, data: Dict[str, Any], lock_fn=None) -> Dict[str, Any]:
    """Append a hash-chained, fsynced record to `.claude/state/integrity.jsonl`."""
    root = Path(root).resolve()
    path = root / INTEGRITY_REL
    path.parent.mkdir(parents=True, exist_ok=True)

    def _do_append() -> Dict[str, Any]:
        prev = ""
        seq = 0
        need_nl = False
        if path.exists():
            raw = path.read_bytes()
            if raw:
                need_nl = not raw.endswith(b"\n")
                for line in raw.decode("utf-8", "replace").splitlines():
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        rec = json.loads(s)
                        if isinstance(rec, dict) and isinstance(rec.get("hash"), str):
                            prev = rec["hash"]
                            seq = int(rec.get("seq", seq)) + 1
                    except (ValueError, TypeError):
                        pass
        row: Dict[str, Any] = {
            "schema": SCHEMA_INTEGRITY,
            "seq": seq,
            "ts": round(time.time(), 3),
            "at": _iso(),
            "harness_version": VERSION,
            "event": event,
            "prev": prev,
            "data": data,
        }
        row["hash"] = _row_hash(row)
        line_bytes = (("\n" if need_nl else "") + json.dumps(row, sort_keys=True) + "\n").encode("utf-8")
        with open(path, "ab") as f:
            f.write(line_bytes)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        return row

    if lock_fn is not None:
        with lock_fn(path, fail_closed=True):
            return _do_append()
    with _builtin_lock(path):
        return _do_append()


def freeze_state(root: Path, cfg: Dict[str, Any], note: str = "", lock_fn=None) -> Dict[str, Any]:
    """Snapshot all frozen + kit/hook files, clear tamper state, and log a `freeze` event."""
    root = Path(root).resolve()
    files = collect_tracked_files(root, cfg)
    entries: Dict[str, Dict[str, Any]] = {}
    h_all = hashlib.sha256()
    for rel in files:
        p = root / rel
        st = p.stat()
        dig = sha256_file(p)
        entries[rel] = {
            "sha256": dig,
            "size": st.st_size,
            "mtime_ns": getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)),
        }
        h_all.update(f"{rel}\0{dig}\n".encode("utf-8"))
    bundle_hash = h_all.hexdigest()
    snap = {
        "schema": SCHEMA_FREEZE,
        "harness_version": VERSION,
        "frozen_at": _iso(),
        "frozen_ts": round(time.time(), 3),
        "note": note or "",
        "bundle_hash": bundle_hash,
        "files": entries,
    }
    _atomic_write_json(root / FREEZE_REL, snap)
    tamper = root / TAMPER_REL
    if tamper.exists():
        try:
            tamper.unlink()
        except OSError:
            pass
    append_integrity_event(
        root,
        "freeze",
        {"bundle_hash": bundle_hash, "file_count": len(entries), "note": note or ""},
        lock_fn=lock_fn,
    )
    return snap


def read_tamper(root: Path) -> Optional[Dict[str, Any]]:
    p = Path(root).resolve() / TAMPER_REL
    if not p.is_file():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {"raw": str(d)}
    except (OSError, ValueError):
        return {"error": "tamper marker unreadable"}


def tripwire_check(root: Path, cfg: Optional[Dict[str, Any]] = None, *,
                   record_tamper: bool = True, tool_name: str = "",
                   full_hash: bool = False, lock_fn=None) -> Dict[str, Any]:
    """Fast (<20 ms) check of frozen + kit + hook files against `.claude/state/frozen-hashes.json`.

    Uses `(size, mtime_ns)` fast-path unless `full_hash=True` or metadata differs, guaranteeing
    tiny overhead on clean tool calls while catching every modification regardless of how it happened.
    """
    t0 = time.perf_counter()
    root = Path(root).resolve()
    freeze_path = root / FREEZE_REL
    latest_fz = _latest_freeze_event(root)
    if not freeze_path.is_file():
        if latest_fz is not None:
            # A freeze was previously anchored in integrity.jsonl, yet frozen-hashes.json was deleted!
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            out = {
                "ok": False,
                "frozen": True,
                "tampered": True,
                "error": "frozen-hashes.json was deleted after an anchored freeze event in integrity.jsonl",
                "changed": [],
                "missing": [FREEZE_REL],
                "checked": 1,
                "elapsed_ms": elapsed_ms,
            }
            if record_tamper:
                prev_t = read_tamper(root) or {}
                payload = {
                    "ts": round(time.time(), 3),
                    "at": _iso(),
                    "tool": tool_name,
                    "changed": [],
                    "missing": [FREEZE_REL],
                    "bundle_hash": (latest_fz.get("data") or {}).get("bundle_hash"),
                }
                _atomic_write_json(root / TAMPER_REL, payload)
                if prev_t.get("missing") != [FREEZE_REL] or prev_t.get("changed") != []:
                    append_integrity_event(root, "tamper", payload, lock_fn=lock_fn)
            return out
        return {
            "ok": True,
            "frozen": False,
            "tampered": False,
            "changed": [],
            "missing": [],
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
    try:
        snap = json.loads(freeze_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        out = {
            "ok": False, "frozen": True, "tampered": True,
            "error": f"frozen-hashes.json unreadable: {e}",
            "changed": [FREEZE_REL], "missing": [],
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
        if record_tamper:
            _atomic_write_json(root / TAMPER_REL, out)
        return out

    # Support legacy frozen-hashes.json (plain dict of rel -> sha256) and v1 schema
    if isinstance(snap.get("files"), dict):
        files_map = snap["files"]
    else:
        files_map = {k: {"sha256": v} for k, v in snap.items() if isinstance(v, str)}

    changed: List[str] = []
    missing: List[str] = []
    # Anchor check: frozen-hashes.json must match the latest anchored freeze event in integrity.jsonl!
    if latest_fz is not None:
        anchored_bh = (latest_fz.get("data") or {}).get("bundle_hash")
        snap_bh = snap.get("bundle_hash")
        recomputed_snap_bh = _compute_bundle_hash({
            rel: meta["sha256"]
            for rel, meta in files_map.items()
            if isinstance(meta, dict) and isinstance(meta.get("sha256"), str)
        })
        if anchored_bh and (snap_bh != anchored_bh or recomputed_snap_bh != anchored_bh):
            changed.append(FREEZE_REL)
    if latest_fz is None and snap.get("schema") == SCHEMA_FREEZE:
        # A v1 freeze snapshot exists without any anchored freeze event in integrity.jsonl (chain wiped/truncated)
        changed.append(INTEGRITY_REL)
    for rel, meta in files_map.items():
        if not isinstance(meta, dict) or not meta.get("sha256"):
            continue
        p = root / rel
        if not p.is_file():
            missing.append(rel)
            continue
        try:
            st = p.stat()
        except OSError:
            missing.append(rel)
            continue
        if (not full_hash
                and meta.get("size") is not None
                and meta.get("mtime_ns") is not None
                and st.st_size == meta["size"]
                and getattr(st, "st_mtime_ns", None) == meta["mtime_ns"]):
            continue
        try:
            dig = sha256_file(p)
        except OSError:
            missing.append(rel)
            continue
        if dig != meta["sha256"]:
            changed.append(rel)

    tampered = bool(changed or missing)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    res = {
        "ok": not tampered,
        "frozen": True,
        "tampered": tampered,
        "changed": changed,
        "missing": missing,
        "checked": len(files_map),
        "elapsed_ms": elapsed_ms,
    }
    if tampered and record_tamper:
        prev_t = read_tamper(root) or {}
        payload = {
            "ts": round(time.time(), 3),
            "at": _iso(),
            "tool": tool_name,
            "changed": changed,
            "missing": missing,
            "bundle_hash": snap.get("bundle_hash"),
        }
        _atomic_write_json(root / TAMPER_REL, payload)
        if prev_t.get("changed") != changed or prev_t.get("missing") != missing:
            append_integrity_event(root, "tamper", payload, lock_fn=lock_fn)
    return res


def write_claim(root: Path, cfg: Dict[str, Any], compare_out: Dict[str, Any],
                meta: Optional[Dict[str, Any]] = None, lock_fn=None) -> Path:
    """Write a self-contained claim artifact and anchor its digest in `integrity.jsonl`."""
    root = Path(root).resolve()
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    claims_dir = runs_dir / CLAIMS_DIR_REL
    claims_dir.mkdir(parents=True, exist_ok=True)
    cid = f"claim-{time.strftime('%Y%m%d-%H%M%S')}-{os.urandom(3).hex()}"
    claim_path = claims_dir / f"{cid}.json"

    run_digests: Dict[str, Dict[str, Any]] = {}
    for side in ("a", "b"):
        for item in ((compare_out.get(side) or {}).get("runs") or []):
            rid = item.get("run")
            if not rid:
                continue
            rdir = runs_dir / rid
            rec: Dict[str, Any] = {"exists": rdir.is_dir()}
            for fname in ("manifest.json", "result.json", "score.json"):
                fp = rdir / fname
                if fp.is_file():
                    rec[fname] = sha256_file(fp)
            run_digests[rid] = rec

    freeze_p = root / FREEZE_REL
    claim = {
        "schema": SCHEMA_CLAIM,
        "claim_id": cid,
        "created_at": _iso(),
        "created_ts": round(time.time(), 3),
        "harness_version": VERSION,
        "metric": compare_out.get("metric"),
        "direction": compare_out.get("direction"),
        "better": compare_out.get("better"),
        "verdict": compare_out.get("verdict"),
        "test": compare_out.get("test"),
        "score_provenance": compare_out.get("score_provenance"),
        "a": compare_out.get("a"),
        "b": compare_out.get("b"),
        "warnings": compare_out.get("warnings"),
        "frozen_bundle_hash": (
            json.loads(freeze_p.read_text(encoding="utf-8")).get("bundle_hash")
            if freeze_p.is_file() else None
        ),
        "run_digests": run_digests,
        "meta": meta or {},
    }
    _atomic_write_json(claim_path, claim)
    claim_sha = sha256_file(claim_path)
    append_integrity_event(
        root,
        "claim",
        {
            "claim_id": cid,
            "path": _rel_posix(claim_path, root),
            "sha256": claim_sha,
            "better": compare_out.get("better"),
            "runs": sorted(run_digests.keys()),
        },
        lock_fn=lock_fn,
    )
    return claim_path


def verify_integrity(root: Path, cfg: Dict[str, Any], target: Optional[str] = None) -> Dict[str, Any]:
    """Verify hash chain, freeze/tamper status, referenced run files, and claim files.

    Fails on:
    - Any broken hash link, edited line, or deleted line (sequence gap) in `integrity.jsonl`
    - Active tamper marker or current drift of frozen/kit files
    - Unknown schema versions
    - A claim whose runs are missing, whose result/score files changed after claim creation,
      or whose file digest no longer matches `integrity.jsonl`
    """
    root = Path(root).resolve()
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    issues: List[str] = []
    checks: List[Dict[str, Any]] = []

    def rec_check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})
        if not ok:
            issues.append(f"{name}: {detail}" if detail else name)

    # 1. Verify hash chain in integrity.jsonl
    chain_path = root / INTEGRITY_REL
    events: List[Dict[str, Any]] = []
    if not chain_path.is_file():
        rec_check("integrity_chain_exists", False, f"{INTEGRITY_REL} not found (run `expctl freeze` first)")
    else:
        raw_lines = [ln for ln in chain_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        prev_hash = ""
        expected_seq = 0
        chain_ok = True
        chain_detail = f"{len(raw_lines)} event(s)"
        for idx, line in enumerate(raw_lines):
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("not a JSON object")
                check_schema(row, "expctl.integrity")
            except Exception as e:  # noqa: BLE001
                chain_ok = False
                chain_detail = f"line {idx + 1}: invalid record ({e})"
                break
            if row.get("seq") != expected_seq:
                chain_ok = False
                chain_detail = f"line {idx + 1}: sequence gap or deletion (expected seq={expected_seq}, got {row.get('seq')})"
                break
            if row.get("prev") != prev_hash:
                chain_ok = False
                chain_detail = f"line {idx + 1}: broken prev hash link (possible deletion or splice)"
                break
            want_hash = _row_hash(row)
            if row.get("hash") != want_hash:
                chain_ok = False
                chain_detail = f"line {idx + 1}: row hash mismatch (record was modified)"
                break
            prev_hash = want_hash
            expected_seq += 1
            events.append(row)
        if chain_ok and not events:
            chain_ok = False
            chain_detail = f"{INTEGRITY_REL} is empty (0 events; possible truncation — run `expctl freeze`)"
        rec_check("integrity_chain_valid", chain_ok, chain_detail)

    # 2. Verify no active tamper & live frozen files match snapshot + anchored freeze bundle_hash (full SHA-256)
    t_marker = read_tamper(root)
    rec_check("no_active_tamper_marker", t_marker is None,
              "tamper.json present (re-review & run `expctl freeze`)" if t_marker else "clean")
    freeze_events = [ev for ev in events if ev.get("event") == "freeze"]
    latest_freeze = freeze_events[-1] if freeze_events else None
    tw = tripwire_check(root, cfg, record_tamper=False, full_hash=True)
    if latest_freeze is not None:
        freeze_p = root / FREEZE_REL
        rec_check("freeze_snapshot_present", freeze_p.is_file(),
                  f"{FREEZE_REL} present" if freeze_p.is_file() else f"{FREEZE_REL} deleted after freeze event!")
        if freeze_p.is_file():
            anchored_bh = (latest_freeze.get("data") or {}).get("bundle_hash")
            try:
                snap_obj = json.loads(freeze_p.read_text(encoding="utf-8"))
                snap_files = snap_obj.get("files") if isinstance(snap_obj.get("files"), dict) else {}
                live_shas = {
                    rel: sha256_file(root / rel)
                    for rel in snap_files.keys()
                    if (root / rel).is_file()
                }
                live_bh = _compute_bundle_hash(live_shas) if len(live_shas) == len(snap_files) else None
                bh_ok = (
                    bool(anchored_bh)
                    and snap_obj.get("bundle_hash") == anchored_bh
                    and live_bh == anchored_bh
                )
                rec_check(
                    "freeze_bundle_hash_matches_chain",
                    bh_ok,
                    f"anchored={str(anchored_bh)[:12]} live={str(live_bh)[:12]}",
                )
                untracked = sorted(set(collect_tracked_files(root, cfg)) - set(snap_files.keys()))
                if untracked:
                    rec_check("no_untracked_frozen_files", False,
                              f"new untracked file(s) under frozen/kit paths: {', '.join(untracked[:5])}")
            except (OSError, ValueError) as e:
                rec_check("freeze_bundle_hash_matches_chain", False, f"unreadable {FREEZE_REL}: {e}")
    if tw["frozen"]:
        if latest_freeze is None:
            rec_check("freeze_anchored_in_chain", False,
                      f"{FREEZE_REL} exists without an anchored freeze event in {INTEGRITY_REL}")
        rec_check("frozen_files_match_snapshot", tw["ok"],
                  f"changed={tw['changed']} missing={tw['missing']}" if not tw["ok"] else f"{tw['checked']} files verified")

    # 3. Verify score events still match on-disk score.json digests AND every on-disk score.json is anchored
    score_mismatches: List[str] = []
    anchored_scores: Dict[Path, tuple] = {}
    for ev in events:
        if ev.get("event") == "score":
            d = ev.get("data") or {}
            rel = d.get("score_file")
            want = d.get("score_sha256")
            if rel and want:
                anchored_scores[_resolve_recorded_path(rel, root)] = (rel, want)
    for fp, (rel, want) in sorted(anchored_scores.items(), key=lambda kv: kv[1][0]):
        if not fp.is_file():
            score_mismatches.append(f"{rel} missing")
        elif sha256_file(fp) != want:
            score_mismatches.append(f"{rel} modified after scoring")
    if runs_dir.is_dir():
        for sp in sorted(runs_dir.glob("*/score.json")):
            if sp.resolve() not in anchored_scores:
                score_mismatches.append(f"{_rel_posix(sp, root)} not anchored in integrity.jsonl")
    if anchored_scores or score_mismatches:
        rec_check("recorded_scores_intact", not score_mismatches,
                  "; ".join(score_mismatches[:5]) if score_mismatches else "all recorded score.json digests match")

    # 4. Verify claim files (targeted claim, or all claims under runs/_claims/)
    claim_events = {
        (ev.get("data") or {}).get("claim_id"): ev.get("data")
        for ev in events if ev.get("event") == "claim"
    }
    claim_paths: List[Path] = []
    if target:
        tp = Path(target)
        if not tp.is_absolute():
            tp = (root / target) if (root / target).exists() else (runs_dir / CLAIMS_DIR_REL / target)
        if tp.is_file():
            claim_paths = [tp]
        else:
            rec_check("target_claim_exists", False, f"claim file not found: {target}")
    else:
        cdir = runs_dir / CLAIMS_DIR_REL
        if cdir.is_dir():
            claim_paths = sorted(cdir.glob("claim-*.json"))

    for cp in claim_paths:
        cname = cp.name
        try:
            cobj = json.loads(cp.read_text(encoding="utf-8"))
            check_schema(cobj, "expctl.claim")
        except Exception as e:  # noqa: BLE001
            rec_check(f"claim:{cname}", False, f"unreadable or invalid schema: {e}")
            continue
        cid = cobj.get("claim_id")
        c_issues: List[str] = []
        if cid in claim_events:
            want_csha = (claim_events[cid] or {}).get("sha256")
            if want_csha and sha256_file(cp) != want_csha:
                c_issues.append("claim file modified after chain recording")
        else:
            c_issues.append("claim not anchored in integrity.jsonl")

        rdigests = cobj.get("run_digests") or {}
        if not rdigests:
            c_issues.append("claim cites no runs")
        for rid, want_map in rdigests.items():
            rdir = runs_dir / rid
            if not rdir.is_dir():
                c_issues.append(f"cited run missing: {rid}")
                continue
            for fname in ("manifest.json", "result.json", "score.json"):
                if fname in want_map:
                    fp = rdir / fname
                    if not fp.is_file():
                        c_issues.append(f"{rid}/{fname} missing")
                    elif sha256_file(fp) != want_map[fname]:
                        c_issues.append(f"{rid}/{fname} altered since claim")
        rec_check(f"claim:{cname}", not c_issues, "; ".join(c_issues[:5]) if c_issues else f"{len(rdigests)} run(s) verified")

    return {
        "ok": len(issues) == 0,
        "root": str(root),
        "events": len(events),
        "claims_checked": len(claim_paths),
        "checks": checks,
        "issues": issues,
    }
