"""Pure-stdlib WAL SQLite warehouse, crash-isolated unidirectional mirrors & OTLP exporter (`nn sync`).

Upgrades the `v3` SQLite warehouse to high-concurrency WAL mode with:
  - `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;`
  - Streaming per-run ingestion with `executemany()` + `run_sync_fingerprints` incremental
    skip & deleted-run pruning (`sync_project`)
  - Metric schema consistency validation (`validate_metric_schema`)
  - Bounded out-of-band crash-isolated mirror queue (`BoundedMirrorQueue` / `CrashIsolatedMirror`)
    with a 3-consecutive-timeout circuit breaker recording explicit `dropped_events` watermarks
    so hanging/500/tarpit endpoints NEVER crash, leak threads, or slow training
  - Trackio `0.46+` lazy adapter with `TRACKIO_HANDLE_SIGTERM=1` graceful flush & idempotent pushes
  - Hardened unidirectional MLflow `3.18+` REST mirror fenced against DNS/IP SSRF (via `nnharness._net`
    IP-pinned `safe_http_fetch` with redirect re-validation & 4 MiB response cap), 1,000-metric
    `log-batch` chunking, `CVE-2026-53995` (`<3.18.0`), `CVE-2026-142248` (AI Gateway LiteLLM),
    and `CVE-2026-64849` (webhooks)
  - Pure-stdlib scrubbed OpenTelemetry OTLP/HTTP JSON export (`export_otlp_json` / `--export-otlp`)
  - Split-brain drift auditing (`audit_mirror_drift` / `--audit-drift`) flagging remote UI edits
    against the authoritative local `nn` ledger without ever letting remote state override local truth

Python 3.8+, pure standard library only.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import importlib
import inspect
import json
import math
import os
import queue
import random
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ._common import (
    atomic_write_json as _atomic_write_json,
    is_finite_num as _is_finite_num,
    is_reparse_or_symlink as _is_reparse_or_symlink,
    iso_now as _iso,
    load_config_fast as _load_config_fast,
    read_json_dict as _read_json_dict,
)
from ._net import (
    resolve_and_check_host as _net_resolve_and_check_host,
    safe_http_fetch as _net_safe_http_fetch,
    validate_remote_uri_ssrf as _net_validate_remote_uri_ssrf,
)
from ._scrub import (
    SECRET_ENV_RE as _SECRET_ENV_RE,
    scrub_obj as _scrub_obj,
    scrub_text as _scrub_text,
)
from .version import VERSION as _HARNESS_VERSION

SCHEMA_VERSION = "nnharness.sqlite/v2"
SCHEMA_CAMPAIGN_ROUND = "nnharness.campaign_round/v1"
MIRROR_DRIFT_REL = ".claude/state/mirror-drift.json"
MAX_HTTP_RESPONSE_BYTES = 4 * 1024 * 1024
OTEL_SCHEMA_URL = "https://opentelemetry.io/schemas/1.29.0"
OTEL_GENAI_SCHEMA_VERSION = "0.1.0"
OTEL_GENAI_RELEASE_DATE = "2026-11-21"
_OTLP_VALID_SIGNALS = ("traces", "metrics")
_OTLP_MAX_SPANS_PER_BATCH = 500
_OTLP_MAX_DATAPOINTS_PER_BATCH = 2000
_OTLP_TRANSIENT_HTTP_STATUSES = frozenset({429, 502, 503, 504})
_MLFLOW_LOG_BATCH_LIMIT = 1000
_SYNC_COMMIT_BATCH = 50
_RESERVED_METRIC_KEYS = frozenset({"t", "ts", "step", "epoch", "batch_id", "timing_split", "per_rank_step_ms"})
_NON_FINITE_STRINGS = frozenset({"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"})
_RUN_MARKER_FILES = frozenset({"manifest.json", "metrics.jsonl", "score.json", "result.json"})
_FINGERPRINT_FILES = frozenset({"manifest.json", "metrics.jsonl", "score.json", "result.json", "exit.json", "config.json"})
_METADATA_HOSTS = frozenset({
    "169.254.169.254",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
    "instance-data.ec2.internal",
    "fd00:ec2::254",
})

_DB_INIT_LOCKS_GUARD = threading.Lock()
_DB_INIT_LOCKS: Dict[str, threading.Lock] = {}


def _get_db_lock(db_key: str) -> threading.Lock:
    with _DB_INIT_LOCKS_GUARD:
        lk = _DB_INIT_LOCKS.get(db_key)
        if lk is None:
            lk = threading.Lock()
            _DB_INIT_LOCKS[db_key] = lk
        return lk


def _read_json(path: Path) -> Dict[str, Any]:
    if _is_reparse_or_symlink(path):
        return {}
    return _read_json_dict(path) or {}


def _clean_json_val(v: Any) -> Any:
    if isinstance(v, float):
        if math.isnan(v):
            return "nan"
        if math.isinf(v):
            return "inf" if v > 0 else "-inf"
        return v
    if isinstance(v, dict):
        return {str(k): _clean_json_val(val) for k, val in v.items()}
    if isinstance(v, list):
        return [_clean_json_val(x) for x in v]
    return v


_NETWORK_FS_TYPES = frozenset((
    "nfs", "nfs4", "lustre", "gpfs", "cifs", "smb", "smb3", "smbfs", "afpfs", "webdav",
    "ceph", "glusterfs", "beegfs", "panfs", "ncpfs",
    "fuse.sshfs", "fuse.gcsfuse", "fuse.s3fs", "fuse.rclone",
))
_PROC_MOUNTS_OCTAL_RE = re.compile(r"\\([0-7]{3})")
_DARWIN_MOUNT_RE = re.compile(r" on (.+) \(([^,)]+)")


def _unescape_proc_mount_path(raw: str) -> str:
    """Decode Linux `/proc/mounts` octal escape sequences (`\\040`, `\\011`, `\\134`, etc.) in a single pass."""
    return _PROC_MOUNTS_OCTAL_RE.sub(lambda m: chr(int(m.group(1), 8)), raw)


def detect_network_filesystem(path: Path) -> Optional[str]:
    """Detect unsafe shared/HPC network mounts (NFS/Lustre/GPFS/SMB/AFP/FUSE) across Linux, Windows, and macOS."""
    if sys.platform.startswith("linux"):
        mounts_p = Path("/proc/mounts")
        if not mounts_p.is_file():
            return None
        try:
            target = str(Path(path).resolve())
            best_mount = ""
            best_fstype: Optional[str] = None
            for line in mounts_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.split()
                if len(parts) < 3:
                    continue
                mp = _unescape_proc_mount_path(parts[1])
                fstype = parts[2].lower()
                if target == mp or (mp == "/" and target.startswith("/")) or target.startswith(mp.rstrip("/") + "/"):
                    if len(mp) > len(best_mount):
                        best_mount = mp
                        best_fstype = fstype
            if best_fstype and (best_fstype in _NETWORK_FS_TYPES or best_fstype.startswith("nfs")):
                return best_fstype
        except OSError:
            return None
        return None

    if sys.platform == "win32":
        try:
            raw_s = str(path)
            try:
                res_s = str(Path(path).resolve())
            except OSError:
                res_s = raw_s
            for cand in (raw_s, res_s):
                cand_u = cand.upper()
                if cand_u.startswith("\\\\?\\UNC\\") or cand_u.startswith("\\\\.\\UNC\\"):
                    return "smb"
                if not (cand.startswith("\\\\?\\") or cand.startswith("\\\\.\\")):
                    if cand.startswith("\\\\") or cand.startswith("//"):
                        return "smb"
            norm_s = res_s
            if norm_s.startswith("\\\\?\\") or norm_s.startswith("\\\\.\\"):
                norm_s = norm_s[4:]
            drive, _ = os.path.splitdrive(norm_s)
            if drive and len(drive) >= 2 and drive[1] == ":":
                windll = getattr(ctypes, "windll", None)
                kernel32 = getattr(windll, "kernel32", None) if windll is not None else None
                get_drive_type = getattr(kernel32, "GetDriveTypeW", None) if kernel32 is not None else None
                if callable(get_drive_type):
                    dtype = int(get_drive_type(drive + "\\"))
                    if dtype == 4:  # DRIVE_REMOTE
                        return "smb"
        except Exception:  # noqa: BLE001
            return None
        return None

    if sys.platform == "darwin":
        try:
            target = str(Path(path).resolve())
            proc = subprocess.run(
                ["mount"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout:
                return None
            best_mount = ""
            best_fstype = None
            for line in proc.stdout.splitlines():
                m = _DARWIN_MOUNT_RE.search(line)
                if not m:
                    continue
                mp = m.group(1)
                fstype = m.group(2).strip().lower()
                if target == mp or (mp == "/" and target.startswith("/")) or target.startswith(mp.rstrip("/") + "/"):
                    if len(mp) > len(best_mount):
                        best_mount = mp
                        best_fstype = fstype
            if best_fstype and (best_fstype in _NETWORK_FS_TYPES or best_fstype.startswith("nfs")):
                return best_fstype
        except (OSError, subprocess.SubprocessError):
            return None
        return None

    return None


def check_sqlite_wal_safety(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Report linked SQLite runtime version, WAL-reset fix awareness (2026-03-13), and mount safety."""
    ver = sqlite3.sqlite_version
    ver_parts = tuple(int(x) for x in ver.split(".")[:3] if x.isdigit())
    wal_reset_fixed_upstream = ver_parts >= (3, 52, 0)
    net_fs = detect_network_filesystem(db_path) if db_path is not None else None
    return {
        "sqlite_version": ver,
        "wal_reset_fixed_upstream": wal_reset_fixed_upstream,
        "network_fs_detected": net_fs,
        "recommended_journal_mode": "DELETE" if net_fs else "WAL",
    }


def _configure_wal(conn: sqlite3.Connection, *, busy_timeout_ms: int = 5000, db_path: Optional[Path] = None) -> None:
    """Apply WAL mode (or DELETE on unsafe HPC network mounts), NORMAL sync, busy_timeout & foreign_keys."""
    bt = max(500, int(busy_timeout_ms))
    conn.execute(f"PRAGMA busy_timeout = {bt}")
    conn.execute("PRAGMA foreign_keys = ON")
    net_fs = detect_network_filesystem(db_path) if db_path is not None else None
    try:
        if net_fs:
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.execute("PRAGMA synchronous = FULL")
        else:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.OperationalError:
        pass


def connect_db(db_path: Path, *, busy_timeout_ms: int = 5000) -> sqlite3.Connection:
    """Open a SQLite connection configured safely for local NVMe (WAL) or HPC shared mounts (DELETE)."""
    db_str = str(db_path)
    conn = sqlite3.connect(db_str, timeout=max(5.0, busy_timeout_ms / 1000.0))
    _configure_wal(conn, busy_timeout_ms=busy_timeout_ms, db_path=None if db_str == ":memory:" else Path(db_path))
    return conn


def _run_with_sqlite_retry(fn: Callable[[], Any], *, max_attempts: int = 12) -> Any:
    """Retry transient SQLite lock/busy errors under heavy concurrent multi-worker ingestion."""
    for attempt in range(max_attempts):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if ("locked" in msg or "busy" in msg) and attempt + 1 < max_attempts:
                time.sleep(min(0.25, 0.005 * (attempt + 1) + random.uniform(0.0, 0.01)))
                continue
            raise
    return fn()


