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

import collections
import contextlib
import datetime
import errno
import hashlib
import json
import os
import platform
import re
import stat
import time
from pathlib import Path
from typing import Any, Deque, Dict, Iterator, List, Optional, Sequence, Set, Tuple, Union

from ._common import (
    _pid_alive_fast,
    atomic_write_json as _atomic_write_json,
    is_finite_real as _is_finite_real,
    iso_now as _iso,
    match_glob as _match_glob,
    sha256_file,
    strip_rel_prefix as _strip_rel_prefix,
)
from .evolve_blocks import collect_region_locked_files, outer_skeleton_sha256
from .version import VERSION, check_schema

SCHEMA_INTEGRITY = "expctl.integrity/v1"
SCHEMA_CLAIM = "expctl.claim/v1"
SCHEMA_FREEZE = "expctl.freeze/v1"

INTEGRITY_REL = ".claude/state/integrity.jsonl"
FREEZE_REL = ".claude/state/frozen-hashes.json"
TAMPER_REL = ".claude/state/tamper.json"
FINAL_RECEIPT_REL = ".claude/state/final-eval/receipt.jsonl"
CLAIMS_DIR_REL = "_claims"

# Mutable runtime state/cache files under `.claude/state/` (excluded from frozen snapshot hashing,
# protected from direct agent edits via guard hooks).
RUNTIME_STATE_LOGS = (
    ".claude/state/guard.log",
    ".claude/state/guard.log.1",
    ".claude/state/integrity.jsonl",
    ".claude/state/frozen-hashes.json",
    ".claude/state/frozen-size-cache.json",
    ".claude/state/tamper.json",
    ".claude/state/audit-stack.json",
    ".claude/state/mirror-drift.json",
    ".claude/state/grader-vaccine.json",
    ".claude/state/grader-vaccine.json.sig",
    ".claude/state/remote-ledger.jsonl",
    ".claude/state/split-audits.jsonl",
    ".claude/state/radar-state.json",
)

# Kit & hook files always protected by the PostToolUse tripwire once frozen.
ALWAYS_TRIPWIRE_FILES = (
    ".claude/nn-training.json",
    ".claude/settings.json",
    ".claude/settings.local.json",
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
    ".claude/state/allowed_signers",
    ".claude/nnharness_thin_pin.json",
    ".claude/state/eval_quarantine.json",
    ".mcp.json",
    ".codex/hooks.json",
    ".codex/config.toml",
    ".cursor/hooks.json",
    ".cursor/mcp.json",
    ".agent/hooks.json",
    ".agent/mcp.json",
    ".agent/rules/nn-training.md",
    ".agents/hooks.json",
    ".agents/mcp_config.json",
    ".gemini/settings.json",
)

# Small frozen/kit files (<= 1 MiB) are ALWAYS SHA-256 hashed even on PostToolUse fast checks
# (<2 ms total), eliminating same-size os.utime() mtime-spoofing bypasses.
SMALL_FILE_HASH_LIMIT = 1024 * 1024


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


def _collect_frozen_matches(root: Path, patterns: List[str], cfg: Dict[str, Any]) -> Set[str]:
    """Fast matcher for `frozen_paths` patterns: avoids full repo `os.walk(root)` when patterns have fixed prefixes."""
    found: Set[str] = set()
    if not patterns:
        return found
    skip = {".git", "__pycache__", ".venv", "venv", "node_modules", ".claude"}
    runs_dir = str(cfg.get("runs_dir") or "runs").strip("/").split("/")[0]
    if runs_dir:
        skip.add(runs_dir)

    wildcard_chars = ("*", "?", "[")
    walk_roots: Dict[Path, List[str]] = {}
    root_wild_pats: List[str] = []

    for raw_pat in patterns:
        pat = _strip_rel_prefix(raw_pat)
        if not pat:
            continue
        if not any(ch in pat for ch in wildcard_chars):
            p = root / pat
            if p.is_file():
                found.add(pat)
            elif p.is_dir():
                walk_roots.setdefault(p, []).append(pat.rstrip("/") + "/**")
            continue
        parts = pat.split("/")
        prefix_parts: List[str] = []
        for seg in parts:
            if any(ch in seg for ch in wildcard_chars):
                break
            prefix_parts.append(seg)
        if prefix_parts:
            sub = root.joinpath(*prefix_parts)
            if sub.is_dir():
                walk_roots.setdefault(sub, []).append(pat)
        else:
            root_wild_pats.append(pat)

    if root_wild_pats:
        walk_roots = {root: list(patterns)}

    for base, pats in walk_roots.items():
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in skip]
            for fn in filenames:
                p = Path(dirpath) / fn
                try:
                    rel = p.relative_to(root).as_posix()
                except ValueError:
                    continue
                if any(_match_glob(rel, pat) for pat in pats):
                    found.add(rel)
    return found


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
        found.update(_collect_frozen_matches(root, patterns, cfg))
    return sorted(found)


def _compute_bundle_hash(
    rel_to_sha: Dict[str, str],
    region_to_sha: Optional[Dict[str, str]] = None,
) -> str:
    h_all = hashlib.sha256()
    for rel in sorted(rel_to_sha.keys()):
        h_all.update(f"{rel}\0{rel_to_sha[rel]}\n".encode("utf-8"))
    if region_to_sha:
        for rel in sorted(region_to_sha.keys()):
            h_all.update(f"region:{rel}\0{region_to_sha[rel]}\n".encode("utf-8"))
    return h_all.hexdigest()


_FLOCK_UNSUPPORTED_ERRNOS = frozenset((
    getattr(errno, "ENOSYS", 38),
    getattr(errno, "EOPNOTSUPP", 95),
    getattr(errno, "ENOLCK", 37),
))


def _is_stale_excl_lock(excl_lp: Path, stale_after_s: float) -> bool:
    """Return True if an atomic O_EXCL lockfile belongs to a dead local PID or exceeded stale age."""
    now_t = time.time()
    my_host = platform.node() or ""
    try:
        raw = excl_lp.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False
    if raw:
        try:
            meta = json.loads(raw)
        except ValueError:
            meta = None
        if isinstance(meta, dict):
            holder_ts = meta.get("ts")
            if isinstance(holder_ts, (int, float)) and not isinstance(holder_ts, bool) and _is_finite_real(holder_ts) and (now_t - float(holder_ts)) > stale_after_s:
                return True
            holder_host = str(meta.get("host") or "")
            holder_pid = meta.get("pid")
            if (not holder_host or holder_host == my_host) and isinstance(holder_pid, int) and holder_pid > 0:
                if not _pid_alive_fast(holder_pid):
                    return True
            return False
    try:
        st = excl_lp.stat()
        return (now_t - float(st.st_mtime)) > stale_after_s
    except OSError:
        return False


@contextlib.contextmanager
def _builtin_lock(path: Path, wait: float = 10.0) -> Iterator[None]:
    """Fail-closed cross-platform advisory file lock with atomic O_EXCL fallback for NFSv3/Lustre."""
    lp = path.with_name(path.name + ".lock")
    excl_lp = path.with_name(path.name + ".excl.lock")
    lp.parent.mkdir(parents=True, exist_ok=True)
    f = open(lp, "a+", encoding="utf-8")
    acquired = False
    used_excl = False
    deadline = time.monotonic() + float(wait)
    stale_after_s = max(30.0, float(wait) * 3.0)
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    locking = getattr(msvcrt, "locking", None)
                    lk_nblck = getattr(msvcrt, "LK_NBLCK", None)
                    if locking is None or lk_nblck is None:
                        raise OSError("msvcrt.locking unavailable")
                    locking(f.fileno(), lk_nblck, 1)
                else:
                    import fcntl
                    flock = getattr(fcntl, "flock", None)
                    lock_ex = getattr(fcntl, "LOCK_EX", None)
                    lock_nb = getattr(fcntl, "LOCK_NB", None)
                    if flock is None or lock_ex is None or lock_nb is None:
                        raise OSError("fcntl.flock unavailable")
                    flock(f.fileno(), lock_ex | lock_nb)
                acquired = True
                break
            except OSError as exc:
                if os.name != "nt" and exc.errno in _FLOCK_UNSUPPORTED_ERRNOS:
                    # NFSv3/Lustre fallback: atomic O_CREAT | O_EXCL lockfile with PID/timestamp stale reclaim
                    while True:
                        try:
                            fd = os.open(str(excl_lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                            try:
                                payload = json.dumps({
                                    "pid": os.getpid(),
                                    "ts": round(time.time(), 3),
                                    "host": platform.node() or "",
                                }).encode("utf-8") + b"\n"
                                os.write(fd, payload)
                            finally:
                                os.close(fd)
                            used_excl = True
                            acquired = True
                            break
                        except FileExistsError:
                            if _is_stale_excl_lock(excl_lp, stale_after_s):
                                try:
                                    excl_lp.unlink()
                                except OSError:
                                    pass
                                continue
                            if time.monotonic() >= deadline:
                                raise TimeoutError(f"could not acquire lock on {excl_lp} within {wait}s") from exc
                            time.sleep(0.02)
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"could not acquire lock on {lp} within {wait}s") from exc
                time.sleep(0.02)
        yield
    finally:
        if used_excl and acquired:
            try:
                excl_lp.unlink()
            except OSError:
                pass
        elif acquired:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    locking = getattr(msvcrt, "locking", None)
                    lk_unlck = getattr(msvcrt, "LK_UNLCK", None)
                    if locking is not None and lk_unlck is not None:
                        locking(f.fileno(), lk_unlck, 1)
                else:
                    import fcntl
                    flock = getattr(fcntl, "flock", None)
                    lock_un = getattr(fcntl, "LOCK_UN", None)
                    if flock is not None and lock_un is not None:
                        flock(f.fileno(), lock_un)
            except OSError:
                pass
        f.close()


_TAIL_CHUNK_INITIAL = 8192
_TAIL_CHUNK_MAX = 1024 * 1024
_TZ_NO_COLON_RE = re.compile(r"([+-]\d{2})(\d{2})$")

CLAIM_VERDICT_VERIFIED = "VERIFIED"
CLAIM_VERDICT_WRONG_ATTRIBUTION = "WRONG_ATTRIBUTION"
CLAIM_VERDICT_MISSING_EVIDENCE = "MISSING_EVIDENCE"
CLAIM_VERDICT_DENOMINATOR_MISMATCH = "DENOMINATOR_MISMATCH"


def _parse_ts(value: Any) -> Optional[float]:
    """Parse a Unix timestamp (int/float) or ISO-8601 string (Python 3.8+ safe) into UTC epoch seconds."""
    if _is_finite_real(value):
        return float(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        num = float(text)
        return num if _is_finite_real(num) else None
    except ValueError:
        pass
    iso = text
    if iso.endswith(("Z", "z")):
        iso = iso[:-1] + "+00:00"
    elif _TZ_NO_COLON_RE.search(iso):
        iso = _TZ_NO_COLON_RE.sub(r"\1:\2", iso)
    try:
        dt = datetime.datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return float(dt.timestamp())


def _iter_jsonl_lines_reverse(
    path: Path,
    initial_chunk: int = _TAIL_CHUNK_INITIAL,
    *,
    required_substrings: Optional[Tuple[bytes, ...]] = None,
) -> Iterator[bytes]:
    """Yield non-empty raw JSONL lines from EOF backwards using bounded `SEEK_END` block reads.

    Starts with an 8 KiB tail block and doubles only if a single JSON line spans past the
    block or when the caller continues searching further back (capped at 1 MiB per read).
    Never loads the entire file into RAM for normal tail operations.
    """
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        if pos <= 0:
            return
        chunk_size = max(512, int(initial_chunk))
        carry = b""
        while pos > 0:
            read_size = min(pos, chunk_size)
            pos -= read_size
            f.seek(pos, os.SEEK_SET)
            buf = f.read(read_size) + carry
            if pos > 0:
                nl_idx = buf.find(b"\n")
                if nl_idx < 0:
                    carry = buf
                    chunk_size = min(chunk_size * 2, _TAIL_CHUNK_MAX)
                    continue
                carry = buf[:nl_idx]
                complete_blob = buf[nl_idx + 1:]
            else:
                carry = b""
                complete_blob = buf
            if required_substrings and not any(sub in complete_blob for sub in required_substrings):
                chunk_size = min(chunk_size * 2, _TAIL_CHUNK_MAX)
                continue
            for raw_line in reversed(complete_blob.split(b"\n")):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                if required_substrings and not any(sub in stripped for sub in required_substrings):
                    continue
                yield stripped
            chunk_size = min(chunk_size * 2, _TAIL_CHUNK_MAX)
        if carry:
            stripped = carry.strip()
            if stripped and (not required_substrings or any(sub in stripped for sub in required_substrings)):
                yield stripped


def _read_tail_tip_meta(
    path: Path,
    initial_chunk: int = _TAIL_CHUNK_INITIAL,
) -> Tuple[str, int, bool, Optional[float]]:
    """Read `(prev_hash, next_seq, need_leading_newline, last_recorded_ts)` from EOF in O(1) I/O."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            if pos <= 0:
                return "", 0, False, None
            chunk_size = max(512, int(initial_chunk))
            carry = b""
            need_nl = False
            first_block = True
            found_prev: Optional[str] = None
            found_rec_ts: Optional[float] = None
            unnumbered_after = 0
            while pos > 0:
                read_size = min(pos, chunk_size)
                pos -= read_size
                f.seek(pos, os.SEEK_SET)
                raw = f.read(read_size)
                if first_block:
                    need_nl = not raw.endswith(b"\n")
                    first_block = False
                buf = raw + carry
                if pos > 0:
                    nl_idx = buf.find(b"\n")
                    if nl_idx < 0:
                        carry = buf
                        chunk_size = min(chunk_size * 2, _TAIL_CHUNK_MAX)
                        continue
                    carry = buf[:nl_idx]
                    complete_blob = buf[nl_idx + 1:]
                else:
                    carry = b""
                    complete_blob = buf
                for raw_line in reversed(complete_blob.split(b"\n")):
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        rec = json.loads(stripped.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if not isinstance(rec, dict) or not isinstance(rec.get("hash"), str):
                        continue
                    if found_prev is None:
                        if rec.get("event") == "checkpoint" and isinstance(rec.get("data"), dict):
                            ckpt_tip = rec["data"].get("compacted_tip_hash")
                            found_prev = ckpt_tip if isinstance(ckpt_tip, str) and ckpt_tip else rec["hash"]
                        else:
                            found_prev = rec["hash"]
                        _, found_rec_ts = _extract_event_and_recorded_times(rec)
                    raw_seq = rec.get("seq")
                    if raw_seq is not None and not isinstance(raw_seq, bool):
                        try:
                            return found_prev, int(raw_seq) + 1 + unnumbered_after, need_nl, found_rec_ts
                        except (TypeError, ValueError):
                            pass
                    unnumbered_after += 1
                chunk_size = min(chunk_size * 2, _TAIL_CHUNK_MAX)
            if carry:
                stripped = carry.strip()
                if stripped:
                    try:
                        rec = json.loads(stripped.decode("utf-8", "replace"))
                    except ValueError:
                        rec = None
                    if isinstance(rec, dict) and isinstance(rec.get("hash"), str):
                        if found_prev is None:
                            if rec.get("event") == "checkpoint" and isinstance(rec.get("data"), dict):
                                ckpt_tip = rec["data"].get("compacted_tip_hash")
                                found_prev = ckpt_tip if isinstance(ckpt_tip, str) and ckpt_tip else rec["hash"]
                            else:
                                found_prev = rec["hash"]
                            _, found_rec_ts = _extract_event_and_recorded_times(rec)
                        raw_seq = rec.get("seq")
                        if raw_seq is not None and not isinstance(raw_seq, bool):
                            try:
                                return found_prev, int(raw_seq) + 1 + unnumbered_after, need_nl, found_rec_ts
                            except (TypeError, ValueError):
                                pass
                        unnumbered_after += 1
            if found_prev is not None:
                return found_prev, unnumbered_after, need_nl, found_rec_ts
            return "", 0, need_nl, None
    except OSError:
        return "", 0, False, None


def _read_tail_tip(path: Path, initial_chunk: int = _TAIL_CHUNK_INITIAL) -> Tuple[str, int, bool]:
    """Read `(prev_hash, next_seq, need_leading_newline)` from EOF in O(1) I/O."""
    prev, seq, need_nl, _ = _read_tail_tip_meta(path, initial_chunk=initial_chunk)
    return prev, seq, need_nl


def _latest_freeze_event(root: Path) -> Optional[Dict[str, Any]]:
    """Return the latest `freeze` event dict from `.claude/state/integrity.jsonl`, or None.

    Uses `SEEK_END` reverse block scanning so PostToolUse tripwire checks stay O(1) I/O
    without reading the full ledger from line 0 into RAM.
    """
    chain_path = Path(root).resolve() / INTEGRITY_REL
    if not chain_path.is_file():
        return None
    try:
        for raw_line in _iter_jsonl_lines_reverse(
            chain_path,
            initial_chunk=_TAIL_CHUNK_INITIAL,
            required_substrings=(b'"freeze"', b'"checkpoint"', b"\\u0066"),
        ):
            try:
                row = json.loads(raw_line.decode("utf-8", "replace"))
                if isinstance(row, dict):
                    if row.get("event") == "freeze":
                        return row
                    if row.get("event") == "checkpoint":
                        ckpt_d = row.get("data")
                        if isinstance(ckpt_d, dict) and isinstance(ckpt_d.get("latest_freeze"), dict):
                            return ckpt_d["latest_freeze"]
            except ValueError:
                continue
    except OSError:
        return None
    return None


def row_hash(row: Dict[str, Any]) -> str:
    """Canonical SHA-256 digest of an integrity chain row (excluding the `hash` field itself)."""
    payload = json.dumps({k: v for k, v in row.items() if k != "hash"}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


_row_hash = row_hash


def append_integrity_event(
    root: Path,
    event: str,
    data: Dict[str, Any],
    lock_fn=None,
    *,
    event_time: Optional[float] = None,
    recorded_time: Optional[float] = None,
) -> Dict[str, Any]:
    """Append a hash-chained, fsynced record to `.claude/state/integrity.jsonl` in O(1) I/O."""
    root = Path(root).resolve()
    path = root / INTEGRITY_REL
    path.parent.mkdir(parents=True, exist_ok=True)

    def _do_append() -> Dict[str, Any]:
        prev, seq, need_nl, last_rec_ts = _read_tail_tip_meta(path) if path.exists() else ("", 0, False, None)
        now_rec = round(float(recorded_time), 3) if recorded_time is not None else round(time.time(), 3)
        row: Dict[str, Any] = {
            "schema": SCHEMA_INTEGRITY,
            "seq": seq,
            "ts": now_rec,
            "at": _iso(now_rec) if recorded_time is not None else _iso(),
            "harness_version": VERSION,
            "event": event,
            "prev": prev,
            "data": data,
        }
        if event_time is not None:
            row["event_time"] = round(float(event_time), 3)
        if recorded_time is not None:
            row["recorded_time"] = now_rec
        if last_rec_ts is not None and now_rec < last_rec_ts:
            row["clock_warning"] = f"non_monotonic_recorded_time: {now_rec} < prev {last_rec_ts}"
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
    """Snapshot all frozen + kit/hook files (and region-locked outer skeletons), clear tamper state,
    and log a `freeze` event."""
    root = Path(root).resolve()
    files = collect_tracked_files(root, cfg)
    entries: Dict[str, Dict[str, Any]] = {}
    file_shas: Dict[str, str] = {}
    for rel in files:
        p = root / rel
        st = p.stat()
        dig = sha256_file(p)
        entries[rel] = {
            "sha256": dig,
            "size": st.st_size,
            "mtime_ns": getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)),
            "ctime_ns": getattr(st, "st_ctime_ns", int(st.st_ctime * 1e9)),
        }
        file_shas[rel] = dig

    region_files = collect_region_locked_files(root, cfg)
    region_hashes: Dict[str, Dict[str, Any]] = {}
    region_shas: Dict[str, str] = {}
    for rel in region_files:
        p = root / rel
        st = p.stat()
        info = outer_skeleton_sha256(p)
        if not info["ok"]:
            raise ValueError(f"Cannot freeze region-locked file {rel!r}: {info['error']}")
        region_hashes[rel] = {
            "outer_sha256": info["outer_sha256"],
            "has_blocks": info["has_blocks"],
            "blocks": info["blocks"],
            "size": st.st_size,
            "mtime_ns": getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)),
            "ctime_ns": getattr(st, "st_ctime_ns", int(st.st_ctime * 1e9)),
        }
        region_shas[rel] = info["outer_sha256"]

    bundle_hash = _compute_bundle_hash(file_shas, region_shas or None)
    snap = {
        "schema": SCHEMA_FREEZE,
        "harness_version": VERSION,
        "frozen_at": _iso(),
        "frozen_ts": round(time.time(), 3),
        "note": note or "",
        "bundle_hash": bundle_hash,
        "files": entries,
        "region_hashes": region_hashes,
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
        {
            "bundle_hash": bundle_hash,
            "file_count": len(entries),
            "region_file_count": len(region_hashes),
            "note": note or "",
        },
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
    region_map = snap.get("region_hashes") if isinstance(snap.get("region_hashes"), dict) else {}

    changed: List[str] = []
    missing: List[str] = []
    region_changed: List[str] = []
    # Anchor check: frozen-hashes.json must match the latest anchored freeze event in integrity.jsonl!
    if latest_fz is not None:
        anchored_bh = (latest_fz.get("data") or {}).get("bundle_hash")
        snap_bh = snap.get("bundle_hash")
        recomputed_snap_bh = _compute_bundle_hash(
            {
                rel: meta["sha256"]
                for rel, meta in files_map.items()
                if isinstance(meta, dict) and isinstance(meta.get("sha256"), str)
            },
            {
                rel: meta["outer_sha256"]
                for rel, meta in region_map.items()
                if isinstance(meta, dict) and isinstance(meta.get("outer_sha256"), str)
            } or None,
        )
        if anchored_bh and (snap_bh != anchored_bh or recomputed_snap_bh != anchored_bh):
            changed.append(FREEZE_REL)
    if latest_fz is None and snap.get("schema") == SCHEMA_FREEZE:
        # A v1 freeze snapshot exists without any anchored freeze event in integrity.jsonl (chain wiped/truncated)
        changed.append(INTEGRITY_REL)
    root_s = str(root)
    for rel, meta in files_map.items():
        if not isinstance(meta, dict) or not meta.get("sha256"):
            continue
        p_str = os.path.join(root_s, rel)
        # Always direct-hash high-value small files (frozen evaluators, hooks, configs) on every
        # PostToolUse call (catches same-size os.utime() attacks). On POSIX, `st_ctime_ns` is
        # kernel-maintained inode metadata change time so the stat fast-path is safe for vendored
        # kit files; on Windows NTFS (`os.name == "nt"`), `st_ctime_ns` is file creation time
        # (unchanged by in-place `"r+b"` overwrite + `os.utime()`), so we direct-hash critical
        # vendored scripts/security modules on Windows PostToolUse (and full-hash all files on verify).
        is_vendored_kit = rel.startswith((".claude/nnharness/", ".claude/skills/"))
        is_critical_vendored = rel.startswith(".claude/skills/nn-training/scripts/") or rel in (
            ".claude/nnharness/integrity.py",
            ".claude/nnharness/guard_rules.py",
            ".claude/nnharness/score.py",
            ".claude/nnharness/finalize.py",
            ".claude/nnharness/signing.py",
            ".claude/nnharness/protection.py",
        )
        expected_size = meta.get("size")
        must_direct_hash = full_hash or (
            isinstance(expected_size, int)
            and 0 <= expected_size <= SMALL_FILE_HASH_LIMIT
            and ((not is_vendored_kit) or (os.name == "nt" and is_critical_vendored))
        )
        if must_direct_hash:
            try:
                with open(p_str, "rb") as f:
                    st = os.fstat(f.fileno())
                    if not stat.S_ISREG(st.st_mode):
                        missing.append(rel)
                        continue
                    if st.st_size <= SMALL_FILE_HASH_LIMIT:
                        dig = hashlib.sha256(f.read()).hexdigest()
                    else:
                        h = hashlib.sha256()
                        while True:
                            chunk = f.read(65536)
                            if not chunk:
                                break
                            h.update(chunk)
                        dig = h.hexdigest()
            except OSError:
                missing.append(rel)
                continue
            if dig != meta["sha256"]:
                changed.append(rel)
            continue
        try:
            st = os.stat(p_str)
        except OSError:
            missing.append(rel)
            continue
        if not stat.S_ISREG(st.st_mode):
            missing.append(rel)
            continue
        allow_stat_fast = (not full_hash) and (
            st.st_size > SMALL_FILE_HASH_LIMIT
            or (is_vendored_kit and (os.name != "nt" or not is_critical_vendored))
        )
        if (allow_stat_fast
                and meta.get("size") is not None
                and meta.get("mtime_ns") is not None
                and st.st_size == meta["size"]
                and getattr(st, "st_mtime_ns", None) == meta["mtime_ns"]
                and (meta.get("ctime_ns") is None or getattr(st, "st_ctime_ns", None) == meta["ctime_ns"])):
            continue
        try:
            h = hashlib.sha256()
            with open(p_str, "rb") as f:
                if st.st_size <= SMALL_FILE_HASH_LIMIT:
                    dig = hashlib.sha256(f.read()).hexdigest()
                else:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
                    dig = h.hexdigest()
        except OSError:
            missing.append(rel)
            continue
        if dig != meta["sha256"]:
            changed.append(rel)

    # Detect newly added untracked files in ALWAYS_TRIPWIRE_FILES (e.g. .claude/settings.local.json),
    # vendored `.claude/nnharness/**/*.py`, and configured `frozen_paths` directories.
    added: List[str] = []
    known_files = set(files_map.keys())
    for rel in ALWAYS_TRIPWIRE_FILES:
        if rel not in known_files and os.path.isfile(os.path.join(root_s, rel)):
            added.append(rel)
            if rel not in changed:
                changed.append(rel)
    vendored_dir_s = os.path.join(root_s, ".claude", "nnharness")
    if os.path.isdir(vendored_dir_s):
        v_stack = [(vendored_dir_s, ".claude/nnharness")]
        v_untracked: List[str] = []
        while v_stack:
            cur_d, cur_rel = v_stack.pop()
            try:
                with os.scandir(cur_d) as it_d:
                    for ent in it_d:
                        ename = ent.name
                        if ename == "__pycache__":
                            continue
                        if ent.is_dir(follow_symlinks=False):
                            v_stack.append((ent.path, f"{cur_rel}/{ename}"))
                        elif ename.endswith(".py") and ent.is_file(follow_symlinks=True):
                            rel_v = f"{cur_rel}/{ename}"
                            if rel_v not in known_files:
                                v_untracked.append(rel_v)
            except OSError:
                continue
        for rel_v in sorted(v_untracked):
            added.append(rel_v)
            if rel_v not in changed:
                changed.append(rel_v)

    cfg_eff = cfg
    if cfg_eff is None:
        cfg_p = root / ".claude" / "nn-training.json"
        if cfg_p.is_file():
            try:
                loaded_cfg = json.loads(cfg_p.read_text(encoding="utf-8") or "{}")
                if isinstance(loaded_cfg, dict):
                    cfg_eff = loaded_cfg
            except (OSError, ValueError):
                cfg_eff = None
    frozen_pats = list((cfg_eff or {}).get("frozen_paths") or [])
    if frozen_pats:
        for rel in sorted(_collect_frozen_matches(root, frozen_pats, cfg_eff or {})):
            if rel not in known_files:
                added.append(rel)
                if rel not in changed:
                    changed.append(rel)

    for rel, meta in region_map.items():
        if not isinstance(meta, dict) or not meta.get("outer_sha256"):
            continue
        p = root / rel
        if not p.is_file():
            if rel not in missing:
                missing.append(rel)
            continue
        try:
            st = p.stat()
        except OSError:
            if rel not in missing:
                missing.append(rel)
            continue
        if (not full_hash
                and st.st_size > SMALL_FILE_HASH_LIMIT
                and meta.get("size") is not None
                and meta.get("mtime_ns") is not None
                and st.st_size == meta["size"]
                and getattr(st, "st_mtime_ns", None) == meta["mtime_ns"]):
            continue
        info = outer_skeleton_sha256(p)
        if not info["ok"] or info["outer_sha256"] != meta["outer_sha256"]:
            region_changed.append(rel)
            if rel not in changed:
                changed.append(rel)

    tampered = bool(changed or missing)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    res = {
        "ok": not tampered,
        "frozen": True,
        "tampered": tampered,
        "changed": changed,
        "missing": missing,
        "added": added,
        "region_changed": region_changed,
        "checked": len(files_map),
        "region_checked": len(region_map),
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
            "region_changed": region_changed,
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


def _is_team_sync_remote_run(run_dir: Path) -> bool:
    """Return True ONLY when `run_dir/manifest.json` explicitly marks `"team_sync_remote": true`."""
    man_p = run_dir / "manifest.json"
    if not man_p.is_file():
        return False
    try:
        obj = json.loads(man_p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(obj, dict) and obj.get("team_sync_remote") is True


def _parse_checkpoint_anchor(row: Dict[str, Any]) -> Optional[Tuple[int, str, Dict[str, Any]]]:
    """Validate and unpack a line-0 compacted `checkpoint` anchor row -> `(next_seq, next_prev_hash, ckpt_data)`."""
    if row.get("event") != "checkpoint":
        return None
    ckpt_data = row.get("data")
    if not isinstance(ckpt_data, dict):
        return None
    tip = ckpt_data.get("compacted_tip_hash")
    seq_val = row.get("seq")
    if not isinstance(tip, str) or len(tip) != 64:
        return None
    if not isinstance(seq_val, int) or isinstance(seq_val, bool) or seq_val < 0:
        return None
    if row.get("hash") != _row_hash(row):
        return None
    return seq_val + 1, tip, ckpt_data


def compact_integrity_ledger(
    root: Path,
    *,
    keep_tail: int = 1000,
    lock_fn: Any = None,
) -> Dict[str, Any]:
    """Roll over a large `.claude/state/integrity.jsonl` ledger by writing a hashed checkpoint anchor.

    Streams the existing ledger under lock, verifies every hash/sequence link before compacting
    (failing closed on any corruption), preserves the exact last `keep_tail` rows untouched
    (so all existing tip hashes and attestations stay valid), and prepends a hashed `checkpoint`
    anchor preserving `latest_freeze`, `anchored_scores`, and `claim_events` from pruned prefix rows.
    """
    root_p = Path(root).resolve()
    chain_path = root_p / INTEGRITY_REL
    keep_n = max(1, int(keep_tail))

    if not chain_path.is_file():
        return {
            "ok": False,
            "compacted": False,
            "total_events": 0,
            "pruned_events": 0,
            "kept_tail": 0,
            "checkpoint_hash": None,
            "compacted_tip_hash": None,
            "error": f"{INTEGRITY_REL} not found",
        }

    def _do_compact() -> Dict[str, Any]:
        tail_buf: Deque[Tuple[str, Dict[str, Any]]] = collections.deque()
        prev_link = ""
        expected_seq = 0
        total_events = 0
        pruned_count = 0
        first_pruned_seq: Optional[int] = None
        last_pruned_seq: Optional[int] = None
        last_pruned_hash = ""
        last_pruned_prev = ""
        pruned_hasher = hashlib.sha256()
        prefix_latest_freeze: Optional[Dict[str, Any]] = None
        prefix_scores: Dict[str, str] = {}
        prefix_claims: Dict[str, Any] = {}

        def _absorb_pruned(raw_line: str, prow: Dict[str, Any]) -> None:
            nonlocal pruned_count, first_pruned_seq, last_pruned_seq, last_pruned_hash, last_pruned_prev
            nonlocal prefix_latest_freeze
            pruned_hasher.update((raw_line + "\n").encode("utf-8"))
            p_seq = prow.get("seq")
            if isinstance(p_seq, int) and not isinstance(p_seq, bool):
                if first_pruned_seq is None:
                    first_pruned_seq = p_seq
                last_pruned_seq = p_seq
            if prow.get("event") == "checkpoint" and isinstance(prow.get("data"), dict):
                cd = prow["data"]
                pruned_count += int(cd.get("pruned_count") or 0)
                if isinstance(cd.get("first_seq"), int):
                    first_pruned_seq = cd["first_seq"] if first_pruned_seq is None else min(first_pruned_seq, cd["first_seq"])
                if isinstance(cd.get("latest_freeze"), dict):
                    prefix_latest_freeze = cd["latest_freeze"]
                if isinstance(cd.get("anchored_scores"), dict):
                    for rel_k, sha_v in cd["anchored_scores"].items():
                        if isinstance(rel_k, str) and isinstance(sha_v, str):
                            prefix_scores[rel_k] = sha_v
                if isinstance(cd.get("claim_events"), dict):
                    for cid_k, cdata in cd["claim_events"].items():
                        prefix_claims[str(cid_k)] = cdata
                ckpt_tip = cd.get("compacted_tip_hash")
                if isinstance(ckpt_tip, str) and ckpt_tip:
                    last_pruned_hash = ckpt_tip
                last_pruned_prev = str(prow.get("prev") or "")
                return
            pruned_count += 1
            last_pruned_hash = str(prow.get("hash") or "")
            last_pruned_prev = str(prow.get("prev") or "")
            ev_kind = prow.get("event")
            if ev_kind == "freeze":
                prefix_latest_freeze = prow
            elif ev_kind == "score":
                d = prow.get("data") or {}
                rel = d.get("score_file")
                want = d.get("score_sha256")
                if isinstance(rel, str) and rel and isinstance(want, str) and want:
                    prefix_scores[rel] = want
            elif ev_kind == "claim":
                d = prow.get("data") or {}
                cid = d.get("claim_id")
                if cid is not None:
                    prefix_claims[str(cid)] = d

        with open(chain_path, "r", encoding="utf-8", errors="replace") as fh:
            line_idx = 0
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError("not a JSON object")
                    check_schema(row, "expctl.integrity")
                except Exception as exc:  # noqa: BLE001
                    return {
                        "ok": False,
                        "compacted": False,
                        "total_events": total_events,
                        "pruned_events": 0,
                        "kept_tail": 0,
                        "checkpoint_hash": None,
                        "compacted_tip_hash": None,
                        "error": f"line {line_idx + 1}: invalid record ({exc})",
                    }
                if line_idx == 0 and row.get("event") == "checkpoint":
                    parsed_ckpt = _parse_checkpoint_anchor(row)
                    if parsed_ckpt is None:
                        return {
                            "ok": False,
                            "compacted": False,
                            "total_events": total_events,
                            "pruned_events": 0,
                            "kept_tail": 0,
                            "checkpoint_hash": None,
                            "compacted_tip_hash": None,
                            "error": "line 1: invalid checkpoint anchor record",
                        }
                    expected_seq, prev_link, _ = parsed_ckpt
                    _absorb_pruned(line, row)
                    line_idx += 1
                    continue
                if row.get("seq") != expected_seq:
                    return {
                        "ok": False,
                        "compacted": False,
                        "total_events": total_events,
                        "pruned_events": 0,
                        "kept_tail": 0,
                        "checkpoint_hash": None,
                        "compacted_tip_hash": None,
                        "error": f"line {line_idx + 1}: sequence gap (expected {expected_seq}, got {row.get('seq')})",
                    }
                if row.get("prev") != prev_link:
                    return {
                        "ok": False,
                        "compacted": False,
                        "total_events": total_events,
                        "pruned_events": 0,
                        "kept_tail": 0,
                        "checkpoint_hash": None,
                        "compacted_tip_hash": None,
                        "error": f"line {line_idx + 1}: broken prev hash link",
                    }
                want_h = _row_hash(row)
                if row.get("hash") != want_h:
                    return {
                        "ok": False,
                        "compacted": False,
                        "total_events": total_events,
                        "pruned_events": 0,
                        "kept_tail": 0,
                        "checkpoint_hash": None,
                        "compacted_tip_hash": None,
                        "error": f"line {line_idx + 1}: row hash mismatch",
                    }
                prev_link = want_h
                expected_seq += 1
                line_idx += 1
                total_events += 1
                tail_buf.append((line, row))
                if len(tail_buf) > keep_n:
                    old_line, old_row = tail_buf.popleft()
                    _absorb_pruned(old_line, old_row)

        if total_events <= keep_n or not last_pruned_hash or last_pruned_seq is None:
            return {
                "ok": True,
                "compacted": False,
                "total_events": total_events,
                "pruned_events": 0,
                "kept_tail": len(tail_buf),
                "checkpoint_hash": None,
                "compacted_tip_hash": None,
                "error": None,
            }

        now_ts = round(time.time(), 3)
        ckpt_row: Dict[str, Any] = {
            "schema": SCHEMA_INTEGRITY,
            "seq": last_pruned_seq,
            "ts": now_ts,
            "at": _iso(now_ts),
            "harness_version": VERSION,
            "event": "checkpoint",
            "prev": last_pruned_prev,
            "data": {
                "pruned_count": pruned_count,
                "first_seq": first_pruned_seq if first_pruned_seq is not None else 0,
                "last_seq": last_pruned_seq,
                "compacted_tip_hash": last_pruned_hash,
                "pruned_sha256": pruned_hasher.hexdigest(),
                "latest_freeze": prefix_latest_freeze,
                "anchored_scores": prefix_scores,
                "claim_events": prefix_claims,
            },
        }
        ckpt_row["hash"] = _row_hash(ckpt_row)

        tmp_p = chain_path.with_name(f".{chain_path.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
        replaced = False
        try:
            with open(tmp_p, "w", encoding="utf-8", newline="\n") as out_fh:
                out_fh.write(json.dumps(ckpt_row, sort_keys=True) + "\n")
                for raw_tail, _ in tail_buf:
                    out_fh.write(raw_tail + "\n")
                out_fh.flush()
                try:
                    os.fsync(out_fh.fileno())
                except OSError:
                    pass
            for attempt in range(20):
                try:
                    os.replace(tmp_p, chain_path)
                    replaced = True
                    break
                except PermissionError:
                    if attempt >= 19:
                        raise
                    time.sleep(0.025)
        finally:
            if not replaced:
                try:
                    if tmp_p.exists():
                        tmp_p.unlink()
                except OSError:
                    pass

        return {
            "ok": True,
            "compacted": True,
            "total_events": total_events,
            "pruned_events": pruned_count,
            "kept_tail": len(tail_buf),
            "checkpoint_hash": ckpt_row["hash"],
            "compacted_tip_hash": last_pruned_hash,
            "error": None,
        }

    if lock_fn is not None:
        with lock_fn(chain_path, fail_closed=True):
            return _do_compact()
    with _builtin_lock(chain_path):
        return _do_compact()


def verify_integrity(root: Path, cfg: Dict[str, Any], target: Optional[str] = None) -> Dict[str, Any]:
    """Verify hash chain, freeze/tamper status, referenced run files, and claim files.

    Streams `.claude/state/integrity.jsonl` line-by-line in O(1) memory for normal events.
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
    clock_warnings: List[str] = []

    def rec_check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})
        if not ok:
            issues.append(f"{name}: {detail}" if detail else name)

    # 1. Stream & verify hash chain in integrity.jsonl line-by-line (constant RAM at 100k+ events)
    chain_path = root / INTEGRITY_REL
    event_count = 0
    latest_freeze: Optional[Dict[str, Any]] = None
    anchored_scores: Dict[Path, Tuple[str, str]] = {}
    claim_events: Dict[Any, Any] = {}
    if not chain_path.is_file():
        rec_check("integrity_chain_exists", False, f"{INTEGRITY_REL} not found (run `expctl freeze` first)")
    else:
        prev_hash = ""
        expected_seq = 0
        chain_ok = True
        chain_detail = ""
        prev_rec_ts: Optional[float] = None
        idx = 0
        try:
            with open(chain_path, "r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise ValueError("not a JSON object")
                        check_schema(row, "expctl.integrity")
                    except Exception as e:  # noqa: BLE001
                        chain_ok = False
                        chain_detail = f"line {idx + 1}: invalid record ({e})"
                        break
                    if idx == 0 and row.get("event") == "checkpoint":
                        parsed_ckpt = _parse_checkpoint_anchor(row)
                        if parsed_ckpt is None:
                            chain_ok = False
                            chain_detail = "line 1: invalid compacted checkpoint anchor"
                            break
                        expected_seq, prev_hash, ckpt_data = parsed_ckpt
                        if isinstance(ckpt_data.get("latest_freeze"), dict):
                            latest_freeze = ckpt_data["latest_freeze"]
                        if isinstance(ckpt_data.get("anchored_scores"), dict):
                            for rel_k, sha_v in ckpt_data["anchored_scores"].items():
                                if isinstance(rel_k, str) and rel_k and isinstance(sha_v, str) and sha_v:
                                    anchored_scores[_resolve_recorded_path(rel_k, root)] = (rel_k, sha_v)
                        if isinstance(ckpt_data.get("claim_events"), dict):
                            for cid_k, cdata in ckpt_data["claim_events"].items():
                                claim_events[cid_k] = cdata
                        idx += 1
                        event_count += 1
                        continue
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
                    _, rec_ts = _extract_event_and_recorded_times(row)
                    if rec_ts is not None:
                        if prev_rec_ts is not None and rec_ts < prev_rec_ts:
                            clock_warnings.append(
                                f"line {idx + 1} (seq={row.get('seq')}): non-monotonic recorded_time "
                                f"({rec_ts} < prev {prev_rec_ts})"
                            )
                        prev_rec_ts = rec_ts
                    prev_hash = want_hash
                    expected_seq += 1
                    idx += 1
                    event_count += 1
                    ev_kind = row.get("event")
                    if ev_kind == "freeze":
                        latest_freeze = row
                    elif ev_kind == "score":
                        d = row.get("data") or {}
                        rel = d.get("score_file")
                        want = d.get("score_sha256")
                        if rel and want:
                            anchored_scores[_resolve_recorded_path(rel, root)] = (rel, want)
                    elif ev_kind == "claim":
                        d = row.get("data") or {}
                        cid = d.get("claim_id")
                        if cid is not None:
                            claim_events[cid] = d
        except OSError as e:
            chain_ok = False
            chain_detail = f"unreadable {INTEGRITY_REL}: {e}"
        if chain_ok:
            if event_count == 0:
                chain_ok = False
                chain_detail = f"{INTEGRITY_REL} is empty (0 events; possible truncation — run `expctl freeze`)"
            else:
                chain_detail = f"{event_count} event(s)"
        rec_check("integrity_chain_valid", chain_ok, chain_detail)

    # 2. Verify no active tamper & live frozen files match snapshot + anchored freeze bundle_hash (full SHA-256)
    t_marker = read_tamper(root)
    rec_check("no_active_tamper_marker", t_marker is None,
              "tamper.json present (re-review & run `expctl freeze`)" if t_marker else "clean")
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
                snap_regions = snap_obj.get("region_hashes") if isinstance(snap_obj.get("region_hashes"), dict) else {}
                live_shas = {
                    rel: sha256_file(root / rel)
                    for rel in snap_files.keys()
                    if (root / rel).is_file()
                }
                live_region_shas: Dict[str, str] = {}
                for rel in snap_regions.keys():
                    if (root / rel).is_file():
                        rinfo = outer_skeleton_sha256(root / rel)
                        if rinfo["ok"]:
                            live_region_shas[rel] = rinfo["outer_sha256"]
                live_bh = (
                    _compute_bundle_hash(live_shas, live_region_shas or None)
                    if (len(live_shas) == len(snap_files) and len(live_region_shas) == len(snap_regions))
                    else None
                )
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
                untracked_regions = sorted(set(collect_region_locked_files(root, cfg)) - set(snap_regions.keys()))
                if untracked_regions:
                    rec_check("no_untracked_region_files", False,
                              f"new untracked file(s) under region_locked_paths: {', '.join(untracked_regions[:5])}")
            except (OSError, ValueError) as e:
                rec_check("freeze_bundle_hash_matches_chain", False, f"unreadable {FREEZE_REL}: {e}")
    if tw["frozen"]:
        if latest_freeze is None:
            rec_check("freeze_anchored_in_chain", False,
                      f"{FREEZE_REL} exists without an anchored freeze event in {INTEGRITY_REL}")
        rec_check("frozen_files_match_snapshot", tw["ok"],
                  f"changed={tw['changed']} missing={tw['missing']}" if not tw["ok"] else f"{tw['checked']} files verified")

    # 3. Verify score events still match on-disk score.json digests AND every local on-disk score.json is anchored
    score_mismatches: List[str] = []
    for fp, (rel, want) in sorted(anchored_scores.items(), key=lambda kv: kv[1][0]):
        if not fp.is_file():
            score_mismatches.append(f"{rel} missing")
        elif sha256_file(fp) != want:
            score_mismatches.append(f"{rel} modified after scoring")
    if runs_dir.is_dir():
        for sp in sorted(runs_dir.glob("*/score.json")):
            if sp.resolve() not in anchored_scores:
                if _is_team_sync_remote_run(sp.parent):
                    continue
                score_mismatches.append(f"{_rel_posix(sp, root)} not anchored in integrity.jsonl")
    if anchored_scores or score_mismatches:
        rec_check("recorded_scores_intact", not score_mismatches,
                  "; ".join(score_mismatches[:5]) if score_mismatches else "all recorded score.json digests match")

    # 4. Verify claim files (targeted claim, or all claims under runs/_claims/)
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
        "events": event_count,
        "claims_checked": len(claim_paths),
        "checks": checks,
        "issues": issues,
        "clock_warnings": clock_warnings,
    }