def init_db(conn: sqlite3.Connection, db_path: Optional[Path] = None) -> None:
    """Create warehouse tables and indexes idempotently without overriding an existing DELETE journal mode."""
    if db_path is not None:
        _configure_wal(conn, busy_timeout_ms=5000, db_path=db_path)
    else:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sync_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT PRIMARY KEY,
            name TEXT,
            state TEXT,
            created_at TEXT,
            created_ts REAL,
            ended_at TEXT,
            ended_ts REAL,
            duration_s REAL,
            seed INTEGER,
            source_hash TEXT,
            git_commit TEXT,
            frozen_hash TEXT,
            launched_by TEXT,
            target TEXT,
            metric_name TEXT,
            metric_direction TEXT,
            trainer_value REAL,
            verified_score REAL,
            score_status TEXT,
            independently_scored INTEGER NOT NULL DEFAULT 0,
            constraints_ok INTEGER,
            checkpoint_sha256 TEXT,
            discrepancy REAL,
            tags_json TEXT,
            manifest_json TEXT,
            result_json TEXT,
            score_json TEXT,
            synced_ts REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS metric_steps (
            run_id TEXT NOT NULL,
            step INTEGER NOT NULL,
            epoch REAL,
            ts REAL,
            metrics_json TEXT NOT NULL,
            PRIMARY KEY (run_id, step),
            FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS metrics (
            run_id TEXT NOT NULL,
            step INTEGER NOT NULL,
            metric_key TEXT NOT NULL,
            value REAL,
            raw_value TEXT,
            epoch REAL,
            ts REAL,
            PRIMARY KEY (run_id, step, metric_key),
            FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_metrics_key_step ON metrics(metric_key, step);
        CREATE INDEX IF NOT EXISTS idx_runs_verified ON runs(independently_scored, verified_score);
        CREATE INDEX IF NOT EXISTS idx_runs_state_created ON runs(state, created_ts);
        CREATE INDEX IF NOT EXISTS idx_runs_name_created ON runs(name, created_ts);
        CREATE INDEX IF NOT EXISTS idx_runs_git_commit ON runs(git_commit);

        CREATE VIEW IF NOT EXISTS v_runs_flat AS
        SELECT
            run_id, name, state, created_at, created_ts, ended_at, duration_s,
            seed, git_commit, frozen_hash, metric_name, metric_direction,
            trainer_value, verified_score, score_status, independently_scored,
            constraints_ok, checkpoint_sha256, discrepancy, tags_json
        FROM runs;

        CREATE VIEW IF NOT EXISTS v_metrics_latest AS
        SELECT m.run_id, m.metric_key, m.step, m.value, m.epoch, m.ts
        FROM metrics m
        INNER JOIN (
            SELECT run_id, metric_key, MAX(step) AS max_step
            FROM metrics
            GROUP BY run_id, metric_key
        ) latest
        ON m.run_id = latest.run_id AND m.metric_key = latest.metric_key AND m.step = latest.max_step;

        CREATE TABLE IF NOT EXISTS pushed_runs (
            run_id TEXT NOT NULL,
            project TEXT NOT NULL,
            space_id TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL,
            pushed_ts REAL NOT NULL,
            PRIMARY KEY (run_id, project, space_id),
            FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS mirror_pushed_runs (
            run_id TEXT NOT NULL,
            mirror_type TEXT NOT NULL,
            target TEXT NOT NULL,
            experiment TEXT NOT NULL DEFAULT '',
            remote_run_id TEXT,
            content_hash TEXT NOT NULL,
            pushed_ts REAL NOT NULL,
            PRIMARY KEY (run_id, mirror_type, target, experiment),
            FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS run_sync_fingerprints (
            run_id TEXT PRIMARY KEY,
            metrics_size INTEGER NOT NULL DEFAULT 0,
            metrics_mtime_ns INTEGER NOT NULL DEFAULT 0,
            manifest_mtime_ns INTEGER NOT NULL DEFAULT 0,
            score_mtime_ns INTEGER NOT NULL DEFAULT 0,
            result_mtime_ns INTEGER NOT NULL DEFAULT 0,
            exit_mtime_ns INTEGER NOT NULL DEFAULT 0,
            meta_sig TEXT NOT NULL DEFAULT '',
            dir_name TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
        );
        """
    )
    # Forward-migrate any pre-existing minimal 5-column run_sync_fingerprints table cleanly
    fp_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(run_sync_fingerprints)").fetchall()}
    for col_name, col_ddl in (
        ("result_mtime_ns", "INTEGER NOT NULL DEFAULT 0"),
        ("exit_mtime_ns", "INTEGER NOT NULL DEFAULT 0"),
        ("meta_sig", "TEXT NOT NULL DEFAULT ''"),
        ("dir_name", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col_name not in fp_cols:
            try:
                conn.execute(f"ALTER TABLE run_sync_fingerprints ADD COLUMN {col_name} {col_ddl}")
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise
    run_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    if "config_json" not in run_cols:
        try:
            conn.execute("ALTER TABLE runs ADD COLUMN config_json TEXT")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise


def _discover_runs_dir(root: Path, runs_dir: Optional[Path] = None) -> Path:
    if runs_dir is not None:
        return runs_dir if runs_dir.is_absolute() else (root / runs_dir)
    cfg = _read_json(root / ".claude" / "nn-training.json")
    rel = str(cfg.get("runs_dir") or "runs")
    p = Path(rel)
    return p if p.is_absolute() else (root / p)


def _parse_metrics_jsonl(path: Path) -> Tuple[Dict[int, Dict[str, Any]], int]:
    """Stream-parse metrics.jsonl into a merged per-step mapping plus count of skipped malformed lines."""
    per_step: Dict[int, Dict[str, Any]] = {}
    skipped = 0
    if _is_reparse_or_symlink(path) or not path.is_file():
        return per_step, skipped
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f):
                s = line.strip()
                if not s:
                    continue
                try:
                    row = json.loads(s)
                except ValueError:
                    skipped += 1
                    continue
                if not isinstance(row, dict):
                    skipped += 1
                    continue
                step_raw = row.get("step")
                step = int(step_raw) if (step_raw is not None and _is_finite_num(step_raw)) else idx
                entry = per_step.setdefault(step, {"epoch": None, "ts": None, "values": {}})
                if _is_finite_num(row.get("epoch")):
                    entry["epoch"] = float(row["epoch"])
                ts_val = row.get("t") if row.get("t") is not None else row.get("ts")
                if ts_val is not None and _is_finite_num(ts_val):
                    entry["ts"] = float(ts_val)
                for k, v in row.items():
                    if k in _RESERVED_METRIC_KEYS:
                        continue
                    entry["values"][str(k)] = v
    except OSError:
        return per_step, skipped
    return per_step, skipped


def _extract_run_row(run_dir: Path, now_ts: float) -> Dict[str, Any]:
    man = _read_json(run_dir / "manifest.json")
    res = _read_json(run_dir / "result.json")
    sc = _read_json(run_dir / "score.json")
    ex = _read_json(run_dir / "exit.json")

    run_id = str(man.get("run_id") or sc.get("run_id") or run_dir.name)
    _snap = man.get("snapshot")
    snap: Dict[str, Any] = _snap if isinstance(_snap, dict) else {}
    _git_info = snap.get("git")
    git_info: Dict[str, Any] = _git_info if isinstance(_git_info, dict) else {}
    _rem = man.get("remote")
    rem: Dict[str, Any] = _rem if isinstance(_rem, dict) else {}
    _best = res.get("best")
    best: Dict[str, Any] = _best if isinstance(_best, dict) else {}

    state = res.get("state")
    if not state:
        if ex:
            state = "completed" if ex.get("returncode") == 0 else "failed"
        elif sc.get("status") or sc.get("ok") is True:
            state = "scored"
        else:
            state = "unknown"

    _sc_metric_obj = sc.get("metric")
    sc_metric_obj: Optional[Dict[str, Any]] = _sc_metric_obj if isinstance(_sc_metric_obj, dict) else None
    metric_name = (sc_metric_obj.get("name") if sc_metric_obj else sc.get("metric")) or best.get("metric")
    metric_dir = (sc_metric_obj.get("direction") if sc_metric_obj else sc.get("direction")) or best.get("direction")

    trainer_val: Optional[float] = None
    if _is_finite_num(sc.get("trainer_reported_value")):
        trainer_val = float(sc["trainer_reported_value"])
    elif _is_finite_num(best.get("value")):
        trainer_val = float(best["value"])

    verified_score: Optional[float] = None
    raw_sc_val = sc_metric_obj.get("value") if sc_metric_obj is not None else sc.get("value")
    if raw_sc_val is not None and _is_finite_num(raw_sc_val):
        verified_score = float(raw_sc_val)

    score_status = str(sc["status"]) if sc.get("status") is not None else ("ok" if sc.get("ok") is True else None)
    indep_scored = 1 if (score_status == "ok" or sc.get("ok") is True) and verified_score is not None else 0

    c_ok = sc.get("constraints_ok")
    if c_ok is None and isinstance(sc.get("constraints"), dict):
        c_ok = sc["constraints"].get("ok")
    constraints_ok = (1 if c_ok else 0) if isinstance(c_ok, bool) else None

    disc = float(sc["discrepancy"]) if _is_finite_num(sc.get("discrepancy")) else None
    seed_raw = man.get("seed")
    seed = int(seed_raw) if isinstance(seed_raw, int) and not isinstance(seed_raw, bool) else None

    dur_raw = res.get("duration_s") if res.get("duration_s") is not None else ex.get("duration_s")
    dur = float(dur_raw) if (dur_raw is not None and _is_finite_num(dur_raw)) else None

    return {
        "run_id": run_id,
        "name": str(man.get("name") or run_dir.name),
        "state": str(state),
        "created_at": man.get("created_at"),
        "created_ts": float(man["created_ts"]) if _is_finite_num(man.get("created_ts")) else None,
        "ended_at": res.get("ended_at") or ex.get("ended_at"),
        "ended_ts": float(res["ended_ts"]) if _is_finite_num(res.get("ended_ts"))
        else (float(ex["ended_ts"]) if _is_finite_num(ex.get("ended_ts")) else None),
        "duration_s": dur,
        "seed": seed,
        "source_hash": snap.get("source_hash") or man.get("source_hash") or sc.get("source_hash"),
        "git_commit": git_info.get("commit"),
        "frozen_hash": man.get("frozen_hash") or sc.get("frozen_hash"),
        "launched_by": man.get("launched_by"),
        "target": rem.get("target"),
        "metric_name": str(metric_name) if metric_name is not None else None,
        "metric_direction": str(metric_dir) if metric_dir is not None else None,
        "trainer_value": trainer_val,
        "verified_score": verified_score,
        "score_status": score_status,
        "independently_scored": indep_scored,
        "constraints_ok": constraints_ok,
        "checkpoint_sha256": sc.get("checkpoint_sha256"),
        "discrepancy": disc,
        "tags_json": json.dumps(_clean_json_val(man.get("tags") or {}), sort_keys=True),
        "config_json": json.dumps(_clean_json_val(_read_json(run_dir / "config.json")), sort_keys=True) if (run_dir / "config.json").is_file() else None,
        "manifest_json": json.dumps(_clean_json_val(man), sort_keys=True) if man else None,
        "result_json": json.dumps(_clean_json_val(res), sort_keys=True) if res else None,
        "score_json": json.dumps(_clean_json_val(sc), sort_keys=True) if sc else None,
        "synced_ts": now_ts,
    }


def _is_run_dir(d: Path) -> bool:
    if _is_reparse_or_symlink(d) or not d.is_dir() or d.name.startswith((".", "_")):
        return False
    return any((d / f).is_file() for f in _RUN_MARKER_FILES)


def _scan_run_dir_fingerprint(
    run_dir: Path,
    *,
    already_checked_dir: bool = False,
) -> Optional[Tuple[int, int, int, int, int, int, str]]:
    """Inspect a candidate run directory in a single os.scandir() pass.

    Returns None if `run_dir` is a symlink/reparse point or lacks run marker files.
    Otherwise returns:
        (metrics_size, metrics_mtime_ns, manifest_mtime_ns, score_mtime_ns,
         result_mtime_ns, exit_mtime_ns, meta_sig)
    """
    if not already_checked_dir and _is_reparse_or_symlink(run_dir):
        return None
    has_marker = False
    metrics_size = 0
    metrics_mtime_ns = 0
    manifest_mtime_ns = 0
    score_mtime_ns = 0
    result_mtime_ns = 0
    exit_mtime_ns = 0
    manifest_size = 0
    score_size = 0
    result_size = 0
    exit_size = 0
    config_size = 0
    config_mtime_ns = 0
    is_nt = os.name == "nt"
    try:
        with os.scandir(run_dir) as it:
            for e in it:
                name = e.name
                if name not in _FINGERPRINT_FILES:
                    continue
                try:
                    if e.is_symlink() or not e.is_file(follow_symlinks=False):
                        continue
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if is_nt and (int(getattr(st, "st_file_attributes", 0) or 0) & 0x0400):
                    continue
                if name in _RUN_MARKER_FILES:
                    has_marker = True
                mt_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
                sz = int(st.st_size)
                if name == "metrics.jsonl":
                    metrics_size = sz
                    metrics_mtime_ns = mt_ns
                elif name == "manifest.json":
                    manifest_mtime_ns = mt_ns
                    manifest_size = sz
                elif name == "score.json":
                    score_mtime_ns = mt_ns
                    score_size = sz
                elif name == "result.json":
                    result_mtime_ns = mt_ns
                    result_size = sz
                elif name == "exit.json":
                    exit_mtime_ns = mt_ns
                    exit_size = sz
                elif name == "config.json":
                    config_mtime_ns = mt_ns
                    config_size = sz
    except OSError:
        return None
    if not has_marker:
        return None
    meta_sig = f"{manifest_size}:{score_size}:{result_size}:{exit_size}:{config_size}:{config_mtime_ns}"
    return (
        metrics_size,
        metrics_mtime_ns,
        manifest_mtime_ns,
        score_mtime_ns,
        result_mtime_ns,
        exit_mtime_ns,
        meta_sig,
    )


def _iter_candidate_run_dirs(rdir: Path) -> List[Tuple[str, Path]]:
    """List non-hidden, non-symlink subdirectories under `rdir` sorted deterministically by name."""
    if not rdir.is_dir() or _is_reparse_or_symlink(rdir):
        return []
    is_nt = os.name == "nt"
    out: List[Tuple[str, Path]] = []
    try:
        with os.scandir(rdir) as it:
            for e in it:
                name = e.name
                if name.startswith((".", "_")):
                    continue
                try:
                    if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                        continue
                    if is_nt:
                        st = e.stat(follow_symlinks=False)
                        if int(getattr(st, "st_file_attributes", 0) or 0) & 0x0400:
                            continue
                except OSError:
                    continue
                out.append((name, Path(e.path)))
    except OSError:
        return []
    out.sort(key=lambda item: item[0])
    return out


def validate_metric_schema(db_path: Path) -> Dict[str, Any]:
    """Check synced SQLite metrics for dynamic type drift and metric-key naming collisions."""
    db_p = Path(db_path)
    if not db_p.is_file():
        return {"ok": False, "error": f"SQLite DB not found: {db_p}", "type_conflicts": [], "naming_warnings": []}

    def _run() -> Dict[str, Any]:
        conn = connect_db(db_p)
        try:
            init_db(conn, db_path=db_p)
            rows = conn.execute(
                """
                SELECT metric_key,
                       COUNT(DISTINCT run_id) AS n_runs,
                       SUM(CASE WHEN value IS NOT NULL THEN 1 ELSE 0 END) AS num_cnt,
                       SUM(CASE WHEN value IS NULL AND raw_value IS NOT NULL
                                AND LOWER(TRIM(raw_value)) NOT IN ('nan','+nan','-nan','inf','+inf','-inf','infinity','+infinity','-infinity')
                           THEN 1 ELSE 0 END) AS str_cnt
                FROM metrics
                GROUP BY metric_key
                ORDER BY metric_key
                """
            ).fetchall()
            total_runs = int(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
        finally:
            conn.close()

        type_conflicts: List[Dict[str, Any]] = []
        norm_groups: Dict[str, List[str]] = {}
        for mk, n_runs, num_cnt, str_cnt in rows:
            mk_s = str(mk)
            if int(num_cnt or 0) > 0 and int(str_cnt or 0) > 0:
                type_conflicts.append({
                    "metric_key": mk_s,
                    "numeric_rows": int(num_cnt),
                    "non_numeric_rows": int(str_cnt),
                    "runs_affected": int(n_runs),
                })
            norm_k = re.sub(r"[^a-z0-9]+", "_", mk_s.lower()).strip("_")
            norm_groups.setdefault(norm_k, []).append(mk_s)

        naming_warnings: List[Dict[str, Any]] = []
        for nk, variants in sorted(norm_groups.items()):
            if len(variants) > 1:
                naming_warnings.append({"normalized": nk, "variants": sorted(variants)})

        return {
            "ok": len(type_conflicts) == 0,
            "checked_runs": total_runs,
            "checked_keys": len(rows),
            "type_conflicts": type_conflicts,
            "naming_warnings": naming_warnings,
        }

    return _run_with_sqlite_retry(_run)


_UPSERT_RUN_SQL = """
    INSERT INTO runs (
        run_id, name, state, created_at, created_ts, ended_at, ended_ts, duration_s,
        seed, source_hash, git_commit, frozen_hash, launched_by, target,
        metric_name, metric_direction, trainer_value, verified_score, score_status,
        independently_scored, constraints_ok, checkpoint_sha256, discrepancy,
        tags_json, config_json, manifest_json, result_json, score_json, synced_ts
    ) VALUES (
        :run_id, :name, :state, :created_at, :created_ts, :ended_at, :ended_ts, :duration_s,
        :seed, :source_hash, :git_commit, :frozen_hash, :launched_by, :target,
        :metric_name, :metric_direction, :trainer_value, :verified_score, :score_status,
        :independently_scored, :constraints_ok, :checkpoint_sha256, :discrepancy,
        :tags_json, :config_json, :manifest_json, :result_json, :score_json, :synced_ts
    )
    ON CONFLICT(run_id) DO UPDATE SET
        name = excluded.name,
        state = excluded.state,
        created_at = excluded.created_at,
        created_ts = excluded.created_ts,
        ended_at = excluded.ended_at,
        ended_ts = excluded.ended_ts,
        duration_s = excluded.duration_s,
        seed = excluded.seed,
        source_hash = excluded.source_hash,
        git_commit = excluded.git_commit,
        frozen_hash = excluded.frozen_hash,
        launched_by = excluded.launched_by,
        target = excluded.target,
        metric_name = excluded.metric_name,
        metric_direction = excluded.metric_direction,
        trainer_value = excluded.trainer_value,
        verified_score = excluded.verified_score,
        score_status = excluded.score_status,
        independently_scored = excluded.independently_scored,
        constraints_ok = excluded.constraints_ok,
        checkpoint_sha256 = excluded.checkpoint_sha256,
        discrepancy = excluded.discrepancy,
        tags_json = excluded.tags_json,
        config_json = excluded.config_json,
        manifest_json = excluded.manifest_json,
        result_json = excluded.result_json,
        score_json = excluded.score_json,
        synced_ts = excluded.synced_ts
"""

_UPSERT_STEP_SQL = """
    INSERT INTO metric_steps (run_id, step, epoch, ts, metrics_json)
    VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(run_id, step) DO UPDATE SET
        epoch = excluded.epoch,
        ts = excluded.ts,
        metrics_json = excluded.metrics_json
"""

_UPSERT_METRIC_SQL = """
    INSERT INTO metrics (run_id, step, metric_key, value, raw_value, epoch, ts)
    VALUES (?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(run_id, step, metric_key) DO UPDATE SET
        value = excluded.value,
        raw_value = excluded.raw_value,
        epoch = excluded.epoch,
        ts = excluded.ts
"""

_UPSERT_FINGERPRINT_SQL = """
    INSERT INTO run_sync_fingerprints (
        run_id, metrics_size, metrics_mtime_ns, manifest_mtime_ns, score_mtime_ns,
        result_mtime_ns, exit_mtime_ns, meta_sig, dir_name
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(run_id) DO UPDATE SET
        metrics_size = excluded.metrics_size,
        metrics_mtime_ns = excluded.metrics_mtime_ns,
        manifest_mtime_ns = excluded.manifest_mtime_ns,
        score_mtime_ns = excluded.score_mtime_ns,
        result_mtime_ns = excluded.result_mtime_ns,
        exit_mtime_ns = excluded.exit_mtime_ns,
        meta_sig = excluded.meta_sig,
        dir_name = excluded.dir_name
"""


def sync_project(
    root: Path,
    db_path: Path,
    *,
    runs_dir: Optional[Path] = None,
    plugin_mirror: Optional[str] = None,
    mirror_plugin_config: Optional[Dict[str, Any]] = None,
    timeout_s: float = 10.0,
    max_queue: int = 1000,
    entry_points_override: Optional[Dict[str, Sequence[Any]]] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Incrementally stream run directories under `root` into `db_path` using WAL SQLite.

    Uses `run_sync_fingerprints` to skip unchanged runs on repeat syncs (zero JSON/metrics reads
    and zero DB writes for unchanged runs), streams one run at a time with `executemany()` to keep
    peak memory bounded, and prunes runs deleted from disk cleanly via `ON DELETE CASCADE`.
    When `plugin_mirror` is provided, dispatches via the fail-closed SHA-256 allowlisted
    `nnharness.mirrors` plugin extension group.
    """
    root_p = Path(root).resolve()
    rdir = _discover_runs_dir(root_p, runs_dir)
    db_p = Path(db_path)
    if not db_p.is_absolute():
        db_p = (root_p / db_p).resolve()
    db_p.parent.mkdir(parents=True, exist_ok=True)

    now_ts = round(time.time(), 3)
    db_lock = _get_db_lock(str(db_p))

    def _do_sync() -> Dict[str, Any]:
        with db_lock:
            conn = connect_db(db_p)
            try:
                init_db(conn, db_path=db_p)
                jm = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                existing_runs: Set[str] = {
                    str(r[0]) for r in conn.execute("SELECT run_id FROM runs").fetchall()
                }
                fp_by_dir: Dict[str, Tuple[str, Tuple[int, int, int, int, int, int, str]]] = {}
                for r in conn.execute(
                    """
                    SELECT run_id, metrics_size, metrics_mtime_ns, manifest_mtime_ns, score_mtime_ns,
                           result_mtime_ns, exit_mtime_ns, meta_sig, dir_name
                    FROM run_sync_fingerprints
                    """
                ).fetchall():
                    rid_s = str(r[0])
                    if rid_s not in existing_runs:
                        continue
                    fp_tup = (
                        int(r[1]),
                        int(r[2]),
                        int(r[3]),
                        int(r[4]),
                        int(r[5]),
                        int(r[6]),
                        str(r[7] or ""),
                    )
                    dname_s = str(r[8] or rid_s)
                    fp_by_dir[dname_s] = (rid_s, fp_tup)

                meta_cached: Dict[str, str] = {
                    str(k): str(v) for k, v in conn.execute("SELECT key, value FROM sync_meta").fetchall()
                }

                candidates = _iter_candidate_run_dirs(rdir)
                active_run_ids: List[str] = []
                active_run_id_set: Set[str] = set()
                updated_run_ids: List[str] = []
                runs_skipped = 0
                skipped_lines = 0
                steps_up = 0
                metrics_up = 0
                batch_pending = 0

                try:
                    for dname, dpath in candidates:
                        cur_fp = _scan_run_dir_fingerprint(dpath, already_checked_dir=True)
                        if cur_fp is None:
                            continue
                        cached = fp_by_dir.get(dname)
                        if cached is not None and cached[1] == cur_fp:
                            rid = cached[0]
                            active_run_ids.append(rid)
                            active_run_id_set.add(rid)
                            runs_skipped += 1
                            continue

                        # Stream-parse single changed/new run and upsert immediately via executemany()
                        row = _extract_run_row(dpath, now_ts)
                        per_step, skipped = _parse_metrics_jsonl(dpath / "metrics.jsonl")
                        skipped_lines += skipped
                        rid = row["run_id"]
                        active_run_ids.append(rid)
                        active_run_id_set.add(rid)

                        step_batch: List[Tuple[Any, ...]] = []
                        metric_batch: List[Tuple[Any, ...]] = []
                        for step in sorted(per_step):
                            entry = per_step[step]
                            vals = entry["values"]
                            step_batch.append(
                                (rid, step, entry["epoch"], entry["ts"], json.dumps(_clean_json_val(vals), sort_keys=True))
                            )
                            for mk, mv in sorted(vals.items()):
                                if _is_finite_num(mv):
                                    fval: Optional[float] = float(mv)
                                    raw_v: Optional[str] = None
                                else:
                                    fval = None
                                    raw_v = str(_clean_json_val(mv))
                                metric_batch.append((rid, step, mk, fval, raw_v, entry["epoch"], entry["ts"]))

                        conn.execute(_UPSERT_RUN_SQL, row)
                        if rid in existing_runs:
                            conn.execute("DELETE FROM metric_steps WHERE run_id = ?", (rid,))
                            conn.execute("DELETE FROM metrics WHERE run_id = ?", (rid,))
                        if step_batch:
                            conn.executemany(_UPSERT_STEP_SQL, step_batch)
                        if metric_batch:
                            conn.executemany(_UPSERT_METRIC_SQL, metric_batch)
                        conn.execute(
                            _UPSERT_FINGERPRINT_SQL,
                            (
                                rid,
                                cur_fp[0],
                                cur_fp[1],
                                cur_fp[2],
                                cur_fp[3],
                                cur_fp[4],
                                cur_fp[5],
                                cur_fp[6],
                                dname,
                            ),
                        )

                        updated_run_ids.append(rid)
                        steps_up += len(step_batch)
                        metrics_up += len(metric_batch)
                        batch_pending += 1
                        # Release per-run structures immediately so peak RAM stays flat
                        del per_step, step_batch, metric_batch

                        if batch_pending >= _SYNC_COMMIT_BATCH:
                            conn.commit()
                            batch_pending = 0

                    # Prune runs deleted from disk (ON DELETE CASCADE removes steps, metrics & fingerprints)
                    stale_rids = sorted(existing_runs - active_run_id_set)
                    runs_pruned = 0
                    if stale_rids:
                        conn.executemany("DELETE FROM runs WHERE run_id = ?", [(rid,) for rid in stale_rids])
                        runs_pruned = len(stale_rids)

                    if updated_run_ids or runs_pruned or not meta_cached.get("total_steps") or not meta_cached.get("total_metrics"):
                        total_runs = int(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
                        total_steps = int(conn.execute("SELECT COUNT(*) FROM metric_steps").fetchone()[0])
                        total_metrics = int(conn.execute("SELECT COUNT(*) FROM metrics").fetchone()[0])
                    else:
                        total_runs = int(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
                        if total_runs == len(active_run_id_set):
                            total_steps = int(meta_cached["total_steps"])
                            total_metrics = int(meta_cached["total_metrics"])
                        else:
                            total_steps = int(conn.execute("SELECT COUNT(*) FROM metric_steps").fetchone()[0])
                            total_metrics = int(conn.execute("SELECT COUNT(*) FROM metrics").fetchone()[0])

                    try:
                        rdir_st = rdir.stat()
                        rdir_mtime_ns = int(getattr(rdir_st, "st_mtime_ns", int(rdir_st.st_mtime * 1_000_000_000)))
                    except OSError:
                        rdir_mtime_ns = 0
                    rdir_names_hash = hashlib.sha256(
                        "\n".join(name for name, _ in candidates).encode("utf-8", errors="replace")
                    ).hexdigest()[:24]
                    meta_rows = [
                        ("schema_version", SCHEMA_VERSION),
                        ("journal_mode", jm),
                        ("root", str(root_p)),
                        ("runs_dir", str(rdir)),
                        ("runs_dir_mtime_ns", str(rdir_mtime_ns)),
                        ("runs_dir_entry_count", str(len(candidates))),
                        ("runs_dir_names_hash", rdir_names_hash),
                        ("last_sync_ts", str(now_ts)),
                        ("runs_synced", str(total_runs)),
                        ("last_runs_updated", str(len(updated_run_ids))),
                        ("last_runs_skipped", str(runs_skipped)),
                        ("last_runs_pruned", str(runs_pruned)),
                        ("total_steps", str(total_steps)),
                        ("total_metrics", str(total_metrics)),
                    ]
                    conn.executemany(
                        "INSERT INTO sync_meta (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        meta_rows,
                    )
                    conn.commit()
                    if jm == "wal" and updated_run_ids:
                        try:
                            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                        except sqlite3.OperationalError:
                            pass
                except Exception:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                    raise

                return {
                    "ok": True,
                    "schema": SCHEMA_VERSION,
                    "journal_mode": jm,
                    "root": str(root_p),
                    "runs_dir": str(rdir),
                    "db": str(db_p),
                    "runs_synced": len(updated_run_ids),
                    "runs_skipped": runs_skipped,
                    "runs_pruned": runs_pruned,
                    "run_ids": active_run_ids,
                    "updated_run_ids": updated_run_ids,
                    "steps_upserted": steps_up,
                    "metrics_upserted": metrics_up,
                    "skipped_lines": skipped_lines,
                    "totals": {
                        "runs": total_runs,
                        "metric_steps": total_steps,
                        "metrics": total_metrics,
                    },
                }
            finally:
                conn.close()

    sync_res = _run_with_sqlite_retry(_do_sync)
    if plugin_mirror:
        pm_res = push_via_plugin(
            root_p,
            str(plugin_mirror),
            db_p,
            run_ids=list(sync_res.get("run_ids") or []),
            config=mirror_plugin_config,
            timeout_s=timeout_s,
            max_queue=max_queue,
            entry_points_override=entry_points_override,
            search_paths=search_paths,
        )
        sync_res["plugin_mirror"] = pm_res
        if not pm_res.get("ok"):
            sync_res["ok"] = False
    return sync_res


def query_leaderboard(db_path: Path, *, limit: int = 20) -> List[Dict[str, Any]]:
    """Query synced runs ordered by independent verification status and timestamp."""
    def _q() -> List[Dict[str, Any]]:
        conn = connect_db(Path(db_path))
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT run_id, name, state, seed, metric_name, metric_direction,
                       trainer_value, verified_score, score_status, independently_scored,
                       constraints_ok, discrepancy, duration_s, checkpoint_sha256
                FROM runs
                ORDER BY independently_scored DESC, created_ts DESC, run_id DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    return _run_with_sqlite_retry(_q)


def _run_push_fingerprint(
    r: sqlite3.Row,
    step_rows: List[sqlite3.Row],
    *,
    dataset_name: Optional[str] = None,
    dataset_digest: Optional[str] = None,
) -> str:
    h = hashlib.sha256()
    base: Dict[str, Any] = {
        "run_id": r["run_id"],
        "name": r["name"],
        "state": r["state"],
        "seed": r["seed"],
        "source_hash": r["source_hash"],
        "frozen_hash": r["frozen_hash"],
        "verified_score": r["verified_score"],
        "independently_scored": r["independently_scored"],
        "checkpoint_sha256": r["checkpoint_sha256"],
    }
    if dataset_name is not None:
        base["dataset_name"] = dataset_name
    if dataset_digest is not None:
        base["dataset_digest"] = dataset_digest
    h.update(json.dumps(base, sort_keys=True).encode("utf-8"))
    for sr in step_rows:
        h.update(f"\n{sr['step']}:{sr['metrics_json']}".encode("utf-8"))
    return h.hexdigest()


def _parse_json_str_dict(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


def _extract_dataset_fields_from_obj(obj: Dict[str, Any]) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Extract `(dataset_name, dataset_digest, split_name)` from a score/manifest/result dict."""
    if not isinstance(obj, dict) or not obj:
        return None, None, None
    ds_name: Optional[str] = None
    ds_digest: Optional[str] = None
    split_name: Optional[str] = None

    ds_block = obj.get("dataset")
    if isinstance(ds_block, dict):
        for nk in ("name", "dataset_name", "id"):
            v = ds_block.get(nk)
            if isinstance(v, str) and v.strip():
                ds_name = v.strip()
                break
        for dk in ("digest", "dataset_digest", "sha256", "merkle_sha256", "root_merkle_sha256", "merkle_root"):
            v = ds_block.get(dk)
            if isinstance(v, str) and v.strip():
                ds_digest = v.strip()
                break
        sp = ds_block.get("split")
        if isinstance(sp, str) and sp.strip():
            split_name = sp.strip()
    elif isinstance(ds_block, str) and ds_block.strip():
        ds_name = ds_block.strip()

    if ds_name is None:
        for nk in ("dataset_name", "eval_dataset", "eval_dataset_name"):
            v = obj.get(nk)
            if isinstance(v, str) and v.strip():
                ds_name = v.strip()
                break
    if ds_digest is None:
        for dk in (
            "dataset_digest",
            "dataset_sha256",
            "eval_dataset_digest",
            "data_merkle_root",
            "root_merkle_sha256",
            "merkle_root",
        ):
            v = obj.get(dk)
            if isinstance(v, str) and v.strip():
                ds_digest = v.strip()
                break
    if split_name is None:
        for sk in ("dataset_split", "eval_split", "split"):
            v = obj.get(sk)
            if isinstance(v, str) and v.strip():
                split_name = v.strip()
                break
    return ds_name, ds_digest, split_name


def _extract_metric_dataset_identity(
    row: sqlite3.Row,
    root: Optional[Path],
    *,
    data_manifest_cache: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve MLflow 3.17 metric dataset identity `(dataset_name, dataset_digest)` for a run.

    Priority: `score.json` -> `manifest.json` -> `result.json` -> `experiments/data_manifest.json`.
    """
    sc_obj = _parse_json_str_dict(row["score_json"])
    man_obj = _parse_json_str_dict(row["manifest_json"])
    res_obj = _parse_json_str_dict(row["result_json"])

    ds_name: Optional[str] = None
    ds_digest: Optional[str] = None
    split_name: Optional[str] = None
    for src in (sc_obj, man_obj, res_obj):
        n, d, sp = _extract_dataset_fields_from_obj(src)
        if ds_name is None and n is not None:
            ds_name = n
        if ds_digest is None and d is not None:
            ds_digest = d
        if split_name is None and sp is not None:
            split_name = sp

    dm = data_manifest_cache
    if dm is None and root is not None:
        dm = _read_json(Path(root).resolve() / "experiments" / "data_manifest.json")

    if isinstance(dm, dict) and dm:
        _splits = dm.get("splits")
        splits: Dict[str, Any] = _splits if isinstance(_splits, dict) else {}
        if ds_digest is None:
            if split_name and isinstance(splits.get(split_name), dict):
                sm_d = splits[split_name].get("merkle_sha256") or splits[split_name].get("sha256")
                if isinstance(sm_d, str) and sm_d.strip():
                    ds_digest = sm_d.strip()
            if ds_digest is None:
                for dk in ("root_merkle_sha256", "merkle_root", "dataset_merkle_root", "manifest_sha256", "root_sha256"):
                    v = dm.get(dk)
                    if isinstance(v, str) and v.strip():
                        ds_digest = v.strip()
                        break
        if ds_name is None and ds_digest is not None:
            for nk in ("dataset_name", "name"):
                v = dm.get(nk)
                if isinstance(v, str) and v.strip():
                    ds_name = v.strip()
                    break
            if ds_name is None and split_name:
                ds_name = split_name
            if ds_name is None and root is not None:
                ds_name = Path(root).resolve().name

    return ds_name, ds_digest


def _logged_model_id_for_run(
    run_id: str,
    checkpoint_sha256: Optional[str],
    dataset_name: Optional[str],
    dataset_digest: Optional[str],
) -> str:
    seed = f"{run_id}|{checkpoint_sha256 or ''}|{dataset_name or ''}|{dataset_digest or ''}"
    return "mdl-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


# ------------------------------------------------------------------ Bounded Crash-Isolated Mirror Queue


class _MirrorWorker:
    """Single reusable daemon worker that exits promptly when stopped or abandoned after timeout."""

    def __init__(self) -> None:
        self.task_q: "queue.Queue[Optional[Tuple[Callable[[], Any], Dict[str, Any], threading.Event]]]" = queue.Queue(maxsize=1)
        self.abandoned = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="nnharness-mirror-worker", daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        while not self.abandoned.is_set():
            item = self.task_q.get()
            if item is None:
                return
            fn, box, done_ev = item
            try:
                box["val"] = fn()
                box["ok"] = True
            except Exception as exc:  # noqa: BLE001
                box["err"] = f"{type(exc).__name__}: {exc}"
            finally:
                box["done"] = True
                done_ev.set()
            if self.abandoned.is_set():
                return

    def stop(self, join_timeout: float = 0.25) -> None:
        self.abandoned.set()
        try:
            self.task_q.put_nowait(None)
        except queue.Full:
            pass
        if self.thread.is_alive():
            self.thread.join(timeout=max(0.01, float(join_timeout)))


class BoundedMirrorQueue:
    """Out-of-band bounded mirror queue with 3-timeout circuit breaker & zero worker-thread leaks."""

    def __init__(
        self,
        *,
        max_queue: int = 1000,
        timeout_s: float = 5.0,
        max_consecutive_timeouts: int = 3,
    ) -> None:
        self.max_queue = max(1, int(max_queue))
        self.timeout_s = max(0.02, float(timeout_s))
        self.max_consecutive_timeouts = max(1, int(max_consecutive_timeouts))
        self._items: List[Tuple[str, Callable[[], Any]]] = []
        self.dropped_events = 0
        self.completed = 0
        self.failed = 0
        self.timed_out = 0
        self._consecutive_timeouts = 0
        self.circuit_open = False
        self.circuit_trips = 0
        self._orphaned_threads: List[threading.Thread] = []
        self.errors: List[Dict[str, Any]] = []

    def reset_circuit(self) -> None:
        """Manually close an open circuit breaker and reset consecutive timeout counter."""
        self.circuit_open = False
        self._consecutive_timeouts = 0

    def enqueue(self, label: str, fn: Callable[[], Any]) -> bool:
        if self.circuit_open:
            self.dropped_events += 1
            return False
        if len(self._items) >= self.max_queue:
            self.dropped_events += 1
            return False
        self._items.append((label, fn))
        return True

    def drain(self) -> List[Tuple[str, bool, Any, Optional[str]]]:
        """Execute queued items with hard per-item wall-clock isolation & circuit breaker; never raises."""
        results: List[Tuple[str, bool, Any, Optional[str]]] = []
        items = list(self._items)
        self._items.clear()
        if not items:
            return results

        worker: Optional[_MirrorWorker] = None
        circuit_err_logged = False
        try:
            for label, fn in items:
                if self.circuit_open:
                    self.dropped_events += 1
                    err_msg = (
                        f"mirror circuit breaker open after {self.max_consecutive_timeouts} consecutive timeouts "
                        f"(event dropped)"
                    )
                    if not circuit_err_logged:
                        self.errors.append({"item": label, "reason": "circuit_open", "error": err_msg})
                        circuit_err_logged = True
                    results.append((label, False, None, err_msg))
                    continue

                if worker is None:
                    worker = _MirrorWorker()

                box: Dict[str, Any] = {"done": False, "ok": False, "val": None, "err": None}
                done_ev = threading.Event()
                worker.task_q.put((fn, box, done_ev))
                finished = done_ev.wait(timeout=self.timeout_s)

                if not finished and not box["done"]:
                    # Abandon hung daemon worker cleanly so it exits immediately once fn() returns
                    worker.abandoned.set()
                    self._orphaned_threads.append(worker.thread)
                    worker = None
                    self.timed_out += 1
                    self.failed += 1
                    self.dropped_events += 1
                    self._consecutive_timeouts += 1
                    err_msg = f"mirror call timed out after {self.timeout_s:.2f}s (crash-isolated)"
                    self.errors.append({"item": label, "reason": "timeout", "error": err_msg})
                    results.append((label, False, None, err_msg))
                    if self._consecutive_timeouts >= self.max_consecutive_timeouts:
                        self.circuit_open = True
                        self.circuit_trips += 1
                elif not box["ok"]:
                    self._consecutive_timeouts = 0
                    self.failed += 1
                    err_msg = str(box["err"] or "mirror error")
                    self.errors.append({"item": label, "reason": "exception", "error": err_msg})
                    results.append((label, False, None, err_msg))
                else:
                    self._consecutive_timeouts = 0
                    self.completed += 1
                    results.append((label, True, box["val"], None))
        finally:
            if worker is not None:
                worker.stop(join_timeout=min(0.25, self.timeout_s))
            self._orphaned_threads = [t for t in self._orphaned_threads if t.is_alive()]
        return results

    def stats(self) -> Dict[str, Any]:
        self._orphaned_threads = [t for t in self._orphaned_threads if t.is_alive()]
        return {
            "max_queue": self.max_queue,
            "timeout_s": self.timeout_s,
            "max_consecutive_timeouts": self.max_consecutive_timeouts,
            "completed": self.completed,
            "failed": self.failed,
            "timed_out": self.timed_out,
            "dropped_events": self.dropped_events,
            "circuit_open": self.circuit_open,
            "circuit_trips": self.circuit_trips,
            "active_orphaned_threads": len(self._orphaned_threads),
            "errors": list(self.errors[:20]),
        }


CrashIsolatedMirror = BoundedMirrorQueue


# ------------------------------------------------------------------ SSRF & MLflow CVE Fence (nnharness._net + audit_stack)


def _parse_semver(ver: Optional[str]) -> Optional[Tuple[int, int, int]]:
    if not ver or not isinstance(ver, str):
        return None
    m = re.match(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", ver.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0))


def _validate_remote_uri_ssrf_fallback(uri: str, *, allow_loopback: bool = False) -> Tuple[bool, str]:
    """Canonical pure-stdlib syntactic SSRF validator delegating to `nnharness._net`."""
    return _net_validate_remote_uri_ssrf(uri, allow_loopback=allow_loopback, allow_http=True)


def validate_remote_uri_ssrf(
    uri: str,
    *,
    allow_loopback: bool = False,
    resolve_dns: bool = True,
) -> Tuple[bool, str]:
    """Validate remote tracking URI against IP & DNS-rebinding SSRF (fail-closed).

    1. Runs `nnharness._net.validate_remote_uri_ssrf` (rejects backslashes, userinfo, non-HTTP(S),
       metadata hosts, `.internal`/`.local`, obfuscated IPs, CGNAT, IPv4-mapped/6to4/NAT64/Teredo).
    2. When `resolve_dns=True` (default), resolves all A/AAAA DNS records via
       `nnharness._net.resolve_and_check_host` and fails closed if resolution fails or ANY returned
       IP targets loopback (unless `allow_loopback=True`), RFC1918, link-local, metadata, or CGNAT
       (blocking e.g. `127.0.0.1.nip.io` and DNS-to-private-IP SSRF).
    3. Layers `nnharness.audit_stack.validate_remote_uri_ssrf` for non-loopback targets when available.
    """
    ok_uri, reason_uri = _net_validate_remote_uri_ssrf(uri, allow_loopback=allow_loopback, allow_http=True)
    if not ok_uri:
        return False, reason_uri

    if resolve_dns:
        parsed = urllib.parse.urlparse(str(uri or "").strip())
        scheme = (parsed.scheme or "").lower()
        host = parsed.hostname or ""
        try:
            port = parsed.port or (443 if scheme == "https" else 80)
        except ValueError:
            return False, "URI contains invalid port"
        ok_dns, _ips, reason_dns = _net_resolve_and_check_host(host, port, allow_loopback=allow_loopback)
        if not ok_dns:
            return False, f"DNS SSRF check failed: {reason_dns}"

    if "loopback explicitly allowed" in reason_uri:
        return True, reason_uri
    try:
        from . import audit_stack as _as  # type: ignore
        if hasattr(_as, "validate_remote_uri_ssrf"):
            res = _as.validate_remote_uri_ssrf(uri, allow_loopback=allow_loopback)
            if isinstance(res, tuple) and len(res) == 2 and not bool(res[0]):
                return False, str(res[1])
    except Exception:  # noqa: BLE001
        pass
    return True, reason_uri


def check_mlflow_security(
    tracking_uri: str,
    *,
    server_version: Optional[str] = None,
    ai_gateway_enabled: Optional[bool] = None,
    webhooks_enabled: bool = False,
    allow_loopback: bool = False,
) -> Dict[str, Any]:
    """Fail-closed SSRF + CVE-2026-53995 / CVE-2026-142248 / CVE-2026-64849 / CVE-2026-2652 gate."""
    uri_ok, uri_reason = validate_remote_uri_ssrf(tracking_uri, allow_loopback=allow_loopback)
    if not uri_ok:
        return {
            "ok": False,
            "tracking_uri": tracking_uri,
            "server_version": server_version,
            "ai_gateway_enabled": ai_gateway_enabled,
            "webhooks_enabled": webhooks_enabled,
            "findings": [{
                "rule_id": "MLFLOW_SSRF_BLOCKED",
                "severity": "critical",
                "message": uri_reason,
            }],
            "error": f"MLFLOW_SSRF_BLOCKED: {uri_reason}",
        }
    try:
        from . import audit_stack as _as  # type: ignore
        if hasattr(_as, "audit_mlflow_target"):
            res = _as.audit_mlflow_target(
                tracking_uri,
                server_version=server_version,
                ai_gateway_enabled=ai_gateway_enabled,
                webhooks_enabled=webhooks_enabled,
                allow_loopback=allow_loopback,
            )
            if isinstance(res, dict) and "ok" in res:
                out = dict(res)
                if not out.get("ok") and not out.get("error"):
                    f_list = [f for f in (out.get("findings") or []) if isinstance(f, dict)]
                    if f_list:
                        out["error"] = "; ".join(
                            f"{f.get('rule_id', 'BLOCKED')}: {f.get('message') or f.get('summary') or f.get('title') or ''}".strip(": ")
                            for f in f_list
                        )
                    elif out.get("ssrf_reason"):
                        out["error"] = str(out["ssrf_reason"])
                    else:
                        out["error"] = "MLflow target blocked by audit_stack"
                return out
    except Exception:  # noqa: BLE001
        pass

    findings: List[Dict[str, Any]] = []

    sv = _parse_semver(server_version)
    if sv is not None and sv < (3, 18, 0):
        findings.append({
            "rule_id": "CVE-2026-53995",
            "severity": "critical",
            "message": f"MLflow {server_version} < 3.18.0 is vulnerable to CVE-2026-53995 (FileStore path traversal) and CVE-2026-2652 (auth bypass)",
        })

    if ai_gateway_enabled is True and (sv is None or sv <= (3, 18, 0)):
        findings.append({
            "rule_id": "CVE-2026-142248",
            "severity": "critical",
            "message": "MLflow AI Gateway / LiteLLM proxy is enabled (CVE-2026-142248 SSRF); disable AI Gateway before mirroring",
        })

    if webhooks_enabled is True and (sv is None or sv <= (3, 18, 0)):
        findings.append({
            "rule_id": "CVE-2026-64849",
            "severity": "high",
            "message": "MLflow webhooks enabled on <= 3.18.0 (CVE-2026-64849 SSRF)",
        })

    return {
        "ok": len(findings) == 0,
        "tracking_uri": tracking_uri,
        "server_version": server_version,
        "ai_gateway_enabled": ai_gateway_enabled,
        "webhooks_enabled": webhooks_enabled,
        "findings": findings,
        "error": "; ".join(f"{f['rule_id']}: {f['message']}" for f in findings) if findings else None,
    }


def _read_integrity_chain_tip(root: Optional[Path]) -> str:
    if root is None:
        return ""
    p = Path(root).resolve() / ".claude" / "state" / "integrity.jsonl"
    if not p.is_file():
        return ""
    tip = ""
    try:
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                row = json.loads(s)
                if isinstance(row, dict) and isinstance(row.get("hash"), str):
                    tip = row["hash"]
            except ValueError:
                pass
    except OSError:
        return ""
    return tip


def _has_ed25519_sig(root: Optional[Path], run_id: str) -> bool:
    if root is None:
        return False
    rp = Path(root).resolve()
    cfg = _read_json(rp / ".claude" / "nn-training.json")
    rdir = rp / str(cfg.get("runs_dir") or "runs") / run_id
    return (rdir / "attestation.json.sig").is_file() or (rp / "attestation.json.sig").is_file()


def _mlflow_auth_headers() -> Dict[str, str]:
    """Build optional MLflow Authorization header from env vars (stripped on cross-origin redirects by _net)."""
    token = os.environ.get("MLFLOW_TRACKING_TOKEN")
    if token:
        tok_s = token.strip()
        if tok_s and not any(c in tok_s for c in ("\r", "\n", "\x00")):
            return {"Authorization": f"Bearer {tok_s}"}
    user = os.environ.get("MLFLOW_TRACKING_USERNAME")
    pwd = os.environ.get("MLFLOW_TRACKING_PASSWORD")
    if user is not None and pwd is not None:
        raw = f"{user}:{pwd}".encode("utf-8")
        b64 = base64.b64encode(raw).decode("ascii")
        return {"Authorization": f"Basic {b64}"}
    return {}


def _make_stdlib_http_transport(
    *,
    allow_loopback: bool,
    timeout_s: float,
    max_bytes: int = MAX_HTTP_RESPONSE_BYTES,
    allow_http: bool = True,
) -> Callable[[str, str, Optional[Dict[str, Any]]], Dict[str, Any]]:
    """Build an IP-pinned, DNS-SSRF-hardened, redirect-revalidating, 4 MiB-capped HTTP(S) transport."""
    cap_bytes = max(1, int(max_bytes))

    def _transport(method: str, url: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers: Dict[str, str] = {"Accept": "application/json"}
        headers.update(_mlflow_auth_headers())
        if data is not None:
            headers["Content-Type"] = "application/json"
        res = _net_safe_http_fetch(
            url,
            method=method.upper(),
            headers=headers,
            body=data,
            timeout_s=timeout_s,
            max_bytes=cap_bytes,
            max_redirects=5,
            allow_loopback=allow_loopback,
            allow_http=allow_http,
            max_retries=0,
        )
        if not res.get("ok"):
            err = str(res.get("error") or f"HTTP {res.get('status', 0)}")
            if "SSRF" in err or "max_bytes" in err:
                raise ValueError(err)
            raise RuntimeError(err)
        raw_bytes = res.get("body") or b""
        if len(raw_bytes) > cap_bytes:
            raise ValueError(f"response body exceeded max_bytes ({cap_bytes} bytes)")
        raw = raw_bytes.decode("utf-8", errors="replace")
        if not raw.strip():
            return {}
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {"raw": obj}
        except ValueError:
            return {"raw": raw}

    return _transport


# ------------------------------------------------------------------ Trackio 0.46+ & Hardened MLflow 3.18+ Mirrors


def push_to_trackio(
    db_path: Path,
    project: str,
    *,
    run_ids: Optional[List[str]] = None,
    space_id: Optional[str] = None,
    force: bool = False,
    handle_sigterm: bool = True,
    timeout_s: float = 30.0,
    max_queue: int = 1000,
) -> Dict[str, Any]:
    """Optionally push synced runs from WAL SQLite to Trackio (lazy import + TRACKIO_HANDLE_SIGTERM=1)."""
    if handle_sigterm:
        os.environ.setdefault("TRACKIO_HANDLE_SIGTERM", "1")
    try:
        trackio = importlib.import_module("trackio")
    except ImportError:
        return {
            "ok": False,
            "pushed": 0,
            "skipped": 0,
            "dropped_events": 0,
            "project": project,
            "space_id": space_id,
            "handle_sigterm": bool(handle_sigterm),
            "error": (
                "optional package 'trackio' is not installed; install it inside an isolated uv environment "
                "(e.g. `uv run --with trackio python tools/sync_trackio.py --root . --db runs/metrics.sqlite "
                f"--push-trackio --project {project}`)"
            ),
        }

    space_key = str(space_id or "").strip()
    conn = connect_db(Path(db_path))
    conn.row_factory = sqlite3.Row
    pushed_runs: List[str] = []
    skipped_runs: List[str] = []
    logged_steps = 0
    queue = BoundedMirrorQueue(max_queue=max_queue, timeout_s=timeout_s)
    try:
        init_db(conn, db_path=Path(db_path))
        if run_ids:
            placeholders = ",".join("?" for _ in run_ids)
            runs = conn.execute(
                f"SELECT * FROM runs WHERE run_id IN ({placeholders}) ORDER BY run_id",  # noqa: S608  # placeholders are static '?' markers
                run_ids,
            ).fetchall()
        else:
            runs = conn.execute("SELECT * FROM runs ORDER BY run_id").fetchall()

        pending: List[Tuple[sqlite3.Row, List[sqlite3.Row], str]] = []
        for r in runs:
            rid = r["run_id"]
            step_rows = conn.execute(
                "SELECT step, metrics_json FROM metric_steps WHERE run_id = ? ORDER BY step ASC",
                (rid,),
            ).fetchall()
            fp = _run_push_fingerprint(r, step_rows)
            if not force:
                prev = conn.execute(
                    "SELECT content_hash FROM pushed_runs WHERE run_id = ? AND project = ? AND space_id = ?",
                    (rid, project, space_key),
                ).fetchone()
                if prev is not None and prev["content_hash"] == fp:
                    skipped_runs.append(rid)
                    continue
            pending.append((r, step_rows, fp))

        for r, step_rows, _fp in pending:
            rid = r["run_id"]

            def _push_one(
                _r: sqlite3.Row = r,
                _steps: List[sqlite3.Row] = step_rows,
                _rid: str = rid,
            ) -> int:
                cfg: Dict[str, Any] = {
                    "run_id": _rid,
                    "state": _r["state"],
                    "seed": _r["seed"],
                    "source_hash": _r["source_hash"],
                    "frozen_hash": _r["frozen_hash"],
                    "independently_scored": bool(_r["independently_scored"]),
                }
                if _r["checkpoint_sha256"]:
                    cfg["checkpoint_sha256"] = _r["checkpoint_sha256"]
                init_kwargs: Dict[str, Any] = {"project": project, "name": _r["name"] or _rid, "config": cfg}
                if space_key:
                    init_kwargs["space_id"] = space_key
                trackio.init(**init_kwargs)
                steps_sent = 0
                try:
                    for sr in _steps:
                        payload = json.loads(sr["metrics_json"])
                        numeric = {k: float(v) for k, v in payload.items() if _is_finite_num(v)}
                        if numeric:
                            numeric["step"] = int(sr["step"])
                            trackio.log(numeric)
                            steps_sent += 1
                    if _r["verified_score"] is not None:
                        mkey = f"verified/{_r['metric_name'] or 'score'}"
                        trackio.log({mkey: float(_r["verified_score"])})
                finally:
                    trackio.finish()
                return steps_sent

            queue.enqueue(rid, _push_one)

        fp_by_rid = {r["run_id"]: fp for r, _, fp in pending}
        for rid, ok, val, _err in queue.drain():
            if ok:
                logged_steps += int(val or 0)
                with conn:
                    conn.execute(
                        """
                        INSERT INTO pushed_runs (run_id, project, space_id, content_hash, pushed_ts)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(run_id, project, space_id) DO UPDATE SET
                            content_hash = excluded.content_hash,
                            pushed_ts = excluded.pushed_ts
                        """,
                        (rid, project, space_key, fp_by_rid[rid], round(time.time(), 3)),
                    )
                pushed_runs.append(rid)
    finally:
        conn.close()

    qstats = queue.stats()
    return {
        "ok": qstats["failed"] == 0 and qstats["dropped_events"] == 0,
        "project": project,
        "space_id": space_key or None,
        "handle_sigterm": bool(handle_sigterm),
        "pushed": len(pushed_runs),
        "skipped": len(skipped_runs),
        "failed": qstats["failed"],
        "timed_out": qstats["timed_out"],
        "dropped_events": qstats["dropped_events"],
        "circuit_open": qstats["circuit_open"],
        "errors": qstats["errors"],
        "run_ids": pushed_runs,
        "skipped_run_ids": skipped_runs,
        "logged_steps": logged_steps,
    }


def _invoke_mirror_plugin(
    plugin_obj: Any,
    root: Path,
    db_path: Path,
    run_ids: List[str],
    config: Dict[str, Any],
) -> Any:
    """Resolve and invoke a verified `nnharness.mirrors` plugin callable/object safely."""
    target = plugin_obj
    if isinstance(target, type):
        target = target()
    if not callable(target):
        for meth in ("push", "sync", "mirror", "export"):
            fn = getattr(target, meth, None)
            if callable(fn):
                target = fn
                break
    if not callable(target):
        raise TypeError(f"Mirror plugin object {type(plugin_obj).__name__!r} is not callable and has no push/sync method")

    try:
        sig = inspect.signature(target)
        params = list(sig.parameters.values())
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        has_varpos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        pos_params = [
            p for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
    except (TypeError, ValueError):
        return target(root, db_path, run_ids=run_ids, config=config)

    avail: Dict[str, Any] = {
        "root": root,
        "db_path": db_path,
        "db": db_path,
        "run_ids": run_ids,
        "config": config,
        "context": {"root": root, "db_path": db_path, "run_ids": run_ids, "config": config},
        "payload": {"root": root, "db_path": db_path, "run_ids": run_ids, "config": config},
    }
    if has_varpos and has_varkw and not pos_params:
        return target(root, db_path, run_ids=run_ids, config=config)

    pos_only = [p for p in params if p.kind == inspect.Parameter.POSITIONAL_ONLY]
    pos_or_kw = [p for p in params if p.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD]
    kw_only = [p for p in params if p.kind == inspect.Parameter.KEYWORD_ONLY]
    fallback_pos = [root, db_path, run_ids, config]

    args_out: List[Any] = []
    kwargs_out: Dict[str, Any] = {}
    used_names: Set[str] = set()
    fb_idx = 0

    for p in pos_only:
        if p.name in avail:
            args_out.append(avail[p.name])
            used_names.add(p.name)
        elif fb_idx < len(fallback_pos):
            args_out.append(fallback_pos[fb_idx])
            fb_idx += 1

    # Check if any POSITIONAL_OR_KEYWORD param has an unknown name (must bind positionally up to that point)
    last_unknown_idx = -1
    for i, p in enumerate(pos_or_kw):
        if p.name not in avail and p.default is inspect.Parameter.empty:
            last_unknown_idx = i

    for i, p in enumerate(pos_or_kw):
        if i <= last_unknown_idx:
            if p.name in avail:
                args_out.append(avail[p.name])
                used_names.add(p.name)
            elif len(pos_or_kw) == 1 and not pos_only:
                args_out.append(avail["context"])
            elif fb_idx < len(fallback_pos):
                args_out.append(fallback_pos[fb_idx])
                fb_idx += 1
        else:
            if p.name in avail:
                kwargs_out[p.name] = avail[p.name]
                used_names.add(p.name)

    for p in kw_only:
        if p.name in avail:
            kwargs_out[p.name] = avail[p.name]
            used_names.add(p.name)

    if has_varkw:
        for k in ("root", "db_path", "run_ids", "config"):
            if k not in used_names and k not in kwargs_out:
                # Avoid passing root/db_path twice if already passed positionally via fallback
                if k == "root" and len(args_out) >= 1 and args_out[0] is root:
                    continue
                if k == "db_path" and len(args_out) >= 2 and args_out[1] is db_path:
                    continue
                kwargs_out[k] = avail[k]

    return target(*args_out, **kwargs_out)


def push_via_plugin(
    root: Path,
    plugin_name: str,
    db_path: Path,
    *,
    run_ids: Optional[List[str]] = None,
    config: Optional[Dict[str, Any]] = None,
    timeout_s: float = 10.0,
    max_queue: int = 1000,
    entry_points_override: Optional[Dict[str, Sequence[Any]]] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Dispatch synced runs to a SHA-256 allowlisted `nnharness.mirrors` plugin (fail-closed & crash-isolated).

    Raises `PluginSecurityError` fail-closed before executing any code if `plugin_name` is
    not allowlisted in `.claude/nn-training.json['allowed_plugins']`, resides inside the
    workspace, or fails SHA-256 digest verification.
    """
    from .plugins import load_plugin

    root_p = Path(root).resolve()
    db_p = Path(db_path)
    if not db_p.is_absolute():
        db_p = (root_p / db_p).resolve()

    plugin_obj = load_plugin(
        root_p,
        "nnharness.mirrors",
        plugin_name,
        entry_points_override=entry_points_override,
        search_paths=search_paths,
    )

    eff_rids = list(run_ids or [])
    eff_cfg = dict(config or {})
    q = BoundedMirrorQueue(max_queue=max_queue, timeout_s=timeout_s)
    q.enqueue(
        f"mirror_plugin:{plugin_name}",
        lambda: _invoke_mirror_plugin(plugin_obj, root_p, db_p, eff_rids, eff_cfg),
    )
    drained = q.drain()
    qstats = q.stats()
    if not drained or not drained[0][1]:
        err_msg = (drained[0][3] if drained else None) or (qstats["errors"][0]["error"] if qstats["errors"] else "mirror plugin failed")
        return {
            "ok": False,
            "blocked": False,
            "plugin": plugin_name,
            "group": "nnharness.mirrors",
            "db": str(db_p),
            "run_ids": eff_rids,
            "result": None,
            "timed_out": qstats["timed_out"],
            "dropped_events": qstats["dropped_events"],
            "errors": qstats["errors"],
            "error": err_msg,
        }

    plugin_res = drained[0][2]
    res_ok = bool(plugin_res.get("ok", True)) if isinstance(plugin_res, dict) else True
    return {
        "ok": res_ok,
        "blocked": False,
        "plugin": plugin_name,
        "group": "nnharness.mirrors",
        "db": str(db_p),
        "run_ids": eff_rids,
        "result": plugin_res,
        "timed_out": qstats["timed_out"],
        "dropped_events": qstats["dropped_events"],
        "errors": qstats["errors"],
        "error": plugin_res.get("error") if isinstance(plugin_res, dict) and not res_ok else None,
    }


def push_to_mlflow(
    db_path: Path,
    tracking_uri: str,
    *,
    experiment: str = "nn-training-harness",
    run_ids: Optional[List[str]] = None,
    allow_loopback: bool = False,
    server_version: Optional[str] = None,
    ai_gateway_enabled: Optional[bool] = None,
    webhooks_enabled: bool = False,
    timeout_s: float = 5.0,
    max_queue: int = 1000,
    force: bool = False,
    root: Optional[Path] = None,
    transport_fn: Optional[Callable[[str, str, Optional[Dict[str, Any]]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Unidirectional, crash-isolated, CVE/SSRF-fenced MLflow 3.18+ REST mirror."""
    sec = check_mlflow_security(
        tracking_uri,
        server_version=server_version,
        ai_gateway_enabled=ai_gateway_enabled,
        webhooks_enabled=webhooks_enabled,
        allow_loopback=allow_loopback,
    )
    if not sec.get("ok"):
        return {
            "ok": False,
            "blocked": True,
            "tracking_uri": tracking_uri,
            "experiment": experiment,
            "pushed": 0,
            "skipped": 0,
            "failed": 0,
            "timed_out": 0,
            "dropped_events": 0,
            "security": sec,
            "error": sec.get("error") or "MLflow target blocked by security/CVE gate",
        }

    base_uri = str(tracking_uri).rstrip("/")
    transport = transport_fn or _make_stdlib_http_transport(allow_loopback=allow_loopback, timeout_s=timeout_s)
    queue = BoundedMirrorQueue(max_queue=max_queue, timeout_s=timeout_s)

    chain_tip = _read_integrity_chain_tip(root)
    data_manifest_cache = _read_json(Path(root).resolve() / "experiments" / "data_manifest.json") if root is not None else {}
    conn = connect_db(Path(db_path))
    conn.row_factory = sqlite3.Row
    pushed_runs: List[str] = []
    skipped_runs: List[str] = []
    logged_metrics = 0
    dataset_identities: Dict[str, Dict[str, Any]] = {}

    try:
        init_db(conn, db_path=Path(db_path))
        if run_ids:
            placeholders = ",".join("?" for _ in run_ids)
            runs = conn.execute(
                f"SELECT * FROM runs WHERE run_id IN ({placeholders}) ORDER BY run_id",  # noqa: S608  # placeholders are static '?' markers
                run_ids,
            ).fetchall()
        else:
            runs = conn.execute("SELECT * FROM runs ORDER BY run_id").fetchall()

        pending: List[Tuple[sqlite3.Row, List[sqlite3.Row], str, Optional[str], Optional[str]]] = []
        for r in runs:
            rid = r["run_id"]
            step_rows = conn.execute(
                "SELECT step, ts, metrics_json FROM metric_steps WHERE run_id = ? ORDER BY step ASC",
                (rid,),
            ).fetchall()
            ds_name, ds_digest = _extract_metric_dataset_identity(r, root, data_manifest_cache=data_manifest_cache)
            fp = _run_push_fingerprint(r, step_rows, dataset_name=ds_name, dataset_digest=ds_digest)
            if not force:
                prev = conn.execute(
                    """
                    SELECT content_hash FROM mirror_pushed_runs
                    WHERE run_id = ? AND mirror_type = 'mlflow' AND target = ? AND experiment = ?
                    """,
                    (rid, base_uri, experiment),
                ).fetchone()
                if prev is not None and prev["content_hash"] == fp:
                    skipped_runs.append(rid)
                    continue
            pending.append((r, step_rows, fp, ds_name, ds_digest))

        if not pending:
            return {
                "ok": True,
                "blocked": False,
                "tracking_uri": base_uri,
                "experiment": experiment,
                "pushed": 0,
                "skipped": len(skipped_runs),
                "failed": 0,
                "timed_out": 0,
                "dropped_events": 0,
                "logged_metrics": 0,
                "run_ids": [],
                "skipped_run_ids": skipped_runs,
                "dataset_identities": dataset_identities,
                "security": sec,
            }

        # Resolve/create experiment inside crash-isolated queue (single call)
        exp_holder: Dict[str, str] = {"id": "0"}
        exp_q = BoundedMirrorQueue(max_queue=1, timeout_s=timeout_s)

        def _ensure_experiment() -> str:
            try:
                res_get = transport(
                    "POST",
                    f"{base_uri}/api/2.0/mlflow/experiments/get-by-name",
                    {"experiment_name": experiment},
                )
                if isinstance(res_get, dict):
                    exp_obj = res_get.get("experiment")
                    if isinstance(exp_obj, dict) and exp_obj.get("experiment_id"):
                        return str(exp_obj["experiment_id"])
            except RuntimeError as exc:
                low = str(exc).lower()
                if "404" not in low and "resource_does_not_exist" not in low:
                    raise
            res_create = transport(
                "POST",
                f"{base_uri}/api/2.0/mlflow/experiments/create",
                {"name": experiment},
            )
            if isinstance(res_create, dict) and res_create.get("experiment_id"):
                return str(res_create["experiment_id"])
            return "0"

        exp_q.enqueue("ensure_experiment", _ensure_experiment)
        exp_res = exp_q.drain()
        if not exp_res or not exp_res[0][1]:
            estats = exp_q.stats()
            return {
                "ok": False,
                "blocked": False,
                "tracking_uri": base_uri,
                "experiment": experiment,
                "pushed": 0,
                "skipped": len(skipped_runs),
                "failed": max(1, estats["failed"]),
                "timed_out": estats["timed_out"],
                "dropped_events": estats["dropped_events"] + len(pending),
                "errors": estats["errors"],
                "run_ids": [],
                "skipped_run_ids": skipped_runs,
                "dataset_identities": dataset_identities,
                "security": sec,
                "error": estats["errors"][0]["error"] if estats["errors"] else "MLflow experiment init failed",
            }
        exp_holder["id"] = str(exp_res[0][2] or "0")

        for r, step_rows, _fp, ds_name, ds_digest in pending:
            rid = r["run_id"]
            ed25519_signed = _has_ed25519_sig(root, rid)
            has_ds_id = bool(ds_name or ds_digest)
            logged_model_id = (
                _logged_model_id_for_run(rid, r["checkpoint_sha256"], ds_name, ds_digest)
                if has_ds_id
                else None
            )
            if has_ds_id:
                dataset_identities[rid] = {
                    "dataset_name": ds_name,
                    "dataset_digest": ds_digest,
                    "dataset_identity": f"{ds_name}@{ds_digest}" if (ds_name and ds_digest) else (ds_digest or ds_name),
                    "logged_model_id": logged_model_id,
                    "checkpoint_sha256": r["checkpoint_sha256"],
                }

            def _push_run(
                _r: sqlite3.Row = r,
                _steps: List[sqlite3.Row] = step_rows,
                _rid: str = rid,
                _signed: bool = ed25519_signed,
                _ds_name: Optional[str] = ds_name,
                _ds_digest: Optional[str] = ds_digest,
                _model_id: Optional[str] = logged_model_id,
            ) -> Tuple[str, int]:
                tags = [
                    {"key": "nnharness.authoritative", "value": "local"},
                    {"key": "nnharness.run_id", "value": _rid},
                    {"key": "nnharness.state", "value": str(_r["state"] or "unknown")},
                    {"key": "nnharness.independently_scored", "value": "true" if _r["independently_scored"] else "false"},
                    {"key": "nnharness.ed25519_signed", "value": "true" if _signed else "false"},
                ]
                if _r["verified_score"] is not None:
                    tags.append({"key": "nnharness.verified_score", "value": str(_r["verified_score"])})
                if _r["checkpoint_sha256"]:
                    tags.append({"key": "nnharness.checkpoint_sha256", "value": str(_r["checkpoint_sha256"])})
                if chain_tip:
                    tags.append({"key": "nnharness.integrity_chain_tip", "value": chain_tip})
                if _r["source_hash"]:
                    tags.append({"key": "nnharness.source_hash", "value": str(_r["source_hash"])})
                if _r["frozen_hash"]:
                    tags.append({"key": "nnharness.frozen_hash", "value": str(_r["frozen_hash"])})
                # MLflow 3.17 metric dataset identity + logged model metadata context
                if _ds_name:
                    tags.append({"key": "mlflow.dataset.name", "value": _ds_name})
                    tags.append({"key": "nnharness.dataset_name", "value": _ds_name})
                    tags.append({"key": "mlflow.logged_model.dataset_name", "value": _ds_name})
                if _ds_digest:
                    tags.append({"key": "mlflow.dataset.digest", "value": _ds_digest})
                    tags.append({"key": "nnharness.dataset_digest", "value": _ds_digest})
                    tags.append({"key": "mlflow.logged_model.dataset_digest", "value": _ds_digest})
                if _ds_name and _ds_digest:
                    tags.append({"key": "nnharness.dataset_identity", "value": f"{_ds_name}@{_ds_digest}"})
                if _model_id:
                    tags.append({"key": "nnharness.logged_model_id", "value": _model_id})
                    if _r["checkpoint_sha256"]:
                        tags.append({"key": "mlflow.logged_model.checkpoint_sha256", "value": str(_r["checkpoint_sha256"])})

                created = transport(
                    "POST",
                    f"{base_uri}/api/2.0/mlflow/runs/create",
                    {
                        "experiment_id": exp_holder["id"],
                        "run_name": str(_r["name"] or _rid),
                        "start_time": int((_r["created_ts"] or time.time()) * 1000),
                        "tags": tags,
                    },
                )
                remote_id = _rid
                if isinstance(created, dict):
                    run_obj = created.get("run")
                    if isinstance(run_obj, dict) and isinstance(run_obj.get("info"), dict) and run_obj["info"].get("run_id"):
                        remote_id = str(run_obj["info"]["run_id"])
                    elif created.get("run_id"):
                        remote_id = str(created["run_id"])

                def _attach_ds_ctx(entry: Dict[str, Any]) -> Dict[str, Any]:
                    if _ds_name:
                        entry["dataset_name"] = _ds_name
                    if _ds_digest:
                        entry["dataset_digest"] = _ds_digest
                    if _model_id:
                        entry["model_id"] = _model_id
                    return entry

                metrics_batch: List[Dict[str, Any]] = []
                now_ms = int(time.time() * 1000)
                for sr in _steps:
                    ts_ms = int(float(sr["ts"]) * 1000) if _is_finite_num(sr["ts"]) else now_ms
                    payload = json.loads(sr["metrics_json"])
                    for k, v in payload.items():
                        if _is_finite_num(v):
                            metrics_batch.append(_attach_ds_ctx({
                                "key": str(k),
                                "value": float(v),
                                "timestamp": ts_ms,
                                "step": int(sr["step"]),
                            }))
                if _r["verified_score"] is not None:
                    metrics_batch.append(_attach_ds_ctx({
                        "key": f"verified/{_r['metric_name'] or 'score'}",
                        "value": float(_r["verified_score"]),
                        "timestamp": now_ms,
                        "step": int(_steps[-1]["step"]) if _steps else 0,
                    }))

                if metrics_batch:
                    for offset in range(0, len(metrics_batch), _MLFLOW_LOG_BATCH_LIMIT):
                        chunk = metrics_batch[offset:offset + _MLFLOW_LOG_BATCH_LIMIT]
                        transport(
                            "POST",
                            f"{base_uri}/api/2.0/mlflow/runs/log-batch",
                            {
                                "run_id": remote_id,
                                "metrics": chunk,
                                "tags": tags if offset == 0 else [],
                            },
                        )
                elif tags:
                    transport(
                        "POST",
                        f"{base_uri}/api/2.0/mlflow/runs/log-batch",
                        {
                            "run_id": remote_id,
                            "metrics": [],
                            "tags": tags,
                        },
                    )
                return remote_id, len(metrics_batch)

            queue.enqueue(rid, _push_run)

        fp_by_rid = {r["run_id"]: fp for r, _, fp, _, _ in pending}
        for rid, ok, val, _err in queue.drain():
            if ok:
                remote_id, m_cnt = val if isinstance(val, tuple) else (rid, 0)
                logged_metrics += int(m_cnt)
                with conn:
                    conn.execute(
                        """
                        INSERT INTO mirror_pushed_runs (
                            run_id, mirror_type, target, experiment, remote_run_id, content_hash, pushed_ts
                        ) VALUES (?, 'mlflow', ?, ?, ?, ?, ?)
                        ON CONFLICT(run_id, mirror_type, target, experiment) DO UPDATE SET
                            remote_run_id = excluded.remote_run_id,
                            content_hash = excluded.content_hash,
                            pushed_ts = excluded.pushed_ts
                        """,
                        (rid, base_uri, experiment, str(remote_id), fp_by_rid[rid], round(time.time(), 3)),
                    )
                pushed_runs.append(rid)
    finally:
        conn.close()

    qstats = queue.stats()
    return {
        "ok": qstats["failed"] == 0 and qstats["dropped_events"] == 0,
        "blocked": False,
        "tracking_uri": base_uri,
        "experiment": experiment,
        "pushed": len(pushed_runs),
        "skipped": len(skipped_runs),
        "failed": qstats["failed"],
        "timed_out": qstats["timed_out"],
        "dropped_events": qstats["dropped_events"],
        "circuit_open": qstats["circuit_open"],
        "errors": qstats["errors"],
        "logged_metrics": logged_metrics,
        "run_ids": pushed_runs,
        "skipped_run_ids": skipped_runs,
        "dataset_identities": dataset_identities,
        "security": sec,
    }


# ------------------------------------------------------------------ Split-Brain Drift Audit (--audit-drift)


def _normalize_remote_run_record(item: Dict[str, Any], fallback_rid: Optional[str] = None) -> Dict[str, Any]:
    """Accept either flat mirror dicts or raw MLflow REST run objects (`info` + `data.tags`/`metrics`)."""
    tags: Dict[str, str] = {}
    metrics: Dict[str, float] = {}

    raw_tags = item.get("tags")
    if isinstance(raw_tags, dict):
        for k, v in raw_tags.items():
            tags[str(k)] = str(v)
    elif isinstance(raw_tags, list):
        for t in raw_tags:
            if isinstance(t, dict) and t.get("key") is not None:
                tags[str(t["key"])] = str(t.get("value", ""))

    _data_obj = item.get("data")
    data_obj: Dict[str, Any] = _data_obj if isinstance(_data_obj, dict) else {}
    if isinstance(data_obj.get("tags"), list):
        for t in data_obj["tags"]:
            if isinstance(t, dict) and t.get("key") is not None:
                tags[str(t["key"])] = str(t.get("value", ""))
    elif isinstance(data_obj.get("tags"), dict):
        for k, v in data_obj["tags"].items():
            tags[str(k)] = str(v)

    if isinstance(data_obj.get("metrics"), list):
        for m in data_obj["metrics"]:
            if isinstance(m, dict) and m.get("key") is not None and _is_finite_num(m.get("value")):
                metrics[str(m["key"])] = float(m["value"])
    elif isinstance(data_obj.get("metrics"), dict):
        for k, v in data_obj["metrics"].items():
            if _is_finite_num(v):
                metrics[str(k)] = float(v)

    _info_obj = item.get("info")
    info_obj: Dict[str, Any] = _info_obj if isinstance(_info_obj, dict) else {}
    rid = (
        tags.get("nnharness.run_id")
        or item.get("run_id")
        or info_obj.get("run_name")
        or info_obj.get("run_id")
        or fallback_rid
        or ""
    )

    remote_score: Optional[float] = None
    if _is_finite_num(item.get("verified_score")):
        remote_score = float(item["verified_score"])
    elif _is_finite_num(item.get("score")):
        remote_score = float(item["score"])
    elif "nnharness.verified_score" in tags:
        try:
            v = float(tags["nnharness.verified_score"])
            if math.isfinite(v):
                remote_score = v
        except ValueError:
            pass
    if remote_score is None:
        for mk, mv in metrics.items():
            if mk.startswith("verified/"):
                remote_score = mv
                break

    remote_status = (
        item.get("status")
        or item.get("state")
        or info_obj.get("status")
        or tags.get("nnharness.state")
    )
    return {
        "run_id": str(rid),
        "verified_score": remote_score,
        "status": str(remote_status).strip().lower() if remote_status is not None else None,
        "checkpoint_sha256": item.get("checkpoint_sha256") or tags.get("nnharness.checkpoint_sha256"),
        "integrity_chain_tip": item.get("integrity_chain_tip") or tags.get("nnharness.integrity_chain_tip"),
        "independently_scored": (
            item["independently_scored"]
            if isinstance(item.get("independently_scored"), bool)
            else (tags["nnharness.independently_scored"].lower() == "true" if "nnharness.independently_scored" in tags else None)
        ),
        "tags": tags,
    }


def _status_equivalent(local_state: str, remote_status: str) -> bool:
    ls = str(local_state or "").strip().lower()
    rs = str(remote_status or "").strip().lower()
    if ls == rs:
        return True
    ok_group = {"completed", "scored", "finished", "ok", "keep"}
    fail_group = {"failed", "crashed", "error", "discard", "rejected", "killed", "interrupted", "timeout", "pruned"}
    if ls in ok_group and rs in ok_group:
        return True
    if ls in fail_group and rs in fail_group:
        return True
    return False


def audit_mirror_drift(
    root: Path,
    db_path: Optional[Path],
    remote_runs: Any,
    *,
    write_state: bool = True,
    score_tol: float = 1e-6,
) -> Dict[str, Any]:
    """Compare remote mirror state against authoritative local `nn` ledger (`runs/*/score.json`, `integrity.jsonl`).

    Flags `SPLIT_BRAIN_DRIFT` findings whenever remote UI edits contradict local truth.
    NEVER overwrites local `runs/`, `score.json`, or `integrity.jsonl`.
    """
    root_p = Path(root).resolve()
    rdir = _discover_runs_dir(root_p)
    local_tip = _read_integrity_chain_tip(root_p)

    # Load authoritative local truth from disk first, supplemented by SQLite if present
    local_truth: Dict[str, Dict[str, Any]] = {}
    if rdir.is_dir():
        for d in sorted(p for p in rdir.iterdir() if _is_run_dir(p)):
            row = _extract_run_row(d, 0.0)
            local_truth[row["run_id"]] = row

    if db_path is not None and Path(db_path).is_file():
        conn = connect_db(Path(db_path))
        conn.row_factory = sqlite3.Row
        try:
            init_db(conn, db_path=Path(db_path))
            for r in conn.execute("SELECT * FROM runs").fetchall():
                rid = str(r["run_id"])
                if rid not in local_truth:
                    local_truth[rid] = dict(r)
        finally:
            conn.close()

    norm_remote: List[Dict[str, Any]] = []
    if isinstance(remote_runs, dict):
        if "runs" in remote_runs and isinstance(remote_runs["runs"], list):
            for item in remote_runs["runs"]:
                if isinstance(item, dict):
                    norm_remote.append(_normalize_remote_run_record(item))
        else:
            for k, v in remote_runs.items():
                if isinstance(v, dict):
                    norm_remote.append(_normalize_remote_run_record(v, fallback_rid=str(k)))
    elif isinstance(remote_runs, list):
        for item in remote_runs:
            if isinstance(item, dict):
                norm_remote.append(_normalize_remote_run_record(item))

    findings: List[Dict[str, Any]] = []
    for rem in norm_remote:
        rid = rem["run_id"]
        if not rid:
            continue
        loc = local_truth.get(rid)
        if loc is None:
            findings.append({
                "code": "SPLIT_BRAIN_DRIFT",
                "kind": "phantom_remote_run",
                "severity": "critical",
                "run_id": rid,
                "message": f"Remote mirror lists run '{rid}' which does not exist in authoritative local ledger",
                "local": None,
                "remote": rem,
            })
            continue

        # 1. Verified score contradiction
        loc_score = loc.get("verified_score")
        rem_score = rem.get("verified_score")
        if loc_score is not None and rem_score is not None and _is_finite_num(loc_score) and _is_finite_num(rem_score):
            if abs(float(rem_score) - float(loc_score)) > float(score_tol):
                findings.append({
                    "code": "SPLIT_BRAIN_DRIFT",
                    "kind": "score_mismatch",
                    "severity": "critical",
                    "run_id": rid,
                    "message": (
                        f"Remote mirror score ({rem_score}) contradicts authoritative local score.json ({loc_score}) "
                        f"for run '{rid}'"
                    ),
                    "local_score": float(loc_score),
                    "remote_score": float(rem_score),
                    "delta": round(float(rem_score) - float(loc_score), 8),
                })
        elif not _is_finite_num(loc_score) and rem_score is not None and _is_finite_num(rem_score):
            findings.append({
                "code": "SPLIT_BRAIN_DRIFT",
                "kind": "unverified_remote_score",
                "severity": "critical",
                "run_id": rid,
                "message": f"Remote mirror reports verified_score={rem_score} for locally unscored run '{rid}'",
                "local_score": None,
                "remote_score": float(rem_score),
            })

        # 2. Run status/state contradiction (e.g. UI edited FAILED -> FINISHED or deleted)
        loc_state = str(loc.get("state") or "unknown")
        rem_status = rem.get("status")
        if rem_status and loc_state != "unknown" and not _status_equivalent(loc_state, rem_status):
            findings.append({
                "code": "SPLIT_BRAIN_DRIFT",
                "kind": "status_mismatch",
                "severity": "critical",
                "run_id": rid,
                "message": (
                    f"Remote mirror status '{rem_status}' contradicts authoritative local state '{loc_state}' "
                    f"for run '{rid}'"
                ),
                "local_state": loc_state,
                "remote_status": rem_status,
            })

        # 3. Checkpoint SHA-256 / integrity chain tip / independently_scored tag tamper
        loc_ckpt = loc.get("checkpoint_sha256")
        rem_ckpt = rem.get("checkpoint_sha256")
        if loc_ckpt and rem_ckpt and str(loc_ckpt).lower() != str(rem_ckpt).lower():
            findings.append({
                "code": "SPLIT_BRAIN_DRIFT",
                "kind": "checkpoint_sha_mismatch",
                "severity": "critical",
                "run_id": rid,
                "message": f"Remote checkpoint_sha256 ({str(rem_ckpt)[:12]}) differs from local ({str(loc_ckpt)[:12]}) for '{rid}'",
                "local_checkpoint_sha256": loc_ckpt,
                "remote_checkpoint_sha256": rem_ckpt,
            })

        rem_tip = rem.get("integrity_chain_tip")
        if local_tip and rem_tip and str(local_tip).lower() != str(rem_tip).lower():
            findings.append({
                "code": "SPLIT_BRAIN_DRIFT",
                "kind": "chain_tip_mismatch",
                "severity": "warning",
                "run_id": rid,
                "message": f"Remote integrity_chain_tip ({str(rem_tip)[:12]}) differs from local ledger tip ({local_tip[:12]})",
                "local_chain_tip": local_tip,
                "remote_chain_tip": rem_tip,
            })

        loc_indep = bool(loc.get("independently_scored"))
        if rem.get("independently_scored") is not None and bool(rem["independently_scored"]) != loc_indep:
            findings.append({
                "code": "SPLIT_BRAIN_DRIFT",
                "kind": "independently_scored_mismatch",
                "severity": "critical",
                "run_id": rid,
                "message": (
                    f"Remote independently_scored={rem['independently_scored']} contradicts local={loc_indep} for '{rid}'"
                ),
                "local_independently_scored": loc_indep,
                "remote_independently_scored": bool(rem["independently_scored"]),
            })

    report: Dict[str, Any] = {
        "ok": len(findings) == 0,
        "schema": "nnharness.mirror_drift/v1",
        "authoritative_source": "local_nn_ledger",
        "root": str(root_p),
        "local_runs": len(local_truth),
        "remote_runs_checked": len(norm_remote),
        "has_drift": len(findings) > 0,
        "drift_count": len(findings),
        "findings": findings,
        "checked_at": _iso(),
        "checked_ts": round(time.time(), 3),
    }

    if write_state:
        _atomic_write_json(root_p / MIRROR_DRIFT_REL, report)

    return report


# ------------------------------------------------------------------ OpenTelemetry OTLP/HTTP JSON Export (Opp #31)


def _otlp_hex_id(seed: str, length: int) -> str:
    """Return a deterministic non-all-zero lowercase hex ID of `length` chars for OTLP traceId/spanId."""
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:length]
    if set(digest) == {"0"}:
        return "1" + digest[1:]
    return digest


def _otlp_time_ns(ts_s: Optional[float], fallback_s: float) -> str:
    """Encode Unix timestamp in seconds as an OTLP Proto3 JSON fixed64 nanosecond string."""
    val = float(ts_s) if (ts_s is not None and _is_finite_num(ts_s)) else float(fallback_s)
    if val < 0.0:
        val = 0.0
    return str(int(round(val * 1_000_000_000)))


_OTLP_SAFE_TOKEN_TELEMETRY_KEYS = frozenset({
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens",
    "gen_ai.token.type",
    "gen_ai.client.token.usage",
})


def _otlp_attr(key: str, val: Any) -> Dict[str, Any]:
    """Encode a key/value attribute in standard OTLP/HTTP JSON KeyValue format, redacting secret keys."""
    ks = str(key)
    if ks not in _OTLP_SAFE_TOKEN_TELEMETRY_KEYS and _SECRET_ENV_RE.search(ks):
        return {"key": ks, "value": {"stringValue": "[REDACTED_SECRET]"}}
    if isinstance(val, bool):
        return {"key": ks, "value": {"boolValue": val}}
    if isinstance(val, int):
        return {"key": ks, "value": {"intValue": str(val)}}
    if _is_finite_num(val):
        return {"key": ks, "value": {"doubleValue": float(val)}}
    return {"key": ks, "value": {"stringValue": str(val)}}


def _otlp_span_status(state: str) -> Dict[str, Any]:
    st = str(state or "").strip().lower()
    if st in {"completed", "scored", "finished", "ok", "keep"}:
        return {"code": 1}
    if st in {"failed", "crashed", "error", "timeout", "killed", "interrupted", "discard", "rejected", "pruned"}:
        return {"code": 2, "message": st}
    return {"code": 0}


def _coerce_nonneg_int(val: Any) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return max(0, val)
    if isinstance(val, float):
        return max(0, int(round(val))) if math.isfinite(val) else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            fv = float(s)
            return max(0, int(round(fv))) if math.isfinite(fv) else None
        except ValueError:
            return None
    return None


def _coerce_finite_num(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    if _is_finite_num(val):
        return float(val)
    if isinstance(val, str):
        try:
            fv = float(val.strip())
            return fv if math.isfinite(fv) else None
        except ValueError:
            return None
    return None


def _extract_genai_context(
    dpath: Path,
    row: Dict[str, Any],
    raw_tags: Dict[str, Any],
    per_step: Dict[int, Dict[str, Any]],
    tel_data: Dict[str, Any],
) -> Dict[str, Any]:
    """Extract CNCF OpenTelemetry GenAI v0.1.0 (2026-11-21) semantic attributes from run artifacts.

    Strictly separates LLM sampling `gen_ai.request.top_k` from retrieval `top_k` (`nn.retrieval.top_k`).
    """
    man = _parse_json_str_dict(row.get("manifest_json"))
    res = _parse_json_str_dict(row.get("result_json"))
    sc = _parse_json_str_dict(row.get("score_json"))
    cfg_run = _read_json(dpath / "config.json")
    rname = str(row.get("name") or row.get("run_id") or dpath.name)

    sources = (raw_tags, man, cfg_run, res, sc, tel_data if isinstance(tel_data, dict) else {})

    def _first_str(keys: Tuple[str, ...]) -> Optional[str]:
        for src in sources:
            if not isinstance(src, dict):
                continue
            for k in keys:
                v = src.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        return None

    system_name = _first_str(("gen_ai.system", "gen_ai_system", "provider", "backend", "framework")) or "nn-training-harness"
    model_name = _first_str(("gen_ai.request.model", "gen_ai_model", "model", "model_name", "arch")) or rname
    default_op = "evaluate" if (str(row.get("state") or "") == "scored" and not per_step) else "train"
    op_name = _first_str(("gen_ai.operation.name", "gen_ai_operation", "operation", "task_type")) or default_op

    # Token usage extraction (input / output)
    def _find_token_count(containers: Sequence[Any], keys: Tuple[str, ...]) -> Optional[int]:
        for cont in containers:
            if not isinstance(cont, dict):
                continue
            for k in keys:
                if k in cont:
                    iv = _coerce_nonneg_int(cont.get(k))
                    if iv is not None:
                        return iv
        return None

    usage_blocks: List[Any] = [
        res.get("token_usage"),
        res.get("usage"),
        man.get("token_usage"),
        man.get("usage"),
        sc.get("token_usage"),
        sc.get("usage"),
        tel_data.get("token_usage") if isinstance(tel_data, dict) else None,
        tel_data.get("usage") if isinstance(tel_data, dict) else None,
        res,
        tel_data,
        sc,
        man,
        raw_tags,
    ]
    in_keys = ("gen_ai.usage.input_tokens", "input_tokens", "prompt_tokens", "total_input_tokens")
    out_keys = ("gen_ai.usage.output_tokens", "output_tokens", "completion_tokens", "total_output_tokens")
    in_tokens = _find_token_count(usage_blocks, in_keys)
    out_tokens = _find_token_count(usage_blocks, out_keys)

    if per_step and (in_tokens is None or out_tokens is None):
        last_step_vals = per_step[max(per_step.keys())].get("values") or {}
        if in_tokens is None:
            in_tokens = _find_token_count([last_step_vals], in_keys + ("tokens", "total_tokens"))
        if out_tokens is None:
            out_tokens = _find_token_count([last_step_vals], out_keys)

    eval_in_tokens = _find_token_count([sc.get("token_usage"), sc.get("usage"), sc], in_keys)
    eval_out_tokens = _find_token_count([sc.get("token_usage"), sc.get("usage"), sc], out_keys)

    # Strictly distinguish sampling `gen_ai.request.top_k` from RAG/retrieval `top_k`!
    request_top_k: Optional[float] = None
    retrieval_top_k: Optional[float] = None

    for src in sources:
        if not isinstance(src, dict):
            continue
        # 1. Explicit retrieval top_k (nested or flat) -> NEVER mapped into gen_ai.request.top_k
        if retrieval_top_k is None:
            ret_blk = src.get("retrieval")
            if isinstance(ret_blk, dict):
                v = _coerce_finite_num(ret_blk.get("top_k"))
                if v is not None:
                    retrieval_top_k = v
            if retrieval_top_k is None:
                for rk in ("retrieval_top_k", "rag_top_k", "retrieval.top_k", "nn.retrieval.top_k", "gen_ai.retrieval.top_k"):
                    if rk in src:
                        v = _coerce_finite_num(src.get(rk))
                        if v is not None:
                            retrieval_top_k = v
                            break
        # 2. Explicit sampling/request top_k -> gen_ai.request.top_k
        if request_top_k is None:
            for sk in ("gen_ai.request.top_k", "request_top_k", "sampling_top_k", "decode_top_k"):
                if sk in src:
                    v = _coerce_finite_num(src.get(sk))
                    if v is not None:
                        request_top_k = v
                        break
            if request_top_k is None:
                samp_blk = src.get("sampling") if isinstance(src.get("sampling"), dict) else (
                    src.get("generation") if isinstance(src.get("generation"), dict) else None
                )
                if isinstance(samp_blk, dict):
                    v = _coerce_finite_num(samp_blk.get("top_k"))
                    if v is not None:
                        request_top_k = v
            if request_top_k is None and "top_k" in src:
                # Top-level `top_k` is treated as sampling request top_k unless this dict itself is tagged retrieval
                if str(src.get("mode") or src.get("kind") or "").lower() != "retrieval":
                    v = _coerce_finite_num(src.get("top_k"))
                    if v is not None:
                        request_top_k = v

    return {
        "operation": op_name,
        "system": system_name,
        "model": model_name,
        "input_tokens": int(in_tokens) if in_tokens is not None else 0,
        "output_tokens": int(out_tokens) if out_tokens is not None else 0,
        "has_token_usage": (in_tokens is not None) or (out_tokens is not None),
        "eval_input_tokens": eval_in_tokens,
        "eval_output_tokens": eval_out_tokens,
        "request_top_k": request_top_k,
        "retrieval_top_k": retrieval_top_k,
    }


def _resolve_otlp_endpoints(
    endpoint: str,
    signals: Optional[Sequence[str]] = None,
) -> Tuple[List[Tuple[str, str]], Optional[str]]:
    """Derive OTLP/HTTP spec-compliant per-signal URLs (`/v1/traces` and `/v1/metrics`)."""
    ep = str(endpoint or "").strip()
    if not ep:
        return [], "empty OTLP endpoint"

    parsed = urllib.parse.urlsplit(ep)
    path_no_slash = (parsed.path or "").rstrip("/")

    def _with_path(new_path: str) -> str:
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, new_path, parsed.query, parsed.fragment))

    if path_no_slash.endswith("/v1/traces"):
        base_prefix = path_no_slash[:-len("/v1/traces")]
        traces_url = ep
        metrics_url = _with_path(f"{base_prefix}/v1/metrics")
        default_sigs: Tuple[str, ...] = ("traces", "metrics")
    elif path_no_slash.endswith("/v1/metrics"):
        base_prefix = path_no_slash[:-len("/v1/metrics")]
        traces_url = _with_path(f"{base_prefix}/v1/traces")
        metrics_url = ep
        default_sigs = ("metrics",)
    else:
        traces_url = _with_path(f"{path_no_slash}/v1/traces")
        metrics_url = _with_path(f"{path_no_slash}/v1/metrics")
        default_sigs = ("traces", "metrics")

    if signals is None:
        chosen = list(default_sigs)
    else:
        chosen = []
        for s in signals:
            sl = str(s or "").strip().lower()
            if sl not in _OTLP_VALID_SIGNALS:
                return [], f"Invalid OTLP signal {s!r} (expected one of: {', '.join(_OTLP_VALID_SIGNALS)})"
            if sl not in chosen:
                chosen.append(sl)
        if not chosen:
            return [], "signals must specify at least one of 'traces' or 'metrics'"

    url_map = {"traces": traces_url, "metrics": metrics_url}
    return [(sig, url_map[sig]) for sig in chosen], None


def _parse_otlp_partial_success(raw_body: bytes) -> Dict[str, Any]:
    """Parse OTLP/HTTP 200 JSON response for `partialSuccess` (`rejectedSpans`, `rejectedDataPoints`, `errorMessage`)."""
    out: Dict[str, Any] = {
        "partial_success": False,
        "rejected_spans": 0,
        "rejected_data_points": 0,
        "error_message": "",
    }
    if not raw_body:
        return out
    try:
        text = raw_body.decode("utf-8", errors="replace").strip()
        if not text:
            return out
        obj = json.loads(text)
    except ValueError:
        return out
    if not isinstance(obj, dict):
        return out
    ps = obj.get("partialSuccess")
    if not isinstance(ps, dict) or not ps:
        return out
    rej_spans = _coerce_nonneg_int(ps.get("rejectedSpans")) or 0
    rej_dps = _coerce_nonneg_int(ps.get("rejectedDataPoints")) or 0
    err_msg = str(ps.get("errorMessage") or "").strip()
    is_partial = (rej_spans > 0) or (rej_dps > 0) or bool(err_msg)
    out["partial_success"] = is_partial
    out["rejected_spans"] = rej_spans
    out["rejected_data_points"] = rej_dps
    out["error_message"] = err_msg
    return out


def _chunk_otlp_resource_spans(
    resource_spans: Sequence[Dict[str, Any]],
    max_spans: int = _OTLP_MAX_SPANS_PER_BATCH,
) -> List[Dict[str, Any]]:
    """Split `resourceSpans` into bounded OTLP/HTTP payloads with at most `max_spans` spans per POST."""
    cap = max(1, int(max_spans))
    batches: List[Dict[str, Any]] = []
    cur_rs: List[Dict[str, Any]] = []
    cur_count = 0

    for rs in resource_spans:
        res_obj = rs.get("resource") or {}
        rs_schema = rs.get("schemaUrl")
        scope_spans = rs.get("scopeSpans") or []
        for ss in scope_spans:
            scope_obj = ss.get("scope") or {}
            ss_schema = ss.get("schemaUrl")
            spans = ss.get("spans") or []
            idx = 0
            total = len(spans)
            while idx < total:
                space = cap - cur_count
                if space <= 0:
                    batches.append({"resourceSpans": cur_rs})
                    cur_rs = []
                    cur_count = 0
                    space = cap
                take = spans[idx : idx + space]
                idx += len(take)
                ss_chunk: Dict[str, Any] = {"scope": scope_obj, "spans": take}
                if ss_schema is not None:
                    ss_chunk["schemaUrl"] = ss_schema
                rs_chunk: Dict[str, Any] = {"resource": res_obj, "scopeSpans": [ss_chunk]}
                if rs_schema is not None:
                    rs_chunk["schemaUrl"] = rs_schema
                cur_rs.append(rs_chunk)
                cur_count += len(take)
                if cur_count >= cap:
                    batches.append({"resourceSpans": cur_rs})
                    cur_rs = []
                    cur_count = 0

    if cur_rs or not batches:
        batches.append({"resourceSpans": cur_rs})
    return batches


def _flush_otlp_scope_metrics(
    cur_rm: List[Dict[str, Any]],
    cur_sm_metrics: List[Dict[str, Any]],
    scope_obj: Any,
    sm_schema: Any,
    res_obj: Any,
    rm_schema: Any,
) -> None:
    if not cur_sm_metrics:
        return
    sm_chunk: Dict[str, Any] = {"scope": scope_obj, "metrics": list(cur_sm_metrics)}
    if sm_schema is not None:
        sm_chunk["schemaUrl"] = sm_schema
    rm_chunk: Dict[str, Any] = {"resource": res_obj, "scopeMetrics": [sm_chunk]}
    if rm_schema is not None:
        rm_chunk["schemaUrl"] = rm_schema
    cur_rm.append(rm_chunk)
    cur_sm_metrics.clear()


def _chunk_otlp_resource_metrics(
    resource_metrics: Sequence[Dict[str, Any]],
    max_datapoints: int = _OTLP_MAX_DATAPOINTS_PER_BATCH,
) -> List[Dict[str, Any]]:
    """Split `resourceMetrics` into bounded OTLP/HTTP payloads with at most `max_datapoints` points per POST."""
    cap = max(1, int(max_datapoints))
    batches: List[Dict[str, Any]] = []
    cur_rm: List[Dict[str, Any]] = []
    cur_count = 0

    for rm in resource_metrics:
        res_obj = rm.get("resource") or {}
        rm_schema = rm.get("schemaUrl")
        for sm in rm.get("scopeMetrics") or []:
            scope_obj = sm.get("scope") or {}
            sm_schema = sm.get("schemaUrl")
            cur_sm_metrics: List[Dict[str, Any]] = []
            for m in sm.get("metrics") or []:
                gauge = m.get("gauge")
                dps = gauge.get("dataPoints") if isinstance(gauge, dict) else None
                if not isinstance(dps, list) or not dps:
                    continue
                idx = 0
                total = len(dps)
                while idx < total:
                    space = cap - cur_count
                    if space <= 0:
                        _flush_otlp_scope_metrics(cur_rm, cur_sm_metrics, scope_obj, sm_schema, res_obj, rm_schema)
                        batches.append({"resourceMetrics": cur_rm})
                        cur_rm = []
                        cur_count = 0
                        space = cap
                    take = dps[idx : idx + space]
                    idx += len(take)
                    cur_sm_metrics.append({
                        "name": m.get("name"),
                        "unit": m.get("unit", "1"),
                        "gauge": {"dataPoints": take},
                    })
                    cur_count += len(take)
                    if cur_count >= cap:
                        _flush_otlp_scope_metrics(cur_rm, cur_sm_metrics, scope_obj, sm_schema, res_obj, rm_schema)
                        batches.append({"resourceMetrics": cur_rm})
                        cur_rm = []
                        cur_count = 0
            _flush_otlp_scope_metrics(cur_rm, cur_sm_metrics, scope_obj, sm_schema, res_obj, rm_schema)

    if cur_rm or not batches:
        batches.append({"resourceMetrics": cur_rm})
    return batches


def export_otlp_json(
    root: Path,
    *,
    endpoint: Optional[str] = None,
    out_path: Optional[Path] = None,
    run_id: Optional[str] = None,
    headers: Optional[Dict[str, str]] = None,
    allow_loopback: bool = False,
    timeout_s: float = 10.0,
    signals: Optional[Sequence[str]] = None,
    transport_fn: Optional[Callable[[str, str, bytes, Dict[str, str]], Dict[str, Any]]] = None,
    max_spans_per_batch: int = _OTLP_MAX_SPANS_PER_BATCH,
    max_datapoints_per_batch: int = _OTLP_MAX_DATAPOINTS_PER_BATCH,
    max_retries: int = 2,
) -> Dict[str, Any]:
    """Export run telemetry metrics & spans in spec-compliant OpenTelemetry OTLP/HTTP JSON (GenAI v0.1.0).

    - Pure stdlib only; builds separate spec-compliant `traces_payload={"resourceSpans": ...}` and
      `metrics_payload={"resourceMetrics": ...}` (plus backwards-compatible combined `payload`)
      sharing scrubbed lists without redundant deep copies.
    - Dual-tags spans and metrics with CNCF OpenTelemetry GenAI `v0.1.0` (`2026-11-21`) semantic
      conventions alongside `nn.*` attributes and `schemaUrl = "https://opentelemetry.io/schemas/1.29.0"`.
    - Scrubs every key, attribute, span, and metric via `nnharness._scrub.scrub_obj` + `SECRET_ENV_RE`
      per run so zero secrets, API keys, or sealed tokens/paths leak and peak RAM stays bounded.
    - When `out_path` is provided, writes atomically via `nnharness._common.atomic_write_json`.
    - When `endpoint` is provided, derives separate `/v1/traces` and `/v1/metrics` URLs, validates
      every URL via `validate_remote_uri_ssrf`, chunks into bounded batches (`<= 500` spans /
      `<= 2,000` datapoints per POST), retries transient HTTP `429`/`502`/`503`/`504` up to
      `max_retries` (default 2) with jittered backoff, and NEVER retries HTTP 200 `partialSuccess`.
    """
    root_p = Path(root).resolve()
    cfg = _load_config_fast(root_p)
    rdir = _discover_runs_dir(root_p)

    def _err_resp(msg: str, *, blocked_flag: bool = False) -> Dict[str, Any]:
        empty_t: Dict[str, Any] = {"resourceSpans": []}
        empty_m: Dict[str, Any] = {"resourceMetrics": []}
        return {
            "ok": False,
            "schema": "otlp/http-json/v1",
            "schema_url": OTEL_SCHEMA_URL,
            "otel_genai_schema_version": OTEL_GENAI_SCHEMA_VERSION,
            "root": str(root_p),
            "runs_exported": 0,
            "run_ids": [],
            "spans_exported": 0,
            "metrics_exported": 0,
            "datapoints_exported": 0,
            "out_path": None,
            "endpoint": endpoint,
            "endpoints_posted": [],
            "blocked": blocked_flag,
            "http_status": 0,
            "delivery_status": "rejected" if endpoint is not None else None,
            "partial_success": False,
            "rejected_spans": 0,
            "rejected_data_points": 0,
            "partial_success_messages": [],
            "signal_results": {},
            "error": msg,
            "resourceSpans": [],
            "resourceMetrics": [],
            "traces_payload": empty_t,
            "metrics_payload": empty_m,
            "payload": {"resourceSpans": [], "resourceMetrics": []},
        }

    req_rid: Optional[str] = None
    if run_id is not None:
        req_rid = str(run_id).strip()
        if not req_rid or "/" in req_rid or "\\" in req_rid or ".." in req_rid or "\x00" in req_rid:
            return _err_resp(f"Invalid run_id: {run_id!r}")

    now_s = time.time()
    candidates = _iter_candidate_run_dirs(rdir)
    selected_dirs: List[Tuple[Path, Dict[str, Any]]] = []
    for dname, dpath in candidates:
        if _scan_run_dir_fingerprint(dpath, already_checked_dir=True) is None:
            continue
        row = _extract_run_row(dpath, now_s)
        rid = str(row["run_id"])
        if req_rid is not None and rid != req_rid and dname != req_rid:
            continue
        selected_dirs.append((dpath, row))

    if req_rid is not None and not selected_dirs:
        return _err_resp(f"Run not found: {req_rid}")

    scrubbed_spans: List[Dict[str, Any]] = []
    scrubbed_metrics: List[Dict[str, Any]] = []
    exported_run_ids: List[str] = []
    total_spans = 0
    total_metrics = 0
    total_datapoints = 0

    for dpath, row in selected_dirs:
        rid = str(row["run_id"])
        rname = str(row.get("name") or rid)
        state = str(row.get("state") or "unknown")
        exported_run_ids.append(rid)

        per_step, _skipped = _parse_metrics_jsonl(dpath / "metrics.jsonl")
        tel_data = _read_json(dpath / "telemetry.json")
        raw_tags: Dict[str, Any] = {}
        try:
            parsed_tags = json.loads(row.get("tags_json") or "{}")
            if isinstance(parsed_tags, dict):
                raw_tags = parsed_tags
        except ValueError:
            raw_tags = {}

        genai = _extract_genai_context(dpath, row, raw_tags, per_step, tel_data)

        # Build & scrub OTLP Resource attributes once per run (nn.* + CNCF OTel GenAI v0.1.0)
        raw_res_attrs: List[Dict[str, Any]] = [
            _otlp_attr("service.name", "nn-training-harness"),
            _otlp_attr("otel.genai.schema_version", OTEL_GENAI_SCHEMA_VERSION),
            _otlp_attr("gen_ai.system", genai["system"]),
            _otlp_attr("gen_ai.request.model", genai["model"]),
            _otlp_attr("gen_ai.operation.name", genai["operation"]),
            _otlp_attr("nn.run_id", rid),
            _otlp_attr("nn.run_name", rname),
            _otlp_attr("nn.state", state),
            _otlp_attr("nn.independently_scored", bool(row.get("independently_scored"))),
        ]
        for attr_k, row_k in (
            ("nn.seed", "seed"),
            ("nn.git_commit", "git_commit"),
            ("nn.source_hash", "source_hash"),
            ("nn.frozen_hash", "frozen_hash"),
            ("nn.metric_name", "metric_name"),
            ("nn.metric_direction", "metric_direction"),
            ("nn.launched_by", "launched_by"),
            ("nn.target", "target"),
            ("nn.checkpoint_sha256", "checkpoint_sha256"),
        ):
            if row.get(row_k) is not None:
                raw_res_attrs.append(_otlp_attr(attr_k, row[row_k]))
        for tk, tv in sorted(raw_tags.items()):
            raw_res_attrs.append(_otlp_attr(f"nn.tag.{tk}", tv))
        res_obj: Dict[str, Any] = {"attributes": _scrub_obj(raw_res_attrs, cfg, redact_paths=True)}

        # Determine run start / end timestamps in seconds
        step_ts = [float(e["ts"]) for e in per_step.values() if _is_finite_num(e.get("ts"))]
        start_s = (
            float(row["created_ts"])
            if _is_finite_num(row.get("created_ts"))
            else (min(step_ts) if step_ts else now_s)
        )
        if _is_finite_num(row.get("ended_ts")):
            end_s = max(start_s, float(row["ended_ts"]))
        elif _is_finite_num(row.get("duration_s")):
            end_s = start_s + max(0.0, float(row["duration_s"]))
        elif step_ts:
            end_s = max(start_s, max(step_ts))
        else:
            end_s = start_s

        trace_id = _otlp_hex_id(f"nnharness:trace:{rid}", 32)
        run_span_id = _otlp_hex_id(f"nnharness:span:{rid}:run", 16)

        span_attrs: List[Dict[str, Any]] = [
            _otlp_attr("nn.run_id", rid),
            _otlp_attr("nn.state", state),
            _otlp_attr("nn.steps_count", len(per_step)),
            _otlp_attr("gen_ai.operation.name", genai["operation"]),
            _otlp_attr("gen_ai.system", genai["system"]),
            _otlp_attr("gen_ai.request.model", genai["model"]),
            _otlp_attr("gen_ai.usage.input_tokens", int(genai["input_tokens"])),
            _otlp_attr("gen_ai.usage.output_tokens", int(genai["output_tokens"])),
        ]
        if genai["request_top_k"] is not None:
            span_attrs.append(_otlp_attr("gen_ai.request.top_k", genai["request_top_k"]))
        if genai["retrieval_top_k"] is not None:
            span_attrs.append(_otlp_attr("nn.retrieval.top_k", genai["retrieval_top_k"]))
        if _is_finite_num(row.get("duration_s")):
            span_attrs.append(_otlp_attr("nn.duration_s", float(row["duration_s"])))
        if _is_finite_num(row.get("trainer_value")):
            span_attrs.append(_otlp_attr("nn.trainer_value", float(row["trainer_value"])))
        if _is_finite_num(row.get("verified_score")):
            span_attrs.append(_otlp_attr("nn.verified_score", float(row["verified_score"])))
        if row.get("constraints_ok") is not None:
            span_attrs.append(_otlp_attr("nn.constraints_ok", bool(row["constraints_ok"])))

        run_spans: List[Dict[str, Any]] = [
            {
                "traceId": trace_id,
                "spanId": run_span_id,
                "name": f"nn.run.{rname}",
                "kind": 1,
                "startTimeUnixNano": _otlp_time_ns(start_s, now_s),
                "endTimeUnixNano": _otlp_time_ns(end_s, start_s),
                "attributes": span_attrs,
                "status": _otlp_span_status(state),
            }
        ]

        # Optional child span for independent verification / scoring
        if row.get("score_json"):
            sc_span_id = _otlp_hex_id(f"nnharness:span:{rid}:score", 16)
            sc_in_tok = genai["eval_input_tokens"] if genai["eval_input_tokens"] is not None else genai["input_tokens"]
            sc_out_tok = genai["eval_output_tokens"] if genai["eval_output_tokens"] is not None else genai["output_tokens"]
            sc_attrs: List[Dict[str, Any]] = [
                _otlp_attr("nn.run_id", rid),
                _otlp_attr("nn.score_status", str(row.get("score_status") or "unknown")),
                _otlp_attr("nn.independently_scored", bool(row.get("independently_scored"))),
                _otlp_attr("gen_ai.operation.name", "evaluate"),
                _otlp_attr("gen_ai.system", genai["system"]),
                _otlp_attr("gen_ai.request.model", genai["model"]),
                _otlp_attr("gen_ai.usage.input_tokens", int(sc_in_tok)),
                _otlp_attr("gen_ai.usage.output_tokens", int(sc_out_tok)),
            ]
            if genai["request_top_k"] is not None:
                sc_attrs.append(_otlp_attr("gen_ai.request.top_k", genai["request_top_k"]))
            if genai["retrieval_top_k"] is not None:
                sc_attrs.append(_otlp_attr("nn.retrieval.top_k", genai["retrieval_top_k"]))
            if _is_finite_num(row.get("verified_score")):
                sc_attrs.append(_otlp_attr("nn.verified_score", float(row["verified_score"])))
            if _is_finite_num(row.get("discrepancy")):
                sc_attrs.append(_otlp_attr("nn.discrepancy", float(row["discrepancy"])))
            sc_ok = bool(row.get("independently_scored")) and row.get("constraints_ok") is not False
            run_spans.append({
                "traceId": trace_id,
                "spanId": sc_span_id,
                "parentSpanId": run_span_id,
                "name": f"nn.score.{row.get('metric_name') or 'metric'}",
                "kind": 1,
                "startTimeUnixNano": _otlp_time_ns(end_s, start_s),
                "endTimeUnixNano": _otlp_time_ns(end_s, start_s),
                "attributes": sc_attrs,
                "status": {"code": 1} if sc_ok else {"code": 2, "message": str(row.get("score_status") or "unverified")},
            })

        scrubbed_run_spans: List[Dict[str, Any]] = _scrub_obj(run_spans, cfg, redact_paths=True)
        total_spans += len(scrubbed_run_spans)
        scrubbed_spans.append({
            "resource": res_obj,
            "scopeSpans": [
                {
                    "scope": {"name": "nnharness.mirrors", "version": "1.0.0"},
                    "spans": scrubbed_run_spans,
                    "schemaUrl": OTEL_SCHEMA_URL,
                }
            ],
            "schemaUrl": OTEL_SCHEMA_URL,
        })

        # Build & scrub OTLP Gauge metrics once per run (avoiding per-datapoint attribute deep copies)
        raw_genai_metric_attrs: List[Dict[str, Any]] = [
            _otlp_attr("gen_ai.operation.name", genai["operation"]),
            _otlp_attr("gen_ai.system", genai["system"]),
            _otlp_attr("gen_ai.request.model", genai["model"]),
        ]
        if genai["request_top_k"] is not None:
            raw_genai_metric_attrs.append(_otlp_attr("gen_ai.request.top_k", genai["request_top_k"]))
        if genai["retrieval_top_k"] is not None:
            raw_genai_metric_attrs.append(_otlp_attr("nn.retrieval.top_k", genai["retrieval_top_k"]))
        genai_metric_attrs: List[Dict[str, Any]] = _scrub_obj(raw_genai_metric_attrs, cfg, redact_paths=True)
        run_id_attr: Dict[str, Any] = _scrub_obj(_otlp_attr("nn.run_id", rid), cfg, redact_paths=True)

        metric_points: Dict[str, List[Dict[str, Any]]] = {}
        metric_units: Dict[str, str] = {}
        for step in sorted(per_step):
            entry = per_step[step]
            pt_ns = _otlp_time_ns(entry.get("ts"), end_s)
            pt_base_attrs: List[Dict[str, Any]] = [
                run_id_attr,
                _otlp_attr("nn.step", int(step)),
            ] + genai_metric_attrs
            if _is_finite_num(entry.get("epoch")):
                pt_base_attrs.append(_otlp_attr("nn.epoch", float(entry["epoch"])))
            for mk, mv in sorted(entry["values"].items()):
                if _is_finite_num(mv):
                    safe_mk = str(_scrub_obj(str(mk), cfg, redact_paths=True))
                    metric_points.setdefault(safe_mk, []).append({
                        "timeUnixNano": pt_ns,
                        "asDouble": float(mv),
                        "attributes": pt_base_attrs,
                    })

        if _is_finite_num(row.get("verified_score")):
            vkey = str(_scrub_obj(f"verified/{row.get('metric_name') or 'score'}", cfg, redact_paths=True))
            last_step = max(per_step.keys()) if per_step else 0
            v_attrs = _scrub_obj(
                [
                    run_id_attr,
                    _otlp_attr("nn.step", int(last_step)),
                    _otlp_attr("nn.independently_scored", bool(row.get("independently_scored"))),
                    _otlp_attr("gen_ai.operation.name", "evaluate"),
                    _otlp_attr("gen_ai.system", genai["system"]),
                    _otlp_attr("gen_ai.request.model", genai["model"]),
                ]
                + ([_otlp_attr("gen_ai.request.top_k", genai["request_top_k"])] if genai["request_top_k"] is not None else []),
                cfg,
                redact_paths=True,
            )
            metric_points.setdefault(vkey, []).append({
                "timeUnixNano": _otlp_time_ns(end_s, now_s),
                "asDouble": float(row["verified_score"]),
                "attributes": v_attrs,
            })

        if genai["has_token_usage"]:
            tok_ns = _otlp_time_ns(end_s, now_s)
            metric_units["gen_ai.client.token.usage"] = "{token}"
            metric_points.setdefault("gen_ai.client.token.usage", []).append({
                "timeUnixNano": tok_ns,
                "asDouble": float(genai["input_tokens"]),
                "attributes": [
                    run_id_attr,
                    _otlp_attr("gen_ai.token.type", "input"),
                    _otlp_attr("gen_ai.usage.input_tokens", int(genai["input_tokens"])),
                ] + genai_metric_attrs,
            })
            metric_points.setdefault("gen_ai.client.token.usage", []).append({
                "timeUnixNano": tok_ns,
                "asDouble": float(genai["output_tokens"]),
                "attributes": [
                    run_id_attr,
                    _otlp_attr("gen_ai.token.type", "output"),
                    _otlp_attr("gen_ai.usage.output_tokens", int(genai["output_tokens"])),
                ] + genai_metric_attrs,
            })

        if isinstance(tel_data, dict):
            tel_ns = _otlp_time_ns(end_s, now_s)
            tel_attrs = [run_id_attr] + genai_metric_attrs
            for tk, tv in sorted(tel_data.items()):
                if _is_finite_num(tv):
                    safe_tk = str(_scrub_obj(f"nn.telemetry.{tk}", cfg, redact_paths=True))
                    metric_points.setdefault(safe_tk, []).append({
                        "timeUnixNano": tel_ns,
                        "asDouble": float(tv),
                        "attributes": tel_attrs,
                    })

        otlp_metrics: List[Dict[str, Any]] = []
        for mk, dps in sorted(metric_points.items()):
            total_datapoints += len(dps)
            otlp_metrics.append({
                "name": mk,
                "unit": metric_units.get(mk, "1"),
                "gauge": {
                    "dataPoints": dps,
                },
            })
        total_metrics += len(otlp_metrics)
        scrubbed_metrics.append({
            "resource": res_obj,
            "scopeMetrics": [
                {
                    "scope": {"name": "nnharness.mirrors", "version": "1.0.0"},
                    "metrics": otlp_metrics,
                    "schemaUrl": OTEL_SCHEMA_URL,
                }
            ],
            "schemaUrl": OTEL_SCHEMA_URL,
        })
        del per_step, metric_points

    # Share single scrubbed list instances across views (zero redundant deep copies)
    traces_payload: Dict[str, Any] = {"resourceSpans": scrubbed_spans}
    metrics_payload: Dict[str, Any] = {"resourceMetrics": scrubbed_metrics}
    otlp_payload: Dict[str, Any] = {
        "resourceSpans": scrubbed_spans,
        "resourceMetrics": scrubbed_metrics,
    }

    written_path: Optional[str] = None
    if out_path is not None:
        out_p = Path(out_path)
        if not out_p.is_absolute():
            out_p = (root_p / out_p).resolve()
        _atomic_write_json(out_p, otlp_payload)
        written_path = str(out_p)

    ok = True
    blocked = False
    http_status = 0
    error_msg: Optional[str] = None
    delivery_status: Optional[str] = None
    partial_success = False
    rejected_spans = 0
    rejected_data_points = 0
    partial_success_messages: List[str] = []
    endpoints_posted: List[str] = []
    signal_results: Dict[str, Dict[str, Any]] = {}

    if endpoint is not None:
        targets, ep_err = _resolve_otlp_endpoints(str(endpoint), signals=signals)
        if ep_err or not targets:
            ok = False
            delivery_status = "rejected"
            error_msg = ep_err or "Invalid OTLP endpoint"
        else:
            # Fail-closed SSRF check on EVERY derived signal URL before any network I/O
            ssrf_blocked_reason: Optional[str] = None
            for sig_name, sig_url in targets:
                u_ok, u_rsn = validate_remote_uri_ssrf(sig_url, allow_loopback=allow_loopback)
                if not u_ok:
                    ssrf_blocked_reason = f"SSRF check rejected URI ({sig_name}): {u_rsn}"
                    break
            if ssrf_blocked_reason is not None:
                ok = False
                blocked = True
                delivery_status = "rejected"
                error_msg = ssrf_blocked_reason
            else:
                post_headers: Dict[str, str] = {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                }
                if isinstance(headers, dict):
                    for hk, hv in headers.items():
                        post_headers[str(hk)] = str(hv)

                err_parts: List[str] = []
                any_http_fail = False
                eff_max_retries = max(0, min(5, int(max_retries)))

                for sig_name, sig_url in targets:
                    if sig_name == "traces":
                        batches = _chunk_otlp_resource_spans(scrubbed_spans, max_spans=max_spans_per_batch)
                    else:
                        batches = _chunk_otlp_resource_metrics(scrubbed_metrics, max_datapoints=max_datapoints_per_batch)

                    if sig_url not in endpoints_posted:
                        endpoints_posted.append(sig_url)

                    sig_ok = True
                    sig_last_status = 0
                    sig_attempts = 0
                    sig_batches_sent = 0
                    sig_ps = False
                    sig_rej_spans = 0
                    sig_rej_dps = 0
                    sig_ps_msgs: List[str] = []
                    sig_err_msg = ""

                    for batch_obj in batches:
                        body_bytes = json.dumps(batch_obj, separators=(",", ":")).encode("utf-8")
                        batch_attempts = 0
                        fetch_res: Dict[str, Any] = {}
                        while True:
                            batch_attempts += 1
                            sig_attempts += 1
                            if transport_fn is not None:
                                fetch_res = transport_fn("POST", sig_url, body_bytes, dict(post_headers))
                            else:
                                # Keep _net max_retries=0 so we control retry strictly by HTTP status
                                fetch_res = _net_safe_http_fetch(
                                    sig_url,
                                    method="POST",
                                    headers=post_headers,
                                    body=body_bytes,
                                    timeout_s=float(timeout_s),
                                    max_bytes=MAX_HTTP_RESPONSE_BYTES,
                                    max_redirects=5,
                                    allow_loopback=allow_loopback,
                                    allow_http=True,
                                    max_retries=0,
                                )
                            st_code = int(fetch_res.get("status") or 0)
                            if fetch_res.get("ok"):
                                # HTTP 2xx (including 200 partialSuccess): strictly 0 retries!
                                break
                            if st_code in _OTLP_TRANSIENT_HTTP_STATUSES and batch_attempts <= eff_max_retries:
                                backoff_s = min(1.0, 0.05 * (2 ** (batch_attempts - 1)) + random.uniform(0.0, 0.03))
                                time.sleep(backoff_s)
                                continue
                            break

                        sig_batches_sent += 1
                        st_code = int(fetch_res.get("status") or 0)
                        sig_last_status = st_code
                        if not fetch_res.get("ok"):
                            sig_ok = False
                            any_http_fail = True
                            http_status = st_code
                            sig_err_msg = str(fetch_res.get("error") or f"HTTP {st_code}")
                            if "SSRF" in sig_err_msg:
                                blocked = True
                            err_parts.append(f"{sig_name}: {sig_err_msg}")
                            break

                        if not any_http_fail:
                            http_status = st_code
                        raw_resp = fetch_res.get("body")
                        if isinstance(raw_resp, str):
                            raw_resp_bytes = raw_resp.encode("utf-8")
                        elif isinstance(raw_resp, (bytes, bytearray)):
                            raw_resp_bytes = bytes(raw_resp)
                        else:
                            raw_resp_bytes = b""
                        ps_info = _parse_otlp_partial_success(raw_resp_bytes)
                        if bool(ps_info["partial_success"]):
                            sig_ps = True
                            partial_success = True
                            b_rej_spans = int(ps_info["rejected_spans"])
                            b_rej_dps = int(ps_info["rejected_data_points"])
                            sig_rej_spans += b_rej_spans
                            sig_rej_dps += b_rej_dps
                            rejected_spans += b_rej_spans
                            rejected_data_points += b_rej_dps
                            b_msg = str(ps_info["error_message"] or "")
                            if b_msg:
                                sig_ps_msgs.append(b_msg)
                                partial_success_messages.append(f"{sig_name}: {b_msg}")

                    signal_results[sig_name] = {
                        "url": sig_url,
                        "ok": sig_ok,
                        "http_status": sig_last_status,
                        "delivery_status": "rejected" if not sig_ok else ("partial_success" if sig_ps else "accepted"),
                        "partial_success": sig_ps,
                        "rejected_spans": sig_rej_spans,
                        "rejected_data_points": sig_rej_dps,
                        "error_message": sig_err_msg if not sig_ok else "; ".join(sig_ps_msgs),
                        "attempts": sig_attempts,
                        "batches": sig_batches_sent,
                    }

                if any_http_fail:
                    ok = False
                    delivery_status = "rejected"
                    error_msg = "; ".join(err_parts)
                elif partial_success:
                    ok = True
                    delivery_status = "partial_success"
                else:
                    ok = True
                    delivery_status = "accepted"

    return {
        "ok": ok,
        "schema": "otlp/http-json/v1",
        "schema_url": OTEL_SCHEMA_URL,
        "otel_genai_schema_version": OTEL_GENAI_SCHEMA_VERSION,
        "root": str(root_p),
        "runs_exported": len(exported_run_ids),
        "run_ids": exported_run_ids,
        "spans_exported": total_spans,
        "metrics_exported": total_metrics,
        "datapoints_exported": total_datapoints,
        "out_path": written_path,
        "endpoint": endpoint,
        "endpoints_posted": endpoints_posted,
        "blocked": blocked,
        "http_status": http_status,
        "delivery_status": delivery_status,
        "partial_success": partial_success,
        "rejected_spans": rejected_spans,
        "rejected_data_points": rejected_data_points,
        "partial_success_messages": partial_success_messages,
        "signal_results": signal_results,
        "error": error_msg,
        "resourceSpans": scrubbed_spans,
        "resourceMetrics": scrubbed_metrics,
        "traces_payload": traces_payload,
        "metrics_payload": metrics_payload,
        "payload": otlp_payload,
    }


# ------------------------------------------------------------------ Campaign Rounds Export & Nested MLflow Campaign Sync


_CAMPAIGN_KEEP_STATUSES = frozenset({"keep", "kept"})


def _atomic_write_text(
    path: Path,
    text: str,
    *,
    tries: int = 20,
    sleep_s: float = 0.025,
) -> None:
    """Atomically write UTF-8 text to `path` via sibling temp + fsync + Windows-safe os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if _is_reparse_or_symlink(target.parent):
        raise ValueError(f"Refusing symlink/reparse point directory: {target.parent}")
    if target.exists() and _is_reparse_or_symlink(target):
        raise ValueError(f"Refusing symlink/reparse point output file: {target}")
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    replaced = False
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        max_tries = max(1, int(tries))
        for attempt in range(max_tries):
            try:
                os.replace(tmp, target)
                replaced = True
                break
            except PermissionError:
                if attempt + 1 >= max_tries:
                    raise
                time.sleep(float(sleep_s))
    finally:
        if not replaced:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass


def _is_campaign_round_row(row: Dict[str, Any]) -> bool:
    rtype = row.get("type")
    if rtype is not None:
        return str(rtype).strip().lower() in ("iteration", "round")
    return any(
        k in row
        for k in ("iter", "round", "status", "decision", "verdict", "score", "mean", "value", "metric_value", "hypothesis")
    )


def _extract_score_json_info(sc: Dict[str, Any]) -> Tuple[Optional[str], Optional[str], Optional[float]]:
    """Extract `(metric_name, direction, finite_value)` from flat or nested `score.json`."""
    if not isinstance(sc, dict) or not sc:
        return None, None, None
    metric_raw = sc.get("metric")
    metric_name: Optional[str] = None
    direction: Optional[str] = None
    raw_val: Any = None
    if isinstance(metric_raw, dict):
        if metric_raw.get("name") is not None:
            metric_name = str(metric_raw.get("name"))
        if metric_raw.get("direction") is not None:
            direction = str(metric_raw.get("direction")).strip().lower()
        raw_val = metric_raw.get("value")
    else:
        if metric_raw is not None:
            metric_name = str(metric_raw)
        if sc.get("direction") is not None:
            direction = str(sc.get("direction")).strip().lower()
        raw_val = sc.get("value")
        if raw_val is None and _is_finite_num(sc.get("score")):
            raw_val = sc.get("score")
    val = float(raw_val) if (raw_val is not None and _is_finite_num(raw_val)) else None
    return metric_name, direction, val


def _extract_tokens_count(raw_tokens: Any) -> int:
    if isinstance(raw_tokens, dict):
        total = 0
        for v in raw_tokens.values():
            iv = _coerce_nonneg_int(v)
            if iv is not None:
                total += iv
        return total
    return _coerce_nonneg_int(raw_tokens) or 0


def _extract_round_e_value(raw: Any) -> Optional[float]:
    if _is_finite_num(raw):
        return float(raw)
    if isinstance(raw, dict):
        for k in ("e_value", "value"):
            if _is_finite_num(raw.get(k)):
                return float(raw[k])
    return None


def _extract_round_p_value(row: Dict[str, Any]) -> Optional[float]:
    for k in ("p_value", "p"):
        if _is_finite_num(row.get(k)):
            return float(row[k])
    for blk_k in ("stats", "e_value", "decision_stats"):
        blk = row.get(blk_k)
        if isinstance(blk, dict):
            for k in ("p_value", "p"):
                if _is_finite_num(blk.get(k)):
                    return float(blk[k])
    return None


def _iter_campaign_dirs(root_p: Path, campaign: Optional[str] = None) -> List[Path]:
    exp_dir = root_p / "experiments"
    loop_root = exp_dir / "loop"
    if _is_reparse_or_symlink(exp_dir) or _is_reparse_or_symlink(loop_root) or not loop_root.is_dir():
        return []
    if campaign is not None:
        cname = str(campaign).strip()
        if not cname or cname in (".", "..") or cname.startswith(".") or "/" in cname or "\\" in cname or "\x00" in cname:
            return []
        cand = loop_root / cname
        if cand.is_dir() and not _is_reparse_or_symlink(cand):
            return [cand]
        return []
    out: List[Path] = []
    try:
        with os.scandir(loop_root) as it:
            for e in it:
                if e.name.startswith((".", "_")):
                    continue
                ep = Path(e.path)
                try:
                    if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if _is_reparse_or_symlink(ep):
                    continue
                out.append(ep)
    except OSError:
        return []
    out.sort(key=lambda p: p.name)
    return out


def collect_exportable_rounds(
    root: Path,
    *,
    campaign: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Collect normalized, scrubbed `nnharness.campaign_round/v1` records from campaign ledgers and runs."""
    root_raw = Path(root)
    if _is_reparse_or_symlink(root_raw):
        return []
    root_p = root_raw.resolve()
    cfg = _load_config_fast(root_p)
    rdir = _discover_runs_dir(root_p)
    _dm_raw = cfg.get("metric")
    default_metric_cfg: Dict[str, Any] = _dm_raw if isinstance(_dm_raw, dict) else {}

    records: List[Dict[str, Any]] = []
    for cdir in _iter_campaign_dirs(root_p, campaign=campaign):
        st = _read_json(cdir / "state.json")
        ledger_p = cdir / "ledger.jsonl"
        if _is_reparse_or_symlink(ledger_p) or not ledger_p.is_file():
            continue

        cname = _scrub_text(cdir.name, cfg, redact_paths=True)
        metric_name = str(st.get("metric") or default_metric_cfg.get("name") or "score")
        direction = str(st.get("direction") or default_metric_cfg.get("direction") or "minimize").strip().lower()
        if direction not in ("minimize", "maximize"):
            direction = "minimize"

        best_so_far: Optional[float] = None
        for bk in ("start_mean", "baseline_score"):
            if _is_finite_num(st.get(bk)):
                best_so_far = float(st[bk])
                break
        default_base_commit = str(st.get("base_commit") or st.get("baseline_commit") or "")

        round_idx = 0
        try:
            with open(ledger_p, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        row = json.loads(s)
                    except ValueError:
                        continue
                    if not isinstance(row, dict) or not _is_campaign_round_row(row):
                        continue

                    round_idx += 1
                    raw_it = row.get("iter") if row.get("iter") is not None else row.get("round")
                    it = max(0, int(raw_it)) if (raw_it is not None and _is_finite_num(raw_it)) else round_idx

                    status = str(
                        row.get("status") or row.get("decision") or row.get("verdict") or "unknown"
                    ).strip().lower()

                    raw_rids: List[str] = []
                    for rk in ("run_ids", "runs"):
                        rv = row.get(rk)
                        if isinstance(rv, list):
                            raw_rids.extend(str(x).strip() for x in rv if x)
                    if row.get("run_id"):
                        raw_rids.append(str(row["run_id"]).strip())
                    seen_rids: Set[str] = set()
                    run_ids: List[str] = []
                    for rid in raw_rids:
                        if not rid or "/" in rid or "\\" in rid or ".." in rid or "\x00" in rid:
                            continue
                        if rid not in seen_rids:
                            seen_rids.add(rid)
                            run_ids.append(rid)

                    # Read matching runs/<id>/{score.json,result.json} safely
                    run_scores: List[float] = []
                    run_durations: List[float] = []
                    row_metric_name = str(row.get("metric_name") or metric_name)
                    row_direction = str(row.get("direction") or direction).strip().lower()
                    if row_direction not in ("minimize", "maximize"):
                        row_direction = direction
                    if run_ids and rdir.is_dir() and not _is_reparse_or_symlink(rdir):
                        for rid in run_ids:
                            run_p = rdir / rid
                            if _is_reparse_or_symlink(run_p) or not run_p.is_dir():
                                continue
                            sc_m, sc_dir, sc_val = _extract_score_json_info(_read_json(run_p / "score.json"))
                            if sc_val is not None:
                                run_scores.append(sc_val)
                            if sc_m and row_metric_name == "score":
                                row_metric_name = sc_m
                            if sc_dir in ("minimize", "maximize") and not st.get("direction"):
                                row_direction = sc_dir
                            res_d = _read_json(run_p / "result.json")
                            if _is_finite_num(res_d.get("duration_s")):
                                run_durations.append(float(res_d["duration_s"]))

                    metric_val: Optional[float] = None
                    for mk in ("metric_value", "mean", "score", "cand_mean", "value"):
                        if _is_finite_num(row.get(mk)):
                            metric_val = float(row[mk])
                            break
                    if metric_val is None and isinstance(row.get("scores"), dict):
                        svals = [float(v) for v in row["scores"].values() if _is_finite_num(v)]
                        if svals:
                            metric_val = sum(svals) / float(len(svals))
                    if metric_val is None and run_scores:
                        metric_val = sum(run_scores) / float(len(run_scores))

                    delta_val: Optional[float] = float(row["delta"]) if _is_finite_num(row.get("delta")) else None
                    if delta_val is None and metric_val is not None and best_so_far is not None:
                        sign = 1.0 if row_direction == "maximize" else -1.0
                        delta_val = round(sign * (metric_val - best_so_far), 8)

                    if _is_finite_num(row.get("best_so_far")):
                        best_so_far = float(row["best_so_far"])
                    elif metric_val is not None and status in _CAMPAIGN_KEEP_STATUSES:
                        if best_so_far is None:
                            best_so_far = metric_val
                        elif row_direction == "maximize":
                            best_so_far = max(best_so_far, metric_val)
                        else:
                            best_so_far = min(best_so_far, metric_val)

                    raw_hyp = str(
                        row.get("hypothesis")
                        or row.get("title")
                        or row.get("note")
                        or row.get("why")
                        or row.get("error")
                        or ""
                    )
                    clean_hyp = _scrub_text(raw_hyp, cfg, redact_paths=True)

                    raw_usd = row.get("usd") if row.get("usd") is not None else row.get("cost_usd")
                    usd_val = max(0.0, float(raw_usd)) if (raw_usd is not None and _is_finite_num(raw_usd)) else 0.0

                    dur_val: Optional[float] = None
                    for dk in ("duration_s", "elapsed_s", "eval_s"):
                        if _is_finite_num(row.get(dk)):
                            dur_val = float(row[dk])
                            break
                    if dur_val is None and run_durations:
                        dur_val = round(sum(run_durations), 4)

                    agent_raw = row.get("agent") or row.get("routed_agent") or st.get("agent")
                    model_raw = row.get("model") or row.get("routed_model") or st.get("model")
                    at_raw = row.get("at") or row.get("ts") or row.get("timestamp")

                    raw_rec: Dict[str, Any] = {
                        "schema": SCHEMA_CAMPAIGN_ROUND,
                        "campaign": cname,
                        "iter": it,
                        "round_id": str(row.get("round_id") or f"{cname}:iter-{it:03d}"),
                        "status": status,
                        "hypothesis": clean_hyp,
                        "commit": str(row.get("commit") or row.get("sha") or "").strip(),
                        "base": str(
                            row.get("base") or row.get("base_commit") or row.get("parent_commit") or default_base_commit
                        ).strip(),
                        "metric_name": row_metric_name,
                        "direction": row_direction,
                        "metric_value": metric_val,
                        "delta": delta_val,
                        "best_so_far": best_so_far,
                        "p_value": _extract_round_p_value(row),
                        "e_value": _extract_round_e_value(row.get("e_value")),
                        "agent": str(agent_raw).strip() if agent_raw else None,
                        "model": str(model_raw).strip() if model_raw else None,
                        "usd": round(usd_val, 6),
                        "tokens": _extract_tokens_count(row.get("tokens")),
                        "duration_s": dur_val,
                        "run_ids": run_ids,
                        "at": str(at_raw) if at_raw is not None else None,
                    }
                    scrubbed_rec: Dict[str, Any] = _scrub_obj(raw_rec, cfg, redact_paths=True)
                    records.append(scrubbed_rec)
        except OSError:
            continue

    return records


def export_campaign_rounds_jsonl(
    root: Path,
    out_path: Path,
    *,
    campaign: Optional[str] = None,
) -> Dict[str, Any]:
    """Atomically write scrubbed `nnharness.campaign_round/v1` campaign rounds to a JSONL file."""
    root_p = Path(root).resolve()
    out_p = Path(out_path)
    if not out_p.is_absolute():
        out_p = root_p / out_p
    if _is_reparse_or_symlink(out_p) or (out_p.parent.exists() and _is_reparse_or_symlink(out_p.parent)):
        return {
            "ok": False,
            "schema": SCHEMA_CAMPAIGN_ROUND,
            "path": str(out_p),
            "rounds_exported": 0,
            "campaigns": [],
            "error": f"Refusing symlink/reparse point output path: {out_p}",
        }

    rounds = collect_exportable_rounds(root_p, campaign=campaign)
    lines = [json.dumps(_clean_json_val(r), sort_keys=True) for r in rounds]
    body = ("\n".join(lines) + "\n") if lines else ""
    try:
        _atomic_write_text(out_p, body)
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "schema": SCHEMA_CAMPAIGN_ROUND,
            "path": str(out_p),
            "rounds_exported": 0,
            "campaigns": [],
            "error": str(exc),
        }

    campaigns_list = sorted({str(r["campaign"]) for r in rounds})
    return {
        "ok": True,
        "schema": SCHEMA_CAMPAIGN_ROUND,
        "path": str(out_p),
        "rounds_exported": len(rounds),
        "campaigns": campaigns_list,
    }


def _format_mlflow_round_card(rnd: Dict[str, Any]) -> str:
    it = int(rnd.get("iter") or 0)
    status = str(rnd.get("status") or "unknown").upper()
    cname = str(rnd.get("campaign") or "")
    hyp = str(rnd.get("hypothesis") or "(none recorded)")
    mname = str(rnd.get("metric_name") or "score")
    lines = [
        f"# Campaign `{cname}` — Round {it:03d} ({status})",
        "",
        f"- **Hypothesis:** {hyp}",
        f"- **Decision:** `{status}`",
    ]
    if _is_finite_num(rnd.get("metric_value")):
        lines.append(f"- **Metric (`{mname}`):** `{float(rnd['metric_value']):.6g}`")
    if _is_finite_num(rnd.get("delta")):
        lines.append(f"- **Delta:** `{float(rnd['delta']):+.6g}`")
    if _is_finite_num(rnd.get("best_so_far")):
        lines.append(f"- **Best So Far:** `{float(rnd['best_so_far']):.6g}`")
    if _is_finite_num(rnd.get("p_value")):
        lines.append(f"- **p-value:** `{float(rnd['p_value']):.4g}`")
    if _is_finite_num(rnd.get("e_value")):
        lines.append(f"- **e-value:** `{float(rnd['e_value']):.4g}`")
    if rnd.get("agent"):
        lines.append(f"- **Agent:** `{rnd['agent']}`")
    if rnd.get("model"):
        lines.append(f"- **Model:** `{rnd['model']}`")
    if _is_finite_num(rnd.get("usd")):
        lines.append(f"- **Cost:** `${float(rnd['usd']):.4f}`")
    if rnd.get("commit"):
        lines.append(f"- **Commit:** `{rnd['commit']}`")
    return "\n".join(lines) + "\n"


def push_campaign_to_mlflow(
    root: Path,
    tracking_uri: str,
    *,
    experiment_name: str = "nn-training-harness",
    campaign: Optional[str] = None,
    upload_artifacts: bool = False,
    allow_insecure_http: bool = False,
    allow_loopback: Optional[bool] = None,
    server_version: Optional[str] = None,
    ai_gateway_enabled: Optional[bool] = None,
    webhooks_enabled: bool = False,
    timeout_s: float = 15.0,
    transport_fn: Optional[Callable[[str, str, Optional[Dict[str, Any]]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Sync autonomous campaign parent runs and nested round child runs to MLflow (SSRF + CVE fenced)."""
    eff_allow_loopback = bool(allow_loopback) if allow_loopback is not None else bool(allow_insecure_http)
    eff_allow_http = bool(allow_insecure_http or eff_allow_loopback)

    ok_scheme, reason_scheme = _net_validate_remote_uri_ssrf(
        tracking_uri,
        allow_loopback=eff_allow_loopback,
        allow_http=eff_allow_http,
    )
    if not ok_scheme:
        err_s = f"MLFLOW_SSRF_BLOCKED: {reason_scheme}"
        return {
            "ok": False,
            "blocked": True,
            "tracking_uri": tracking_uri,
            "experiment": experiment_name,
            "campaigns_synced": 0,
            "rounds_synced": 0,
            "parent_runs": {},
            "child_runs": {},
            "errors": [err_s],
            "error": err_s,
        }

    sec = check_mlflow_security(
        tracking_uri,
        server_version=server_version,
        ai_gateway_enabled=ai_gateway_enabled,
        webhooks_enabled=webhooks_enabled,
        allow_loopback=eff_allow_loopback,
    )
    if not sec.get("ok"):
        sec_err = str(sec.get("error") or "MLflow target blocked by security/CVE gate")
        return {
            "ok": False,
            "blocked": True,
            "tracking_uri": tracking_uri,
            "experiment": experiment_name,
            "campaigns_synced": 0,
            "rounds_synced": 0,
            "parent_runs": {},
            "child_runs": {},
            "errors": [sec_err],
            "security": sec,
            "error": sec_err,
        }

    root_p = Path(root).resolve()
    base_uri = str(tracking_uri).rstrip("/")
    all_rounds = collect_exportable_rounds(root_p, campaign=campaign)
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for rnd in all_rounds:
        grouped.setdefault(str(rnd["campaign"]), []).append(rnd)

    if not grouped:
        return {
            "ok": True,
            "blocked": False,
            "tracking_uri": base_uri,
            "experiment": experiment_name,
            "campaigns_synced": 0,
            "rounds_synced": 0,
            "parent_runs": {},
            "child_runs": {},
            "artifacts_uploaded": 0,
            "artifact_proxy_status": "skipped",
            "errors": [],
            "security": sec,
        }

    # Read topology per campaign from experiments/loop/<cname>/state.json safely
    cfg = _load_config_fast(root_p)
    topologies: Dict[str, str] = {}
    for cdir in _iter_campaign_dirs(root_p, campaign=campaign):
        st = _read_json(cdir / "state.json")
        cname_clean = _scrub_text(cdir.name, cfg, redact_paths=True)
        topo = str(st.get("topology") or "linear").strip() or "linear"
        topologies[cname_clean] = _scrub_text(topo, cfg, redact_paths=True)

    transport = transport_fn or _make_stdlib_http_transport(
        allow_loopback=eff_allow_loopback,
        timeout_s=timeout_s,
        allow_http=eff_allow_http,
    )

    exp_q = BoundedMirrorQueue(max_queue=1, timeout_s=timeout_s)

    def _ensure_campaign_experiment() -> str:
        try:
            res_get = transport(
                "POST",
                f"{base_uri}/api/2.0/mlflow/experiments/get-by-name",
                {"experiment_name": experiment_name},
            )
            if isinstance(res_get, dict):
                exp_obj = res_get.get("experiment")
                if isinstance(exp_obj, dict) and exp_obj.get("experiment_id"):
                    return str(exp_obj["experiment_id"])
        except RuntimeError as exc:
            low = str(exc).lower()
            if "404" not in low and "resource_does_not_exist" not in low:
                raise
        res_create = transport(
            "POST",
            f"{base_uri}/api/2.0/mlflow/experiments/create",
            {"name": experiment_name},
        )
        if isinstance(res_create, dict) and res_create.get("experiment_id"):
            return str(res_create["experiment_id"])
        return "0"

    exp_q.enqueue("ensure_experiment", _ensure_campaign_experiment)
    exp_res = exp_q.drain()
    if not exp_res or not exp_res[0][1]:
        estats = exp_q.stats()
        err_msg = estats["errors"][0]["error"] if estats["errors"] else "MLflow experiment init failed"
        return {
            "ok": False,
            "blocked": False,
            "tracking_uri": base_uri,
            "experiment": experiment_name,
            "campaigns_synced": 0,
            "rounds_synced": 0,
            "parent_runs": {},
            "child_runs": {},
            "errors": [err_msg],
            "security": sec,
            "error": err_msg,
        }
    exp_id = str(exp_res[0][2] or "0")

    def _extract_run_id(created: Any, fallback: str) -> str:
        if isinstance(created, dict):
            run_obj = created.get("run")
            if isinstance(run_obj, dict) and isinstance(run_obj.get("info"), dict) and run_obj["info"].get("run_id"):
                return str(run_obj["info"]["run_id"])
            if created.get("run_id"):
                return str(created["run_id"])
        return fallback

    parent_runs: Dict[str, str] = {}
    child_runs: Dict[str, List[str]] = {}
    errors: List[str] = []
    campaigns_synced = 0
    rounds_synced = 0
    artifacts_uploaded = 0
    artifact_proxy_unavailable = False

    for cname in sorted(grouped.keys()):
        camp_rounds = grouped[cname]
        topo = topologies.get(cname, "linear")
        now_ms = int(time.time() * 1000)

        try:
            parent_created = transport(
                "POST",
                f"{base_uri}/api/2.0/mlflow/runs/create",
                {
                    "experiment_id": exp_id,
                    "run_name": f"campaign:{cname}",
                    "start_time": now_ms,
                    "tags": [
                        {"key": "nnharness.authoritative", "value": "local"},
                        {"key": "nnharness.entity", "value": "campaign"},
                        {"key": "nnharness.campaign", "value": cname[:250]},
                        {"key": "nnharness.topology", "value": topo[:120]},
                        {"key": "nnharness.harness_version", "value": _HARNESS_VERSION},
                    ],
                },
            )
            parent_run_id = _extract_run_id(parent_created, f"campaign-{cname}")
            parent_runs[cname] = parent_run_id
            camp_child_ids: List[str] = []

            keep_count = 0
            total_usd = 0.0
            best_metric: Optional[float] = None
            camp_dir_dir = "minimize"

            for rnd in camp_rounds:
                it = int(rnd.get("iter") or 0)
                status = str(rnd.get("status") or "unknown")
                hyp = str(rnd.get("hypothesis") or "")[:500]
                camp_dir_dir = str(rnd.get("direction") or camp_dir_dir)

                if status in _CAMPAIGN_KEEP_STATUSES:
                    keep_count += 1
                if _is_finite_num(rnd.get("usd")):
                    total_usd += float(rnd["usd"])
                if _is_finite_num(rnd.get("best_so_far")):
                    best_metric = float(rnd["best_so_far"])
                elif _is_finite_num(rnd.get("metric_value")) and status in _CAMPAIGN_KEEP_STATUSES:
                    mv = float(rnd["metric_value"])
                    if best_metric is None:
                        best_metric = mv
                    elif camp_dir_dir == "maximize":
                        best_metric = max(best_metric, mv)
                    else:
                        best_metric = min(best_metric, mv)

                child_tags: List[Dict[str, str]] = [
                    {"key": "mlflow.parentRunId", "value": parent_run_id},
                    {"key": "nnharness.authoritative", "value": "local"},
                    {"key": "nnharness.entity", "value": "round"},
                    {"key": "nnharness.campaign", "value": cname[:250]},
                    {"key": "nnharness.round", "value": str(it)},
                    {"key": "nnharness.round_id", "value": str(rnd.get("round_id") or f"{cname}:iter-{it:03d}")[:250]},
                    {"key": "nnharness.decision", "value": status[:120]},
                    {"key": "nnharness.hypothesis", "value": hyp},
                ]
                for tk, rk in (
                    ("nnharness.commit", "commit"),
                    ("nnharness.base_commit", "base"),
                    ("nnharness.agent", "agent"),
                    ("nnharness.model", "model"),
                    ("nnharness.metric_name", "metric_name"),
                    ("nnharness.direction", "direction"),
                ):
                    rv = rnd.get(rk)
                    if rv:
                        child_tags.append({"key": tk, "value": str(rv)[:500]})

                child_created = transport(
                    "POST",
                    f"{base_uri}/api/2.0/mlflow/runs/create",
                    {
                        "experiment_id": exp_id,
                        "run_name": f"{cname}:iter-{it:03d}",
                        "start_time": int(time.time() * 1000),
                        "tags": child_tags,
                    },
                )
                child_run_id = _extract_run_id(child_created, f"{cname}-iter-{it:03d}")
                camp_child_ids.append(child_run_id)

                ts_ms = int(time.time() * 1000)
                metrics_payload: List[Dict[str, Any]] = []
                for mkey, rkey in (
                    ("verified_score", "metric_value"),
                    ("delta", "delta"),
                    ("best_so_far", "best_so_far"),
                    ("e_value", "e_value"),
                    ("p_value", "p_value"),
                    ("agent_cost_usd", "usd"),
                    ("duration_s", "duration_s"),
                ):
                    mval = rnd.get(rkey)
                    if mval is not None and _is_finite_num(mval):
                        metrics_payload.append({
                            "key": mkey,
                            "value": float(mval),
                            "timestamp": ts_ms,
                            "step": it,
                        })

                params_payload: List[Dict[str, str]] = [
                    {"key": "campaign", "value": cname[:250]},
                    {"key": "round", "value": str(it)},
                    {"key": "decision", "value": status[:250]},
                    {"key": "metric_name", "value": str(rnd.get("metric_name") or "score")[:250]},
                    {"key": "direction", "value": str(rnd.get("direction") or "minimize")[:50]},
                ]
                for pk, rk in (("agent", "agent"), ("model", "model"), ("commit", "commit")):
                    pv = rnd.get(rk)
                    if pv:
                        params_payload.append({"key": pk, "value": str(pv)[:500]})

                transport(
                    "POST",
                    f"{base_uri}/api/2.0/mlflow/runs/log-batch",
                    {
                        "run_id": child_run_id,
                        "metrics": metrics_payload,
                        "params": params_payload,
                        "tags": [],
                    },
                )

                if upload_artifacts and not artifact_proxy_unavailable:
                    card_md = _format_mlflow_round_card(rnd)
                    art_url = (
                        f"{base_uri}/api/2.0/mlflow-artifacts/artifacts/"
                        f"round_{it:03d}_summary.md?run_id={urllib.parse.quote(child_run_id, safe='')}"
                    )
                    if transport_fn is not None:
                        try:
                            transport_fn("PUT", art_url, {"content": card_md})
                            artifacts_uploaded += 1
                        except Exception as exc:  # noqa: BLE001
                            low_e = str(exc).lower()
                            if "404" in low_e or "405" in low_e:
                                artifact_proxy_unavailable = True
                            else:
                                artifact_proxy_unavailable = True
                    else:
                        art_headers: Dict[str, str] = {"Content-Type": "text/markdown; charset=utf-8"}
                        art_headers.update(_mlflow_auth_headers())
                        art_res = _net_safe_http_fetch(
                            art_url,
                            method="PUT",
                            headers=art_headers,
                            body=card_md.encode("utf-8"),
                            timeout_s=float(timeout_s),
                            max_bytes=MAX_HTTP_RESPONSE_BYTES,
                            max_redirects=5,
                            allow_loopback=eff_allow_loopback,
                            allow_http=eff_allow_http,
                            max_retries=0,
                        )
                        if art_res.get("ok"):
                            artifacts_uploaded += 1
                        elif int(art_res.get("status") or 0) in (404, 405) or not art_res.get("ok"):
                            artifact_proxy_unavailable = True

                rounds_synced += 1

            child_runs[cname] = camp_child_ids
            parent_ts_ms = int(time.time() * 1000)
            parent_metrics: List[Dict[str, Any]] = [
                {"key": "total_rounds", "value": float(len(camp_rounds)), "timestamp": parent_ts_ms, "step": len(camp_rounds)},
                {"key": "keep_count", "value": float(keep_count), "timestamp": parent_ts_ms, "step": len(camp_rounds)},
                {"key": "total_usd", "value": float(round(total_usd, 6)), "timestamp": parent_ts_ms, "step": len(camp_rounds)},
            ]
            if best_metric is not None and math.isfinite(best_metric):
                parent_metrics.append({
                    "key": "best_metric",
                    "value": float(best_metric),
                    "timestamp": parent_ts_ms,
                    "step": len(camp_rounds),
                })
            transport(
                "POST",
                f"{base_uri}/api/2.0/mlflow/runs/log-batch",
                {
                    "run_id": parent_run_id,
                    "metrics": parent_metrics,
                    "params": [],
                    "tags": [],
                },
            )
            campaigns_synced += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"campaign '{cname}': {type(exc).__name__}: {exc}")

    if not upload_artifacts:
        artifact_status = "disabled"
    elif artifact_proxy_unavailable:
        artifact_status = "artifact_proxy_unavailable"
    else:
        artifact_status = "uploaded"

    ok = len(errors) == 0
    return {
        "ok": ok,
        "blocked": False,
        "tracking_uri": base_uri,
        "experiment": experiment_name,
        "campaigns_synced": campaigns_synced,
        "rounds_synced": rounds_synced,
        "parent_runs": parent_runs,
        "child_runs": child_runs,
        "artifacts_uploaded": artifacts_uploaded,
        "artifact_proxy_status": artifact_status,
        "errors": errors,
        "security": sec,
        "error": errors[0] if errors else None,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Sync nn-training-harness runs into WAL SQLite and optional crash-isolated Trackio/MLflow mirrors."
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--db", default="runs/metrics.sqlite", help="SQLite DB path (relative to --root if not absolute)")
    ap.add_argument("--runs-dir", help="Optional override for runs directory")
    ap.add_argument(
        "--mirror",
        choices=["none", "trackio", "mlflow"],
        default="none",
        help="Optional unidirectional mirror target (pick at most one: none|trackio|mlflow)",
    )
    ap.add_argument("--mirror-plugin", default=None, help="Optional SHA-256 allowlisted nnharness.mirrors plugin name")
    ap.add_argument("--push-trackio", action="store_true", help="Legacy alias for --mirror trackio")
    ap.add_argument("--project", help="Trackio project name (default: project root directory name)")
    ap.add_argument("--space-id", help="Optional Hugging Face Space ID (e.g. username/my-space) for Trackio sync")
    ap.add_argument("--force-push", action="store_true", help="Re-push runs even if unchanged since last push")
    ap.add_argument("--tracking-uri", help="MLflow tracking server URI (for --mirror mlflow)")
    ap.add_argument("--experiment", default="nn-training-harness", help="MLflow experiment name")
    ap.add_argument("--allow-loopback", action="store_true", help="Permit loopback MLflow URI (127.0.0.1/localhost)")
    ap.add_argument("--mlflow-version", default=None, help="Known MLflow server version for CVE-2026-53995 check")
    ap.add_argument("--ai-gateway", action="store_true", help="Indicate MLflow AI Gateway is enabled (blocked by CVE-2026-142248)")
    ap.add_argument("--include-campaigns", action="store_true", help="Also sync campaign parent/child rounds when --mirror mlflow is set")
    ap.add_argument("--upload-artifacts", action="store_true", help="Best-effort upload scrubbed round Markdown cards to MLflow artifact proxy")
    ap.add_argument("--campaign", default=None, help="Optional single campaign name filter for campaign sync/export")
    ap.add_argument("--timeout", type=float, default=5.0, help="Per-request mirror isolation timeout in seconds (default: 5.0)")
    ap.add_argument("--max-queue", type=int, default=1000, help="Max bounded mirror queue depth (default: 1000)")
    ap.add_argument("--validate-schema", action="store_true", help="Run metric schema consistency validation")
    ap.add_argument("--audit-drift", action="store_true", help="Audit remote mirror snapshot for split-brain drift vs local ledger")
    ap.add_argument("--remote-snapshot", default=None, help="Path to JSON snapshot of remote mirror runs for --audit-drift")
    ap.add_argument("--export-otlp", action="store_true", help="Export run telemetry spans & metrics in OpenTelemetry OTLP/HTTP JSON format")
    ap.add_argument("--otlp-endpoint", default=None, help="Optional OTLP/HTTP JSON endpoint URL to POST exported telemetry (SSRF-hardened)")
    ap.add_argument("--otlp-out", default=None, help="Optional file path to atomically write OTLP/HTTP JSON export")
    ap.add_argument("--otlp-run-id", default=None, help="Optional single run_id to export with --export-otlp")
    ap.add_argument("--otlp-signals", default=None, help="Optional comma-separated OTLP signals to POST (traces,metrics)")
    ap.add_argument("--export-tensorboard", default=None, metavar="LOGDIR", help="Export runs and campaigns to pure-stdlib TensorBoard .tfevents logdir")
    ap.add_argument("--export-rounds-jsonl", default=None, metavar="PATH", help="Export scrubbed campaign rounds to nnharness.campaign_round/v1 JSONL")
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    a = ap.parse_args(argv)

    root = Path(a.root).resolve()
    runs_override = Path(a.runs_dir) if a.runs_dir else None
    res = sync_project(root, Path(a.db), runs_dir=runs_override)
    exit_code = 0

    if a.validate_schema:
        sres = validate_metric_schema(Path(res["db"]))
        res["schema_validation"] = sres
        if not sres.get("ok"):
            res["ok"] = False
            exit_code = 1

    mirror_mode = "trackio" if a.push_trackio else a.mirror
    if mirror_mode == "trackio":
        proj_name = str(a.project or root.name or "nn-training-harness")
        push_res = push_to_trackio(
            Path(res["db"]),
            proj_name,
            run_ids=res["run_ids"],
            space_id=a.space_id,
            force=bool(a.force_push),
            timeout_s=max(1.0, float(a.timeout)),
            max_queue=int(a.max_queue),
        )
        res["trackio"] = push_res
        if not push_res.get("ok"):
            res["ok"] = False
            exit_code = 1
    elif mirror_mode == "mlflow":
        if not a.tracking_uri:
            ml_res: Dict[str, Any] = {"ok": False, "error": "--tracking-uri is required with --mirror mlflow"}
        else:
            ml_res = push_to_mlflow(
                Path(res["db"]),
                a.tracking_uri,
                experiment=a.experiment,
                run_ids=res["run_ids"],
                allow_loopback=bool(a.allow_loopback),
                server_version=a.mlflow_version,
                ai_gateway_enabled=True if a.ai_gateway else None,
                timeout_s=float(a.timeout),
                max_queue=int(a.max_queue),
                force=bool(a.force_push),
                root=root,
            )
        res["mlflow"] = ml_res
        if not ml_res.get("ok"):
            res["ok"] = False
            exit_code = 1

        if a.include_campaigns and a.tracking_uri:
            camp_res = push_campaign_to_mlflow(
                root,
                a.tracking_uri,
                experiment_name=a.experiment,
                campaign=a.campaign,
                upload_artifacts=bool(a.upload_artifacts),
                allow_insecure_http=bool(a.allow_loopback),
                allow_loopback=bool(a.allow_loopback),
                server_version=a.mlflow_version,
                ai_gateway_enabled=True if a.ai_gateway else None,
                timeout_s=float(a.timeout),
            )
            res["mlflow_campaigns"] = camp_res
            if not camp_res.get("ok"):
                res["ok"] = False
                exit_code = 1

    if a.mirror_plugin:
        from .plugins import PluginSecurityError

        try:
            pm_res = push_via_plugin(
                root,
                str(a.mirror_plugin),
                Path(res["db"]),
                run_ids=res["run_ids"],
                timeout_s=float(a.timeout),
                max_queue=int(a.max_queue),
            )
        except PluginSecurityError as exc:
            pm_res = {
                "ok": False,
                "blocked": True,
                "plugin": str(a.mirror_plugin),
                "group": "nnharness.mirrors",
                "error": str(exc),
            }
        res["plugin_mirror"] = pm_res
        if not pm_res.get("ok"):
            res["ok"] = False
            exit_code = 1

    if a.audit_drift:
        remote_data: Any = []
        if a.remote_snapshot:
            sp = Path(a.remote_snapshot)
            if not sp.is_absolute():
                sp = (root / sp).resolve()
            try:
                remote_data = json.loads(sp.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                drift_res: Dict[str, Any] = {"ok": False, "error": f"Could not read --remote-snapshot: {e}"}
                res["drift_audit"] = drift_res
                res["ok"] = False
                exit_code = 1
            else:
                drift_res = audit_mirror_drift(root, Path(res["db"]), remote_data)
                res["drift_audit"] = drift_res
                if not drift_res.get("ok"):
                    res["ok"] = False
                    exit_code = 1
        else:
            drift_res = audit_mirror_drift(root, Path(res["db"]), remote_data)
            res["drift_audit"] = drift_res

    if a.export_otlp or a.otlp_endpoint or a.otlp_out:
        otlp_sigs = (
            [s.strip() for s in str(a.otlp_signals).split(",") if s.strip()]
            if a.otlp_signals
            else None
        )
        otlp_res = export_otlp_json(
            root,
            endpoint=a.otlp_endpoint,
            out_path=Path(a.otlp_out) if a.otlp_out else None,
            run_id=a.otlp_run_id,
            allow_loopback=bool(a.allow_loopback),
            timeout_s=float(a.timeout),
            signals=otlp_sigs,
        )
        otlp_out_obj = dict(otlp_res)
        if a.otlp_out or a.otlp_endpoint:
            for k_drop in ("payload", "traces_payload", "metrics_payload", "resourceSpans", "resourceMetrics"):
                otlp_out_obj.pop(k_drop, None)
        res["otlp"] = otlp_out_obj
        if not otlp_res.get("ok"):
            res["ok"] = False
            exit_code = 1

    if a.export_tensorboard:
        from .tb_export import export_to_tensorboard

        tb_res = export_to_tensorboard(root, Path(a.export_tensorboard), include_campaigns=True)
        res["tensorboard"] = tb_res
        if not tb_res.get("ok"):
            res["ok"] = False
            exit_code = 1

    if a.export_rounds_jsonl:
        rj_res = export_campaign_rounds_jsonl(root, Path(a.export_rounds_jsonl), campaign=a.campaign)
        res["rounds_jsonl"] = rj_res
        if not rj_res.get("ok"):
            res["ok"] = False
            exit_code = 1

    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print(
            f"Synced {res['runs_synced']} run(s) (skipped {res.get('runs_skipped', 0)} unchanged, "
            f"pruned {res.get('runs_pruned', 0)} deleted), {res['steps_upserted']} step(s), "
            f"{res['metrics_upserted']} metric point(s) -> {res['db']} (WAL={res.get('journal_mode')})"
        )
        if "trackio" in res:
            tr = res["trackio"]
            if tr.get("ok"):
                print(
                    f"Pushed {tr['pushed']} run(s) (skipped {tr.get('skipped', 0)} unchanged, "
                    f"{tr['logged_steps']} step(s)) to Trackio project '{tr['project']}'"
                )
            else:
                sys.stderr.write(f"Trackio push failed: {tr.get('error') or tr.get('errors')}\n")
        if "mlflow" in res:
            ml = res["mlflow"]
            if ml.get("ok"):
                print(
                    f"Pushed {ml['pushed']} run(s) (skipped {ml.get('skipped', 0)} unchanged, "
                    f"{ml.get('logged_metrics', 0)} metric(s)) to MLflow '{ml['tracking_uri']}'"
                )
            else:
                sys.stderr.write(f"MLflow push blocked/failed: {ml.get('error') or ml.get('errors')}\n")
        if "mlflow_campaigns" in res:
            mc = res["mlflow_campaigns"]
            if mc.get("ok"):
                print(
                    f"Synced {mc.get('campaigns_synced', 0)} campaign(s), "
                    f"{mc.get('rounds_synced', 0)} round(s) to MLflow '{mc.get('tracking_uri')}'"
                )
            else:
                sys.stderr.write(f"MLflow campaign sync blocked/failed: {mc.get('error') or mc.get('errors')}\n")
        if "plugin_mirror" in res:
            pm = res["plugin_mirror"]
            if pm.get("ok"):
                print(f"Mirror plugin '{pm.get('plugin')}' completed cleanly for {len(pm.get('run_ids') or [])} run(s)")
            else:
                sys.stderr.write(f"Mirror plugin '{pm.get('plugin')}' blocked/failed: {pm.get('error')}\n")
        if "drift_audit" in res:
            dr = res["drift_audit"]
            if dr.get("ok"):
                print(f"Drift audit PASS: 0 split-brain discrepancies across {dr.get('remote_runs_checked', 0)} remote run(s)")
            else:
                sys.stderr.write(f"SPLIT_BRAIN_DRIFT: {dr.get('drift_count', 0)} discrepancy(s) found\n")
        if "otlp" in res:
            ot = res["otlp"]
            if ot.get("ok"):
                print(
                    f"Exported OTLP JSON: {ot.get('runs_exported', 0)} run(s), "
                    f"{ot.get('spans_exported', 0)} span(s), {ot.get('datapoints_exported', 0)} datapoint(s)"
                )
            else:
                sys.stderr.write(f"OTLP export failed: {ot.get('error')}\n")
        if "tensorboard" in res:
            tb = res["tensorboard"]
            if tb.get("ok"):
                print(
                    f"Exported TensorBoard .tfevents -> {tb.get('logdir')} "
                    f"(runs={tb.get('run_files', 0)}, campaigns={tb.get('campaign_files', 0)}, "
                    f"events={tb.get('total_events', 0)})"
                )
            else:
                sys.stderr.write(f"TensorBoard export failed: {tb.get('error')}\n")
        if "rounds_jsonl" in res:
            rj = res["rounds_jsonl"]
            if rj.get("ok"):
                print(
                    f"Exported {rj.get('rounds_exported', 0)} campaign round(s) -> {rj.get('path')}"
                )
            else:
                sys.stderr.write(f"Campaign rounds JSONL export failed: {rj.get('error')}\n")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