def _load_project_cfg(root: Path) -> Dict[str, Any]:
    cfg_p = root / ".claude" / "nn-training.json"
    if not cfg_p.is_file():
        return {}
    try:
        data = json.loads(cfg_p.read_text(encoding="utf-8") or "{}")
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _verify_line_chained_jsonl(path: Path) -> Dict[str, Any]:
    """Verify a line-chained JSONL file (`prev == sha256(previous_raw_line)`), used by
    campaign `ledger.jsonl` and `.claude/state/final-eval/receipt.jsonl`."""
    if not path.is_file():
        return {"exists": False, "ok": True, "rows": [], "count": 0, "tip": "", "error": None}
    rows: List[Dict[str, Any]] = []
    prev = ""
    try:
        raw_lines = path.read_bytes().splitlines()
    except OSError as e:
        return {"exists": True, "ok": False, "rows": [], "count": 0, "tip": "", "error": str(e)}
    for idx, raw in enumerate(raw_lines, start=1):
        try:
            row = json.loads(raw)
        except ValueError as e:
            return {
                "exists": True, "ok": False, "rows": rows, "count": len(rows), "tip": prev,
                "error": f"line {idx}: invalid JSON ({e})",
            }
        if not isinstance(row, dict):
            return {
                "exists": True, "ok": False, "rows": rows, "count": len(rows), "tip": prev,
                "error": f"line {idx}: record is not a JSON object",
            }
        if row.get("prev") != prev:
            return {
                "exists": True, "ok": False, "rows": rows, "count": len(rows), "tip": prev,
                "error": f"line {idx}: broken prev hash link (possible edit or deletion)",
            }
        prev = hashlib.sha256(raw).hexdigest()
        rows.append(row)
    return {"exists": True, "ok": True, "rows": rows, "count": len(rows), "tip": prev, "error": None}


def _read_integrity_events(root: Path) -> List[Dict[str, Any]]:
    chain_path = root / INTEGRITY_REL
    if not chain_path.is_file():
        return []
    out: List[Dict[str, Any]] = []
    try:
        for line in chain_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                row = json.loads(s)
                if isinstance(row, dict):
                    out.append(row)
            except ValueError:
                pass
    except OSError:
        return []
    return out


def verify_trajectory(
    root: Path,
    *,
    campaign_dir: Optional[Path] = None,
    run_id: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    verify_checkpoints: bool = True,
) -> Dict[str, Any]:
    """End-to-end cryptographic provenance verification across the entire experiment trajectory:
      `frozen-hashes.json` -> `integrity.jsonl` -> campaign `ledger.jsonl` (if present)
      -> `runs/*/manifest.json` & `score.json` -> `final-eval` receipt consistency.

    Returns:
        {
            "ok": bool,
            "chain_ok": bool,
            "tampered": bool,
            "chain_tip": str,
            "freeze_hash": str,
            "runs_checked": int,
            "issues": List[str],
            "details": Dict[str, Any],
        }
    """
    root = Path(root).resolve()
    cfg_eff = cfg if isinstance(cfg, dict) else _load_project_cfg(root)
    runs_dir = root / (cfg_eff.get("runs_dir") or "runs")

    issues: List[str] = []

    def add_issue(msg: str) -> None:
        if msg and msg not in issues:
            issues.append(msg)

    # 1. Core integrity chain, freeze snapshot, region hashes, and claims
    vi = verify_integrity(root, cfg_eff)
    for iss in vi.get("issues") or []:
        add_issue(iss)

    checks_by_name = {c["check"]: c for c in (vi.get("checks") or [])}
    chain_ok = bool(
        checks_by_name.get("integrity_chain_valid", {}).get("ok", False)
    )
    tw = tripwire_check(root, cfg_eff, record_tamper=False, full_hash=True)
    t_marker = read_tamper(root)
    tampered = bool(t_marker is not None or tw.get("tampered"))

    events = _read_integrity_events(root)
    chain_tip = ""
    if chain_ok and events and isinstance(events[-1].get("hash"), str):
        chain_tip = events[-1]["hash"]

    freeze_hash = ""
    freeze_events = [ev for ev in events if ev.get("event") == "freeze"]
    if freeze_events:
        bh = (freeze_events[-1].get("data") or {}).get("bundle_hash")
        if isinstance(bh, str):
            freeze_hash = bh
    elif events and events[0].get("event") == "checkpoint":
        ckpt_fz = (events[0].get("data") or {}).get("latest_freeze")
        if isinstance(ckpt_fz, dict):
            bh = (ckpt_fz.get("data") or {}).get("bundle_hash")
            if isinstance(bh, str):
                freeze_hash = bh
    if not freeze_hash and (root / FREEZE_REL).is_file():
        try:
            snap_tmp = json.loads((root / FREEZE_REL).read_text(encoding="utf-8"))
            if isinstance(snap_tmp, dict) and isinstance(snap_tmp.get("bundle_hash"), str):
                freeze_hash = snap_tmp["bundle_hash"]
        except (OSError, ValueError):
            pass

    # 2. Campaign ledger.jsonl verification (explicit campaign_dir or discovered under experiments/loop/)
    campaign_details: Dict[str, Dict[str, Any]] = {}
    ledger_targets: List[Path] = []
    if campaign_dir is not None:
        cpath = Path(campaign_dir)
        if not cpath.is_absolute():
            cpath = (root / cpath).resolve()
        else:
            cpath = cpath.resolve()
        lp = cpath if (cpath.is_file() and cpath.name == "ledger.jsonl") else (cpath / "ledger.jsonl")
        if not lp.is_file():
            rel_lp = _rel_posix(lp, root)
            add_issue(f"campaign_ledger_missing: {rel_lp} not found")
            campaign_details[rel_lp] = {"exists": False, "ok": False, "count": 0, "tip": "", "error": "missing"}
        else:
            ledger_targets.append(lp)
    else:
        loop_root = root / "experiments" / "loop"
        if loop_root.is_dir():
            ledger_targets.extend(sorted(loop_root.glob("*/ledger.jsonl")))

    for lp in ledger_targets:
        rel_lp = _rel_posix(lp, root)
        lres = _verify_line_chained_jsonl(lp)
        campaign_details[rel_lp] = {
            "exists": lres["exists"],
            "ok": lres["ok"],
            "count": lres["count"],
            "tip": lres["tip"],
            "error": lres["error"],
        }
        if not lres["ok"]:
            add_issue(f"campaign_ledger_invalid ({rel_lp}): {lres['error']}")

    # 3. Runs verification: runs/*/manifest.json & runs/*/score.json cross-checked with integrity.jsonl
    anchored_scores_by_path: Dict[Path, Dict[str, Any]] = {}
    anchored_scores_by_run: Dict[str, Dict[str, Any]] = {}
    anchored_launches_by_run: Dict[str, Dict[str, Any]] = {}
    for ev in events:
        ev_type = ev.get("event")
        d = ev.get("data") or {}
        if ev_type == "score":
            rel_sf = d.get("score_file")
            if rel_sf:
                anchored_scores_by_path[_resolve_recorded_path(rel_sf, root)] = d
            rid_ev = d.get("run_id")
            if isinstance(rid_ev, str) and rid_ev:
                anchored_scores_by_run[rid_ev] = d
        elif ev_type == "launch":
            rid_ev = d.get("run_id")
            if isinstance(rid_ev, str) and rid_ev:
                anchored_launches_by_run[rid_ev] = d

    run_dirs: List[Path] = []
    if run_id is not None:
        rd = runs_dir / run_id
        if not rd.is_dir():
            add_issue(f"run_missing: run directory not found for {run_id!r}")
        else:
            run_dirs = [rd]
    elif runs_dir.is_dir():
        for child in sorted(runs_dir.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "_")):
                continue
            if any((child / m).is_file() for m in ("manifest.json", "result.json", "score.json")):
                run_dirs.append(child)

    runs_checked = 0
    run_details: Dict[str, Dict[str, Any]] = {}
    for rdir in run_dirs:
        runs_checked += 1
        rid = rdir.name
        r_issues: List[str] = []
        man_p = rdir / "manifest.json"
        score_p = rdir / "score.json"
        man_obj: Optional[Dict[str, Any]] = None
        score_obj: Optional[Dict[str, Any]] = None

        if not man_p.is_file():
            r_issues.append("manifest.json missing")
        else:
            try:
                man_raw = json.loads(man_p.read_text(encoding="utf-8"))
                if not isinstance(man_raw, dict):
                    raise ValueError("manifest.json is not a JSON object")
                check_schema(man_raw, "expctl.manifest")
                man_obj = man_raw
                if man_obj.get("run_id") and str(man_obj["run_id"]) != rid:
                    r_issues.append(f"manifest run_id mismatch ({man_obj['run_id']!r} != {rid!r})")
            except Exception as e:  # noqa: BLE001
                r_issues.append(f"invalid manifest.json ({e})")

        if man_obj is not None:
            launch_ev = anchored_launches_by_run.get(rid)
            if launch_ev is not None:
                l_man_sha = launch_ev.get("manifest_sha256")
                if isinstance(l_man_sha, str) and l_man_sha and sha256_file(man_p) != l_man_sha:
                    r_issues.append("manifest.json SHA-256 differs from anchored launch event")
                l_sh = launch_ev.get("source_hash")
                man_sh_chk = (man_obj.get("snapshot") or {}).get("source_hash") or man_obj.get("source_hash")
                if isinstance(l_sh, str) and l_sh and man_sh_chk and man_sh_chk != l_sh:
                    r_issues.append("manifest.json source_hash disagrees with anchored launch event")
                l_fh = launch_ev.get("frozen_hash")
                if isinstance(l_fh, str) and l_fh and man_obj.get("frozen_hash") and man_obj.get("frozen_hash") != l_fh:
                    r_issues.append("manifest.json frozen_hash disagrees with anchored launch event")

        if score_p.is_file():
            try:
                sc_raw = json.loads(score_p.read_text(encoding="utf-8"))
                if not isinstance(sc_raw, dict):
                    raise ValueError("score.json is not a JSON object")
                check_schema(sc_raw, "expctl.score")
                score_obj = sc_raw
                if score_obj.get("run_id") and str(score_obj["run_id"]) != rid:
                    r_issues.append(f"score.json run_id mismatch ({score_obj['run_id']!r} != {rid!r})")
            except Exception as e:  # noqa: BLE001
                r_issues.append(f"invalid score.json ({e})")

            anchored = anchored_scores_by_path.get(score_p.resolve()) or anchored_scores_by_run.get(rid)
            if anchored is None:
                if not (man_obj is not None and man_obj.get("team_sync_remote") is True):
                    r_issues.append("score.json not anchored in integrity.jsonl")
            else:
                want_sha = anchored.get("score_sha256")
                if want_sha and sha256_file(score_p) != want_sha:
                    r_issues.append("score.json SHA-256 does not match integrity.jsonl anchor")
                if score_obj is not None:
                    if anchored.get("value") != score_obj.get("value"):
                        r_issues.append("score.json value disagrees with integrity.jsonl anchor")
                    if anchored.get("checkpoint_sha256") != score_obj.get("checkpoint_sha256"):
                        r_issues.append("score.json checkpoint_sha256 disagrees with integrity.jsonl anchor")

            if score_obj is not None:
                if man_obj is not None:
                    sc_man_sha = score_obj.get("manifest_sha256")
                    if isinstance(sc_man_sha, str) and sc_man_sha and sha256_file(man_p) != sc_man_sha:
                        r_issues.append("manifest.json SHA-256 differs from score.json anchor")
                if verify_checkpoints:
                    ckpt_raw = score_obj.get("checkpoint")
                    ckpt_sha = score_obj.get("checkpoint_sha256")
                    if isinstance(ckpt_raw, str) and ckpt_raw and isinstance(ckpt_sha, str) and ckpt_sha:
                        ckpt_p = Path(ckpt_raw)
                        if not ckpt_p.is_absolute():
                            ckpt_p = (root / ckpt_p).resolve()
                        if not ckpt_p.is_file():
                            r_issues.append("checkpoint file missing after independent scoring")
                        elif sha256_file(ckpt_p) != ckpt_sha:
                            r_issues.append("checkpoint file modified after independent scoring")

                if man_obj is not None:
                    man_fh = man_obj.get("frozen_hash")
                    sc_fh = score_obj.get("frozen_hash")
                    if man_fh and sc_fh and man_fh != sc_fh:
                        r_issues.append("manifest/score frozen_hash mismatch")
                    man_sh = (man_obj.get("snapshot") or {}).get("source_hash") or man_obj.get("source_hash")
                    sc_sh = score_obj.get("source_hash")
                    if man_sh and sc_sh and man_sh != sc_sh:
                        r_issues.append("manifest/score source_hash mismatch")

        for r_iss in r_issues:
            add_issue(f"run:{rid}: {r_iss}")
        git_commit = None
        if man_obj is not None:
            git_commit = ((man_obj.get("snapshot") or {}).get("git") or {}).get("commit") or man_obj.get("git_commit")
        run_details[rid] = {
            "ok": not r_issues,
            "has_manifest": man_obj is not None,
            "has_score": score_obj is not None,
            "git_commit": git_commit,
            "score_value": score_obj.get("value") if score_obj is not None else None,
            "issues": r_issues,
        }

    # 4. Final-eval receipt consistency (`.claude/state/final-eval/receipt.jsonl` vs integrity.jsonl)
    receipt_p = root / FINAL_RECEIPT_REL
    fe_events = [ev.get("data") or {} for ev in events if ev.get("event") == "final_eval"]
    fe_details: Dict[str, Any] = {
        "receipt_exists": receipt_p.is_file(),
        "chain_ok": True,
        "uses": 0,
        "integrity_events": len(fe_events),
        "issues": [],
    }
    if receipt_p.is_file():
        rchk = _verify_line_chained_jsonl(receipt_p)
        fe_details["chain_ok"] = rchk["ok"]
        fe_details["tip"] = rchk["tip"]
        if not rchk["ok"]:
            msg = f"final_eval_receipt_invalid: {rchk['error']}"
            fe_details["issues"].append(msg)
            add_issue(msg)
        end_rows = [r for r in rchk["rows"] if r.get("event") == "end"]
        start_rows = [r for r in rchk["rows"] if r.get("event") == "start"]
        fe_details["uses"] = len(start_rows)
        start_by_use = {r.get("use"): r for r in start_rows if r.get("use") is not None}
        start_by_nonce = {r.get("nonce"): r for r in start_rows if r.get("nonce")}
        receipt_end_by_use: Dict[Any, Dict[str, Any]] = {}
        for er in end_rows:
            use_n = er.get("use")
            if use_n is not None:
                receipt_end_by_use[use_n] = er
            sr = start_by_nonce.get(er.get("nonce")) or start_by_use.get(use_n) or {}
            log_rel = er.get("log") or sr.get("log")
            out_sha = er.get("output_sha256")
            if isinstance(log_rel, str) and log_rel and isinstance(out_sha, str) and out_sha:
                log_p = _resolve_recorded_path(log_rel, root)
                if not log_p.is_file():
                    msg = f"final_eval_log_missing: {log_rel} referenced by receipt is missing"
                    fe_details["issues"].append(msg)
                    add_issue(msg)
                elif sha256_file(log_p) != out_sha:
                    msg = f"final_eval_log_modified: {log_rel} SHA-256 differs from receipt"
                    fe_details["issues"].append(msg)
                    add_issue(msg)
        # Reverse check: receipt.jsonl start rows MUST NOT exceed integrity.jsonl final_eval events
        fe_uses = {fev.get("use") for fev in fe_events if fev.get("use") is not None}
        if len(start_rows) > len(fe_events):
            msg = (
                f"final_eval_unlogged: receipt.jsonl records {len(start_rows)} start row(s) "
                f"but integrity.jsonl only has {len(fe_events)} final_eval event(s)"
            )
            fe_details["issues"].append(msg)
            add_issue(msg)
        for sr in start_rows:
            use_n = sr.get("use")
            if use_n is not None and use_n not in fe_uses:
                msg = f"final_eval_unlogged: receipt.jsonl start use={use_n} has no matching integrity.jsonl final_eval event"
                if msg not in fe_details["issues"]:
                    fe_details["issues"].append(msg)
                    add_issue(msg)
        # Cross-check integrity.jsonl final_eval events against receipt end rows
        for fev in fe_events:
            use_n = fev.get("use")
            match = receipt_end_by_use.get(use_n)
            if match is None:
                msg = f"final_eval_mismatch: integrity.jsonl records use={use_n} absent from receipt.jsonl"
                fe_details["issues"].append(msg)
                add_issue(msg)
            else:
                if fev.get("output_sha256") and match.get("output_sha256") != fev.get("output_sha256"):
                    msg = f"final_eval_mismatch: output_sha256 for use={use_n} differs between receipt and integrity.jsonl"
                    fe_details["issues"].append(msg)
                    add_issue(msg)
                if "exit_code" in fev and match.get("exit_code") != fev.get("exit_code"):
                    msg = f"final_eval_mismatch: exit_code for use={use_n} differs between receipt and integrity.jsonl"
                    fe_details["issues"].append(msg)
                    add_issue(msg)
    elif fe_events:
        msg = f"final_eval_receipt_missing: integrity.jsonl has {len(fe_events)} final_eval event(s) but {FINAL_RECEIPT_REL} is missing"
        fe_details["chain_ok"] = False
        fe_details["issues"].append(msg)
        add_issue(msg)

    ok = (len(issues) == 0) and chain_ok and (not tampered)
    return {
        "ok": ok,
        "chain_ok": chain_ok,
        "tampered": tampered,
        "chain_tip": chain_tip,
        "freeze_hash": freeze_hash,
        "runs_checked": runs_checked,
        "issues": issues,
        "details": {
            "verify_checkpoints": bool(verify_checkpoints),
            "integrity": vi,
            "tripwire": tw,
            "campaigns": campaign_details,
            "runs": run_details,
            "final_eval": fe_details,
        },
    }


def _extract_event_and_recorded_times(row: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    """Extract `(event_time, recorded_time)` UTC epoch timestamps from an integrity ledger row."""
    data_raw = row.get("data")
    data: Dict[str, Any] = data_raw if isinstance(data_raw, dict) else {}
    rec_ts: Optional[float] = None
    for cand in (row.get("recorded_time"), data.get("recorded_time"), row.get("ts"), row.get("at")):
        parsed = _parse_ts(cand)
        if parsed is not None:
            rec_ts = parsed
            break
    evt_ts: Optional[float] = None
    for cand in (
        row.get("event_time"),
        data.get("event_time"),
        data.get("event_ts"),
        data.get("scored_ts"),
        data.get("created_ts"),
    ):
        parsed = _parse_ts(cand)
        if parsed is not None:
            evt_ts = parsed
            break
    if evt_ts is None:
        evt_ts = rec_ts
    return evt_ts, rec_ts


def query_integrity_as_of(
    root: Path,
    as_of_ts: Any,
    *,
    recorded_as_of: Any = None,
    event_as_of: Any = None,
    event_types: Optional[Sequence[str]] = None,
    run_id: Optional[str] = None,
    verify_chain: bool = False,
) -> Dict[str, Any]:
    """Bi-temporal (`event_time` / `recorded_time`) as-of query over `.claude/state/integrity.jsonl`.

    Guarantees historical replay never peeks at post-decision amendments: an event is visible
    only if BOTH `recorded_time <= recorded_as_of` (transaction time) AND `event_time <= event_as_of`
    (valid time), where both cutoffs default to `as_of_ts`.
    """
    as_of = _parse_ts(as_of_ts)
    if as_of is None:
        raise ValueError(f"invalid as_of_ts: {as_of_ts!r}")
    rec_cutoff = _parse_ts(recorded_as_of) if recorded_as_of is not None else as_of
    if rec_cutoff is None:
        raise ValueError(f"invalid recorded_as_of: {recorded_as_of!r}")
    evt_cutoff = _parse_ts(event_as_of) if event_as_of is not None else as_of
    if evt_cutoff is None:
        raise ValueError(f"invalid event_as_of: {event_as_of!r}")

    want_types = {str(t) for t in event_types} if event_types else None
    chain_path = Path(root).resolve() / INTEGRITY_REL
    if not chain_path.is_file():
        return {
            "ok": not verify_chain,
            "as_of_ts": as_of,
            "recorded_as_of": rec_cutoff,
            "event_as_of": evt_cutoff,
            "total_events_scanned": 0,
            "excluded_future_recorded": 0,
            "excluded_future_event": 0,
            "count": 0,
            "events": [],
            "chain_tip": "",
            "latest_freeze": None,
            "chain_ok": not verify_chain,
            "chain_error": f"{INTEGRITY_REL} not found" if verify_chain else None,
            "monotonic_recorded_time": True,
            "clock_warnings": [],
        }

    matched: List[Dict[str, Any]] = []
    total_scanned = 0
    excluded_rec = 0
    excluded_evt = 0
    prev_hash = ""
    expected_seq = 0
    chain_ok = True
    chain_error: Optional[str] = None
    last_visible_hash = ""
    latest_freeze: Optional[Dict[str, Any]] = None
    prev_rec_ts: Optional[float] = None
    clock_warnings: List[str] = []

    try:
        with open(chain_path, "r", encoding="utf-8", errors="replace") as fh:
            for line_no, raw in enumerate(fh, start=1):
                s = raw.strip()
                if not s:
                    continue
                try:
                    row = json.loads(s)
                except ValueError as exc:
                    if verify_chain and chain_ok:
                        chain_ok = False
                        chain_error = f"line {line_no}: invalid JSON ({exc})"
                    continue
                if not isinstance(row, dict):
                    if verify_chain and chain_ok:
                        chain_ok = False
                        chain_error = f"line {line_no}: record is not a JSON object"
                    continue
                total_scanned += 1
                is_ckpt_anchor = False
                if total_scanned == 1 and row.get("event") == "checkpoint":
                    parsed_ckpt = _parse_checkpoint_anchor(row)
                    if parsed_ckpt is not None:
                        is_ckpt_anchor = True
                        expected_seq, prev_hash, ckpt_d = parsed_ckpt
                        if isinstance(ckpt_d.get("latest_freeze"), dict):
                            latest_freeze = dict(ckpt_d["latest_freeze"])
                    elif verify_chain and chain_ok:
                        chain_ok = False
                        chain_error = f"line {line_no}: invalid checkpoint anchor"
                elif verify_chain and chain_ok:
                    try:
                        check_schema(row, "expctl.integrity")
                    except Exception as exc:  # noqa: BLE001
                        chain_ok = False
                        chain_error = f"line {line_no}: invalid schema ({exc})"
                    if chain_ok and row.get("seq") != expected_seq:
                        chain_ok = False
                        chain_error = f"line {line_no}: sequence gap (expected {expected_seq}, got {row.get('seq')})"
                    if chain_ok and row.get("prev") != prev_hash:
                        chain_ok = False
                        chain_error = f"line {line_no}: broken prev hash link"
                    if chain_ok:
                        want_h = _row_hash(row)
                        if row.get("hash") != want_h:
                            chain_ok = False
                            chain_error = f"line {line_no}: row hash mismatch"
                        else:
                            prev_hash = want_h
                            expected_seq += 1

                evt_ts, rec_ts = _extract_event_and_recorded_times(row)
                if not is_ckpt_anchor and rec_ts is not None:
                    if prev_rec_ts is not None and rec_ts < prev_rec_ts:
                        clock_warnings.append(
                            f"line {line_no} (seq={row.get('seq')}): non-monotonic recorded_time "
                            f"({rec_ts} < prev {prev_rec_ts})"
                        )
                    prev_rec_ts = rec_ts
                if rec_ts is None or rec_ts > rec_cutoff:
                    excluded_rec += 1
                    continue
                if evt_ts is None or evt_ts > evt_cutoff:
                    excluded_evt += 1
                    continue

                if isinstance(row.get("hash"), str):
                    last_visible_hash = row["hash"]
                if row.get("event") == "freeze":
                    latest_freeze = dict(row)

                if want_types is not None and str(row.get("event") or "") not in want_types:
                    continue
                if run_id is not None:
                    d_raw = row.get("data")
                    d_obj: Dict[str, Any] = d_raw if isinstance(d_raw, dict) else {}
                    row_rid = d_obj.get("run_id")
                    runs_raw = d_obj.get("runs")
                    runs_list: List[Any] = runs_raw if isinstance(runs_raw, list) else []
                    if row_rid != run_id and run_id not in runs_list:
                        continue

                entry = dict(row)
                entry.setdefault("event_time", evt_ts)
                entry.setdefault("recorded_time", rec_ts)
                matched.append(entry)
    except OSError as exc:
        return {
            "ok": False,
            "as_of_ts": as_of,
            "recorded_as_of": rec_cutoff,
            "event_as_of": evt_cutoff,
            "total_events_scanned": total_scanned,
            "excluded_future_recorded": excluded_rec,
            "excluded_future_event": excluded_evt,
            "count": 0,
            "events": [],
            "chain_tip": "",
            "latest_freeze": None,
            "chain_ok": False,
            "chain_error": str(exc),
            "monotonic_recorded_time": len(clock_warnings) == 0,
            "clock_warnings": clock_warnings,
        }

    return {
        "ok": chain_ok if verify_chain else True,
        "as_of_ts": as_of,
        "recorded_as_of": rec_cutoff,
        "event_as_of": evt_cutoff,
        "total_events_scanned": total_scanned,
        "excluded_future_recorded": excluded_rec,
        "excluded_future_event": excluded_evt,
        "count": len(matched),
        "events": matched,
        "chain_tip": last_visible_hash,
        "latest_freeze": latest_freeze,
        "chain_ok": chain_ok,
        "chain_error": chain_error,
        "monotonic_recorded_time": len(clock_warnings) == 0,
        "clock_warnings": clock_warnings,
    }


def _norm_str(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    s = val.strip()
    return s if s else None


def _norm_hex(val: Any) -> Optional[str]:
    s = _norm_str(val)
    return s.lower() if s is not None else None


def _norm_denom(val: Any) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val if val >= 0 else None
    if isinstance(val, float) and _is_finite_real(val) and float(val).is_integer() and val >= 0:
        return int(val)
    return None


def _first_present(sources: Sequence[Dict[str, Any]], keys: Sequence[str]) -> Any:
    for src in sources:
        if not isinstance(src, dict):
            continue
        for k in keys:
            if k in src and src[k] is not None:
                return src[k]
    return None


def _extract_attribution_tuple(sources: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    raw_val = _first_present(sources, ("value", "metric_value", "score"))
    metric_val = float(raw_val) if _is_finite_real(raw_val) else None
    red_norm = _norm_str(_first_present(sources, ("reduction", "aggregation", "reducer")))
    return {
        "run_id": _norm_str(_first_present(sources, ("run_id",))),
        "metric": _norm_str(_first_present(sources, ("metric", "metric_name"))),
        "value": metric_val,
        "checkpoint_sha256": _norm_hex(_first_present(sources, ("checkpoint_sha256", "ckpt_sha256"))),
        "split_sha256": _norm_hex(_first_present(sources, ("split_sha256", "dataset_sha256", "data_merkle_root"))),
        "scorer_sha256": _norm_hex(_first_present(sources, ("scorer_sha256", "evaluator_sha256", "grader_sha256"))),
        "assigned_denominator": _norm_denom(
            _first_present(sources, ("assigned_denominator", "denominator", "assigned_total", "n_samples"))
        ),
        "reduction": red_norm.lower() if red_norm is not None else None,
    }


def verify_claim_attribution(
    root: Path,
    claim: Union[Dict[str, Any], Path, str],
    *,
    tolerance: float = 1e-6,
    verify_chain: bool = True,
    as_of_ts: Any = None,
    strict: bool = True,
) -> Dict[str, Any]:
    """Verify that a claimed metric value matches the exact
    `(run_id, checkpoint_sha256, split_sha256, scorer_sha256, assigned_denominator, reduction)`
    tuple anchored in `.claude/state/integrity.jsonl`.

    Returns distinct verdict codes:
      - `"VERIFIED"` — exact attribution tuple and metric value match verified ledger evidence.
      - `"DENOMINATOR_MISMATCH"` — identity/provenance matches, but `assigned_denominator` disagrees.
      - `"WRONG_ATTRIBUTION"` — value or run collides with ledger evidence from a different
        run, checkpoint, split, scorer, reduction, or metric.
      - `"MISSING_EVIDENCE"` — ledger missing/invalid, required provenance field absent, or no
        supporting ledger record exists.
    """
    root_p = Path(root).resolve()
    if isinstance(claim, (str, Path)):
        cp = Path(claim)
        if not cp.is_absolute():
            cp = (root_p / cp).resolve()
        if not cp.is_file():
            return {
                "ok": False,
                "verdict": CLAIM_VERDICT_MISSING_EVIDENCE,
                "run_id": None,
                "claimed_value": None,
                "matched_event": None,
                "mismatches": [],
                "missing_fields": ["claim_file"],
                "chain_ok": False,
                "detail": f"claim file not found: {claim}",
            }
        try:
            loaded_claim = json.loads(cp.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "verdict": CLAIM_VERDICT_MISSING_EVIDENCE,
                "run_id": None,
                "claimed_value": None,
                "matched_event": None,
                "mismatches": [],
                "missing_fields": ["claim_file"],
                "chain_ok": False,
                "detail": f"unreadable claim file: {exc}",
            }
        claim_obj = loaded_claim if isinstance(loaded_claim, dict) else {}
    elif isinstance(claim, dict):
        claim_obj = dict(claim)
    else:
        return {
            "ok": False,
            "verdict": CLAIM_VERDICT_MISSING_EVIDENCE,
            "run_id": None,
            "claimed_value": None,
            "matched_event": None,
            "mismatches": [],
            "missing_fields": ["claim"],
            "chain_ok": False,
            "detail": "claim must be a dict or path to JSON",
        }

    eff_tol = float(claim_obj["tolerance"]) if _is_finite_real(claim_obj.get("tolerance")) else float(tolerance)
    eff_tol = max(0.0, eff_tol)
    want = _extract_attribution_tuple([claim_obj])
    required_fields = (
        "run_id",
        "checkpoint_sha256",
        "split_sha256",
        "scorer_sha256",
        "assigned_denominator",
        "reduction",
    )
    identity_fields = (
        "run_id",
        "checkpoint_sha256",
        "split_sha256",
        "scorer_sha256",
        "reduction",
    )

    # Load and optionally validate integrity ledger (with optional bi-temporal as-of cutoff)
    chain_path = root_p / INTEGRITY_REL
    if not chain_path.is_file():
        return {
            "ok": False,
            "verdict": CLAIM_VERDICT_MISSING_EVIDENCE,
            "run_id": want["run_id"],
            "claimed_value": want["value"],
            "matched_event": None,
            "mismatches": [],
            "missing_fields": [INTEGRITY_REL],
            "chain_ok": False,
            "detail": f"integrity ledger not found: {INTEGRITY_REL}",
        }

    if as_of_ts is not None:
        qres = query_integrity_as_of(root_p, as_of_ts, verify_chain=verify_chain)
        events = qres["events"]
        chain_ok = bool(qres["chain_ok"])
        chain_err = qres.get("chain_error")
    else:
        events = []
        chain_ok = True
        chain_err = None
        prev_h = ""
        exp_seq = 0
        try:
            with open(chain_path, "r", encoding="utf-8", errors="replace") as fh:
                for idx, raw in enumerate(fh, start=1):
                    s = raw.strip()
                    if not s:
                        continue
                    try:
                        row = json.loads(s)
                    except ValueError as exc:
                        chain_ok = False
                        chain_err = f"line {idx}: invalid JSON ({exc})"
                        break
                    if not isinstance(row, dict):
                        chain_ok = False
                        chain_err = f"line {idx}: non-object ledger row"
                        break
                    if verify_chain:
                        if idx == 1 and row.get("event") == "checkpoint":
                            parsed_ckpt = _parse_checkpoint_anchor(row)
                            if parsed_ckpt is None:
                                chain_ok = False
                                chain_err = f"line {idx}: invalid checkpoint anchor"
                                break
                            exp_seq, prev_h, _ = parsed_ckpt
                            events.append(row)
                            continue
                        try:
                            check_schema(row, "expctl.integrity")
                        except Exception as exc:  # noqa: BLE001
                            chain_ok = False
                            chain_err = f"line {idx}: invalid schema ({exc})"
                            break
                        if row.get("seq") != exp_seq or row.get("prev") != prev_h or row.get("hash") != _row_hash(row):
                            chain_ok = False
                            chain_err = f"line {idx}: hash chain integrity failure"
                            break
                        prev_h = row["hash"]
                        exp_seq += 1
                    events.append(row)
        except OSError as exc:
            chain_ok = False
            chain_err = str(exc)

    if verify_chain and (not chain_ok or not events):
        return {
            "ok": False,
            "verdict": CLAIM_VERDICT_MISSING_EVIDENCE,
            "run_id": want["run_id"],
            "claimed_value": want["value"],
            "matched_event": None,
            "mismatches": [],
            "missing_fields": [INTEGRITY_REL],
            "chain_ok": False,
            "detail": chain_err or "integrity ledger is empty or invalid",
        }

    # Build verified evidence tuples from ledger score/eval/rescore events (+ digest-verified score.json)
    evidence_rows: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for ev in events:
        if ev.get("event") not in ("score", "eval", "eval_import", "rescore"):
            continue
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        sources: List[Dict[str, Any]] = [data]
        rel_sf = data.get("score_file")
        want_sha = data.get("score_sha256")
        if isinstance(rel_sf, str) and rel_sf and isinstance(want_sha, str) and want_sha:
            sf_p = _resolve_recorded_path(rel_sf, root_p)
            if sf_p.is_file():
                try:
                    if sha256_file(sf_p) == want_sha:
                        sc_doc = json.loads(sf_p.read_text(encoding="utf-8"))
                        if isinstance(sc_doc, dict):
                            sources.append(sc_doc)
                            if isinstance(sc_doc.get("extra"), dict):
                                sources.append(sc_doc["extra"])
                except (OSError, ValueError):
                    pass
        ev_tuple = _extract_attribution_tuple(sources)
        if ev_tuple["run_id"] is not None or ev_tuple["value"] is not None:
            evidence_rows.append((ev, ev_tuple))

    claim_missing = [f for f in required_fields if want[f] is None]
    if want["value"] is None:
        claim_missing.append("value")

    # 1. Exact verification pass
    best_denom_mismatch: Optional[Tuple[Dict[str, Any], Dict[str, Any], List[str]]] = None
    best_wrong_attr: Optional[Tuple[int, Dict[str, Any], Dict[str, Any], List[str]]] = None
    missing_ledger_fields: List[str] = []

    for ev, ev_t in evidence_rows:
        val_matches = (
            want["value"] is not None
            and ev_t["value"] is not None
            and abs(want["value"] - ev_t["value"]) <= eff_tol
        )
        run_matches = want["run_id"] is not None and ev_t["run_id"] == want["run_id"]

        id_mismatches: List[str] = []
        id_missing: List[str] = []
        for f in identity_fields:
            cv, evv = want[f], ev_t[f]
            if cv is None:
                if strict:
                    id_missing.append(f"claim.{f}")
            elif evv is None:
                id_missing.append(f"ledger.{f}")
            elif cv != evv:
                id_mismatches.append(f"{f}: claimed={cv!r} != ledger={evv!r}")

        if want["metric"] is not None and ev_t["metric"] is not None and want["metric"] != ev_t["metric"]:
            id_mismatches.append(f"metric: claimed={want['metric']!r} != ledger={ev_t['metric']!r}")

        denom_mismatch: Optional[str] = None
        denom_missing: Optional[str] = None
        if want["assigned_denominator"] is None:
            if strict:
                denom_missing = "claim.assigned_denominator"
        elif ev_t["assigned_denominator"] is None:
            denom_missing = "ledger.assigned_denominator"
        elif want["assigned_denominator"] != ev_t["assigned_denominator"]:
            denom_mismatch = (
                f"assigned_denominator: claimed={want['assigned_denominator']} "
                f"!= ledger={ev_t['assigned_denominator']}"
            )

        # Perfect verified match!
        if (
            val_matches
            and not id_mismatches
            and not id_missing
            and denom_mismatch is None
            and denom_missing is None
            and (not strict or not claim_missing)
        ):
            return {
                "ok": True,
                "verdict": CLAIM_VERDICT_VERIFIED,
                "run_id": want["run_id"],
                "claimed_value": want["value"],
                "matched_event": {
                    "seq": ev.get("seq"),
                    "hash": ev.get("hash"),
                    "event": ev.get("event"),
                    "attribution": ev_t,
                },
                "mismatches": [],
                "missing_fields": [],
                "chain_ok": chain_ok,
                "detail": "claimed metric value and full attribution tuple verified against signed ledger",
            }

        # Denominator mismatch on otherwise matching run/identity
        if run_matches and not id_mismatches and denom_mismatch is not None and not id_missing:
            mm = [denom_mismatch]
            if want["value"] is not None and ev_t["value"] is not None and not val_matches:
                mm.append(f"value: claimed={want['value']} != ledger={ev_t['value']}")
            best_denom_mismatch = (ev, ev_t, mm)

        # Wrong attribution: either same run with conflicting provenance OR same real signed value from another run/ckpt/split!
        if (run_matches or val_matches) and id_mismatches:
            score_rel = (2 if val_matches else 0) + (2 if run_matches else 0) - len(id_mismatches)
            if best_wrong_attr is None or score_rel > best_wrong_attr[0]:
                best_wrong_attr = (score_rel, ev, ev_t, list(id_mismatches))
        elif run_matches and not id_mismatches and (id_missing or denom_missing):
            for mf in id_missing + ([denom_missing] if denom_missing else []):
                if mf not in missing_ledger_fields:
                    missing_ledger_fields.append(mf)

    if best_denom_mismatch is not None:
        ev, ev_t, mm = best_denom_mismatch
        return {
            "ok": False,
            "verdict": CLAIM_VERDICT_DENOMINATOR_MISMATCH,
            "run_id": want["run_id"],
            "claimed_value": want["value"],
            "matched_event": {
                "seq": ev.get("seq"),
                "hash": ev.get("hash"),
                "event": ev.get("event"),
                "attribution": ev_t,
            },
            "mismatches": mm,
            "missing_fields": [],
            "chain_ok": chain_ok,
            "detail": "; ".join(mm),
        }

    if best_wrong_attr is not None:
        _, ev, ev_t, mm = best_wrong_attr
        return {
            "ok": False,
            "verdict": CLAIM_VERDICT_WRONG_ATTRIBUTION,
            "run_id": want["run_id"],
            "claimed_value": want["value"],
            "matched_event": {
                "seq": ev.get("seq"),
                "hash": ev.get("hash"),
                "event": ev.get("event"),
                "attribution": ev_t,
            },
            "mismatches": mm,
            "missing_fields": [],
            "chain_ok": chain_ok,
            "detail": "; ".join(mm),
        }

    all_missing = list(dict.fromkeys(([f"claim.{f}" for f in claim_missing] if strict else []) + missing_ledger_fields))
    return {
        "ok": False,
        "verdict": CLAIM_VERDICT_MISSING_EVIDENCE,
        "run_id": want["run_id"],
        "claimed_value": want["value"],
        "matched_event": None,
        "mismatches": [],
        "missing_fields": all_missing,
        "chain_ok": chain_ok,
        "detail": (
            f"missing attribution evidence ({', '.join(all_missing)})"
            if all_missing
            else "no ledger score evidence supports the claimed run_id and metric value"
        ),
    }


def check_offline_trust_root_age(
    trust_root_meta: Union[Dict[str, Any], Path, str, None],
    *,
    max_age_days: float = 180.0,
    now_ts: Optional[Any] = None,
    require_revocation: bool = False,
) -> Dict[str, Any]:
    """Check offline trust-root snapshot age and revocation-list freshness cleanly.

    Accepts a metadata dict or path to a JSON metadata file. Reports snapshot age in days,
    remaining validity window, explicit expiry, and revocation freshness without network I/O.
    """
    now = _parse_ts(now_ts) if now_ts is not None else time.time()
    if now is None:
        raise ValueError(f"invalid now_ts: {now_ts!r}")
    max_days = float(max_age_days)
    if not _is_finite_real(max_days) or max_days <= 0.0:
        raise ValueError(f"max_age_days must be a positive number, got {max_age_days!r}")

    meta: Dict[str, Any] = {}
    warnings: List[str] = []
    if isinstance(trust_root_meta, (str, Path)):
        p = Path(trust_root_meta)
        if not p.is_file():
            return {
                "ok": False,
                "status": "missing_timestamp",
                "stale": True,
                "age_days": None,
                "max_age_days": max_days,
                "remaining_days": None,
                "snapshot_ts": None,
                "now_ts": round(now, 3),
                "revocation_ts": None,
                "revocation_age_days": None,
                "revocation_fresh": False if require_revocation else None,
                "revocation_status": "missing",
                "expired": False,
                "warnings": [f"trust root metadata file not found: {p}"],
            }
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "status": "missing_timestamp",
                "stale": True,
                "age_days": None,
                "max_age_days": max_days,
                "remaining_days": None,
                "snapshot_ts": None,
                "now_ts": round(now, 3),
                "revocation_ts": None,
                "revocation_age_days": None,
                "revocation_fresh": False if require_revocation else None,
                "revocation_status": "missing",
                "expired": False,
                "warnings": [f"unreadable trust root metadata: {exc}"],
            }
    elif isinstance(trust_root_meta, dict):
        meta = trust_root_meta

    snap_ts: Optional[float] = None
    for key in (
        "snapshot_ts",
        "captured_ts",
        "updated_ts",
        "created_ts",
        "fetched_ts",
        "snapshot_at",
        "captured_at",
        "updated_at",
        "created_at",
        "fetched_at",
        "timestamp",
        "at",
        "ts",
    ):
        parsed = _parse_ts(meta.get(key))
        if parsed is not None:
            snap_ts = parsed
            break

    rev_ts: Optional[float] = None
    for key in (
        "revocation_ts",
        "crl_ts",
        "revocations_updated_ts",
        "revocation_checked_ts",
        "revocation_at",
        "revocations_updated_at",
        "crl_updated_at",
        "revocation_checked_at",
        "revocation_list_at",
    ):
        parsed = _parse_ts(meta.get(key))
        if parsed is not None:
            rev_ts = parsed
            break

    exp_ts: Optional[float] = None
    for key in ("expires_ts", "expires_at", "not_after"):
        parsed = _parse_ts(meta.get(key))
        if parsed is not None:
            exp_ts = parsed
            break

    rev_max_days = max_days
    if _is_finite_real(meta.get("revocation_max_age_days")) and float(meta["revocation_max_age_days"]) > 0:
        rev_max_days = float(meta["revocation_max_age_days"])

    # Evaluate revocation freshness independently
    rev_age_days: Optional[float] = None
    rev_fresh: Optional[bool] = None
    rev_status = "missing"
    if rev_ts is not None:
        if rev_ts > now + 300.0:
            rev_age_days = round((now - rev_ts) / 86400.0, 3)
            rev_fresh = False
            rev_status = "future_timestamp"
            warnings.append("revocation timestamp is in the future (possible clock skew)")
        else:
            rev_age_days = round(max(0.0, (now - rev_ts) / 86400.0), 3)
            rev_fresh = rev_age_days <= rev_max_days
            rev_status = "fresh" if rev_fresh else "stale"
            if not rev_fresh:
                warnings.append(
                    f"offline revocation list is stale ({rev_age_days:.1f}d > {rev_max_days:g}d max)"
                )
    elif require_revocation:
        rev_fresh = False
        warnings.append("revocation freshness timestamp missing from offline trust root")

    if snap_ts is None:
        warnings.append("offline trust root metadata is missing a valid snapshot timestamp")
        return {
            "ok": False,
            "status": "missing_timestamp",
            "stale": True,
            "age_days": None,
            "max_age_days": max_days,
            "remaining_days": None,
            "snapshot_ts": None,
            "now_ts": round(now, 3),
            "revocation_ts": rev_ts,
            "revocation_age_days": rev_age_days,
            "revocation_fresh": rev_fresh,
            "revocation_status": rev_status,
            "expired": bool(exp_ts is not None and now > exp_ts),
            "warnings": warnings,
        }

    expired = bool(exp_ts is not None and now > exp_ts)
    if snap_ts > now + 300.0:
        age_days = round((now - snap_ts) / 86400.0, 3)
        warnings.append("trust root snapshot timestamp is in the future (possible clock skew)")
        return {
            "ok": False,
            "status": "future_timestamp",
            "stale": True,
            "age_days": age_days,
            "max_age_days": max_days,
            "remaining_days": None,
            "snapshot_ts": round(snap_ts, 3),
            "now_ts": round(now, 3),
            "revocation_ts": round(rev_ts, 3) if rev_ts is not None else None,
            "revocation_age_days": rev_age_days,
            "revocation_fresh": rev_fresh,
            "revocation_status": rev_status,
            "expired": expired,
            "warnings": warnings,
        }

    age_days = round(max(0.0, (now - snap_ts) / 86400.0), 3)
    remaining_days = round(max_days - age_days, 3)
    snapshot_stale = age_days > max_days

    if expired:
        status = "expired"
        warnings.append("offline trust root has passed its explicit expiration timestamp")
    elif snapshot_stale:
        status = "stale"
        warnings.append(f"offline trust root snapshot is stale ({age_days:.1f}d > {max_days:g}d max)")
    elif rev_fresh is False:
        status = "revocation_stale"
    else:
        status = "fresh"
        if remaining_days <= min(30.0, max_days * 0.2):
            warnings.append(f"offline trust root expires in {remaining_days:.1f} day(s); refresh soon")

    stale = bool(snapshot_stale or expired or rev_fresh is False)
    return {
        "ok": not stale,
        "status": status,
        "stale": stale,
        "age_days": age_days,
        "max_age_days": max_days,
        "remaining_days": remaining_days,
        "snapshot_ts": round(snap_ts, 3),
        "now_ts": round(now, 3),
        "revocation_ts": round(rev_ts, 3) if rev_ts is not None else None,
        "revocation_age_days": rev_age_days,
        "revocation_fresh": rev_fresh,
        "revocation_status": rev_status,
        "expired": expired,
        "warnings": warnings,
    }
