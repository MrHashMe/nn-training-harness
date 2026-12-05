"""Zero-dependency live local WebUI with SSE streaming & offline HTML export (`nn ui`).

Hard invariants:
- Pure Python 3.8+ stdlib only (`http.server.ThreadingHTTPServer`).
- Binds strictly to `127.0.0.1` by default; exposes ONLY read-only GET endpoints.
- Zero external CDN URLs (100% air-gapped offline HTML5/CSS/JS + inline SVG).
- Strict XSS sanitization (escaped HTML, script-safe JSON encoding, DOM textContent).
- Strictly sealed-path safe (never exposes `sealed_paths`, `.env*`, or `sealed_tokens`).

Endpoints:
  GET /                             Self-contained dark/light inline-SVG dashboard
  GET /api/state                    Protection Level, integrity chain, spend/ROI, cache pacing, alerts
  GET /api/runs                     Ranked runs (with ?limit=&offset= pagination), downsampled curves, O(N log N) Pareto frontier
  GET /api/lineage                  Linear / branch-on-stall / MAP-Elites / UCT tree + FailureMemory/DEAD_ENDS
  GET /api/rounds                   Unified Campaign Rounds timeline (ledger + runs + guard.log + scrubbed diffs)
  GET /api/campaign/<name>/rounds   Campaign-scoped unified rounds timeline (strict campaign name validation)
  GET /api/diff?a=..&b=..           Bounded sealed-path-safe unified diff between two runs/commits
  GET /api/run/<id>                 Run detail (manifest, score, export check, scrubbed stdout tail)
  GET /api/curve/<id>               Uncapped per-run step & wall-time curve series
  GET /api/compare?a=..&b=..        O(1) statistical comparison (`decide.decide_comparison`) between runs/panels
  GET /api/traces?q=..              Read-only scrubbed trace search (`traces.search_traces`)
  GET /api/tables?run=..&compare=.. Eval tables, histograms, wandb_alerts & paired item-ID row-level diff
  GET /api/sysmetrics?run=..        Hardware GPU/VRAM/Power/Energy & host CPU/RAM telemetry sparklines
  GET /api/sweeps[?id=..]           WAL-SQLite HPO sweeps, trials, Pareto front & condPED-ANOVA SVG
  GET /api/genai-traces[?id=..]     OTel GenAI v0.1.0 hierarchical traces, cost rollups & SVG waterfall
  GET /api/compliance               Full OSPO audit findings, grader-vaccine status & capsule scorecard
  GET /api/radar                    Quarantined Ecosystem Radar digest (or clean empty state)
  GET /api/query?q=..               Safe SQL-like run query & filter DSL (`nnharness.query`)
  GET /api/models                   LoggedModel multi-checkpoint ontology (`nnharness.models`)
  GET /api/roots                    Allowlisted `--roots` projects for Mission Control switching
  GET /api/artifact/<run>/<file>    Sandboxed allowlisted visual artifact (PNG/JPEG/WebP/sanitized SVG)
  GET /api/events                   Server-Sent Events (`text/event-stream`) with bounded history ring buffer
                                    & `Last-Event-ID` catch-up (supports `?once=1` for deterministic testing)
  POST /v1/traces                   Opt-in (`--collect-traces`) loopback-only OTLP/HTTP JSON trace collector (4 MiB cap)
"""
from __future__ import annotations

import argparse
import base64
import collections
import hashlib
import hmac
import html
import importlib.resources
import inspect
import json
import os
import re
import secrets
import selectors
import socket
import sqlite3
import sys
import threading
import time
import urllib.parse
import webbrowser
import zlib
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ._common import (
    atomic_write_json as _atomic_write_json,
    is_finite_num as _is_finite_num,
    is_reparse_or_symlink as _is_reparse_or_symlink,
    load_config_fast as _load_config_fast,
    safe_git as _safe_git,
    safe_json_loads as _safe_json_loads,
    safe_resolve_under as _safe_resolve_under,
)
from ._scrub import (
    is_sensitive_path as _is_sensitive_path,
    path_or_suffix_sensitive as _path_or_suffix_sensitive,
    scrub_config_fingerprint as _scrub_config_fingerprint,
    scrub_diff_text as _scrub_diff_text,
    scrub_obj as _scrub_obj,
    scrub_text as _scrub_text,
)
from .alerts import (
    _iso,
    load_config,
    read_json_safe,
    read_remote_spend,
    scan_alerts,
    verify_chain_readonly,
)
from .integrity import FREEZE_REL, INTEGRITY_REL, TAMPER_REL, read_tamper, tripwire_check
from .mcp_server import (
    _RpcError,
    collect_runs,
    compute_run_curve,
    compute_run_diff,
    query_failure_memory_and_lessons,
)
from .protection import detect_protection_level, protection_banner
from .score import validate_visual_artifact
from .telemetry import summarize_project_telemetry
from .version import VERSION

AUDIT_STACK_REL = ".claude/state/audit-stack.json"
MIRROR_DRIFT_REL = ".claude/state/mirror-drift.json"
GRADER_VACCINE_REL = ".claude/state/grader-vaccine.json"
CAPSULE_REL_CANDIDATES = (
    ".claude/state/capsule.json",
    ".claude/state/compliance-capsule.json",
    "experiments/capsule/scorecard.json",
)
RADAR_BRIEF_REL_CANDIDATES = (
    ".claude/state/radar_brief.json",
    "experiments/radar/radar_brief.json",
    ".claude/state/radar/radar_brief.json",
)
RADAR_STATE_REL_CANDIDATES = (
    ".claude/state/radar_state.json",
    "experiments/radar/radar_state.json",
)
_TPL_TOKEN_RE = re.compile(
    r"__(?:TITLE|PROJECT|MODE_LABEL|INLINE_CSS|STATIC_SNAPSHOT|INTERACTIVE_ENABLED|INLINE_JS)__"
)
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,160}$")
_ROUND_CAMPAIGN_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_TZ_COMPACT_RE = re.compile(r"([+-]\d{2})(\d{2})$")
_MAX_ROUND_DIFF_CHARS = 4000
_COUNTED_ROUND_STATUSES = ("keep", "revert", "crash", "clone_skipped", "guard_blocked", "confirmed")
_ROUND_DIFF_CACHE_LOCK = threading.Lock()
_ROUND_DIFF_CACHE: "collections.OrderedDict[Tuple[str, str, str, str], Optional[str]]" = collections.OrderedDict()


def _safe_json_for_script(obj: Any) -> str:
    """Serialize JSON safely for embedding inside `<script>` tags (prevents `</script>` XSS)."""
    raw = json.dumps(obj, separators=(",", ":"), default=str)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


_MAX_JSONL_BYTES = 8 * 1024 * 1024
_MAX_JSONL_ROWS = 20000


def _safe_resolve_file(
    base: Path,
    target: Path,
    root: Path,
    cfg: Dict[str, Any],
) -> Optional[Path]:
    """Resolve `target` strictly inside `base`, rejecting symlinks/reparse points and sealed/sensitive paths."""
    resolved = _safe_resolve_under(base, target, allow_missing=False)
    if resolved is None or not resolved.is_file() or _is_reparse_or_symlink(resolved):
        return None
    root_res = Path(root).resolve()
    try:
        rel = resolved.relative_to(root_res).as_posix()
    except ValueError:
        rel = str(resolved)
    if _is_sensitive_path(rel, cfg) or _path_or_suffix_sensitive(str(resolved), cfg):
        return None
    return resolved


def _safe_read_json_under(
    base: Path,
    target: Path,
    root: Path,
    cfg: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    resolved = _safe_resolve_file(base, target, root, cfg)
    if resolved is None:
        return None
    return read_json_safe(resolved)


def _safe_read_text_under(
    base: Path,
    target: Path,
    root: Path,
    cfg: Dict[str, Any],
    *,
    max_bytes: int = 128 * 1024,
    tail: bool = False,
) -> Optional[str]:
    resolved = _safe_resolve_file(base, target, root, cfg)
    if resolved is None:
        return None
    try:
        with open(resolved, "rb") as f:
            if tail:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                start = max(0, size - max_bytes)
                f.seek(start)
                raw = f.read(max_bytes)
            else:
                raw = f.read(max_bytes)
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None


def _read_jsonl_safe(
    path: Path,
    *,
    max_bytes: int = _MAX_JSONL_BYTES,
    max_rows: int = _MAX_JSONL_ROWS,
    base_dir: Optional[Path] = None,
    root: Optional[Path] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Stream JSONL up to bounded byte & row limits, refusing symlinks/reparse points and sealed paths."""
    p = Path(path)
    if _is_reparse_or_symlink(p) or _is_reparse_or_symlink(p.parent):
        return []
    if base_dir is not None and root is not None:
        resolved = _safe_resolve_file(base_dir, p, root, cfg or {})
        if resolved is None:
            return []
        p = resolved
    elif not p.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    bytes_read = 0
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                bytes_read += len(ln.encode("utf-8", errors="replace"))
                if bytes_read > max_bytes or len(rows) >= max_rows:
                    break
                s = ln.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        rows.append(obj)
                except ValueError:
                    pass
    except OSError:
        return []
    return rows


def _compute_pareto_ids(runs: List[Dict[str, Any]], maximize: bool) -> List[Dict[str, Any]]:
    """Compute Pareto frontier over `(metric_value, cost)` in O(N log N) via sort-and-sweep skyline.

    Preserves exact tie semantics: two distinct runs with identical `(cost, metric_value)` do not
    dominate each other, while any run with equal cost and strictly worse quality or strictly higher
    cost and worse-or-equal quality is excluded.
    """
    candidates: List[Tuple[Dict[str, Any], float, float, str]] = []
    for r in runs:
        if r.get("constraints_ok") is False:
            continue
        mv = r.get("metric_value")
        if mv is None or not _is_finite_num(mv):
            continue
        cost_key = "duration_s"
        cost = r.get("duration_s")
        if cost is None or not _is_finite_num(cost):
            cost_key = "vram_gb"
            cost = r.get("vram_gb")
        if cost is None or not _is_finite_num(cost):
            continue
        candidates.append((r, float(mv), float(cost), cost_key))

    if not candidates:
        return []

    # Sort by cost ascending, then quality best-first (maximize -> -q, minimize -> +q), then run_id
    candidates.sort(key=lambda item: (item[2], -item[1] if maximize else item[1], str(item[0].get("run_id") or "")))

    frontier: List[Dict[str, Any]] = []
    best_prev_q: Optional[float] = None
    n = len(candidates)
    idx = 0
    while idx < n:
        cur_cost = candidates[idx][2]
        group_best_q = candidates[idx][1]
        # Find end of equal-cost group
        end = idx + 1
        while end < n and candidates[end][2] == cur_cost:
            end += 1

        dominated_by_lower_cost = (
            best_prev_q is not None
            and ((best_prev_q >= group_best_q) if maximize else (best_prev_q <= group_best_q))
        )
        if not dominated_by_lower_cost:
            for k in range(idx, end):
                r, q, c, ckey = candidates[k]
                if q != group_best_q:
                    break
                frontier.append({
                    "run_id": r["run_id"],
                    "name": r["name"],
                    "metric_value": q,
                    "cost": c,
                    "cost_key": ckey,
                    "independently_scored": bool(r.get("independently_scored")),
                })
            best_prev_q = group_best_q
        idx = end

    return frontier


_INTEGRITY_CACHE_LOCK = threading.Lock()
_INTEGRITY_CACHE: "collections.OrderedDict[Tuple[str, bool], Tuple[Any, Dict[str, Any]]]" = collections.OrderedDict()

_STATE_CACHE_LOCK = threading.Lock()
_STATE_SNAPSHOT_CACHE: "collections.OrderedDict[Tuple[str, bool], Tuple[float, Any, Any, int, Dict[str, Any]]]" = collections.OrderedDict()
_STATE_BUILD_LOCKS_GUARD = threading.Lock()
_STATE_BUILD_LOCKS: Dict[Tuple[str, bool], threading.Lock] = {}
_STATE_CACHE_TTL_S = 1.0
_LARGE_RUNS_THRESHOLD = 100
_LARGE_RUNS_TTL_S = 3.0

_RUNS_BASE_CACHE_LOCK = threading.Lock()
_RUNS_BASE_CACHE: "collections.OrderedDict[Tuple[str, int, int], Tuple[float, Any, Dict[str, Any]]]" = collections.OrderedDict()
_RUNS_BUILD_LOCKS_GUARD = threading.Lock()
_RUNS_BUILD_LOCKS: Dict[Tuple[str, int, int], threading.Lock] = {}

_RUNS_REV_CACHE_LOCK = threading.Lock()
_RUNS_REV_CACHE: "collections.OrderedDict[Tuple[str, str], Tuple[float, Tuple[bool, int, int], int, str]]" = collections.OrderedDict()


def _get_state_build_lock(skey: Tuple[str, bool]) -> threading.Lock:
    with _STATE_BUILD_LOCKS_GUARD:
        lk = _STATE_BUILD_LOCKS.get(skey)
        if lk is None:
            if len(_STATE_BUILD_LOCKS) >= 128:
                _STATE_BUILD_LOCKS.clear()
            lk = threading.Lock()
            _STATE_BUILD_LOCKS[skey] = lk
        return lk


def _get_runs_build_lock(rkey: Tuple[str, int, int]) -> threading.Lock:
    with _RUNS_BUILD_LOCKS_GUARD:
        lk = _RUNS_BUILD_LOCKS.get(rkey)
        if lk is None:
            if len(_RUNS_BUILD_LOCKS) >= 128:
                _RUNS_BUILD_LOCKS.clear()
            lk = threading.Lock()
            _RUNS_BUILD_LOCKS[rkey] = lk
        return lk


def _stat_sig(path: Path) -> Tuple[bool, int, int]:
    try:
        st = path.stat()
        return (True, int(st.st_size), int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))))
    except OSError:
        return (False, 0, 0)


def _compute_runs_rev(root: Path, cfg: Dict[str, Any]) -> str:
    """Stat-based revision hash over run directories, throttled by `runs_dir` mtime/TTL on large projects."""
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    rdir_sig = _stat_sig(runs_dir)
    ckey = (str(root), str(runs_dir))
    now_mono = time.monotonic()
    with _RUNS_REV_CACHE_LOCK:
        hit = _RUNS_REV_CACHE.get(ckey)
        if hit is not None:
            ts_m, prev_dir_sig, prev_cnt, prev_rev = hit
            if prev_cnt > _LARGE_RUNS_THRESHOLD and prev_dir_sig == rdir_sig and (now_mono - ts_m) < _LARGE_RUNS_TTL_S:
                _RUNS_REV_CACHE.move_to_end(ckey)
                return prev_rev

    h = hashlib.sha256()
    cnt = 0
    if runs_dir.is_dir():
        try:
            entries: List[str] = []
            with os.scandir(runs_dir) as it:
                for e in it:
                    if not e.name.startswith((".", "_")) and not e.is_symlink() and e.is_dir(follow_symlinks=False):
                        entries.append(e.name)
            entries.sort()
        except OSError:
            entries = []
        cnt = len(entries)
        for name in entries:
            rd = runs_dir / name
            h.update(name.encode("utf-8", errors="replace"))
            for fn in ("manifest.json", "heartbeat.json", "result.json", "score.json", "metrics.jsonl"):
                ex, sz, mt = _stat_sig(rd / fn)
                if ex:
                    h.update(f":{fn}:{sz}:{mt}".encode("ascii"))
            h.update(b"\n")
    rev = h.hexdigest()[:16]
    done_mono = time.monotonic()
    with _RUNS_REV_CACHE_LOCK:
        while len(_RUNS_REV_CACHE) >= 64:
            _RUNS_REV_CACHE.popitem(last=False)
        _RUNS_REV_CACHE[ckey] = (done_mono, rdir_sig, cnt, rev)
    return rev


def _compute_lineage_rev(root: Path) -> str:
    """Cheap stat-based revision hash over campaign state/ledgers/failure-memory/lessons."""
    h = hashlib.sha256()
    loop_root = root / "experiments" / "loop"
    if loop_root.is_dir():
        try:
            cdirs = sorted(d for d in loop_root.iterdir() if d.is_dir() and not _is_reparse_or_symlink(d))
        except OSError:
            cdirs = []
        for cdir in cdirs:
            h.update(cdir.name.encode("utf-8", errors="replace"))
            for fn in ("state.json", "ledger.jsonl", "map_elites.json", "uct_tree.json", "DEAD_ENDS.md", "failure-memory.jsonl", "cache-pacing.json"):
                ex, sz, mt = _stat_sig(cdir / fn)
                if ex:
                    h.update(f":{fn}:{sz}:{mt}".encode("ascii"))
            h.update(b"\n")
    for p in (root / "DEAD_ENDS.md", root / "experiments" / "DEAD_ENDS.md", root / ".nnharness" / "failure-memory.jsonl", root / ".nnharness" / "lessons.jsonl"):
        ex, sz, mt = _stat_sig(p)
        if ex:
            h.update(f"{p.name}:{sz}:{mt}\n".encode("utf-8", errors="replace"))
    return h.hexdigest()[:16]


def _integrity_cache_sig(root: Path, cfg: Dict[str, Any]) -> Any:
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    score_sigs: List[Tuple[str, int, int]] = []
    if runs_dir.is_dir():
        try:
            with os.scandir(runs_dir) as it:
                rnames = sorted(e.name for e in it if not e.name.startswith((".", "_")) and not e.is_symlink() and e.is_dir(follow_symlinks=False))
        except OSError:
            rnames = []
        for rn in rnames:
            ex, sz, mt = _stat_sig(runs_dir / rn / "score.json")
            if ex:
                score_sigs.append((rn, sz, mt))
    ledger_sigs: List[Tuple[str, int, int]] = []
    loop_root = root / "experiments" / "loop"
    if loop_root.is_dir():
        for lp in sorted(loop_root.glob("*/ledger.jsonl")):
            ex, sz, mt = _stat_sig(lp)
            if ex:
                ledger_sigs.append((lp.parent.name, sz, mt))
    # Stat-fast tripwire (<2ms) catches live frozen-file edits without hashing checkpoints
    tw = tripwire_check(root, cfg, record_tamper=False, full_hash=False)
    return (
        _stat_sig(root / INTEGRITY_REL),
        _stat_sig(root / FREEZE_REL),
        _stat_sig(root / TAMPER_REL),
        tuple(score_sigs),
        tuple(ledger_sigs),
        bool(tw.get("ok", True)),
        tuple(tw.get("changed") or ()),
        tuple(tw.get("missing") or ()),
        tuple(tw.get("region_changed") or ()),
    )


def _cached_verify_integrity(
    root: Path,
    cfg: Dict[str, Any],
    *,
    verify_checkpoints: bool = False,
) -> Tuple[Dict[str, Any], Any, bool]:
    """Stat-cached read-only integrity check avoiding GB-checkpoint re-hashing on SSE ticks."""
    key = (str(root), bool(verify_checkpoints))
    sig = _integrity_cache_sig(root, cfg)
    with _INTEGRITY_CACHE_LOCK:
        hit = _INTEGRITY_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            _INTEGRITY_CACHE.move_to_end(key)
            return dict(hit[1]), sig, True
    res = verify_chain_readonly(root, cfg, verify_checkpoints=verify_checkpoints)
    with _INTEGRITY_CACHE_LOCK:
        while len(_INTEGRITY_CACHE) >= 64:
            _INTEGRITY_CACHE.popitem(last=False)
        _INTEGRITY_CACHE[key] = (sig, dict(res))
    return res, sig, False


def _collect_ospo_audit_summary(root: Path, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Read `.claude/state/audit-stack.json` strictly read-only into a sanitized dashboard summary."""
    cfg_eff = cfg if isinstance(cfg, dict) else load_config(root)
    raw = _safe_read_json_under(root, root / AUDIT_STACK_REL, root, cfg_eff)
    if not isinstance(raw, dict):
        return {
            "available": False,
            "status": "not_run",
            "ok": None,
            "policy": None,
            "verification_tier": None,
            "critical_count": 0,
            "high_count": 0,
            "finding_count": 0,
            "active_waivers": 0,
            "expired_waivers": 0,
            "top_rules": [],
            "scanned_at": None,
        }

    findings = [f for f in (raw.get("findings") or []) if isinstance(f, dict)]
    crit_c = sum(1 for f in findings if str(f.get("severity") or "").lower() == "critical" and not f.get("waived"))
    high_c = sum(1 for f in findings if str(f.get("severity") or "").lower() == "high" and not f.get("waived"))
    _summary_obj = raw.get("summary")
    summary_obj: Dict[str, Any] = _summary_obj if isinstance(_summary_obj, dict) else {}
    _cbs = raw.get("counts_by_severity")
    cbs: Dict[str, Any] = _cbs if isinstance(_cbs, dict) else {}
    for src_counts in (summary_obj, cbs):
        if isinstance(src_counts.get("critical"), int) and crit_c == 0:
            crit_c = int(src_counts["critical"])
        if isinstance(src_counts.get("high"), int) and high_c == 0:
            high_c = int(src_counts["high"])

    _waivers_obj = raw.get("waivers")
    waivers_obj: Dict[str, Any] = _waivers_obj if isinstance(_waivers_obj, dict) else {}
    expired_w = int(
        raw.get("expired_waivers")
        or summary_obj.get("expired_waivers_count")
        or len(waivers_obj.get("expired") or [])
        or 0
    )
    if not expired_w:
        expired_w = sum(1 for f in findings if str(f.get("rule_id") or f.get("code") or "") == "EXPIRED_WAIVER")
    active_w = int(
        raw.get("active_waivers")
        or waivers_obj.get("active_count")
        or len(waivers_obj.get("applied") or [])
        or len(raw.get("waivers_applied") or [])
        or 0
    )
    ok_flag = bool(raw.get("ok")) if "ok" in raw else (crit_c == 0 and high_c == 0)
    status = "pass" if ok_flag else ("fail" if crit_c > 0 else "warn")

    top_rules: List[str] = []
    for f in findings:
        rid = str(f.get("rule_id") or f.get("code") or f.get("id") or "").strip()
        if rid and rid not in top_rules and not f.get("waived"):
            top_rules.append(rid[:64])
        if len(top_rules) >= 6:
            break

    return {
        "available": True,
        "status": status,
        "ok": ok_flag,
        "policy": str(raw.get("policy") or "commercial"),
        "verification_tier": str(raw.get("verification_tier") or raw.get("tier") or "prod-verified"),
        "critical_count": crit_c,
        "high_count": high_c,
        "finding_count": len(findings),
        "active_waivers": active_w,
        "expired_waivers": expired_w,
        "top_rules": top_rules,
        "scanned_at": raw.get("audited_at") or raw.get("scanned_at") or raw.get("at"),
    }


def _collect_mirror_sync_summary(root: Path, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Read `.claude/state/mirror-drift.json` and read-only WAL SQLite metadata without mutating disk."""
    raw_drift = _safe_read_json_under(root, root / MIRROR_DRIFT_REL, root, cfg)
    drift_available = isinstance(raw_drift, dict)
    resolved = bool(raw_drift.get("resolved")) if isinstance(raw_drift, dict) else False
    raw_findings = [f for f in ((raw_drift or {}).get("findings") or []) if isinstance(f, dict)]
    drift_count = 0 if resolved else (
        len(raw_findings) if raw_findings else (
            int((raw_drift or {}).get("drift_count") or 0) if (raw_drift or {}).get("has_drift") else 0
        )
    )
    has_drift = drift_count > 0

    safe_findings = [
        {
            "kind": str(f.get("kind") or "drift"),
            "run_id": str(f.get("run_id") or ""),
            "severity": str(f.get("severity") or "critical"),
            "message": str(f.get("message") or "")[:240],
        }
        for f in raw_findings[:10]
    ]

    runs_dir = root / (cfg.get("runs_dir") or "runs")
    db_path = runs_dir / "metrics.sqlite"
    sqlite_present = db_path.is_file()
    sqlite_meta: Dict[str, str] = {}
    if sqlite_present:
        try:
            uri = f"{db_path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=0.5)
            try:
                for k, v in conn.execute("SELECT key, value FROM sync_meta").fetchall():
                    sqlite_meta[str(k)] = str(v)
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            pass

    if has_drift:
        status = "drift"
    elif drift_available or sqlite_present:
        status = "synced"
    else:
        status = "idle"

    return {
        "status": status,
        "has_drift": has_drift,
        "drift_count": drift_count,
        "findings": safe_findings,
        "checked_at": (raw_drift or {}).get("checked_at") if drift_available else None,
        "remote_runs_checked": int((raw_drift or {}).get("remote_runs_checked") or 0) if drift_available else 0,
        "sqlite_present": sqlite_present,
        "sqlite_journal_mode": sqlite_meta.get("journal_mode"),
        "sqlite_runs_synced": int(sqlite_meta["runs_synced"]) if sqlite_meta.get("runs_synced", "").isdigit() else None,
        "last_sync_ts": sqlite_meta.get("last_sync_ts"),
    }


_GUARD_LOG_REL = ".claude/state/guard.log"


def _collect_watchman_latency(root: Path, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Summarize Watchman hook latency & decisions from `.claude/state/guard.log` tail (strictly read-only)."""
    raw = _safe_read_text_under(root, root / _GUARD_LOG_REL, root, cfg, max_bytes=128 * 1024, tail=True)
    if not raw:
        return {
            "available": False,
            "samples": 0,
            "p50_ms": None,
            "p95_ms": None,
            "max_ms": None,
            "mean_ms": None,
            "deny_count": 0,
            "ask_count": 0,
            "allow_count": 0,
        }
    latencies: List[float] = []
    deny_cnt = 0
    ask_cnt = 0
    allow_cnt = 0
    lines = raw.splitlines()[-500:]
    for ln in lines:
        s = ln.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        dec = str(obj.get("decision") or "").lower()
        if dec == "deny":
            deny_cnt += 1
        elif dec == "ask":
            ask_cnt += 1
        elif dec == "allow":
            allow_cnt += 1
        ms = obj.get("elapsed_ms") if obj.get("elapsed_ms") is not None else obj.get("latency_ms")
        if ms is not None and _is_finite_num(ms):
            fms = float(ms)
            if fms >= 0.0:
                latencies.append(fms)
    if not latencies:
        return {
            "available": (deny_cnt + ask_cnt + allow_cnt) > 0,
            "samples": 0,
            "p50_ms": None,
            "p95_ms": None,
            "max_ms": None,
            "mean_ms": None,
            "deny_count": deny_cnt,
            "ask_count": ask_cnt,
            "allow_count": allow_cnt,
        }
    latencies.sort()
    n = len(latencies)
    p50 = latencies[min(n - 1, int(0.50 * (n - 1)))]
    p95 = latencies[min(n - 1, int(0.95 * (n - 1)))]
    return {
        "available": True,
        "samples": n,
        "p50_ms": round(p50, 2),
        "p95_ms": round(p95, 2),
        "max_ms": round(latencies[-1], 2),
        "mean_ms": round(sum(latencies) / float(n), 2),
        "deny_count": deny_cnt,
        "ask_count": ask_cnt,
        "allow_count": allow_cnt,
    }


def collect_dashboard_state(root: Path, *, verify_checkpoints: bool = False) -> Dict[str, Any]:
    """Collect the primary live state snapshot for `GET /api/state` and `GET /api/events`.

    Uses a single-flight locked server-side snapshot cache keyed by `(runs_rev, lineage_rev,
    integrity_sig, scrub_fp)` with fast large-project (>100 runs) throttling so 2,000-run warm
    polls complete in <50ms while any tamper/config/audit/runs_dir edit invalidates immediately.
    """
    root = Path(root).resolve()
    cfg = load_config(root)
    scrub_fp = _scrub_config_fingerprint(cfg)
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    cfg_sig = _stat_sig(root / ".claude" / "nn-training.json")
    audit_sig = _stat_sig(root / AUDIT_STACK_REL)
    drift_sig = _stat_sig(root / MIRROR_DRIFT_REL)
    sqlite_sig = _stat_sig(runs_dir / "metrics.sqlite")
    guard_sig = _stat_sig(root / _GUARD_LOG_REL)
    loop_sig = _stat_sig(root / "experiments" / "loop")
    fast_sig = (
        _stat_sig(root / INTEGRITY_REL),
        _stat_sig(root / FREEZE_REL),
        _stat_sig(root / TAMPER_REL),
        _stat_sig(runs_dir),
        cfg_sig,
        audit_sig,
        drift_sig,
        sqlite_sig,
        guard_sig,
        loop_sig,
        scrub_fp,
    )
    skey = (str(root), bool(verify_checkpoints))
    now_mono = time.monotonic()

    # Fast-path for large projects (>100 runs): avoid 10k per-file stats on warm polls within TTL
    with _STATE_CACHE_LOCK:
        cached_fast = _STATE_SNAPSHOT_CACHE.get(skey)
        if cached_fast is not None:
            c_ts, c_fast_sig, _c_full_sig, c_run_cnt, c_snap = cached_fast
            if (
                c_run_cnt > _LARGE_RUNS_THRESHOLD
                and c_fast_sig == fast_sig
                and (now_mono - c_ts) < _LARGE_RUNS_TTL_S
            ):
                _STATE_SNAPSHOT_CACHE.move_to_end(skey)
                snap_copy = dict(c_snap)
                snap_copy["timestamp"] = _iso()
                snap_copy["ts"] = round(time.time(), 3)
                return snap_copy

    # Single-flight lock prevents thundering-herd cache misses under concurrent polls
    with _get_state_build_lock(skey):
        now_mono = time.monotonic()
        with _STATE_CACHE_LOCK:
            cached_fast2 = _STATE_SNAPSHOT_CACHE.get(skey)
            if cached_fast2 is not None:
                c_ts, c_fast_sig, _c_full_sig, c_run_cnt, c_snap = cached_fast2
                if (
                    c_run_cnt > _LARGE_RUNS_THRESHOLD
                    and c_fast_sig == fast_sig
                    and (now_mono - c_ts) < _LARGE_RUNS_TTL_S
                ):
                    _STATE_SNAPSHOT_CACHE.move_to_end(skey)
                    snap_copy = dict(c_snap)
                    snap_copy["timestamp"] = _iso()
                    snap_copy["ts"] = round(time.time(), 3)
                    return snap_copy

        integrity, ig_sig, ig_hit = _cached_verify_integrity(root, cfg, verify_checkpoints=verify_checkpoints)
        runs_rev = _compute_runs_rev(root, cfg)
        lineage_rev = _compute_lineage_rev(root)
        full_sig = (runs_rev, lineage_rev, ig_sig, cfg_sig, audit_sig, drift_sig, sqlite_sig, guard_sig, scrub_fp)

        if ig_hit:
            with _STATE_CACHE_LOCK:
                cached = _STATE_SNAPSHOT_CACHE.get(skey)
                if cached is not None and cached[2] == full_sig and (now_mono - cached[0]) < _STATE_CACHE_TTL_S:
                    _STATE_SNAPSHOT_CACHE.move_to_end(skey)
                    snap_copy = dict(cached[4])
                    snap_copy["timestamp"] = _iso()
                    snap_copy["ts"] = round(time.time(), 3)
                    return snap_copy

        return _build_dashboard_state_locked(
            root=root,
            cfg=cfg,
            skey=skey,
            fast_sig=fast_sig,
            full_sig=full_sig,
            integrity=integrity,
            runs_rev=runs_rev,
            lineage_rev=lineage_rev,
            verify_checkpoints=verify_checkpoints,
        )


def _build_dashboard_state_locked(
    *,
    root: Path,
    cfg: Dict[str, Any],
    skey: Tuple[str, bool],
    fast_sig: Any,
    full_sig: Any,
    integrity: Dict[str, Any],
    runs_rev: str,
    lineage_rev: str,
    verify_checkpoints: bool,
) -> Dict[str, Any]:

    pinfo = detect_protection_level(root, cfg)
    tamper = read_tamper(root)
    alerts_res = scan_alerts(root, cfg, verify_checkpoints=verify_checkpoints, precomputed_integrity=integrity)
    runs = collect_runs(root, cfg)
    spend = read_remote_spend(root, cfg)

    _mcfg = cfg.get("metric")
    mcfg: Dict[str, Any] = _mcfg if isinstance(_mcfg, dict) else {}
    m_name = mcfg.get("name") or "metric"
    m_dir = mcfg.get("direction") or "minimize"
    maximize = m_dir == "maximize"

    counts_by_state: Dict[str, int] = {}
    scored_count = 0
    best_run: Optional[Dict[str, Any]] = None
    for r in runs:
        st = str(r.get("state") or "unknown")
        counts_by_state[st] = counts_by_state.get(st, 0) + 1
        if r.get("independently_scored"):
            scored_count += 1
        if _is_finite_num(r.get("metric_value")) and r.get("constraints_ok") is not False:
            if best_run is None:
                best_run = r
            else:
                cur_v = float(r["metric_value"])
                best_v = float(best_run["metric_value"])
                if (maximize and cur_v > best_v) or (not maximize and cur_v < best_v):
                    best_run = r

    # Campaign budgets & ROI summary
    campaigns: List[Dict[str, Any]] = []
    total_usd = float(spend.get("committed_usd") or 0.0)
    total_tokens = 0
    total_gpu_hours = 0.0
    total_gain = 0.0
    loop_root = root / "experiments" / "loop"
    if loop_root.is_dir():
        for cdir in sorted(d for d in loop_root.iterdir() if d.is_dir()):
            cst = read_json_safe(cdir / "state.json")
            if not cst:
                continue
            _ctrs = cst.get("counters")
            ctrs: Dict[str, Any] = _ctrs if isinstance(_ctrs, dict) else {}
            _lims = cst.get("limits")
            lims: Dict[str, Any] = _lims if isinstance(_lims, dict) else {}
            usd = float(ctrs.get("usd") or 0.0)
            toks = int(ctrs.get("tokens") or 0)
            gpuh = float(ctrs.get("gpu_s") or 0.0) / 3600.0
            total_usd += usd
            total_tokens += toks
            total_gpu_hours += gpuh
            start_m = cst.get("start_mean")
            cur_m = (cst.get("baseline") or {}).get("mean")
            gain = None
            if start_m is not None and cur_m is not None and _is_finite_num(start_m) and _is_finite_num(cur_m):
                sign = 1.0 if (cst.get("direction") or m_dir) == "maximize" else -1.0
                gain = round(sign * (float(cur_m) - float(start_m)), 6)
                if gain > 0:
                    total_gain += gain
            campaigns.append({
                "name": cdir.name,
                "status": cst.get("status") or "unknown",
                "topology": cst.get("topology") or "linear",
                "start_mean": start_m,
                "best_mean": cur_m,
                "gain": gain,
                "stall": int(cst.get("stall") or 0),
                "runs_used": int(ctrs.get("runs") or 0),
                "usd": round(usd, 4),
                "tokens": toks,
                "gpu_hours": round(gpuh, 4),
                "limits": lims,
                "confirm_status": (cst.get("confirm") or {}).get("status"),
            })

    roi = {
        "total_usd": round(total_usd, 4),
        "remote_cap_usd": spend.get("cap_usd"),
        "remote_committed_usd": spend.get("committed_usd", 0.0),
        "remote_ratio": spend.get("ratio"),
        "total_tokens": total_tokens,
        "total_gpu_hours": round(total_gpu_hours, 4),
        "verified_gain": round(total_gain, 6),
        "gain_per_usd": round(total_gain / total_usd, 6) if total_usd > 0 and total_gain > 0 else None,
        "gain_per_run": round(total_gain / float(len(runs)), 6) if runs and total_gain > 0 else None,
    }

    telemetry_summary = summarize_project_telemetry(root, cfg)
    ospo_audit = _collect_ospo_audit_summary(root, cfg)
    mirror_sync = _collect_mirror_sync_summary(root, cfg)
    watchman_stats = _collect_watchman_latency(root, cfg)
    spike_runs_map: Dict[str, Dict[str, Any]] = {
        str(item["run_id"]): dict(item)
        for item in (telemetry_summary.get("grad_norm_spike_runs") or [])
        if isinstance(item, dict) and item.get("run_id")
    }
    for al in alerts_res.get("alerts") or []:
        if isinstance(al, dict) and al.get("code") == "GRAD_NORM_SPIKE" and al.get("run_id"):
            rid_k = str(al["run_id"])
            if rid_k not in spike_runs_map:
                _det = al.get("details")
                det: Dict[str, Any] = _det if isinstance(_det, dict) else {}
                spike_runs_map[rid_k] = {
                    "run_id": rid_k,
                    "spike_count": int(det.get("spike_count") or 1),
                    "first_spike": det.get("first_spike"),
                    "max_z": det.get("max_z"),
                }
    grad_norm_spikes = {
        "count": len(spike_runs_map),
        "runs": list(spike_runs_map.values())[:20],
    }

    # 3-Axis Assurance Vector: procedural integrity, statistical health, unfrozen surface
    tampered_any = bool(pinfo.get("tampered") or integrity.get("tampered") or tamper is not None)
    procedural_ok = bool(integrity.get("ok")) and (not tampered_any) and (ospo_audit.get("ok") is not False)
    vb_raw = alerts_res.get("val_budget")
    vb_status = str(vb_raw.get("status") or "").lower() if isinstance(vb_raw, dict) else ""
    if alerts_res["has_critical"] or vb_status in ("critical", "exhausted"):
        stat_health = "critical"
    elif alerts_res["has_warning"] or vb_status in ("high", "elevated", "warn") or len(spike_runs_map) > 0:
        stat_health = "warning"
    elif scored_count > 0:
        stat_health = "healthy"
    else:
        stat_health = "idle"
    frozen_cnt = len(cfg.get("frozen_paths") or [])
    sealed_cnt = len(cfg.get("sealed_paths") or [])
    region_cnt = len(cfg.get("region_locked_paths") or [])
    freeze_active = bool(integrity.get("freeze_hash"))
    surface_unfrozen = (not freeze_active) or (frozen_cnt == 0)
    assurance_vector = {
        "procedural_ok": procedural_ok,
        "statistical_health": stat_health,
        "unfrozen_surface": {
            "unfrozen": surface_unfrozen,
            "status": "unfrozen" if surface_unfrozen else "locked",
            "freeze_active": freeze_active,
            "frozen_paths_count": frozen_cnt,
            "sealed_paths_count": sealed_cnt,
            "region_locked_paths_count": region_cnt,
        },
    }

    state_obj = {
        "ok": True,
        "harness_version": VERSION,
        "project_name": root.name,
        "timestamp": _iso(),
        "ts": round(time.time(), 3),
        "runs_rev": runs_rev,
        "lineage_rev": lineage_rev,
        "metric": {"name": m_name, "direction": m_dir},
        "protection": {
            "level": pinfo.get("level", 0),
            "label": pinfo.get("label", ""),
            "platform": pinfo.get("platform", ""),
            "tampered": bool(pinfo.get("tampered") or tamper is not None),
            "banner": protection_banner(pinfo),
            "caveats": list(pinfo.get("caveats") or []),
        },
        "integrity": {
            "ok": bool(integrity.get("ok")),
            "chain_ok": bool(integrity.get("chain_ok", integrity.get("ok"))),
            "tampered": bool(integrity.get("tampered") or tamper is not None),
            "chain_tip": integrity.get("chain_tip") or "",
            "freeze_hash": integrity.get("freeze_hash") or "",
            "events": int(integrity.get("events", 0)),
            "issues": list(integrity.get("issues") or [])[:10],
        },
        "assurance_vector": assurance_vector,
        "watchman": watchman_stats,
        "summary": {
            "total_runs": len(runs),
            "independently_scored": scored_count,
            "counts_by_state": counts_by_state,
            "best_run": {
                "run_id": best_run["run_id"],
                "name": best_run["name"],
                "metric_value": best_run["metric_value"],
                "metric_source": best_run["metric_source"],
            } if best_run else None,
        },
        "roi": roi,
        "val_budget": alerts_res.get("val_budget"),
        "cache_pacing": alerts_res.get("cache_pacing"),
        "telemetry": telemetry_summary,
        "grad_norm_spikes": grad_norm_spikes,
        "ospo_audit": ospo_audit,
        "mirror_sync": mirror_sync,
        "campaigns": campaigns,
        "rounds_summary": _collect_rounds_summary_compact(root, cfg),
        "alerts": {
            "count": alerts_res["alert_count"],
            "has_critical": alerts_res["has_critical"],
            "has_warning": alerts_res["has_warning"],
            "counts_by_severity": alerts_res["counts_by_severity"],
            "items": alerts_res["alerts"],
        },
    }
    state_obj = _scrub_obj(state_obj, cfg, redact_paths=False)
    done_mono = time.monotonic()
    with _STATE_CACHE_LOCK:
        while len(_STATE_SNAPSHOT_CACHE) >= 64:
            _STATE_SNAPSHOT_CACHE.popitem(last=False)
        _STATE_SNAPSHOT_CACHE[skey] = (done_mono, fast_sig, full_sig, len(runs), dict(state_obj))
    return state_obj


def _get_cached_runs_base(
    root: Path,
    cfg: Dict[str, Any],
    *,
    max_curves: int = 12,
    curve_points: int = 60,
) -> Dict[str, Any]:
    """Build or reuse cached ranked runs, Pareto frontier, curves & discrepancies for pagination."""
    runs_rev = _compute_runs_rev(root, cfg)
    cfg_sig = _stat_sig(root / ".claude" / "nn-training.json")
    scrub_fp = _scrub_config_fingerprint(cfg)
    sig = (runs_rev, cfg_sig, scrub_fp)
    rkey = (str(root), int(max_curves), int(curve_points))
    now_mono = time.monotonic()

    with _RUNS_BASE_CACHE_LOCK:
        hit = _RUNS_BASE_CACHE.get(rkey)
        if hit is not None and hit[1] == sig:
            _RUNS_BASE_CACHE.move_to_end(rkey)
            return hit[2]

    with _get_runs_build_lock(rkey):
        with _RUNS_BASE_CACHE_LOCK:
            hit2 = _RUNS_BASE_CACHE.get(rkey)
            if hit2 is not None and hit2[1] == sig:
                _RUNS_BASE_CACHE.move_to_end(rkey)
                return hit2[2]

        _mcfg = cfg.get("metric")
        mcfg: Dict[str, Any] = _mcfg if isinstance(_mcfg, dict) else {}
        m_name = mcfg.get("name") or "metric"
        m_dir = mcfg.get("direction") or "minimize"
        maximize = m_dir == "maximize"

        runs = collect_runs(root, cfg)

        def _sort_key(r: Dict[str, Any]) -> Tuple[int, int, float]:
            has_v = 0 if _is_finite_num(r.get("metric_value")) else 1
            feas = 0 if r.get("constraints_ok") is not False else 1
            val = float(r["metric_value"]) if has_v == 0 else 0.0
            return (has_v, feas, -val if maximize else val)

        runs.sort(key=_sort_key)
        pareto = _compute_pareto_ids(runs, maximize)
        pareto_ids = {p["run_id"] for p in pareto}
        for r in runs:
            r["pareto"] = r["run_id"] in pareto_ids

        curves: Dict[str, Any] = {}
        selected_ids: List[str] = []
        for r in runs[:max_curves]:
            selected_ids.append(r["run_id"])
        newest = sorted(runs, key=lambda r: r.get("created_ts") or 0.0, reverse=True)
        for r in newest[:max_curves]:
            if r["run_id"] not in selected_ids and len(selected_ids) < max_curves:
                selected_ids.append(r["run_id"])

        for rid in selected_ids:
            try:
                c = compute_run_curve(root, cfg, rid, points=curve_points)
                if c.get("series"):
                    curves[rid] = c["series"]
            except _RpcError:
                pass

        discrepancies = [
            {
                "run_id": r["run_id"],
                "name": r["name"],
                "evaluator": r["metric_value"],
                "trainer": r["trainer_reported_value"],
                "delta": r["discrepancy"],
            }
            for r in runs
            if r.get("independently_scored") and _is_finite_num(r.get("discrepancy")) and abs(float(r["discrepancy"])) > 1e-6
        ]

        base_obj: Dict[str, Any] = {
            "metric": {"name": m_name, "direction": m_dir},
            "runs": runs,
            "pareto_frontier": pareto,
            "curves": curves,
            "discrepancies": discrepancies,
        }
        with _RUNS_BASE_CACHE_LOCK:
            while len(_RUNS_BASE_CACHE) >= 32:
                _RUNS_BASE_CACHE.popitem(last=False)
            _RUNS_BASE_CACHE[rkey] = (now_mono, sig, base_obj)
        return base_obj


def collect_runs_payload(
    root: Path,
    *,
    max_curves: int = 12,
    curve_points: int = 60,
    limit: Optional[int] = None,
    offset: int = 0,
) -> Dict[str, Any]:
    """Collect ranked runs (with cached server-side pagination), downsampled curves, and Pareto frontier."""
    root = Path(root).resolve()
    cfg = load_config(root)
    base = _get_cached_runs_base(root, cfg, max_curves=max_curves, curve_points=curve_points)
    all_runs: List[Dict[str, Any]] = base["runs"]
    total = len(all_runs)
    eff_offset = max(0, int(offset or 0))
    eff_limit: Optional[int] = None
    if limit is not None:
        eff_limit = max(1, min(1000, int(limit)))
        page_slice = all_runs[eff_offset : eff_offset + eff_limit]
    else:
        page_slice = all_runs[eff_offset:] if eff_offset > 0 else all_runs
    page_runs = [dict(r) for r in page_slice]
    has_more = (eff_offset + len(page_runs)) < total

    runs_dir = (root / (cfg.get("runs_dir") or "runs")).resolve()
    for r in page_runs:
        rid = str(r.get("run_id") or "")
        if not rid:
            continue
        rdir = _safe_resolve_under(runs_dir, Path(rid), allow_missing=False)
        if rdir is not None and rdir.is_dir():
            cfg_obj = _safe_read_json_under(rdir, rdir / "config.json", root, cfg)
            if isinstance(cfg_obj, dict):
                r["config"] = _scrub_obj(cfg_obj, cfg, redact_paths=False)
            res_obj = _safe_read_json_under(rdir, rdir / "result.json", root, cfg)
            if isinstance(res_obj, dict):
                extra_m = res_obj.get("metrics") or res_obj.get("extra") or {}
                if isinstance(extra_m, dict) and _is_finite_num(extra_m.get("mfu")) and "mfu" not in r:
                    r["mfu"] = float(extra_m["mfu"])

    payload = {
        "ok": True,
        "metric": base["metric"],
        "total_runs": total,
        "total": total,
        "limit": eff_limit,
        "offset": eff_offset,
        "has_more": has_more,
        "runs": page_runs,
        "pareto_frontier": base["pareto_frontier"],
        "curves": base["curves"],
        "discrepancies": base["discrepancies"],
    }
    return _scrub_obj(payload, cfg, redact_paths=False)


def collect_lineage_payload(root: Path) -> Dict[str, Any]:
    """Collect campaign search topologies (linear, branch-on-stall, MAP-Elites, UCT tree) + FailureMemory/DEAD_ENDS."""
    root = Path(root).resolve()
    cfg = load_config(root)
    campaigns_out: List[Dict[str, Any]] = []
    loop_root = root / "experiments" / "loop"
    if loop_root.is_dir() and not _is_reparse_or_symlink(loop_root):
        for cdir in sorted(d for d in loop_root.iterdir() if d.is_dir() and not _is_reparse_or_symlink(d)):
            st = _safe_read_json_under(cdir, cdir / "state.json", root, cfg) or {}
            led = _read_jsonl_safe(cdir / "ledger.jsonl", base_dir=cdir, root=root, cfg=cfg)
            me_data = _safe_read_json_under(cdir, cdir / "map_elites.json", root, cfg) or st.get("map_elites")
            uct_data = _safe_read_json_under(cdir, cdir / "uct_tree.json", root, cfg) or st.get("uct_tree")
            brancher_data = st.get("brancher")

            # Build linear/DAG nodes & edges from ledger.jsonl
            nodes: List[Dict[str, Any]] = []
            edges: List[Dict[str, Any]] = []
            base_commit = st.get("base_commit") or "root"
            nodes.append({
                "id": "iter-0",
                "label": "baseline",
                "status": "baseline",
                "commit": base_commit[:10] if isinstance(base_commit, str) else "root",
                "score": st.get("start_mean"),
                "delta": 0.0,
                "parent": None,
            })
            commit_to_node = {base_commit: "iter-0"}
            for row in led:
                if row.get("type") != "iteration":
                    continue
                it = row.get("iter")
                nid = f"iter-{it}"
                parent_sha = row.get("base") or base_commit
                parent_id = commit_to_node.get(parent_sha, "iter-0")
                status = str(row.get("status") or "unknown")
                commit = row.get("commit")
                if status == "keep" and commit:
                    commit_to_node[commit] = nid
                nodes.append({
                    "id": nid,
                    "iter": it,
                    "label": _scrub_text(str(row.get("title") or f"iter {it}"), cfg, redact_paths=True)[:60],
                    "status": status,
                    "commit": commit[:10] if isinstance(commit, str) else None,
                    "score": row.get("mean") if row.get("mean") is not None else row.get("score"),
                    "delta": row.get("delta"),
                    "parent": parent_id,
                    "why": _scrub_text(str(row.get("why") or ""), cfg, redact_paths=True)[:160],
                })
                edges.append({"from": parent_id, "to": nid, "status": status})

            camp_dead_ends = ""
            raw_camp_de = _safe_read_text_under(cdir, cdir / "DEAD_ENDS.md", root, cfg, max_bytes=32 * 1024)
            if raw_camp_de:
                camp_dead_ends = _scrub_text(raw_camp_de[:8000], cfg, redact_paths=True)

            campaigns_out.append({
                "name": cdir.name,
                "status": st.get("status") or "unknown",
                "topology": st.get("topology") or ("tree" if uct_data else ("map-elites" if me_data else "linear")),
                "base_commit": base_commit,
                "kept_commit": st.get("kept_commit"),
                "start_mean": st.get("start_mean"),
                "best_mean": (st.get("baseline") or {}).get("mean"),
                "nodes": nodes,
                "edges": edges,
                "brancher": brancher_data if isinstance(brancher_data, dict) else None,
                "map_elites": me_data if isinstance(me_data, dict) else None,
                "uct_tree": uct_data if isinstance(uct_data, dict) else None,
                "dead_ends_md": camp_dead_ends,
            })

    fm = query_failure_memory_and_lessons(root, query="", limit=50)
    dead_ends_candidates: List[Tuple[Path, Path]] = [
        (root, root / "DEAD_ENDS.md"),
        (root / "experiments", root / "experiments" / "DEAD_ENDS.md"),
    ]
    if loop_root.is_dir() and not _is_reparse_or_symlink(loop_root):
        for cdir in sorted(d for d in loop_root.iterdir() if d.is_dir() and not _is_reparse_or_symlink(d)):
            dead_ends_candidates.append((cdir, cdir / "DEAD_ENDS.md"))

    dead_ends_parts: List[str] = []
    dead_ends_files: List[str] = []
    for base_d, cand in dead_ends_candidates:
        txt = _safe_read_text_under(base_d, cand, root, cfg, max_bytes=64 * 1024)
        if not txt or not txt.strip():
            continue
        clean_txt = _scrub_text(txt.strip(), cfg, redact_paths=True)
        try:
            rel = cand.relative_to(root).as_posix()
        except ValueError:
            rel = cand.as_posix()
        dead_ends_files.append(rel)
        dead_ends_parts.append(clean_txt if len(dead_ends_candidates) == 1 else f"<!-- {rel} -->\n{clean_txt}")
    dead_ends_md = _scrub_text("\n\n".join(dead_ends_parts)[:12000], cfg, redact_paths=True)

    payload = {
        "ok": True,
        "campaigns": campaigns_out,
        "failure_memory": fm["failures"],
        "lessons": fm["lessons"],
        "total_failures": fm["total_failures"],
        "total_lessons": fm["total_lessons"],
        "dead_ends_files": dead_ends_files,
        "dead_ends_md": dead_ends_md,
    }
    return _scrub_obj(payload, cfg, redact_paths=False)


# ------------------------------------------------------------------ Unified Campaign Rounds Timeline Collector


def _validate_campaign_name_param(raw_name: str) -> Tuple[Optional[str], Optional[str]]:
    """Strictly validate a campaign name parameter against path traversal and `^[A-Za-z0-9._-]{1,80}$`."""
    if not isinstance(raw_name, str):
        return None, "campaign must be a string"
    low = raw_name.lower()
    if "%2f" in low or "%5c" in low or "%00" in low:
        return None, "Encoded path separator or null byte rejected"
    cname = urllib.parse.unquote(raw_name).strip()
    if (
        not cname
        or cname in (".", "..")
        or cname.startswith(".")
        or "/" in cname
        or "\\" in cname
        or ".." in cname
        or "\x00" in cname
        or not _ROUND_CAMPAIGN_NAME_RE.match(cname)
    ):
        return None, f"Invalid campaign name rejected: {cname!r}"
    return cname, None


def _parse_ts_epoch(val: Any) -> Optional[float]:
    """Parse epoch seconds or ISO-8601 timestamp strings into UTC epoch float (Python 3.8+ stdlib)."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if _is_finite_num(val) else None
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    if s[0].isdigit() and ":" not in s and "-" not in s and "T" not in s and "t" not in s:
        try:
            f = float(s)
            return f if _is_finite_num(f) else None
        except ValueError:
            return None
    norm = s
    if norm.endswith(("Z", "z")):
        norm = norm[:-1] + "+00:00"
    else:
        norm = _TZ_COMPACT_RE.sub(r"\1:\2", norm)
    try:
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return float(dt.timestamp())
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt2 = datetime.strptime(s[:19], fmt).replace(tzinfo=timezone.utc)
            return float(dt2.timestamp())
        except ValueError:
            continue
    return None


def _epoch_to_iso(ts: Optional[float]) -> Optional[str]:
    if ts is None or not _is_finite_num(ts):
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return None


def _discover_campaign_dirs(root_res: Path) -> Tuple[List[str], Dict[str, Path], Optional[str]]:
    """Discover non-symlink campaign directories under `experiments/loop/` and return `(names, map, latest)`."""
    loop_root = root_res / "experiments" / "loop"
    if not loop_root.is_dir() or _is_reparse_or_symlink(loop_root):
        return [], {}, None
    loop_res = loop_root.resolve()
    cdir_map: Dict[str, Path] = {}
    mtime_rank: List[Tuple[float, str]] = []
    try:
        entries = list(loop_root.iterdir())
    except OSError:
        return [], {}, None
    for d in entries:
        if not d.is_dir() or _is_reparse_or_symlink(d):
            continue
        cname, cerr = _validate_campaign_name_param(d.name)
        if cerr or not cname:
            continue
        resolved = _safe_resolve_under(loop_res, Path(cname), allow_missing=False)
        if resolved is None or resolved.parent != loop_res or not resolved.is_dir() or _is_reparse_or_symlink(resolved):
            continue
        cdir_map[cname] = resolved
        best_mt = 0.0
        for probe in (resolved / "ledger.jsonl", resolved / "state.json", resolved):
            try:
                if not _is_reparse_or_symlink(probe) and probe.exists():
                    mt = float(probe.stat().st_mtime)
                    if mt > best_mt:
                        best_mt = mt
            except OSError:
                continue
        mtime_rank.append((best_mt, cname))
    names = sorted(cdir_map.keys())
    if not mtime_rank:
        return names, cdir_map, None
    mtime_rank.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return names, cdir_map, mtime_rank[0][1]


def _normalize_round_status(
    raw_status: Any,
    *,
    why: str = "",
    guard_denials: int = 0,
    guard_events: Optional[List[Dict[str, Any]]] = None,
    row_type: str = "",
) -> str:
    """Normalize ledger/trace status values into canonical round timeline statuses."""
    st = str(raw_status or "").strip().lower()
    why_low = str(why or "").lower()
    if row_type == "baseline" and st in ("", "ok", "baseline", "pass", "passed", "completed"):
        return "baseline"
    if row_type == "confirm":
        if st == "confirmed":
            return "confirmed"
        if st in ("failed", "crash", "error", "timeout"):
            return "crash"
        if st in ("unclear", "not_reproduced", "unfinished", "revert", "reverted", "discard", "not_run"):
            return "revert"
    if st in ("keep", "revert", "crash", "clone_skipped", "guard_blocked", "confirmed", "baseline"):
        return st
    if st in ("kept", "accept", "accepted", "improve", "branch_candidate"):
        return "keep"
    if st in ("duplicate", "clone", "duplicate_skipped", "cloned"):
        return "clone_skipped"
    if st in ("blocked", "denied", "guard_denied", "policy_blocked"):
        return "guard_blocked"
    if st == "invalid":
        has_deny = guard_denials > 0 or any(
            str(g.get("decision") or "").lower() == "deny" for g in (guard_events or [])
        )
        if has_deny or "guard" in why_low or "denied" in why_low or "outside editable_paths" in why_low:
            return "guard_blocked"
        if "duplicate" in why_low or "clone" in why_low:
            return "clone_skipped"
        return "revert"
    if st in (
        "discard",
        "discarded",
        "reverted",
        "inconclusive",
        "reject",
        "rejected",
        "declined",
        "no_change",
        "unfinished",
        "unclear",
        "not_reproduced",
        "pruned",
    ):
        return "revert"
    if st in ("crashed", "failed", "error", "timeout", "agent_error", "oom", "nan", "diverged"):
        return "crash"
    if st == "confirm":
        return "confirmed"
    if st == "start":
        return "baseline"
    return "unknown"


def _empty_rounds_summary(
    *,
    campaign: Optional[str] = None,
    topology: str = "linear",
    metric_name: str = "metric",
    direction: str = "minimize",
) -> Dict[str, Any]:
    return {
        "campaign": campaign,
        "topology": topology,
        "metric_name": metric_name,
        "direction": direction,
        "current_round": 0,
        "max_runs": None,
        "progress_pct": None,
        "best_metric": None,
        "best_round": None,
        "counts": {k: 0 for k in _COUNTED_ROUND_STATUSES},
        "total_usd": 0.0,
        "total_tokens": 0,
        "total_duration_s": 0.0,
        "active_phase": "idle",
    }


def _as_finite_float(val: Any) -> Optional[float]:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and _is_finite_num(val):
        return float(val)
    return None


def _extract_finite_metric_from_score(sc: Optional[Dict[str, Any]], m_name: str) -> Optional[float]:
    if not isinstance(sc, dict):
        return None
    for k in ("metric_value", "value", "score"):
        if _is_finite_num(sc.get(k)):
            return float(sc[k])
    met_obj = sc.get("metric")
    if isinstance(met_obj, dict) and _is_finite_num(met_obj.get("value")):
        return float(met_obj["value"])
    mets = sc.get("metrics")
    if isinstance(mets, dict):
        if m_name and _is_finite_num(mets.get(m_name)):
            return float(mets[m_name])
        for v in mets.values():
            if _is_finite_num(v):
                return float(v)
    return None


def _extract_finite_metric_from_result(res: Optional[Dict[str, Any]], m_name: str) -> Optional[float]:
    if not isinstance(res, dict):
        return None
    best_obj = res.get("best")
    if isinstance(best_obj, dict) and _is_finite_num(best_obj.get("value")):
        return float(best_obj["value"])
    mets = res.get("metrics")
    if isinstance(mets, dict) and m_name and _is_finite_num(mets.get(m_name)):
        return float(mets[m_name])
    for k in ("metric_value", "value", "score"):
        if _is_finite_num(res.get(k)):
            return float(res[k])
    return None


def _extract_run_manifest_commit(man: Optional[Dict[str, Any]]) -> Optional[str]:
    if not isinstance(man, dict):
        return None
    snap = man.get("snapshot")
    snap_git = snap.get("git") if isinstance(snap, dict) else None
    git_obj = man.get("git")
    for cand in (
        snap_git.get("commit") if isinstance(snap_git, dict) else None,
        snap_git.get("head") if isinstance(snap_git, dict) else None,
        git_obj.get("commit") if isinstance(git_obj, dict) else None,
        git_obj.get("head") if isinstance(git_obj, dict) else None,
        man.get("commit"),
        man.get("git_commit"),
    ):
        if isinstance(cand, str) and cand.strip():
            return cand.strip()
    return None


def _index_runs_for_rounds(
    root_res: Path,
    cfg: Dict[str, Any],
    m_name: str,
    extra_run_ids: Sequence[str],
) -> Dict[str, Dict[str, Any]]:
    """Safely index `runs/<id>/{manifest.json,score.json,result.json,exit.json}` strictly read-only."""
    runs_dir = (root_res / (cfg.get("runs_dir") or "runs")).resolve()
    if not runs_dir.is_dir() or _is_reparse_or_symlink(runs_dir):
        return {}

    run_dirs: List[Path] = _list_safe_run_dirs(root_res, cfg)[:500]
    seen_ids: Set[str] = {rd.name for rd in run_dirs}
    for raw_rid in extra_run_ids:
        rid, rerr = _validate_run_id_param(str(raw_rid))
        if rerr or not rid or rid in seen_ids:
            continue
        rdir = _safe_resolve_under(runs_dir, Path(rid), allow_missing=False)
        if rdir is not None and rdir.parent == runs_dir and rdir.is_dir() and not _is_reparse_or_symlink(rdir):
            run_dirs.append(rdir)
            seen_ids.add(rid)

    out: Dict[str, Dict[str, Any]] = {}
    for rdir in run_dirs:
        rid = rdir.name
        man = _safe_read_json_under(rdir, rdir / "manifest.json", root_res, cfg)
        sc = _safe_read_json_under(rdir, rdir / "score.json", root_res, cfg)
        res = _safe_read_json_under(rdir, rdir / "result.json", root_res, cfg)
        ex = _safe_read_json_under(rdir, rdir / "exit.json", root_res, cfg)

        raw_tags = man.get("tags") if isinstance(man, dict) else None
        tags: Dict[str, Any] = raw_tags if isinstance(raw_tags, dict) else {}
        camp_raw = (
            (man.get("campaign") if isinstance(man, dict) else None)
            or tags.get("campaign")
        )
        iter_raw = (
            (man.get("iter") if isinstance(man, dict) else None)
            or (man.get("iteration") if isinstance(man, dict) else None)
            or (man.get("round") if isinstance(man, dict) else None)
            or tags.get("iter")
            or tags.get("iteration")
        )
        iter_num: Optional[int] = None
        if iter_raw is not None and not isinstance(iter_raw, bool):
            try:
                iter_num = int(iter_raw)
            except (TypeError, ValueError):
                iter_num = None

        eval_metric = _extract_finite_metric_from_score(sc, m_name)
        trainer_metric = _extract_finite_metric_from_result(res, m_name)
        has_score = isinstance(sc, dict) and (eval_metric is not None or sc.get("ok") is True)
        has_result = isinstance(res, dict) and (trainer_metric is not None or bool(res))

        started_ts: Optional[float] = None
        if isinstance(man, dict):
            for k in ("started_ts", "started_at", "created_ts", "created_at", "ts"):
                started_ts = _parse_ts_epoch(man.get(k))
                if started_ts is not None:
                    break
        ended_ts: Optional[float] = None
        for src in (ex, res, sc):
            if isinstance(src, dict):
                for k in ("ended_ts", "ended_at", "finished_at", "scored_at", "ts"):
                    ended_ts = _parse_ts_epoch(src.get(k))
                    if ended_ts is not None:
                        break
            if ended_ts is not None:
                break

        dur_s: Optional[float] = None
        for src in (ex, res, sc, man):
            if isinstance(src, dict):
                for k in ("duration_s", "elapsed_s"):
                    if _is_finite_num(src.get(k)) and float(src[k]) >= 0.0:
                        dur_s = float(src[k])
                        break
            if dur_s is not None:
                break
        if dur_s is None and started_ts is not None and ended_ts is not None and ended_ts >= started_ts:
            dur_s = round(ended_ts - started_ts, 3)

        rc_val: Optional[int] = None
        if isinstance(ex, dict):
            for k in ("returncode", "exit_code", "code"):
                v = ex.get(k)
                if isinstance(v, int) and not isinstance(v, bool):
                    rc_val = int(v)
                    break

        constraints_ok: Optional[bool] = None
        if isinstance(sc, dict):
            if isinstance(sc.get("constraints_ok"), bool):
                constraints_ok = bool(sc["constraints_ok"])
            elif isinstance(sc.get("constraints"), dict) and isinstance(sc["constraints"].get("ok"), bool):
                constraints_ok = bool(sc["constraints"]["ok"])
        if constraints_ok is None and isinstance(res, dict) and isinstance(res.get("constraints_ok"), bool):
            constraints_ok = bool(res["constraints_ok"])

        run_alerts: List[str] = []
        if rc_val is not None and rc_val != 0:
            run_alerts.append("RUN_FAILED")
        if constraints_ok is False:
            run_alerts.append("CONSTRAINT_VIOLATED")
        for src in (sc, res):
            if isinstance(src, dict):
                for al_key in ("pathology_alerts", "alerts"):
                    raw_als = src.get(al_key)
                    if isinstance(raw_als, list):
                        for item in raw_als[:20]:
                            if isinstance(item, str) and item.strip():
                                run_alerts.append(item.strip()[:64])
                            elif isinstance(item, dict) and item.get("code"):
                                run_alerts.append(str(item["code"]).strip()[:64])

        out[rid] = {
            "run_id": rid,
            "commit": _extract_run_manifest_commit(man),
            "campaign": str(camp_raw).strip() if isinstance(camp_raw, str) and camp_raw.strip() else None,
            "iter": iter_num,
            "eval_metric": eval_metric,
            "trainer_metric": trainer_metric,
            "has_score": has_score,
            "has_result": has_result,
            "started_ts": started_ts,
            "ended_ts": ended_ts,
            "duration_s": dur_s,
            "returncode": rc_val,
            "constraints_ok": constraints_ok,
            "alerts": run_alerts,
        }
    return out


def _index_campaign_traces(
    root_res: Path,
    cfg: Dict[str, Any],
    campaign_name: str,
) -> Tuple[Dict[int, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Safely index bounded scrubbed traces from `experiments/traces/*.jsonl` and `experiments/traces/<campaign>/`."""
    traces_root = root_res / "experiments" / "traces"
    if not traces_root.is_dir() or _is_reparse_or_symlink(traces_root):
        return {}, {}
    traces_res = traces_root.resolve()
    by_iter: Dict[int, Dict[str, Any]] = {}
    by_commit: Dict[str, Dict[str, Any]] = {}

    def _ingest_row(row: Dict[str, Any], *, implicit_match: bool) -> None:
        row_camp = str(row.get("campaign") or "").strip()
        if row_camp and row_camp != campaign_name:
            return
        if not row_camp and not implicit_match:
            return
        raw_it = row.get("iter") if row.get("iter") is not None else row.get("iteration")
        it_num: Optional[int] = None
        if raw_it is not None and not isinstance(raw_it, bool):
            try:
                it_num = int(raw_it)
            except (TypeError, ValueError):
                it_num = None
        raw_commit = str(row.get("commit") or "").strip()
        raw_diff = str(row.get("diff") or row.get("patch") or row.get("diff_preview") or "")
        clean_diff = ""
        if raw_diff:
            clean_diff, _ = _scrub_diff_text(raw_diff, cfg, redact_paths=True)
            if len(clean_diff) > _MAX_ROUND_DIFF_CHARS:
                clean_diff = clean_diff[: _MAX_ROUND_DIFF_CHARS - 16] + "\n... [truncated]"
        rec = {
            "iter": it_num,
            "commit": raw_commit,
            "title": _scrub_text(str(row.get("title") or ""), cfg, redact_paths=True)[:300],
            "hypothesis": _scrub_text(str(row.get("hypothesis") or ""), cfg, redact_paths=True)[:1000],
            "verdict": str(row.get("verdict") or row.get("status") or "").strip().lower(),
            "score": float(row["score"]) if _is_finite_num(row.get("score")) else None,
            "delta": float(row["delta"]) if _is_finite_num(row.get("delta")) else None,
            "diff": clean_diff if clean_diff.strip() else None,
            "ts": row.get("ts") or row.get("at"),
        }
        if it_num is not None:
            by_iter[it_num] = rec
        if raw_commit:
            by_commit[raw_commit] = rec
            if len(raw_commit) >= 7:
                by_commit[raw_commit[:10]] = rec
                by_commit[raw_commit[:7]] = rec

    # 1. Index `experiments/traces/*.jsonl` (bounded)
    try:
        top_jsonl = sorted(
            (p for p in traces_root.iterdir() if p.is_file() and p.suffix == ".jsonl" and not _is_reparse_or_symlink(p)),
            key=lambda p: p.name,
        )
    except OSError:
        top_jsonl = []
    for tf in top_jsonl[:64]:
        rows = _read_jsonl_safe(tf, max_bytes=2 * 1024 * 1024, max_rows=2000, base_dir=traces_res, root=root_res, cfg=cfg)
        stem_match = (tf.stem == campaign_name)
        for row in rows:
            _ingest_row(row, implicit_match=stem_match or (not row.get("campaign")))

    # 2. Index `experiments/traces/<campaign>/*.json` and `*.jsonl` (bounded)
    cdir = _safe_resolve_under(traces_res, Path(campaign_name), allow_missing=False)
    if cdir is not None and cdir.parent == traces_res and cdir.is_dir() and not _is_reparse_or_symlink(cdir):
        try:
            cfiles = sorted(
                (p for p in cdir.iterdir() if p.is_file() and p.suffix in (".json", ".jsonl") and not _is_reparse_or_symlink(p)),
                key=lambda p: p.name,
            )
        except OSError:
            cfiles = []
        for cf in cfiles[:500]:
            if cf.suffix == ".jsonl":
                for row in _read_jsonl_safe(cf, max_bytes=2 * 1024 * 1024, max_rows=2000, base_dir=cdir, root=root_res, cfg=cfg):
                    _ingest_row(row, implicit_match=True)
            else:
                obj = _safe_read_json_under(cdir, cf, root_res, cfg)
                if isinstance(obj, dict):
                    _ingest_row(obj, implicit_match=True)

    return by_iter, by_commit


def _load_guard_events_for_rounds(root_res: Path, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Read tail-bounded `.claude/state/guard.log` entries with parsed epoch timestamps & scrubbed metadata."""
    raw = _safe_read_text_under(root_res, root_res / _GUARD_LOG_REL, root_res, cfg, max_bytes=256 * 1024, tail=True)
    if not raw:
        return []
    events: List[Dict[str, Any]] = []
    for ln in raw.splitlines()[-2000:]:
        s = ln.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        ts_raw = obj.get("ts") or obj.get("at") or obj.get("timestamp")
        ts_ep = _parse_ts_epoch(ts_raw)
        dec = str(obj.get("decision") or "unknown").strip().lower()
        rids_raw = obj.get("rule_ids")
        rids: List[str] = []
        if isinstance(rids_raw, list):
            for x in rids_raw[:12]:
                xs = _scrub_text(str(x or "").strip(), cfg, redact_paths=True)[:64]
                if xs and xs not in rids:
                    rids.append(xs)
        elif obj.get("rule_id"):
            xs = _scrub_text(str(obj["rule_id"]).strip(), cfg, redact_paths=True)[:64]
            if xs:
                rids.append(xs)
        raw_it = obj.get("iter") if obj.get("iter") is not None else obj.get("iteration")
        it_num: Optional[int] = None
        if raw_it is not None and not isinstance(raw_it, bool):
            try:
                it_num = int(raw_it)
            except (TypeError, ValueError):
                it_num = None
        events.append({
            "ts_epoch": ts_ep,
            "ts": str(ts_raw or _epoch_to_iso(ts_ep) or ""),
            "decision": dec,
            "rule_ids": rids,
            "tool": _scrub_text(str(obj.get("tool") or ""), cfg, redact_paths=True)[:80],
            "reason": _scrub_text(str(obj.get("reason") or ""), cfg, redact_paths=True)[:240],
            "campaign": str(obj.get("campaign") or "").strip() or None,
            "iter": it_num,
            "round_id": str(obj.get("round_id") or "").strip() or None,
        })
    return events


def _compute_round_diff_preview(
    root_res: Path,
    cfg: Dict[str, Any],
    scrub_fp: str,
    *,
    base_sha: Optional[str],
    commit_sha: Optional[str],
    trace_diff: Optional[str],
    iter_diff_patch: Optional[str],
) -> Optional[str]:
    """Return bounded (`<= 4000` chars) strictly scrubbed unified diff via safe git or trace fallback."""
    def _bound_scrubbed(cleaned: str) -> Optional[str]:
        if not cleaned or not cleaned.strip():
            return None
        if len(cleaned) > _MAX_ROUND_DIFF_CHARS:
            return cleaned[: _MAX_ROUND_DIFF_CHARS - 16] + "\n... [truncated]"
        return cleaned

    if (
        isinstance(base_sha, str)
        and isinstance(commit_sha, str)
        and _HEX_SHA_RE.match(base_sha)
        and _HEX_SHA_RE.match(commit_sha)
        and base_sha != commit_sha
    ):
        ckey = (str(root_res), base_sha, commit_sha, scrub_fp)
        with _ROUND_DIFF_CACHE_LOCK:
            if ckey in _ROUND_DIFF_CACHE:
                _ROUND_DIFF_CACHE.move_to_end(ckey)
                cached = _ROUND_DIFF_CACHE[ckey]
                if cached is not None:
                    return cached
        rc, out, _err = _safe_git(
            root_res,
            "diff",
            "--no-ext-diff",
            f"{base_sha}..{commit_sha}",
            "--",
            timeout=3.0,
        )
        if rc == 0:
            cleaned_git, _red = _scrub_diff_text(out, cfg, redact_paths=True)
            bounded_git = _bound_scrubbed(cleaned_git)
            with _ROUND_DIFF_CACHE_LOCK:
                while len(_ROUND_DIFF_CACHE) >= 256:
                    _ROUND_DIFF_CACHE.popitem(last=False)
                _ROUND_DIFF_CACHE[ckey] = bounded_git
            if bounded_git is not None:
                return bounded_git
            # If git diff succeeded cleanly (e.g. only touched sealed files, all redacted), never leak fallback
            if out.strip():
                return None

    for fallback in (trace_diff, iter_diff_patch):
        if isinstance(fallback, str) and fallback.strip():
            cleaned_fb, _ = _scrub_diff_text(fallback, cfg, redact_paths=True)
            bounded_fb = _bound_scrubbed(cleaned_fb)
            if bounded_fb is not None:
                return bounded_fb
    return None


def _collect_rounds_summary_compact(root: Path, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Fast zero-subprocess summary of active campaign rounds for `collect_dashboard_state()` / SSE ticks."""
    root_res = Path(root).resolve()
    names, cdir_map, latest = _discover_campaign_dirs(root_res)
    if not latest or latest not in cdir_map:
        return {
            "campaign": None,
            "campaigns": names,
            "round_count": 0,
            "keep_count": 0,
            "revert_count": 0,
            "crash_count": 0,
            "clone_skipped_count": 0,
            "guard_blocked_count": 0,
            "confirmed_count": 0,
            "best_metric": None,
            "best_round": None,
            "active_phase": "idle",
        }
    cdir = cdir_map[latest]
    st = _safe_read_json_under(cdir, cdir / "state.json", root_res, cfg) or {}
    led = _read_jsonl_safe(cdir / "ledger.jsonl", base_dir=cdir, root=root_res, cfg=cfg)
    _mcfg = cfg.get("metric")
    mcfg: Dict[str, Any] = _mcfg if isinstance(_mcfg, dict) else {}
    direction = str(st.get("direction") or mcfg.get("direction") or "minimize").lower()
    maximize = direction == "maximize"

    counts: Dict[str, int] = {k: 0 for k in _COUNTED_ROUND_STATUSES}
    round_cnt = 0
    best_metric: Optional[float] = None
    best_round: Optional[int] = None
    has_baseline_rows = any(r.get("type") == "baseline" for r in led)
    if has_baseline_rows:
        round_cnt += 1
        sm_f = _as_finite_float(st.get("start_mean"))
        if sm_f is not None:
            best_metric = sm_f
            best_round = 0

    max_it = 0
    for row in led:
        rtype = str(row.get("type") or "")
        if rtype == "iteration" or (rtype == "" and row.get("iter") is not None):
            round_cnt += 1
            try:
                it_n = int(row.get("iter") or round_cnt)
            except (TypeError, ValueError):
                it_n = round_cnt
            max_it = max(max_it, it_n)
            cst = _normalize_round_status(
                row.get("status"),
                why=str(row.get("why") or ""),
                guard_denials=int(row.get("guard_denials") or 0),
                row_type="iteration",
            )
            if cst in counts:
                counts[cst] += 1
            mv: Optional[float] = None
            for k in ("metric_value", "mean", "score"):
                if _is_finite_num(row.get(k)):
                    mv = float(row[k])
                    break
            if mv is None and isinstance(row.get("scores"), dict):
                vals = [float(v) for v in row["scores"].values() if _is_finite_num(v)]
                if vals:
                    mv = sum(vals) / float(len(vals))
            if cst == "keep" and mv is not None:
                if best_metric is None or (maximize and mv > best_metric) or ((not maximize) and mv < best_metric):
                    best_metric = round(mv, 6)
                    best_round = it_n
        elif rtype == "confirm":
            round_cnt += 1
            cst = _normalize_round_status(row.get("status"), why=str(row.get("why") or ""), row_type="confirm")
            if cst in counts:
                counts[cst] += 1
            km_f = _as_finite_float(row.get("kept_mean"))
            if cst == "confirmed" and km_f is not None:
                if best_metric is None or (maximize and km_f > best_metric) or ((not maximize) and km_f < best_metric):
                    best_metric = round(km_f, 6)
                    best_round = max_it + 1

    if best_metric is None:
        base_obj = st.get("baseline")
        bm_f = _as_finite_float(base_obj.get("mean") if isinstance(base_obj, dict) else st.get("start_mean"))
        if bm_f is not None:
            best_metric = round(bm_f, 6)

    phase = str(st.get("active_phase") or "")
    if not phase:
        if (cdir / "stop.request").is_file():
            phase = "stopping"
        elif (cdir / "pause.request").is_file():
            phase = "paused"
        else:
            phase = str(st.get("status") or ("iterating" if round_cnt > 0 else "idle"))

    return {
        "campaign": latest,
        "campaigns": names,
        "round_count": round_cnt,
        "keep_count": counts["keep"],
        "revert_count": counts["revert"],
        "crash_count": counts["crash"],
        "clone_skipped_count": counts["clone_skipped"],
        "guard_blocked_count": counts["guard_blocked"],
        "confirmed_count": counts["confirmed"],
        "best_metric": best_metric,
        "best_round": best_round,
        "active_phase": phase,
    }


def collect_campaign_rounds(
    root: Path,
    *,
    campaign: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 200,
) -> Dict[str, Any]:
    """Collect unified chronological Campaign Rounds Timeline merging ledger, traces, runs, guard.log & scrubbed diffs.

    Strictly read-only (creates zero files on disk) and scrubbed via `_scrub` + `load_config_fast(root)`.
    """
    root_res = Path(root).resolve()
    cfg = _load_config_fast(root_res)
    scrub_fp = _scrub_config_fingerprint(cfg)
    _mcfg = cfg.get("metric")
    mcfg: Dict[str, Any] = _mcfg if isinstance(_mcfg, dict) else {}
    cfg_m_name = str(mcfg.get("name") or "metric")
    cfg_m_dir = str(mcfg.get("direction") or "minimize").lower()

    campaigns, cdir_map, latest_camp = _discover_campaign_dirs(root_res)
    eff_limit = max(1, min(500, int(limit)))

    selected_campaign: Optional[str] = None
    if campaign is not None and str(campaign).strip():
        req_name, req_err = _validate_campaign_name_param(str(campaign))
        if not req_err and req_name and req_name in cdir_map:
            selected_campaign = req_name
    elif latest_camp and latest_camp in cdir_map:
        selected_campaign = latest_camp

    if not selected_campaign or selected_campaign not in cdir_map:
        return _scrub_obj(
            {
                "ok": True,
                "campaigns": campaigns,
                "selected_campaign": None,
                "summary": _empty_rounds_summary(
                    campaign=None,
                    metric_name=cfg_m_name,
                    direction=cfg_m_dir,
                ),
                "rounds": [],
                "total_rounds": 0,
            },
            cfg,
            redact_paths=True,
        )

    cdir = cdir_map[selected_campaign]
    st = _safe_read_json_under(cdir, cdir / "state.json", root_res, cfg) or {}
    led = _read_jsonl_safe(cdir / "ledger.jsonl", base_dir=cdir, root=root_res, cfg=cfg)

    m_name = str(st.get("metric_name") or cfg_m_name or "metric")
    direction = str(st.get("direction") or cfg_m_dir or "minimize").lower()
    maximize = direction == "maximize"
    topology = str(
        st.get("topology")
        or (
            "tree"
            if (cdir / "uct_tree.json").is_file()
            else ("map-elites" if (cdir / "map_elites.json").is_file() else "linear")
        )
    )
    default_agent = str(st.get("agent") or "").strip() or None
    default_model = str(st.get("model") or "").strip() or None
    base_commit_full = str(st.get("base_commit") or "").strip() or None

    # Gather explicit run IDs referenced anywhere in ledger so direct lookups never miss
    explicit_rids: List[str] = []
    for row in led:
        for rk in ("runs", "run_ids"):
            rv = row.get(rk)
            if isinstance(rv, list):
                for item in rv:
                    if isinstance(item, str) and item.strip():
                        explicit_rids.append(item.strip())
        for rk in ("run", "run_id"):
            rv = row.get(rk)
            if isinstance(rv, str) and rv.strip():
                explicit_rids.append(rv.strip())
    base_state_obj = st.get("baseline")
    if isinstance(base_state_obj, dict) and isinstance(base_state_obj.get("run"), str):
        explicit_rids.append(base_state_obj["run"].strip())

    runs_idx = _index_runs_for_rounds(root_res, cfg, m_name, explicit_rids)
    traces_by_iter, traces_by_commit = _index_campaign_traces(root_res, cfg, selected_campaign)
    guard_all = _load_guard_events_for_rounds(root_res, cfg)

    # Index pathology alerts per run_id (strictly read-only)
    alerts_by_run: Dict[str, List[str]] = {}
    try:
        alerts_res = scan_alerts(root_res, cfg, verify_checkpoints=False)
        for al in alerts_res.get("alerts") or []:
            if not isinstance(al, dict):
                continue
            al_rid = al.get("run_id")
            al_code = str(al.get("code") or "").strip()
            if al_rid and al_code:
                bucket = alerts_by_run.setdefault(str(al_rid), [])
                if al_code not in bucket:
                    bucket.append(al_code)
    except Exception:  # noqa: BLE001
        pass
    for rid_k, rinfo in runs_idx.items():
        for code in rinfo.get("alerts") or []:
            bucket = alerts_by_run.setdefault(rid_k, [])
            if code not in bucket:
                bucket.append(code)

    # Partition ledger rows into baseline, iteration, and confirm entries
    baseline_rows: List[Dict[str, Any]] = []
    iter_rows: List[Dict[str, Any]] = []
    confirm_rows: List[Dict[str, Any]] = []
    for row in led:
        rtype = str(row.get("type") or "").strip().lower()
        if rtype == "baseline":
            baseline_rows.append(row)
        elif rtype == "confirm":
            confirm_rows.append(row)
        elif rtype == "iteration" or (rtype == "" and row.get("iter") is not None):
            iter_rows.append(row)

    # Raw chronological candidate tuples: (iter_num, row_type, raw_row_dict)
    raw_entries: List[Tuple[int, str, Dict[str, Any]]] = []
    if baseline_rows:
        b_runs: List[str] = []
        b_scores: Dict[str, float] = {}
        b_ts_list: List[float] = []
        b_whys: List[str] = []
        b_status = "baseline"
        for br in baseline_rows:
            rid_b = br.get("run") or br.get("run_id")
            if isinstance(rid_b, str) and rid_b.strip() and rid_b.strip() not in b_runs:
                b_runs.append(rid_b.strip())
            if isinstance(br.get("runs"), list):
                for rr in br["runs"]:
                    if isinstance(rr, str) and rr.strip() and rr.strip() not in b_runs:
                        b_runs.append(rr.strip())
            if _is_finite_num(br.get("score")):
                b_scores[str(br.get("seed") if br.get("seed") is not None else len(b_scores))] = float(br["score"])
            bt = _parse_ts_epoch(br.get("ts") or br.get("ended_at") or br.get("at"))
            if bt is not None:
                b_ts_list.append(bt)
            if br.get("why"):
                b_whys.append(str(br["why"]))
            if str(br.get("status") or "").lower() in ("failed", "crash", "error"):
                b_status = "crash"
        b_mean: Optional[float] = None
        if b_scores:
            b_mean = sum(b_scores.values()) / float(len(b_scores))
        elif _is_finite_num(st.get("start_mean")):
            b_mean = float(st["start_mean"])
        raw_entries.append((
            0,
            "baseline",
            {
                "iter": 0,
                "status": b_status,
                "title": "Baseline evaluation",
                "hypothesis": "Initial baseline measurement on seed panel",
                "why": "; ".join(b_whys)[:400],
                "commit": base_commit_full,
                "base": None,
                "runs": b_runs,
                "mean": b_mean,
                "scores": b_scores,
                "delta": 0.0,
                "started_ts": min(b_ts_list) if b_ts_list else None,
                "ended_ts": max(b_ts_list) if b_ts_list else None,
            },
        ))

    max_iter_seen = 0
    for seq_idx, irow in enumerate(iter_rows, start=1):
        raw_it_val = irow.get("iter")
        if raw_it_val is None or isinstance(raw_it_val, bool):
            it_n = seq_idx
        else:
            try:
                it_n = int(raw_it_val)
            except (TypeError, ValueError):
                it_n = seq_idx
        max_iter_seen = max(max_iter_seen, it_n)
        raw_entries.append((it_n, "iteration", irow))

    for c_idx, crow in enumerate(confirm_rows, start=1):
        c_it = max_iter_seen + c_idx
        raw_entries.append((c_it, "confirm", crow))

    # If ledger had no rows yet but state.json already captured baseline, show baseline round #0
    bm_f0 = _as_finite_float(st.get("start_mean"))
    if bm_f0 is None and isinstance(base_state_obj, dict):
        bm_f0 = _as_finite_float(base_state_obj.get("mean"))
    if not raw_entries and bm_f0 is not None:
        b_run_s = [str(base_state_obj["run"])] if (isinstance(base_state_obj, dict) and base_state_obj.get("run")) else []
        raw_entries.append((
            0,
            "baseline",
            {
                "iter": 0,
                "status": "baseline",
                "title": "Baseline evaluation",
                "hypothesis": "Initial baseline measurement",
                "commit": base_commit_full,
                "runs": b_run_s,
                "mean": bm_f0,
                "delta": 0.0,
                "ts": st.get("created") or st.get("updated"),
            },
        ))

    raw_entries.sort(key=lambda item: item[0])

    # Build chronological rounds with running baseline, best_so_far, parent_round & guard-event matching
    rounds_full: List[Dict[str, Any]] = []
    round_diff_inputs: List[Dict[str, Optional[str]]] = []
    commit_to_round: Dict[str, str] = {}
    if base_commit_full:
        commit_to_round[base_commit_full] = "round-000"
        commit_to_round[base_commit_full[:10]] = "round-000"

    running_baseline: Optional[float] = float(st["start_mean"]) if _is_finite_num(st.get("start_mean")) else None
    running_best: Optional[float] = running_baseline
    best_round_num: Optional[int] = 0 if (running_best is not None and baseline_rows) else None
    prev_ended_ts: Optional[float] = _parse_ts_epoch(st.get("created") or st.get("started_at"))
    matched_guard_indices: Set[int] = set()
    all_seen_run_ids: Set[str] = set()

    for it_num, rtype, row in raw_entries:
        round_id = str(row.get("round_id") or f"round-{it_num:03d}")
        commit_full = str(row.get("commit") or "").strip() or None
        base_full = str(row.get("base") or row.get("parent_commit") or "").strip() or None
        if rtype == "confirm" and base_full is None:
            base_full = base_commit_full
        commit_short = commit_full[:10] if commit_full else None
        base_short = base_full[:10] if base_full else None

        trace_rec = traces_by_iter.get(it_num)
        if trace_rec is None and commit_full:
            trace_rec = traces_by_commit.get(commit_full) or traces_by_commit.get(commit_full[:10])

        # Resolve matched run_ids from ledger + runs/<id>/manifest.json
        rids_ordered: List[str] = []

        def _add_rid(cand_r: Any, target_list: List[str] = rids_ordered) -> None:
            if not isinstance(cand_r, str):
                return
            cleaned_r, cerr = _validate_run_id_param(cand_r)
            if cerr or not cleaned_r:
                return
            if cleaned_r not in target_list:
                target_list.append(cleaned_r)

        for rk in ("runs", "run_ids"):
            rv = row.get(rk)
            if isinstance(rv, list):
                for x in rv:
                    _add_rid(x)
        for rk in ("run", "run_id"):
            _add_rid(row.get(rk))

        # Auto-discover runs linked by manifest campaign+iter or unique commit SHA
        for rid_k, rinfo in runs_idx.items():
            if rid_k in rids_ordered:
                continue
            if rinfo.get("campaign") == selected_campaign and rinfo.get("iter") == it_num:
                _add_rid(rid_k)
            elif (
                not rids_ordered
                and commit_full
                and len(commit_full) >= 7
                and rinfo.get("commit")
                and (rinfo["commit"] == commit_full or str(rinfo["commit"]).startswith(commit_full[:10]))
                and rinfo.get("campaign") in (None, selected_campaign)
                and rid_k not in all_seen_run_ids
            ):
                _add_rid(rid_k)

        for rid_k in rids_ordered:
            all_seen_run_ids.add(rid_k)

        matched_runs = [runs_idx[rid_k] for rid_k in rids_ordered if rid_k in runs_idx]

        # Determine timestamps [started_ts, ended_ts] and duration_s
        ended_ts = _parse_ts_epoch(
            row.get("ended_ts") or row.get("ended_at") or row.get("end_ts") or row.get("end_at") or row.get("ts")
        )
        started_ts = _parse_ts_epoch(
            row.get("started_ts") or row.get("started_at") or row.get("start_ts") or row.get("start_at")
        )
        run_starts = [r["started_ts"] for r in matched_runs if r.get("started_ts") is not None]
        run_ends = [r["ended_ts"] for r in matched_runs if r.get("ended_ts") is not None]
        if started_ts is None and run_starts:
            started_ts = min(run_starts)
        if ended_ts is None and run_ends:
            ended_ts = max(run_ends)
        if ended_ts is None and trace_rec is not None:
            ended_ts = _parse_ts_epoch(trace_rec.get("ts"))

        dur_s: Optional[float] = None
        for dk in ("duration_s", "elapsed_s"):
            if _is_finite_num(row.get(dk)) and float(row[dk]) >= 0.0:
                dur_s = round(float(row[dk]), 2)
                break
        if dur_s is None and started_ts is not None and ended_ts is not None and ended_ts >= started_ts:
            dur_s = round(ended_ts - started_ts, 2)
        if dur_s is None:
            run_durs = [float(r["duration_s"]) for r in matched_runs if _is_finite_num(r.get("duration_s"))]
            if run_durs:
                dur_s = round(sum(run_durs), 2)

        if started_ts is None and ended_ts is not None:
            if dur_s is not None and dur_s > 0.0:
                started_ts = ended_ts - dur_s
            elif prev_ended_ts is not None and prev_ended_ts <= ended_ts:
                started_ts = prev_ended_ts
            else:
                started_ts = ended_ts
        if ended_ts is None and started_ts is not None:
            ended_ts = started_ts + (dur_s or 0.0)
        if ended_ts is not None:
            prev_ended_ts = ended_ts

        # Match `.claude/state/guard.log` events occurring during `[started_ts, ended_ts]`
        round_guard_events: List[Dict[str, Any]] = []
        raw_embedded_ge = row.get("guard_events")
        if isinstance(raw_embedded_ge, list):
            for g in raw_embedded_ge[:50]:
                if isinstance(g, dict):
                    raw_rids_g = g.get("rule_ids")
                    rids_g: List[Any] = raw_rids_g if isinstance(raw_rids_g, list) else ([g["rule_id"]] if g.get("rule_id") else [])
                    round_guard_events.append({
                        "ts": str(g.get("ts") or ""),
                        "decision": str(g.get("decision") or "unknown").lower(),
                        "rule_ids": [_scrub_text(str(x), cfg, redact_paths=True)[:64] for x in rids_g[:12] if x],
                        "tool": _scrub_text(str(g.get("tool") or ""), cfg, redact_paths=True)[:80],
                        "reason": _scrub_text(str(g.get("reason") or ""), cfg, redact_paths=True)[:240],
                    })
                elif isinstance(g, str) and g.strip():
                    round_guard_events.append({
                        "ts": "",
                        "decision": "deny",
                        "rule_ids": [_scrub_text(g.strip(), cfg, redact_paths=True)[:64]],
                        "tool": "",
                        "reason": "",
                    })

        for ge_idx, ge in enumerate(guard_all):
            if ge_idx in matched_guard_indices:
                continue
            if ge.get("campaign") and ge["campaign"] != selected_campaign:
                continue
            matched_ge = False
            if ge.get("round_id") and ge["round_id"] == round_id:
                matched_ge = True
            elif ge.get("iter") is not None and ge["iter"] == it_num and ge.get("campaign") == selected_campaign:
                matched_ge = True
            elif ge.get("ts_epoch") is not None and started_ts is not None and ended_ts is not None:
                lo_t = min(started_ts, ended_ts)
                hi_t = max(started_ts, ended_ts)
                if lo_t <= float(ge["ts_epoch"]) <= hi_t:
                    matched_ge = True
            if matched_ge:
                matched_guard_indices.add(ge_idx)
                round_guard_events.append({
                    "ts": ge["ts"],
                    "decision": ge["decision"],
                    "rule_ids": list(ge["rule_ids"]),
                    "tool": ge["tool"],
                    "reason": ge["reason"],
                })
                if len(round_guard_events) >= 50:
                    break

        why_raw = str(row.get("why") or "").strip()
        status_norm = _normalize_round_status(
            row.get("status"),
            why=why_raw,
            guard_denials=int(row.get("guard_denials") or 0),
            guard_events=round_guard_events,
            row_type=rtype,
        )

        # Metric value, verified_source, baseline_value, delta, best_so_far
        eval_vals = [float(r["eval_metric"]) for r in matched_runs if _is_finite_num(r.get("eval_metric"))]
        trainer_vals = [float(r["trainer_metric"]) for r in matched_runs if _is_finite_num(r.get("trainer_metric"))]
        has_eval_score = any(bool(r.get("has_score")) for r in matched_runs)
        has_trainer_res = any(bool(r.get("has_result")) for r in matched_runs)

        metric_val: Optional[float] = None
        for mk in ("metric_value", "mean", "kept_mean", "score"):
            if _is_finite_num(row.get(mk)):
                metric_val = round(float(row[mk]), 6)
                break
        if metric_val is None and isinstance(row.get("scores"), dict):
            sc_dict_vals = [float(v) for v in row["scores"].values() if _is_finite_num(v)]
            if sc_dict_vals:
                metric_val = round(sum(sc_dict_vals) / float(len(sc_dict_vals)), 6)
        if metric_val is None and eval_vals:
            metric_val = round(sum(eval_vals) / float(len(eval_vals)), 6)
        if metric_val is None and trainer_vals:
            metric_val = round(sum(trainer_vals) / float(len(trainer_vals)), 6)
        if metric_val is None and trace_rec is not None and _is_finite_num(trace_rec.get("score")):
            metric_val = round(float(trace_rec["score"]), 6)

        explicit_vsrc = str(row.get("verified_source") or "").strip().lower()
        if has_eval_score or explicit_vsrc == "evaluator" or row.get("independently_scored") is True:
            verified_source = "evaluator"
        elif explicit_vsrc == "trainer" or has_trainer_res:
            verified_source = "trainer"
        elif metric_val is not None:
            verified_source = "evaluator" if isinstance(row.get("scores"), dict) and bool(row.get("scores")) else "trainer"
        else:
            verified_source = "unknown"

        baseline_val: Optional[float] = None
        for bk in ("baseline_value", "start_mean"):
            if _is_finite_num(row.get(bk)):
                baseline_val = round(float(row[bk]), 6)
                break
        if baseline_val is None:
            baseline_val = round(running_baseline, 6) if running_baseline is not None else None

        delta_val: Optional[float] = None
        if _is_finite_num(row.get("delta")):
            delta_val = round(float(row["delta"]), 6)
        elif trace_rec is not None and _is_finite_num(trace_rec.get("delta")):
            delta_val = round(float(trace_rec["delta"]), 6)
        elif metric_val is not None and baseline_val is not None:
            delta_val = round(metric_val - baseline_val, 6)

        if status_norm == "baseline" and metric_val is not None:
            if running_baseline is None:
                running_baseline = metric_val
            if running_best is None:
                running_best = metric_val
                best_round_num = it_num
        elif status_norm in ("keep", "confirmed") and metric_val is not None:
            running_baseline = metric_val
            if (
                running_best is None
                or (maximize and metric_val > running_best)
                or ((not maximize) and metric_val < running_best)
            ):
                running_best = metric_val
                best_round_num = it_num
        best_so_far = round(running_best, 6) if running_best is not None else None

        # Statistical & search metadata
        p_value: Optional[float] = None
        for p_cand in (
            row.get("p_value"),
            row["stats"].get("p_value") if isinstance(row.get("stats"), dict) else None,
            row["decision"].get("p_value") if isinstance(row.get("decision"), dict) else None,
            row["e_value"].get("p_value") if isinstance(row.get("e_value"), dict) else None,
        ):
            p_f = _as_finite_float(p_cand)
            if p_f is not None:
                p_value = round(p_f, 6)
                break

        e_value: Optional[float] = None
        raw_ev = row.get("e_value")
        if isinstance(raw_ev, dict):
            ev_f = _as_finite_float(raw_ev.get("e_value"))
            if ev_f is not None:
                e_value = round(ev_f, 4)
        else:
            ev_f = _as_finite_float(raw_ev)
            if ev_f is not None:
                e_value = round(ev_f, 4)

        parsimony_verdict: Optional[str] = None
        if isinstance(row.get("parsimony_verdict"), str) and row["parsimony_verdict"].strip():
            parsimony_verdict = _scrub_text(row["parsimony_verdict"].strip(), cfg, redact_paths=True)[:120]
        elif isinstance(row.get("parsimony"), dict):
            pv = row["parsimony"].get("decision") or row["parsimony"].get("verdict")
            if pv:
                parsimony_verdict = _scrub_text(str(pv).strip(), cfg, redact_paths=True)[:120]
        elif isinstance(row.get("parsimony"), str) and row["parsimony"].strip():
            parsimony_verdict = _scrub_text(row["parsimony"].strip(), cfg, redact_paths=True)[:120]

        agent_val = str(row.get("routed_agent") or row.get("agent") or default_agent or "").strip() or None
        model_val = str(row.get("routed_model") or row.get("model") or default_model or "").strip() or None
        strategy_arm = (
            str(
                row.get("strategy_arm")
                or row.get("meta_strategy")
                or row.get("ada_strategy")
                or row.get("tree_action")
                or ""
            ).strip()
            or None
        )

        raw_mcgs = row.get("mcgs_parents") if row.get("mcgs_parents") is not None else row.get("mcgs_parent_ids")
        mcgs_parents: List[str] = []
        if isinstance(raw_mcgs, list):
            for mp in raw_mcgs[:12]:
                mps = str(mp or "").strip()
                if mps:
                    mcgs_parents.append(_scrub_text(mps, cfg, redact_paths=True)[:80])

        self_challenge_verdict: Optional[str] = None
        if isinstance(row.get("self_challenge_verdict"), str) and row["self_challenge_verdict"].strip():
            self_challenge_verdict = _scrub_text(row["self_challenge_verdict"].strip(), cfg, redact_paths=True)[:200]
        elif isinstance(row.get("self_challenge"), dict):
            sc_obj = row["self_challenge"]
            scv = sc_obj.get("verdict") or sc_obj.get("reason") or ("triggered" if sc_obj.get("triggered") else None)
            if scv:
                self_challenge_verdict = _scrub_text(str(scv).strip(), cfg, redact_paths=True)[:200]
        elif isinstance(row.get("self_challenge"), str) and row["self_challenge"].strip():
            self_challenge_verdict = _scrub_text(row["self_challenge"].strip(), cfg, redact_paths=True)[:200]

        usd_val: Optional[float] = round(float(row["usd"]), 6) if _is_finite_num(row.get("usd")) else None
        tok_val: Optional[int] = None
        if _is_finite_num(row.get("tokens")):
            tok_val = int(row["tokens"])

        # Pathology alerts for this round's runs
        pathology_alerts: List[str] = []
        raw_row_al = row.get("pathology_alerts")
        if isinstance(raw_row_al, list):
            for al_item in raw_row_al[:20]:
                al_s = _scrub_text(str(al_item or "").strip(), cfg, redact_paths=True)[:64]
                if al_s and al_s not in pathology_alerts:
                    pathology_alerts.append(al_s)
        for rid_k in rids_ordered:
            for code in alerts_by_run.get(rid_k) or []:
                al_s = _scrub_text(str(code).strip(), cfg, redact_paths=True)[:64]
                if al_s and al_s not in pathology_alerts:
                    pathology_alerts.append(al_s)

        # Parent round tracking
        parent_round: Optional[str] = None
        if isinstance(row.get("parent_round"), str) and row["parent_round"].strip():
            parent_round = str(row["parent_round"]).strip()[:64]
        elif base_full and base_full in commit_to_round:
            parent_round = commit_to_round[base_full]
        elif base_short and base_short in commit_to_round:
            parent_round = commit_to_round[base_short]

        if status_norm in ("baseline", "keep") and commit_full:
            commit_to_round[commit_full] = round_id
            commit_to_round[commit_full[:10]] = round_id

        title_raw = str(row.get("title") or (trace_rec.get("title") if trace_rec else "") or "").strip()
        if not title_raw:
            title_raw = "Fresh-seed Confirmation" if rtype == "confirm" else (
                "Baseline evaluation" if rtype == "baseline" else f"Round #{it_num}"
            )
        hyp_raw = str(
            row.get("hypothesis")
            or (trace_rec.get("hypothesis") if trace_rec else "")
            or why_raw
            or title_raw
        ).strip()

        started_at_str = (
            str(row.get("started_at")) if isinstance(row.get("started_at"), str) and row["started_at"].strip() else _epoch_to_iso(started_ts)
        )
        ended_at_str = (
            str(row.get("ended_at") or row.get("ts"))
            if isinstance(row.get("ended_at") or row.get("ts"), str) and str(row.get("ended_at") or row.get("ts")).strip()
            else _epoch_to_iso(ended_ts)
        )

        # Collect optional iter-NNN/diff.patch fallback path safely
        iter_patch_txt: Optional[str] = None
        if rtype == "iteration":
            p_cand_file = cdir / f"iter-{it_num:03d}" / "diff.patch"
            iter_patch_txt = _safe_read_text_under(cdir, p_cand_file, root_res, cfg, max_bytes=64 * 1024)

        rounds_full.append({
            "iter": it_num,
            "round_id": round_id,
            "status": status_norm,
            "title": _scrub_text(title_raw, cfg, redact_paths=True)[:300],
            "hypothesis": _scrub_text(hyp_raw, cfg, redact_paths=True)[:1000],
            "why": _scrub_text(why_raw, cfg, redact_paths=True)[:500],
            "commit": commit_short,
            "base": base_short,
            "parent_round": parent_round,
            "run_ids": rids_ordered,
            "metric_value": metric_val,
            "baseline_value": baseline_val,
            "delta": delta_val,
            "best_so_far": best_so_far,
            "verified_source": verified_source,
            "p_value": p_value,
            "e_value": e_value,
            "parsimony_verdict": parsimony_verdict,
            "agent": _scrub_text(agent_val, cfg, redact_paths=True)[:120] if agent_val else None,
            "model": _scrub_text(model_val, cfg, redact_paths=True)[:120] if model_val else None,
            "strategy_arm": _scrub_text(strategy_arm, cfg, redact_paths=True)[:120] if strategy_arm else None,
            "mcgs_parents": mcgs_parents,
            "self_challenge_verdict": self_challenge_verdict,
            "usd": usd_val,
            "tokens": tok_val,
            "duration_s": dur_s,
            "started_at": started_at_str,
            "ended_at": ended_at_str,
            "guard_events": round_guard_events,
            "pathology_alerts": pathology_alerts,
            "diff_preview": None,
        })
        round_diff_inputs.append({
            "base_full": base_full,
            "commit_full": commit_full,
            "trace_diff": trace_rec.get("diff") if isinstance(trace_rec, dict) else None,
            "iter_patch": iter_patch_txt,
        })

    # Compute campaign progress summary across ALL rounds before filtering
    counts: Dict[str, int] = {k: 0 for k in _COUNTED_ROUND_STATUSES}
    sum_usd = 0.0
    sum_tokens = 0
    sum_dur = 0.0
    for r in rounds_full:
        st_k = str(r.get("status") or "unknown")
        if st_k in counts:
            counts[st_k] += 1
        if _is_finite_num(r.get("usd")):
            sum_usd += float(r["usd"])
        if isinstance(r.get("tokens"), int):
            sum_tokens += int(r["tokens"])
        if _is_finite_num(r.get("duration_s")):
            sum_dur += float(r["duration_s"])

    _ctrs = st.get("counters")
    ctrs: Dict[str, Any] = _ctrs if isinstance(_ctrs, dict) else {}
    _lims = st.get("limits")
    lims: Dict[str, Any] = _lims if isinstance(_lims, dict) else {}

    total_usd = round(max(sum_usd, float(ctrs.get("usd") or 0.0)), 4)
    total_tokens = max(sum_tokens, int(ctrs.get("tokens") or 0))
    total_dur = round(max(sum_dur, float(ctrs.get("elapsed_s") or 0.0)), 2)

    current_round = max((int(r["iter"]) for r in rounds_full), default=int(st.get("iteration") or 0))
    max_runs_raw = lims.get("max_runs") if lims.get("max_runs") is not None else (
        lims.get("runs") if lims.get("runs") is not None else st.get("max_runs")
    )
    max_runs: Optional[int] = None
    if max_runs_raw is not None and not isinstance(max_runs_raw, bool):
        try:
            mr_i = int(max_runs_raw)
            if mr_i > 0:
                max_runs = mr_i
        except (TypeError, ValueError):
            max_runs = None

    runs_used_cnt = int(ctrs.get("runs") or 0)
    if runs_used_cnt <= 0:
        runs_used_cnt = len(all_seen_run_ids) if all_seen_run_ids else sum(1 for r in rounds_full if r["status"] != "baseline")
    progress_pct: Optional[float] = None
    if max_runs is not None and max_runs > 0:
        progress_pct = min(100.0, round((float(runs_used_cnt) / float(max_runs)) * 100.0, 1))
    else:
        max_it_raw = lims.get("max_iterations") or lims.get("max_rounds") or lims.get("iterations")
        if max_it_raw is not None and not isinstance(max_it_raw, bool):
            try:
                mi_i = int(max_it_raw)
                if mi_i > 0:
                    progress_pct = min(100.0, round((float(current_round) / float(mi_i)) * 100.0, 1))
            except (TypeError, ValueError):
                pass
        elif str(st.get("status") or "").lower() in ("done", "completed", "finished", "stopped", "confirmed"):
            progress_pct = 100.0

    best_metric: Optional[float] = round(running_best, 6) if running_best is not None else None
    if best_metric is None:
        bm_s_f = _as_finite_float(base_state_obj.get("mean") if isinstance(base_state_obj, dict) else st.get("start_mean"))
        if bm_s_f is not None:
            best_metric = round(bm_s_f, 6)

    active_phase = str(st.get("active_phase") or "").strip()
    if not active_phase:
        if (cdir / "stop.request").is_file():
            active_phase = "stopping"
        elif (cdir / "pause.request").is_file():
            active_phase = "paused"
        else:
            st_str = str(st.get("status") or "").strip().lower()
            if st_str in ("done", "completed", "finished"):
                active_phase = "confirmed" if counts["confirmed"] > 0 else "completed"
            elif st_str in ("running", "active"):
                active_phase = "iterating" if current_round > 0 else "baseline"
            elif st_str:
                active_phase = st_str
            else:
                active_phase = "completed" if rounds_full else "idle"

    summary = {
        "campaign": selected_campaign,
        "topology": topology,
        "metric_name": m_name,
        "direction": direction,
        "current_round": current_round,
        "max_runs": max_runs,
        "progress_pct": progress_pct,
        "best_metric": best_metric,
        "best_round": best_round_num,
        "counts": counts,
        "total_usd": total_usd,
        "total_tokens": total_tokens,
        "total_duration_s": total_dur,
        "active_phase": active_phase,
    }

    # Optional status filter + limit cap (1 <= limit <= 500)
    status_filter: Optional[str] = None
    if status is not None and str(status).strip():
        s_clean = str(status).strip().lower()
        if s_clean != "all":
            status_filter = _normalize_round_status(s_clean) if s_clean not in _COUNTED_ROUND_STATUSES and s_clean not in ("baseline", "unknown") else s_clean

    indexed_pairs = list(zip(rounds_full, round_diff_inputs))
    if status_filter is not None:
        indexed_pairs = [(r, di) for r, di in indexed_pairs if r["status"] == status_filter]
    total_rounds = len(indexed_pairs)
    selected_pairs = indexed_pairs[:eff_limit]

    # Populate bounded scrubbed `diff_preview` for the returned rounds
    rounds_out: List[Dict[str, Any]] = []
    for r, di in selected_pairs:
        r["diff_preview"] = _compute_round_diff_preview(
            root_res,
            cfg,
            scrub_fp,
            base_sha=di["base_full"],
            commit_sha=di["commit_full"],
            trace_diff=di["trace_diff"],
            iter_diff_patch=di["iter_patch"],
        )
        rounds_out.append(r)

    payload = {
        "ok": True,
        "campaigns": campaigns,
        "selected_campaign": selected_campaign,
        "summary": summary,
        "rounds": rounds_out,
        "total_rounds": total_rounds,
    }
    return _scrub_obj(payload, cfg, redact_paths=True)


# ------------------------------------------------------------------ Cockpit Read-Only Detail / Compare / Traces / Compliance / Radar

def _validate_run_id_param(raw_run_id: str) -> Tuple[Optional[str], Optional[str]]:
    if not isinstance(raw_run_id, str):
        return None, "run_id must be a string"
    low = raw_run_id.lower()
    if "%2f" in low or "%5c" in low or "%00" in low:
        return None, "Encoded path separator or null byte rejected"
    rid = urllib.parse.unquote(raw_run_id).strip()
    if (
        not rid
        or rid in (".", "..")
        or rid.startswith(".")
        or "/" in rid
        or "\\" in rid
        or ".." in rid
        or "\x00" in rid
        or not _SAFE_RUN_ID_RE.match(rid)
    ):
        return None, f"Invalid run_id rejected: {rid!r}"
    return rid, None


def collect_run_detail(root: Path, raw_run_id: str) -> Tuple[int, Dict[str, Any]]:
    """Return scrubbed run detail (`manifest`, `score`, `result`, `heartbeat`, `export_check`, `stdout_tail`)."""
    root_res = Path(root).resolve()
    cfg = load_config(root_res)
    rid, err = _validate_run_id_param(raw_run_id)
    if err or not rid:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": err or "invalid run_id"}
    runs_dir = (root_res / (cfg.get("runs_dir") or "runs")).resolve()
    rdir = _safe_resolve_under(runs_dir, Path(rid), allow_missing=False)
    if rdir is None or not rdir.is_dir():
        return HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Run not found: {rid!r}"}

    manifest = _safe_read_json_under(rdir, rdir / "manifest.json", root_res, cfg)
    score = _safe_read_json_under(rdir, rdir / "score.json", root_res, cfg)
    result = _safe_read_json_under(rdir, rdir / "result.json", root_res, cfg)
    heartbeat = _safe_read_json_under(rdir, rdir / "heartbeat.json", root_res, cfg)
    telemetry_obj = _safe_read_json_under(rdir, rdir / "telemetry.json", root_res, cfg)
    export_check = _safe_read_json_under(rdir, rdir / "export_check.json", root_res, cfg)
    if export_check is None:
        for src in (score, result):
            if isinstance(src, dict) and isinstance(src.get("export_check"), dict):
                export_check = src["export_check"]
                break

    stdout_tail = ""
    stdout_source = None
    for log_name in ("stdout.log", "train.log", "run.log", "output.log"):
        txt = _safe_read_text_under(rdir, rdir / log_name, root_res, cfg, max_bytes=8192, tail=True)
        if txt is not None:
            stdout_tail = _scrub_text(txt, cfg, redact_paths=True)
            stdout_source = log_name
            break

    q_rows = _read_jsonl_safe(rdir / "quarantined_batches.jsonl", max_rows=200, base_dir=rdir, root=root_res, cfg=cfg)
    payload = {
        "ok": True,
        "run_id": rid,
        "manifest": manifest,
        "score": score,
        "result": result,
        "heartbeat": heartbeat,
        "telemetry": telemetry_obj,
        "export_check": export_check,
        "stdout_source": stdout_source,
        "stdout_tail": stdout_tail,
        "quarantined_batches": q_rows[:50],
    }
    return HTTPStatus.OK, _scrub_obj(payload, cfg, redact_paths=False)


def _extract_wall_time_series(
    rdir: Path,
    root_res: Path,
    cfg: Dict[str, Any],
    *,
    max_points: int = 120,
) -> Dict[str, List[List[float]]]:
    """Extract downsampled `[elapsed_s, value]` series from `metrics.jsonl` strictly symlink-safe & bounded."""
    mpath = _safe_resolve_file(rdir, rdir / "metrics.jsonl", root_res, cfg)
    if mpath is None:
        return {}
    rows = _read_jsonl_safe(mpath, max_bytes=4 * 1024 * 1024, max_rows=20000, base_dir=rdir, root=root_res, cfg=cfg)
    if not rows:
        return {}
    t0: Optional[float] = None
    raw_by_k: Dict[str, List[List[float]]] = {}
    for row in rows:
        tv = row.get("t") if _is_finite_num(row.get("t")) else (row.get("ts") if _is_finite_num(row.get("ts")) else None)
        if tv is None:
            continue
        tf = float(tv)
        if t0 is None:
            t0 = tf
        elapsed = max(0.0, round(tf - t0, 3))
        for k, v in row.items():
            if k in ("step", "t", "ts", "time", "at", "epoch"):
                continue
            if _is_finite_num(v):
                raw_by_k.setdefault(str(k), []).append([elapsed, float(v)])
    out: Dict[str, List[List[float]]] = {}
    cap = max(2, int(max_points))
    for k, pts in raw_by_k.items():
        if len(pts) <= cap:
            out[k] = pts
        else:
            step = (len(pts) - 1) / float(cap - 1)
            out[k] = [pts[min(len(pts) - 1, int(round(i * step)))] for i in range(cap)]
    return out


def collect_run_curve_payload(
    root: Path,
    raw_run_id: str,
    *,
    metric: Optional[str] = None,
    points: int = 120,
) -> Tuple[int, Dict[str, Any]]:
    """Return uncapped per-run step + wall-time curve series (`GET /api/curve/<id>`)."""
    root_res = Path(root).resolve()
    cfg = load_config(root_res)
    rid, err = _validate_run_id_param(raw_run_id)
    if err or not rid:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": err or "invalid run_id"}
    runs_dir = (root_res / (cfg.get("runs_dir") or "runs")).resolve()
    rdir = _safe_resolve_under(runs_dir, Path(rid), allow_missing=False)
    if rdir is None or not rdir.is_dir():
        return HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Run not found: {rid!r}"}
    pts_cap = max(5, min(500, int(points)))
    try:
        curve = compute_run_curve(root_res, cfg, rid, points=pts_cap)
    except _RpcError as e:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": e.message}
    series_map = dict(curve.get("series") or {})
    if metric and metric in series_map:
        series_map = {metric: series_map[metric]}
    time_series = _extract_wall_time_series(rdir, root_res, cfg, max_points=pts_cap)
    if metric and metric in time_series:
        time_series = {metric: time_series[metric]}
    payload = {
        "ok": True,
        "run_id": rid,
        "series": series_map,
        "time_series": time_series,
    }
    return HTTPStatus.OK, _scrub_obj(payload, cfg, redact_paths=False)


def _load_run_summary_direct(root_res: Path, cfg: Dict[str, Any], rid: str) -> Optional[Dict[str, Any]]:
    """Load a single run summary in O(1) directly from `runs_dir/<rid>` without scanning all runs."""
    runs_dir = (root_res / (cfg.get("runs_dir") or "runs")).resolve()
    if not runs_dir.is_dir() or _is_reparse_or_symlink(runs_dir):
        return None
    cand = runs_dir / rid
    if _is_reparse_or_symlink(cand):
        return None
    rdir = _safe_resolve_under(runs_dir, Path(rid), allow_missing=False)
    if rdir is None or not rdir.is_dir() or rdir.parent != runs_dir:
        return None
    try:
        rel_root = rdir.relative_to(root_res).as_posix()
    except ValueError:
        return None
    if _is_sensitive_path(rel_root, cfg) or _path_or_suffix_sensitive(str(rdir), cfg):
        return None
    from .mcp_server import _extract_run_summary
    return _extract_run_summary(rdir, root_res, cfg)


def collect_compare_payload(root: Path, raw_a: str, raw_b: str) -> Tuple[int, Dict[str, Any]]:
    """Compare two runs (or comma-separated seed panels) via `decide.decide_comparison()` in O(1)."""
    root_res = Path(root).resolve()
    cfg = load_config(root_res)
    a_ids = [s.strip() for s in str(raw_a or "").split(",") if s.strip()]
    b_ids = [s.strip() for s in str(raw_b or "").split(",") if s.strip()]
    if not a_ids or not b_ids:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Query parameters 'a' and 'b' are required"}
    for rid in a_ids + b_ids:
        _, err = _validate_run_id_param(rid)
        if err:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": err}

    # Load only the requested runs directly in O(|a| + |b|) instead of scanning every run on disk
    loaded_cache: Dict[str, Optional[Dict[str, Any]]] = {}
    for rid in a_ids + b_ids:
        if rid not in loaded_cache:
            loaded_cache[rid] = _load_run_summary_direct(root_res, cfg, rid)

    a_vals: List[float] = []
    b_vals: List[float] = []
    missing: List[str] = []
    for rid in a_ids:
        r = loaded_cache.get(rid)
        if not r:
            missing.append(rid)
        elif _is_finite_num(r.get("metric_value")):
            a_vals.append(float(r["metric_value"]))
    for rid in b_ids:
        r = loaded_cache.get(rid)
        if not r:
            missing.append(rid)
        elif _is_finite_num(r.get("metric_value")):
            b_vals.append(float(r["metric_value"]))
    if missing:
        return HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Run(s) not found: {', '.join(missing)}"}
    if not a_vals or not b_vals:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Both 'a' and 'b' must have finite verified metric values"}

    _mcfg = cfg.get("metric")
    mcfg: Dict[str, Any] = _mcfg if isinstance(_mcfg, dict) else {}
    direction = str(mcfg.get("direction") or "minimize")
    m_name = str(mcfg.get("name") or "metric")
    from .decide import decide_comparison
    decision = decide_comparison(a_vals, b_vals, direction=direction)
    payload = {
        "ok": True,
        "metric": {"name": m_name, "direction": direction},
        "a_runs": a_ids,
        "b_runs": b_ids,
        "a_values": a_vals,
        "b_values": b_vals,
        "decision": decision,
    }
    return HTTPStatus.OK, _scrub_obj(payload, cfg, redact_paths=False)


def collect_traces_payload(
    root: Path,
    *,
    query: str = "",
    campaign: Optional[str] = None,
    verdict: Optional[str] = None,
    regex: bool = False,
    limit: int = 30,
) -> Tuple[int, Dict[str, Any]]:
    """Run strictly read-only scrubbed trace search (`GET /api/traces`)."""
    root_res = Path(root).resolve()
    cfg = load_config(root_res)
    from .traces import search_traces
    try:
        res = search_traces(
            root_res,
            query=str(query or ""),
            campaign=campaign or None,
            verdict=verdict or None,
            regex=bool(regex),
            limit=max(1, min(100, int(limit))),
            cfg=cfg,
        )
    except ValueError as exc:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}
    return HTTPStatus.OK, _scrub_obj(res, cfg, redact_paths=False)


def collect_query_payload(
    root: Path,
    expr: str = "",
    *,
    limit: Optional[int] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Run strictly read-only SQL-like query DSL (`GET /api/query?q=...`)."""
    root_res = Path(root).resolve()
    cfg = load_config(root_res)
    from .query import QuerySyntaxError, query_runs

    eff_limit: Optional[int] = None
    if limit is not None:
        eff_limit = max(1, min(500, int(limit)))
    try:
        res = query_runs(root_res, str(expr or ""), cfg=cfg, limit=eff_limit)
    except QuerySyntaxError as exc:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Query syntax error: {exc}"}
    return HTTPStatus.OK, _scrub_obj(res, cfg, redact_paths=False)


def collect_models_payload(
    root: Path,
    *,
    run_id: Optional[str] = None,
    verified_only: bool = False,
) -> Dict[str, Any]:
    """Collect read-only LoggedModel multi-checkpoint ontology (`GET /api/models`)."""
    root_res = Path(root).resolve()
    cfg = load_config(root_res)
    from .models import collect_logged_models

    res = collect_logged_models(root_res, cfg=cfg, run_id=run_id or None, verified_only=bool(verified_only))
    return _scrub_obj(res, cfg, redact_paths=False)


def collect_compliance_payload(root: Path) -> Dict[str, Any]:
    """Aggregate scrubbed OSPO audit findings, grader-vaccine status, and capsule scorecard."""
    root_res = Path(root).resolve()
    cfg = load_config(root_res)
    ospo_raw = _safe_read_json_under(root_res, root_res / AUDIT_STACK_REL, root_res, cfg)
    ospo_summary = _collect_ospo_audit_summary(root_res, cfg)
    ospo_findings: List[Dict[str, Any]] = []
    ospo_waivers: Any = {}
    if isinstance(ospo_raw, dict):
        ospo_findings = [f for f in (ospo_raw.get("findings") or []) if isinstance(f, dict)][:200]
        ospo_waivers = ospo_raw.get("waivers") or {}

    vaccine_raw = _safe_read_json_under(root_res, root_res / GRADER_VACCINE_REL, root_res, cfg)
    vaccine = (
        {"available": True, **vaccine_raw}
        if isinstance(vaccine_raw, dict)
        else {"available": False, "status": "not_run", "probes": []}
    )

    capsule_raw: Optional[Dict[str, Any]] = None
    for rel in CAPSULE_REL_CANDIDATES:
        obj = _safe_read_json_under(root_res, root_res / rel, root_res, cfg)
        if isinstance(obj, dict):
            capsule_raw = obj
            break
    capsule = (
        {"available": True, **capsule_raw}
        if isinstance(capsule_raw, dict)
        else {"available": False, "status": "not_generated", "checks": []}
    )

    payload = {
        "ok": True,
        "ospo": {**ospo_summary, "findings": ospo_findings, "waivers": ospo_waivers},
        "grader_vaccine": vaccine,
        "capsule": capsule,
    }
    return _scrub_obj(payload, cfg, redact_paths=False)


def collect_radar_payload(root: Path) -> Dict[str, Any]:
    """Read quarantined Ecosystem Radar brief strictly read-only, or return clean empty state."""
    root_res = Path(root).resolve()
    cfg = load_config(root_res)
    brief: Optional[Dict[str, Any]] = None
    brief_source: Optional[str] = None
    for rel in RADAR_BRIEF_REL_CANDIDATES:
        obj = _safe_read_json_under(root_res, root_res / rel, root_res, cfg)
        if isinstance(obj, dict):
            brief = obj
            brief_source = rel
            break
    rstate: Optional[Dict[str, Any]] = None
    for rel in RADAR_STATE_REL_CANDIDATES:
        obj = _safe_read_json_under(root_res, root_res / rel, root_res, cfg)
        if isinstance(obj, dict):
            rstate = obj
            break

    if brief is None:
        return {
            "ok": True,
            "available": False,
            "source": None,
            "generated_at": None,
            "items": [],
            "advisories": [],
            "summary": "No Ecosystem Radar brief generated yet. Run `nn radar check` to scan.",
            "state": _scrub_obj(rstate, cfg, redact_paths=False) if rstate else None,
        }
    items = brief.get("items") or brief.get("advisories") or brief.get("findings") or []
    payload = {
        "ok": True,
        "available": True,
        "source": brief_source,
        "generated_at": brief.get("generated_at") or brief.get("checked_at") or brief.get("at"),
        "summary": brief.get("summary") or "",
        "items": items[:100] if isinstance(items, list) else [],
        "brief": brief,
        "state": rstate,
    }
    return _scrub_obj(payload, cfg, redact_paths=False)


# ------------------------------------------------------------------ v9.0 Live Superpower Collectors (Tables, SysMetrics, Sweeps, GenAI Traces)

_STEP_SUFFIX_RE = re.compile(r"_step_\d+$")
_SAFE_ID_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ITEM_ID_KEYS: Tuple[str, ...] = (
    "item_id",
    "example_id",
    "sample_id",
    "case_id",
    "question_id",
    "task_id",
    "id",
    "uid",
    "key",
    "prompt_id",
    "input_id",
    "record_id",
)
_FALLBACK_TEXT_ID_KEYS: Tuple[str, ...] = ("input", "prompt", "question")
_SCORE_KEYS: Tuple[str, ...] = (
    "score",
    "passed",
    "pass",
    "correct",
    "accuracy",
    "acc",
    "reward",
    "f1",
    "exact_match",
    "em",
    "loss",
    "error",
    "perplexity",
    "ppl",
    "bpb",
    "latency_ms",
    "cost_usd",
)
_LOWER_IS_BETTER_KEYS = frozenset({
    "loss",
    "error",
    "err",
    "perplexity",
    "ppl",
    "bpb",
    "wer",
    "cer",
    "latency",
    "latency_ms",
    "duration",
    "duration_s",
    "cost",
    "cost_usd",
})


def _as_numeric_score(val: Any) -> Optional[float]:
    if isinstance(val, bool):
        return 1.0 if val else 0.0
    if _is_finite_num(val):
        return float(val)
    return None


def _list_safe_run_dirs(root_res: Path, cfg: Dict[str, Any]) -> List[Path]:
    """List verified non-symlink run directories sorted newest-mtime first."""
    runs_dir = (root_res / (cfg.get("runs_dir") or "runs")).resolve()
    if not runs_dir.is_dir() or _is_reparse_or_symlink(runs_dir):
        return []
    dirs: List[Tuple[float, str, Path]] = []
    try:
        with os.scandir(runs_dir) as it:
            for e in it:
                if e.name.startswith((".", "_")) or e.is_symlink() or not e.is_dir(follow_symlinks=False):
                    continue
                rd = _safe_resolve_under(runs_dir, Path(e.name), allow_missing=False)
                if rd is None or rd.parent != runs_dir or _is_reparse_or_symlink(rd):
                    continue
                try:
                    mt = float(e.stat(follow_symlinks=False).st_mtime)
                except OSError:
                    mt = 0.0
                dirs.append((mt, e.name, rd))
    except OSError:
        return []
    dirs.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in dirs]


def _read_run_tables_bundle(
    rdir: Path,
    root_res: Path,
    cfg: Dict[str, Any],
    *,
    table_filter: Optional[str] = None,
    max_table_rows: int = 500,
) -> Dict[str, Any]:
    """Read `tables/*.jsonl`, `histograms/*.jsonl`, and `wandb_alerts.jsonl` safely for one run."""
    tables: List[Dict[str, Any]] = []
    full_rows_by_name: Dict[str, List[Dict[str, Any]]] = {}
    tdir = _safe_resolve_under(rdir, Path("tables"), allow_missing=False)
    if tdir is not None and tdir.is_dir() and not _is_reparse_or_symlink(tdir):
        try:
            tfiles = sorted(
                (p for p in tdir.iterdir() if p.is_file() and p.suffix == ".jsonl" and not _is_reparse_or_symlink(p)),
                key=lambda p: p.name,
            )
        except OSError:
            tfiles = []
        for tf in tfiles[:50]:
            tname = tf.stem
            base_name = _STEP_SUFFIX_RE.sub("", tname) or tname
            if table_filter and table_filter not in (tname, base_name, tf.name):
                continue
            rows = _read_jsonl_safe(tf, max_bytes=4 * 1024 * 1024, max_rows=2000, base_dir=rdir, root=root_res, cfg=cfg)
            cols: List[str] = []
            seen_cols = set()
            for row in rows:
                for ck in row.keys():
                    if ck not in seen_cols:
                        seen_cols.add(ck)
                        cols.append(str(ck))
            full_rows_by_name[tname] = rows
            tables.append({
                "name": tname,
                "base_name": base_name,
                "filename": tf.name,
                "row_count": len(rows),
                "truncated": len(rows) > max_table_rows,
                "columns": cols,
                "rows": rows[:max_table_rows],
            })

    histograms: List[Dict[str, Any]] = []
    hdir = _safe_resolve_under(rdir, Path("histograms"), allow_missing=False)
    if hdir is not None and hdir.is_dir() and not _is_reparse_or_symlink(hdir):
        try:
            hfiles = sorted(
                (p for p in hdir.iterdir() if p.is_file() and p.suffix == ".jsonl" and not _is_reparse_or_symlink(p)),
                key=lambda p: p.name,
            )
        except OSError:
            hfiles = []
        for hf in hfiles[:50]:
            hrows = _read_jsonl_safe(hf, max_bytes=2 * 1024 * 1024, max_rows=500, base_dir=rdir, root=root_res, cfg=cfg)
            histograms.append({
                "name": hf.stem,
                "filename": hf.name,
                "entry_count": len(hrows),
                "entries": hrows[-50:],
                "latest": hrows[-1] if hrows else None,
            })

    alerts = _read_jsonl_safe(
        rdir / "wandb_alerts.jsonl",
        max_bytes=1 * 1024 * 1024,
        max_rows=200,
        base_dir=rdir,
        root=root_res,
        cfg=cfg,
    )
    return {
        "tables": tables,
        "full_rows_by_name": full_rows_by_name,
        "histograms": histograms,
        "alerts": alerts,
    }


def _select_item_id_column(rows_a: List[Dict[str, Any]], rows_b: List[Dict[str, Any]]) -> Optional[str]:
    """Identify a shared item-ID column across both eval tables (never falls back to list index)."""
    keys_a = {k for r in rows_a for k, v in r.items() if v is not None and not isinstance(v, (dict, list))}
    keys_b = {k for r in rows_b for k, v in r.items() if v is not None and not isinstance(v, (dict, list))}
    shared = keys_a & keys_b
    for cand in _ITEM_ID_KEYS:
        if cand in shared:
            return cand
    for cand in _FALLBACK_TEXT_ID_KEYS:
        if cand in shared:
            return cand
    return None


def _compute_paired_table_diff(
    table_a_name: str,
    table_b_name: str,
    rows_a: List[Dict[str, Any]],
    rows_b: List[Dict[str, Any]],
    cfg: Dict[str, Any],
    *,
    max_matched_rows: int = 500,
) -> Dict[str, Any]:
    """Compute Braintrust / MLflow-style paired item-ID row-level diff (never pairs by list index)."""
    id_col = _select_item_id_column(rows_a, rows_b)
    if not id_col:
        return {
            "table_a": table_a_name,
            "table_b": table_b_name,
            "id_column": None,
            "primary_metric": None,
            "direction": None,
            "matched_rows": [],
            "regressions": [],
            "improvements": [],
            "unmatched_a": [{"index": i, "row": r} for i, r in enumerate(rows_a[:100])],
            "unmatched_b": [{"index": i, "row": r} for i, r in enumerate(rows_b[:100])],
            "summary": {
                "id_column": None,
                "unmatched_reason": "no_shared_item_id_column",
                "matched_count": 0,
                "improvement_count": 0,
                "regression_count": 0,
                "changed_count": 0,
                "unchanged_count": 0,
                "unmatched_a_count": len(rows_a),
                "unmatched_b_count": len(rows_b),
                "mean_delta": None,
            },
        }

    map_a: Dict[str, Dict[str, Any]] = {}
    order_a: List[str] = []
    dup_a: List[str] = []
    for r in rows_a:
        raw_id = r.get(id_col)
        if raw_id is None or isinstance(raw_id, (dict, list)):
            continue
        k = str(raw_id)
        if k in map_a:
            dup_a.append(k)
        else:
            order_a.append(k)
        map_a[k] = r

    map_b: Dict[str, Dict[str, Any]] = {}
    order_b: List[str] = []
    dup_b: List[str] = []
    for r in rows_b:
        raw_id = r.get(id_col)
        if raw_id is None or isinstance(raw_id, (dict, list)):
            continue
        k = str(raw_id)
        if k in map_b:
            dup_b.append(k)
        else:
            order_b.append(k)
        map_b[k] = r

    matched_ids = [k for k in order_a if k in map_b]
    unmatched_a_ids = [k for k in order_a if k not in map_b]
    unmatched_b_ids = [k for k in order_b if k not in map_a]

    # Discover numeric/bool columns across matched rows
    shared_num_cols: List[str] = []
    seen_num = set()
    for mid in matched_ids:
        ra, rb = map_a[mid], map_b[mid]
        for ck in ra.keys():
            if ck == id_col or ck in ("step", "ts", "t") or ck in seen_num:
                continue
            if ck in rb and _as_numeric_score(ra.get(ck)) is not None and _as_numeric_score(rb.get(ck)) is not None:
                seen_num.add(ck)
                shared_num_cols.append(ck)

    _mcfg = cfg.get("metric")
    mcfg: Dict[str, Any] = _mcfg if isinstance(_mcfg, dict) else {}
    proj_metric = str(mcfg.get("name") or "")
    proj_dir = str(mcfg.get("direction") or "minimize").lower()

    primary_col: Optional[str] = None
    if proj_metric and proj_metric in shared_num_cols:
        primary_col = proj_metric
    else:
        for cand in _SCORE_KEYS:
            if cand in shared_num_cols:
                primary_col = cand
                break
        if primary_col is None and shared_num_cols:
            primary_col = shared_num_cols[0]

    if primary_col is None:
        direction = None
    elif primary_col == proj_metric:
        direction = "maximize" if proj_dir == "maximize" else "minimize"
    elif primary_col.lower() in _LOWER_IS_BETTER_KEYS or any(primary_col.lower().endswith(suf) for suf in ("_loss", "_error", "_ms", "_usd")):
        direction = "minimize"
    else:
        direction = "maximize"

    regressions: List[Dict[str, Any]] = []
    improvements: List[Dict[str, Any]] = []
    changed: List[Dict[str, Any]] = []
    unchanged: List[Dict[str, Any]] = []
    primary_deltas: List[float] = []

    for mid in matched_ids:
        ra, rb = map_a[mid], map_b[mid]
        deltas: Dict[str, float] = {}
        for ck in shared_num_cols:
            va = _as_numeric_score(ra.get(ck))
            vb = _as_numeric_score(rb.get(ck))
            if va is not None and vb is not None:
                d = round(vb - va, 6)
                if abs(d) > 1e-12:
                    deltas[ck] = d

        sa = _as_numeric_score(ra.get(primary_col)) if primary_col else None
        sb = _as_numeric_score(rb.get(primary_col)) if primary_col else None
        p_delta = round(sb - sa, 6) if (sa is not None and sb is not None) else None
        if p_delta is not None:
            primary_deltas.append(p_delta)

        status = "unchanged"
        if p_delta is not None and abs(p_delta) > 1e-12:
            signed = p_delta if direction == "maximize" else -p_delta
            status = "improvement" if signed > 0 else "regression"
        elif deltas or any(ra.get(k) != rb.get(k) for k in set(ra.keys()) | set(rb.keys()) if k != id_col):
            status = "changed"

        rec = {
            "item_id": mid,
            "status": status,
            "primary_metric": primary_col,
            "score_a": sa,
            "score_b": sb,
            "delta": p_delta,
            "deltas": deltas,
            "row_a": ra,
            "row_b": rb,
        }
        if status == "regression":
            regressions.append(rec)
        elif status == "improvement":
            improvements.append(rec)
        elif status == "changed":
            changed.append(rec)
        else:
            unchanged.append(rec)

    matched_ordered = (regressions + improvements + changed + unchanged)[:max_matched_rows]
    mean_delta = round(sum(primary_deltas) / float(len(primary_deltas)), 6) if primary_deltas else None
    return {
        "table_a": table_a_name,
        "table_b": table_b_name,
        "id_column": id_col,
        "primary_metric": primary_col,
        "direction": direction,
        "matched_rows": matched_ordered,
        "regressions": regressions[:max_matched_rows],
        "improvements": improvements[:max_matched_rows],
        "unmatched_a": [{"item_id": k, "row": map_a[k]} for k in unmatched_a_ids[:200]],
        "unmatched_b": [{"item_id": k, "row": map_b[k]} for k in unmatched_b_ids[:200]],
        "duplicate_ids_a": dup_a[:50],
        "duplicate_ids_b": dup_b[:50],
        "summary": {
            "id_column": id_col,
            "primary_metric": primary_col,
            "direction": direction,
            "matched_count": len(matched_ids),
            "improvement_count": len(improvements),
            "regression_count": len(regressions),
            "changed_count": len(changed),
            "unchanged_count": len(unchanged),
            "unmatched_a_count": len(unmatched_a_ids),
            "unmatched_b_count": len(unmatched_b_ids),
            "mean_delta": mean_delta,
        },
    }


def collect_tables_payload(
    root: Path,
    *,
    run_id: Optional[str] = None,
    compare_run_id: Optional[str] = None,
    table: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Collect `tables/*.jsonl`, `histograms/*.jsonl`, `wandb_alerts.jsonl`, and optional paired item-ID row diff."""
    root_res = Path(root).resolve()
    cfg = load_config(root_res)
    runs_dir = (root_res / (cfg.get("runs_dir") or "runs")).resolve()

    run_dirs = _list_safe_run_dirs(root_res, cfg)
    available_runs: List[Dict[str, Any]] = []
    auto_rid: Optional[str] = None
    for rd in run_dirs[:200]:
        has_t = (rd / "tables").is_dir() and any((rd / "tables").glob("*.jsonl"))
        has_h = (rd / "histograms").is_dir() and any((rd / "histograms").glob("*.jsonl"))
        has_a = (rd / "wandb_alerts.jsonl").is_file()
        available_runs.append({
            "run_id": rd.name,
            "has_tables": has_t,
            "has_histograms": has_h,
            "has_alerts": has_a,
        })
        if auto_rid is None and (has_t or has_h or has_a):
            auto_rid = rd.name
    if auto_rid is None and run_dirs:
        auto_rid = run_dirs[0].name

    eff_rid: Optional[str] = None
    if run_id is not None and str(run_id).strip():
        rid, err = _validate_run_id_param(str(run_id))
        if err or not rid:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": err or "invalid run_id"}
        rdir = _safe_resolve_under(runs_dir, Path(rid), allow_missing=False)
        if rdir is None or not rdir.is_dir() or rdir.parent != runs_dir:
            return HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Run not found: {rid!r}"}
        eff_rid = rid
    elif auto_rid is not None:
        eff_rid = auto_rid
        rdir = runs_dir / auto_rid
    else:
        return HTTPStatus.OK, {
            "ok": True,
            "run_id": None,
            "compare_run_id": None,
            "available_runs": [],
            "tables": [],
            "histograms": [],
            "alerts": [],
            "diff": None,
        }

    bundle_a = _read_run_tables_bundle(rdir, root_res, cfg, table_filter=table)

    diff_obj: Optional[Dict[str, Any]] = None
    eff_cid: Optional[str] = None
    if compare_run_id is not None and str(compare_run_id).strip():
        cid, cerr = _validate_run_id_param(str(compare_run_id))
        if cerr or not cid:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": cerr or "invalid compare run_id"}
        cdir = _safe_resolve_under(runs_dir, Path(cid), allow_missing=False)
        if cdir is None or not cdir.is_dir() or cdir.parent != runs_dir:
            return HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Compare run not found: {cid!r}"}
        eff_cid = cid
        bundle_b = _read_run_tables_bundle(cdir, root_res, cfg, table_filter=table)

        # Pair tables by exact name first, then base_name (stripping _step_N), or single-table fallback
        b_by_name = {t["name"]: t for t in bundle_b["tables"]}
        b_by_base: Dict[str, Dict[str, Any]] = {}
        for tb in bundle_b["tables"]:
            b_by_base[tb["base_name"]] = tb

        table_diffs: List[Dict[str, Any]] = []
        used_b = set()
        for ta in bundle_a["tables"]:
            tb = b_by_name.get(ta["name"]) or b_by_base.get(ta["base_name"])
            if tb is None and len(bundle_a["tables"]) == 1 and len(bundle_b["tables"]) == 1:
                tb = bundle_b["tables"][0]
            if tb is None:
                continue
            used_b.add(tb["name"])
            rows_a = bundle_a["full_rows_by_name"].get(ta["name"]) or []
            rows_b = bundle_b["full_rows_by_name"].get(tb["name"]) or []
            table_diffs.append(_compute_paired_table_diff(ta["name"], tb["name"], rows_a, rows_b, cfg))

        primary = table_diffs[0] if table_diffs else {
            "matched_rows": [],
            "regressions": [],
            "improvements": [],
            "unmatched_a": [],
            "unmatched_b": [],
            "summary": {
                "id_column": None,
                "primary_metric": None,
                "direction": None,
                "matched_count": 0,
                "improvement_count": 0,
                "regression_count": 0,
                "changed_count": 0,
                "unchanged_count": 0,
                "unmatched_a_count": 0,
                "unmatched_b_count": 0,
                "mean_delta": None,
            },
        }
        diff_obj = {
            "run_a": eff_rid,
            "run_b": eff_cid,
            "tables": table_diffs,
            "matched_rows": primary["matched_rows"],
            "regressions": primary["regressions"],
            "improvements": primary["improvements"],
            "unmatched_a": primary["unmatched_a"],
            "unmatched_b": primary["unmatched_b"],
            "summary": primary["summary"],
        }

    payload = {
        "ok": True,
        "run_id": eff_rid,
        "compare_run_id": eff_cid,
        "available_runs": available_runs,
        "tables": bundle_a["tables"],
        "histograms": bundle_a["histograms"],
        "alerts": bundle_a["alerts"],
        "diff": diff_obj,
    }
    return HTTPStatus.OK, _scrub_obj(payload, cfg, redact_paths=False)


def collect_sysmetrics_payload(
    root: Path,
    *,
    run_id: Optional[str] = None,
    max_points: int = 400,
) -> Tuple[int, Dict[str, Any]]:
    """Collect hardware GPU/VRAM/Power/Energy & host CPU/RAM telemetry (`GET /api/sysmetrics`)."""
    root_res = Path(root).resolve()
    cfg = load_config(root_res)
    runs_dir = (root_res / (cfg.get("runs_dir") or "runs")).resolve()
    run_dirs = _list_safe_run_dirs(root_res, cfg)

    available_runs: List[Dict[str, Any]] = []
    auto_rid: Optional[str] = None
    for rd in run_dirs[:200]:
        sm_p = rd / "system_metrics.jsonl"
        has_sm = sm_p.is_file() and not _is_reparse_or_symlink(sm_p)
        available_runs.append({"run_id": rd.name, "has_sysmetrics": has_sm})
        if auto_rid is None and has_sm:
            auto_rid = rd.name
    if auto_rid is None and run_dirs:
        auto_rid = run_dirs[0].name

    if run_id is not None and str(run_id).strip():
        rid, err = _validate_run_id_param(str(run_id))
        if err or not rid:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": err or "invalid run_id"}
        rdir = _safe_resolve_under(runs_dir, Path(rid), allow_missing=False)
        if rdir is None or not rdir.is_dir() or rdir.parent != runs_dir:
            return HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Run not found: {rid!r}"}
    elif auto_rid is not None:
        rdir = runs_dir / auto_rid
    else:
        return HTTPStatus.OK, {
            "ok": True,
            "run_id": None,
            "count": 0,
            "points": [],
            "summary": {},
            "available_runs": [],
        }

    sm_file = rdir / "system_metrics.jsonl"
    if _is_reparse_or_symlink(sm_file):
        return HTTPStatus.FORBIDDEN, {"ok": False, "error": "system_metrics.jsonl symlink/reparse point rejected"}

    eff_pts = max(10, min(5000, int(max_points)))
    max_sm_bytes = 4 * 1024 * 1024
    max_sm_rows = 5000
    rows = _read_jsonl_safe(
        sm_file,
        max_bytes=max_sm_bytes,
        max_rows=max_sm_rows,
        base_dir=rdir,
        root=root_res,
        cfg=cfg,
    )
    if not rows:
        res: Dict[str, Any] = {"run_id": rdir.name, "count": 0, "points": [], "summary": {}}
    else:
        gpu_u = [float(r["gpu_util_pct"]) for r in rows if _is_finite_num(r.get("gpu_util_pct"))]
        vram_u = [float(r["gpu_vram_used_mb"]) for r in rows if _is_finite_num(r.get("gpu_vram_used_mb"))]
        pwr = [float(r["gpu_power_w"]) for r in rows if _is_finite_num(r.get("gpu_power_w"))]
        ram_u = [float(r["ram_used_mb"]) for r in rows if _is_finite_num(r.get("ram_used_mb"))]
        summary = {
            "samples": len(rows),
            "gpu_util_mean_pct": round(sum(gpu_u) / len(gpu_u), 1) if gpu_u else None,
            "gpu_vram_peak_mb": round(max(vram_u), 1) if vram_u else None,
            "gpu_power_mean_w": round(sum(pwr) / len(pwr), 1) if pwr else None,
            "gpu_energy_j": rows[-1].get("gpu_energy_j"),
            "gpu_energy_kwh": rows[-1].get("gpu_energy_kwh"),
            "ram_peak_mb": round(max(ram_u), 1) if ram_u else None,
        }
        if len(rows) > eff_pts:
            stride = max(1, len(rows) // eff_pts)
            sampled = rows[::stride]
            if sampled[-1] is not rows[-1]:
                sampled.append(rows[-1])
        else:
            sampled = rows
        res = {"run_id": rdir.name, "count": len(rows), "points": sampled, "summary": summary}
    payload = {"ok": True, "available_runs": available_runs, **res}
    return HTTPStatus.OK, _scrub_obj(payload, cfg, redact_paths=False)


def _call_sweep_ro(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Invoke a `sweep` query function with `read_only=True` when supported, safely falling back otherwise."""
    try:
        sig = inspect.signature(fn)
        if "read_only" in sig.parameters:
            return fn(*args, read_only=True, **kwargs)
    except (TypeError, ValueError):
        pass
    try:
        return fn(*args, read_only=True, **kwargs)
    except TypeError:
        return fn(*args, **kwargs)


def collect_sweeps_payload(
    root: Path,
    *,
    sweep_id: Optional[str] = None,
    baseline_quantile: float = 0.25,
) -> Tuple[int, Dict[str, Any]]:
    """Collect read-only HPO sweeps, trials, Pareto front & `condPED-ANOVA` SVG (`GET /api/sweeps`)."""
    root_res = Path(root).resolve()
    cfg = load_config(root_res)
    db_file = root_res / ".claude" / "state" / "sweeps.sqlite"
    if _is_reparse_or_symlink(db_file) or not db_file.is_file():
        if sweep_id and str(sweep_id).strip():
            return HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Sweep not found: {sweep_id!r}"}
        return HTTPStatus.OK, {"ok": True, "count": 0, "sweeps": []}

    from .sweep import compute_param_importance, get_sweep_status, list_sweeps

    if not sweep_id or not str(sweep_id).strip():
        sweeps = _call_sweep_ro(list_sweeps, root_res)
        return HTTPStatus.OK, _scrub_obj({"ok": True, "count": len(sweeps), "sweeps": sweeps}, cfg, redact_paths=False)

    sid = str(sweep_id).strip()
    if "/" in sid or "\\" in sid or ".." in sid or "\x00" in sid or not _SAFE_ID_TOKEN_RE.match(sid):
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid sweep_id rejected: {sid!r}"}

    try:
        status = _call_sweep_ro(get_sweep_status, root_res, sid)
        importance = _call_sweep_ro(compute_param_importance, root_res, sid, baseline_quantile=float(baseline_quantile))
    except KeyError:
        return HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Sweep not found: {sid!r}"}

    payload = {
        "ok": True,
        "sweep_id": sid,
        "status": status,
        "importance": importance,
        "importance_svg": importance.get("svg"),
    }
    return HTTPStatus.OK, _scrub_obj(payload, cfg, redact_paths=False)


def collect_genai_traces_payload(
    root: Path,
    *,
    trace_id: Optional[str] = None,
    run_id: Optional[str] = None,
    limit: int = 50,
) -> Tuple[int, Dict[str, Any]]:
    """Collect OTel GenAI v0.1.0 hierarchical traces, cost rollups & SVG waterfall (`GET /api/genai-traces`)."""
    root_res = Path(root).resolve()
    cfg = load_config(root_res)
    traces_dir = root_res / "experiments" / "genai_traces"
    if _is_reparse_or_symlink(traces_dir) or not traces_dir.is_dir():
        if trace_id and str(trace_id).strip():
            return HTTPStatus.NOT_FOUND, {"ok": False, "error": f"GenAI trace not found: {trace_id!r}"}
        return HTTPStatus.OK, {"ok": True, "count": 0, "traces": []}

    from .genai_traces import list_traces, load_trace

    if not trace_id or not str(trace_id).strip():
        eff_lim = max(1, min(200, int(limit)))
        rid_filter = str(run_id).strip() if run_id and str(run_id).strip() else None
        if rid_filter is not None:
            rid_clean, rerr = _validate_run_id_param(rid_filter)
            if rerr:
                return HTTPStatus.BAD_REQUEST, {"ok": False, "error": rerr}
            rid_filter = rid_clean
        traces = list_traces(root_res, limit=eff_lim, run_id=rid_filter)
        return HTTPStatus.OK, _scrub_obj({"ok": True, "count": len(traces), "traces": traces}, cfg, redact_paths=False)

    tid = str(trace_id).strip()
    if "/" in tid or "\\" in tid or ".." in tid or "\x00" in tid or not _SAFE_ID_TOKEN_RE.match(tid):
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid trace_id rejected: {tid!r}"}
    safe_tid = "".join(c for c in tid if c.isalnum() or c in ("-", "_"))[:64]
    tfile = _safe_resolve_under(traces_dir, Path(f"{safe_tid}.jsonl"), allow_missing=False)
    if tfile is None or not tfile.is_file() or _is_reparse_or_symlink(tfile):
        return HTTPStatus.NOT_FOUND, {"ok": False, "error": f"GenAI trace not found: {tid!r}"}

    tr = load_trace(root_res, tid)
    return HTTPStatus.OK, _scrub_obj({"ok": True, **tr}, cfg, redact_paths=False)


# ------------------------------------------------------------------ Self-Contained Offline HTML Dashboard

_STATIC_ASSET_CACHE: Dict[str, str] = {}
_STATIC_DIR = Path(__file__).resolve().parent / "static"


def _load_static_asset(name: str) -> str:
    """Load a static dashboard asset (`index.html`, `app.css`, `app.js`) purely via stdlib (Python 3.8+)."""
    cached = _STATIC_ASSET_CACHE.get(name)
    if cached is not None:
        return cached
    fpath = _STATIC_DIR / name
    if fpath.is_file():
        data = fpath.read_text(encoding="utf-8")
    else:
        # Wheel/zipimport fallback via stdlib importlib.resources (Python 3.8+)
        if hasattr(importlib.resources, "files"):
            data = importlib.resources.files("nnharness.static").joinpath(name).read_text(encoding="utf-8")
        else:
            data = importlib.resources.read_text("nnharness.static", name, encoding="utf-8")
    _STATIC_ASSET_CACHE[name] = data
    return data


def render_dashboard_html(
    root: Path,
    *,
    static_snapshot: Optional[Dict[str, Any]] = None,
    interactive: bool = False,
) -> str:
    """Render the self-contained air-gapped HTML5/SVG dashboard (zero external URLs, XSS-safe)."""
    root = Path(root).resolve()
    title = html.escape(f"nn-training-harness UI — {root.name}", quote=True)
    proj_lbl = html.escape(root.name, quote=True)
    mode_lbl = "Static Export" if static_snapshot is not None else ("Live Interactive" if interactive else "Live Local")
    snap_js = _safe_json_for_script(static_snapshot) if static_snapshot is not None else "null"
    inter_js = "true" if (interactive and static_snapshot is None) else "false"
    tpl = _load_static_asset("index.html")
    css = _load_static_asset("app.css")
    js = _load_static_asset("app.js")
    repl = {
        "__TITLE__": title,
        "__PROJECT__": proj_lbl,
        "__MODE_LABEL__": mode_lbl,
        "__INLINE_CSS__": css,
        "__STATIC_SNAPSHOT__": snap_js,
        "__INTERACTIVE_ENABLED__": inter_js,
        "__INLINE_JS__": js,
    }
    # Single-pass substitution prevents __INLINE_JS__ / __STATIC_SNAPSHOT__ re-expansion (RT-P1-14)
    return _TPL_TOKEN_RE.sub(lambda m: repl[m.group(0)], tpl)


_MAX_STATIC_ARTIFACT_BYTES = 2 * 1024 * 1024
_MAX_STATIC_TOTAL_BYTES = 12 * 1024 * 1024


def _resolve_registered_visual_artifact(
    root: Path,
    cfg: Dict[str, Any],
    raw_run_id: str,
    raw_rel: str,
    *,
    url_encoded: bool = True,
) -> Tuple[int, Optional[str], Optional[bytes], Optional[str]]:
    """Strictly resolve and verify an allowlisted visual artifact for `GET /api/artifact/<run_id>/<filename>`.

    Enforces:
    - Path traversal / null-byte / backslash / encoded-slash rejection (400)
    - Strict allowlist against `runs/<run_id>/score.json["visual_artifacts"]` (404 if unregistered)
    - On-disk magic-byte, symlink-escape, sealed-path, and SVG XSS validation via `validate_visual_artifact` (403/404)
    - Constant-time SHA-256 verification against registered digest (403 on tamper)
    """
    if url_encoded:
        raw_r_low = raw_run_id.lower()
        raw_f_low = raw_rel.lower()
        if "%2f" in raw_r_low or "%5c" in raw_r_low or "%00" in raw_r_low or "%5c" in raw_f_low or "%00" in raw_f_low:
            return HTTPStatus.BAD_REQUEST, None, None, "Encoded path separator or null byte rejected"
        run_id = urllib.parse.unquote(raw_run_id)
        rel_filename = urllib.parse.unquote(raw_rel)
    else:
        run_id = raw_run_id
        rel_filename = raw_rel
    if (
        not run_id
        or run_id in (".", "..")
        or run_id.startswith(".")
        or "/" in run_id
        or "\\" in run_id
        or ".." in run_id
        or "\x00" in run_id
    ):
        return HTTPStatus.BAD_REQUEST, None, None, f"Invalid run_id rejected: {run_id!r}"
    if (
        not rel_filename
        or rel_filename.startswith("/")
        or "\\" in rel_filename
        or "\x00" in rel_filename
    ):
        return HTTPStatus.BAD_REQUEST, None, None, f"Invalid artifact path rejected: {rel_filename!r}"
    segs = rel_filename.split("/")
    if any(seg in ("", ".", "..") for seg in segs):
        return HTTPStatus.BAD_REQUEST, None, None, f"Path traversal rejected: {rel_filename!r}"

    root_res = Path(root).resolve()
    runs_dir = (root_res / (cfg.get("runs_dir") or "runs")).resolve()
    rdir = _safe_resolve_under(runs_dir, Path(run_id), allow_missing=False)
    if rdir is None or rdir.parent != runs_dir:
        cand_raw = runs_dir / run_id
        if not cand_raw.exists() and not cand_raw.is_symlink():
            return HTTPStatus.NOT_FOUND, None, None, f"Run not found: {run_id!r}"
        return HTTPStatus.BAD_REQUEST, None, None, f"Run directory invalid or escapes runs_dir: {run_id!r}"
    if not rdir.is_dir():
        return HTTPStatus.NOT_FOUND, None, None, f"Run not found: {run_id!r}"

    score_data = _safe_read_json_under(rdir, rdir / "score.json", root_res, cfg)
    reg_list = score_data.get("visual_artifacts") if isinstance(score_data, dict) else None
    if not isinstance(reg_list, list):
        return HTTPStatus.NOT_FOUND, None, None, f"No visual artifacts registered for run {run_id!r}"

    reg_entry: Optional[Dict[str, Any]] = None
    for item in reg_list:
        if isinstance(item, dict) and str(item.get("filename") or "").replace("\\", "/") == rel_filename:
            reg_entry = item
            break
    if reg_entry is None:
        return HTTPStatus.NOT_FOUND, None, None, f"Artifact {rel_filename!r} is not registered in score.json"

    real_path, rec, err = validate_visual_artifact(rdir, root_res, rel_filename, cfg=cfg)
    if err or real_path is None or rec is None:
        cand = rdir / rel_filename
        if not cand.exists() and not cand.is_symlink():
            return HTTPStatus.NOT_FOUND, None, None, err or "Artifact file missing"
        return HTTPStatus.FORBIDDEN, None, None, err or "Artifact failed security validation"

    try:
        raw_bytes = real_path.read_bytes()
    except OSError as e:
        return HTTPStatus.NOT_FOUND, None, None, f"Could not read artifact: {e}"

    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if not hmac.compare_digest(actual_sha, str(rec.get("sha256") or "")):
        return HTTPStatus.FORBIDDEN, None, None, "Artifact changed concurrently during verification"

    expected_sha = str(reg_entry.get("sha256") or "").strip().lower()
    if expected_sha and not hmac.compare_digest(actual_sha.lower(), expected_sha):
        return HTTPStatus.FORBIDDEN, None, None, "Visual artifact SHA-256 digest mismatch (tampered on disk)"

    return HTTPStatus.OK, str(rec["mime"]), raw_bytes, None


def _collect_static_visual_artifacts(root: Path, cfg: Dict[str, Any], runs: List[Dict[str, Any]]) -> Dict[str, str]:
    """Embed allowlisted, verified visual artifacts as base64 data URIs for air-gapped static HTML export."""
    out: Dict[str, str] = {}
    total_bytes = 0
    for r in runs:
        rid = str(r.get("run_id") or "")
        arts = r.get("visual_artifacts")
        if not rid or not isinstance(arts, list):
            continue
        for item in arts:
            if not isinstance(item, dict):
                continue
            fname = str(item.get("filename") or "")
            if not fname:
                continue
            status, mime, body, err = _resolve_registered_visual_artifact(root, cfg, rid, fname, url_encoded=False)
            if status != HTTPStatus.OK or not mime or body is None or err:
                continue
            if len(body) > _MAX_STATIC_ARTIFACT_BYTES or (total_bytes + len(body)) > _MAX_STATIC_TOTAL_BYTES:
                continue
            b64 = base64.b64encode(body).decode("ascii")
            out[f"{rid}/{fname}"] = f"data:{mime};base64,{b64}"
            total_bytes += len(body)
    return out


def _collect_static_extra_panels(root: Path, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Collect scrubbed `tables`, `sweeps`, `genai_traces`, and `sysmetrics` summaries for static exports."""
    _, tables_obj = collect_tables_payload(root)
    _, sys_obj = collect_sysmetrics_payload(root, max_points=200)
    _, sweeps_list_obj = collect_sweeps_payload(root)
    sweeps_items = sweeps_list_obj.get("sweeps") if isinstance(sweeps_list_obj, dict) else []
    selected_sweep: Optional[Dict[str, Any]] = None
    if isinstance(sweeps_items, list) and sweeps_items and isinstance(sweeps_items[0], dict):
        first_sid = str(sweeps_items[0].get("sweep_id") or "").strip()
        if first_sid:
            st_sw, det_sw = collect_sweeps_payload(root, sweep_id=first_sid)
            if st_sw == HTTPStatus.OK:
                selected_sweep = det_sw
    sweeps_bundle = {
        "ok": True,
        "count": len(sweeps_items) if isinstance(sweeps_items, list) else 0,
        "sweeps": sweeps_items[:50] if isinstance(sweeps_items, list) else [],
        "selected": selected_sweep,
    }

    _, traces_list_obj = collect_genai_traces_payload(root, limit=50)
    traces_items = traces_list_obj.get("traces") if isinstance(traces_list_obj, dict) else []
    selected_trace: Optional[Dict[str, Any]] = None
    if isinstance(traces_items, list) and traces_items and isinstance(traces_items[0], dict):
        first_tid = str(traces_items[0].get("trace_id") or "").strip()
        if first_tid:
            st_tr, det_tr = collect_genai_traces_payload(root, trace_id=first_tid)
            if st_tr == HTTPStatus.OK:
                selected_trace = det_tr
    genai_bundle = {
        "ok": True,
        "count": len(traces_items) if isinstance(traces_items, list) else 0,
        "traces": traces_items[:50] if isinstance(traces_items, list) else [],
        "selected": selected_trace,
    }

    return {
        "tables": _scrub_obj(tables_obj, cfg, redact_paths=False),
        "sweeps": _scrub_obj(sweeps_bundle, cfg, redact_paths=False),
        "genai_traces": _scrub_obj(genai_bundle, cfg, redact_paths=False),
        "sysmetrics": _scrub_obj(sys_obj, cfg, redact_paths=False),
    }


def export_static_html(root: Path, out_path: Path) -> Dict[str, Any]:
    """Export a frozen, self-contained offline HTML dashboard artifact to `out_path`."""
    root = Path(root).resolve()
    cfg = load_config(root)
    out_p = Path(out_path)
    if not out_p.is_absolute():
        out_p = (root / out_p).resolve()
    runs_payload = collect_runs_payload(root)
    static_artifacts = _collect_static_visual_artifacts(root, cfg, runs_payload.get("runs") or [])
    extras = _collect_static_extra_panels(root, cfg)
    snapshot = {
        "state": _scrub_obj(collect_dashboard_state(root), cfg, redact_paths=False),
        "runs": _scrub_obj(runs_payload, cfg, redact_paths=False),
        "lineage": _scrub_obj(collect_lineage_payload(root), cfg, redact_paths=False),
        "rounds": collect_campaign_rounds(root),
        "compliance": _scrub_obj(collect_compliance_payload(root), cfg, redact_paths=False),
        "radar": _scrub_obj(collect_radar_payload(root), cfg, redact_paths=False),
        "models": _scrub_obj(collect_models_payload(root), cfg, redact_paths=False),
        "tables": extras["tables"],
        "sweeps": extras["sweeps"],
        "genai_traces": extras["genai_traces"],
        "sysmetrics": extras["sysmetrics"],
        "static_artifacts": static_artifacts,
    }
    html_doc = render_dashboard_html(root, static_snapshot=snapshot)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(html_doc, encoding="utf-8")
    return {
        "ok": True,
        "output": str(out_p),
        "bytes": len(html_doc.encode("utf-8")),
        "runs": snapshot["runs"]["total_runs"],
        "models": snapshot["models"]["total_models"],
        "alerts": snapshot["state"]["alerts"]["count"],
        "embedded_artifacts": len(static_artifacts),
    }


def export_static_site(
    root: Path,
    out_dir: Path,
    *,
    hf_space: bool = False,
    title: Optional[str] = None,
) -> Dict[str, Any]:
    """Export a zero-cost shareable static site bundle for GitHub Pages or Hugging Face Static Spaces.

    Writes strictly scrubbed, air-gapped files:
      - `index.html`: full self-contained interactive dashboard (inline SVG + embedded snapshot)
      - `snapshot.json`: scrubbed machine-readable dashboard snapshot
      - `.nojekyll`: disables Jekyll processing on GitHub Pages
      - `README.md` (when `hf_space=True`): valid Hugging Face Static Space YAML frontmatter
    """
    root = Path(root).resolve()
    cfg = load_config(root)
    out_d = Path(out_dir)
    if not out_d.is_absolute():
        out_d = (root / out_d).resolve()
    out_d.mkdir(parents=True, exist_ok=True)

    runs_payload = collect_runs_payload(root)
    static_artifacts = _collect_static_visual_artifacts(root, cfg, runs_payload.get("runs") or [])
    extras = _collect_static_extra_panels(root, cfg)
    snapshot = {
        "state": _scrub_obj(collect_dashboard_state(root), cfg, redact_paths=False),
        "runs": _scrub_obj(runs_payload, cfg, redact_paths=False),
        "lineage": _scrub_obj(collect_lineage_payload(root), cfg, redact_paths=False),
        "rounds": collect_campaign_rounds(root),
        "compliance": _scrub_obj(collect_compliance_payload(root), cfg, redact_paths=False),
        "radar": _scrub_obj(collect_radar_payload(root), cfg, redact_paths=False),
        "models": _scrub_obj(collect_models_payload(root), cfg, redact_paths=False),
        "tables": extras["tables"],
        "sweeps": extras["sweeps"],
        "genai_traces": extras["genai_traces"],
        "sysmetrics": extras["sysmetrics"],
        "static_artifacts": static_artifacts,
    }
    html_doc = render_dashboard_html(root, static_snapshot=snapshot)
    index_p = out_d / "index.html"
    index_p.write_text(html_doc, encoding="utf-8")

    snap_json = json.dumps(snapshot, indent=2, sort_keys=True, default=str) + "\n"
    snap_p = out_d / "snapshot.json"
    snap_p.write_text(snap_json, encoding="utf-8")

    nojekyll_p = out_d / ".nojekyll"
    nojekyll_p.write_text("", encoding="utf-8")

    files_written = ["index.html", "snapshot.json", ".nojekyll"]
    if hf_space:
        proj = str(title or snapshot["state"].get("project_name") or root.name or "nn-training-harness")
        safe_title = re.sub(r"[\r\n\"'\\:]+", " ", proj).strip()[:60] or "nn-training-harness"
        readme_text = (
            "---\n"
            f"title: {safe_title}\n"
            "emoji: 🔬\n"
            "colorFrom: blue\n"
            "colorTo: green\n"
            "sdk: static\n"
            "pinned: false\n"
            "---\n\n"
            f"# {safe_title} — Verified Experiment Report\n\n"
            f"Static offline dashboard generated by `nn-training-harness v{VERSION}`.\n\n"
            f"- Runs tracked: **{snapshot['runs']['total_runs']}** "
            f"({snapshot['state']['summary']['independently_scored']} independently scored)\n"
            f"- Logged models: **{snapshot['models']['total_models']}**\n"
            f"- Integrity chain: **{'PASS' if snapshot['state']['integrity']['ok'] else 'FAIL'}**\n"
            "- Zero external CDN dependencies, zero backend servers, 100% secret-scrubbed.\n"
        )
        (out_d / "README.md").write_text(readme_text, encoding="utf-8")
        files_written.append("README.md")

    return {
        "ok": True,
        "mode": "hf_space" if hf_space else "github_pages",
        "output_dir": str(out_d),
        "files": files_written,
        "index_bytes": len(html_doc.encode("utf-8")),
        "runs": snapshot["runs"]["total_runs"],
        "models": snapshot["models"]["total_models"],
        "embedded_artifacts": len(static_artifacts),
    }


# ------------------------------------------------------------------ Pure-Stdlib ThreadingHTTPServer

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_CAMPAIGN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_COMMIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{0,120}$")
_CONTROL_ACTIONS = frozenset({"pause", "resume", "stop", "inject_hint", "pin_candidate", "ping"})
_MAX_CONTROL_BODY_BYTES = 65536


def _is_allowed_host_header(host_header: Optional[str], bound_host: str = "127.0.0.1") -> bool:
    """Reject non-loopback HTTP `Host` headers to prevent DNS-rebinding attacks."""
    if not isinstance(host_header, str):
        return False
    raw = host_header.strip()
    if not raw or any(ch in raw for ch in (" ", "\t", "\r", "\n", "/", "@", "\\")):
        return False
    if raw.startswith("["):
        end = raw.find("]")
        if end < 0:
            return False
        hostname = raw[1:end].lower()
        rest = raw[end + 1:]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return False
    elif ":" in raw:
        hostname, port = raw.split(":", 1)
        hostname = hostname.lower()
        if not port.isdigit():
            return False
    else:
        hostname = raw.lower()
    allowed = set(_LOOPBACK_HOSTS)
    bh = str(bound_host or "").strip().lower().strip("[]")
    if bh and bh not in ("0.0.0.0", "::"):  # noqa: S104  # exclusion check, not binding
        allowed.add(bh)
    return hostname in allowed


def _is_allowed_origin_header(
    origin_header: Optional[str],
    bound_host: str = "127.0.0.1",
    bound_port: Optional[int] = None,
) -> bool:
    """Validate optional `Origin` header (host AND port pinned) for CSRF defense on interactive POST `/api/control`."""
    if origin_header is None:
        return True
    raw = str(origin_header).strip()
    if not raw or raw.lower() == "null":
        return False
    try:
        parsed = urllib.parse.urlsplit(raw)
        origin_port = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    if not _is_allowed_host_header(parsed.netloc, bound_host=bound_host):
        return False
    if bound_port is not None:
        eff_port = origin_port if origin_port is not None else (443 if parsed.scheme == "https" else 80)
        if int(eff_port) != int(bound_port):
            return False
    return True


def _resolve_safe_campaign_dir(root: Path, campaign: Any) -> Tuple[Optional[Path], Optional[str]]:
    """Validate `campaign` against path traversal & symlinks and resolve `<root>/experiments/loop/<campaign>`."""
    if not isinstance(campaign, str) or not campaign.strip():
        return None, "Field 'campaign' must be a non-empty string"
    cname = campaign.strip()
    if (
        "/" in cname
        or "\\" in cname
        or ".." in cname
        or cname.startswith(".")
        or "\x00" in cname
        or not _CAMPAIGN_NAME_RE.match(cname)
    ):
        return None, f"Invalid campaign name rejected (path traversal blocked): {cname!r}"
    loop_root = (Path(root).resolve() / "experiments" / "loop").resolve()
    if loop_root.exists() and _is_reparse_or_symlink(loop_root):
        return None, "experiments/loop/ is a symlink/reparse point (rejected)"
    cdir = _safe_resolve_under(loop_root, Path(cname), allow_missing=True)
    if cdir is None or cdir.parent != loop_root:
        return None, f"Campaign path escapes experiments/loop/: {cname!r}"
    return cdir, None


def _apply_control_action(root: Path, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    """Execute one validated human-only interactive control action."""
    action = str(body.get("action") or "").strip().lower()
    if action not in _CONTROL_ACTIONS:
        return HTTPStatus.BAD_REQUEST, {
            "ok": False,
            "error": f"Unsupported control action {action!r}; expected one of {sorted(_CONTROL_ACTIONS)}",
        }
    if action == "ping":
        return HTTPStatus.OK, {"ok": True, "action": "ping", "verified": True}
    cdir, cerr = _resolve_safe_campaign_dir(root, body.get("campaign"))
    if cerr or cdir is None:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": cerr or "invalid campaign"}

    cname = cdir.name
    note = str(body.get("text") or body.get("note") or "").strip()[:4000]
    now_iso = _iso()
    now_ts = round(time.time(), 3)

    if action == "pause":
        pfile = cdir / "pause.request"
        _atomic_write_json(pfile, {
            "schema": "nnharness.pause_request/v1",
            "campaign": cname,
            "requested_at": now_iso,
            "requested_ts": now_ts,
            "source": "nn-ui-interactive",
            "note": note,
        })
        return HTTPStatus.OK, {"ok": True, "action": action, "campaign": cname, "path": str(pfile)}

    if action == "resume":
        pfile = cdir / "pause.request"
        existed = pfile.is_file()
        if existed:
            try:
                pfile.unlink()
            except OSError as e:
                return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": f"Could not remove pause.request: {e}"}
        return HTTPStatus.OK, {"ok": True, "action": action, "campaign": cname, "resumed": existed}

    if action == "stop":
        sfile = cdir / "stop.request"
        _atomic_write_json(sfile, {
            "schema": "nnharness.stop_request/v1",
            "campaign": cname,
            "requested_at": now_iso,
            "requested_ts": now_ts,
            "source": "nn-ui-interactive",
            "note": note,
        })
        return HTTPStatus.OK, {"ok": True, "action": action, "campaign": cname, "path": str(sfile)}

    if action == "inject_hint":
        if not note:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Action 'inject_hint' requires non-empty 'text'"}
        hfile = cdir / "human_hints.jsonl"
        cdir.mkdir(parents=True, exist_ok=True)
        row = {
            "schema": "nnharness.human_hint/v1",
            "campaign": cname,
            "ts": now_ts,
            "at": now_iso,
            "source": "nn-ui-interactive",
            "text": note,
        }
        with open(hfile, "ab") as f:
            f.write((json.dumps(row, sort_keys=True) + "\n").encode("utf-8"))
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        return HTTPStatus.OK, {"ok": True, "action": action, "campaign": cname, "path": str(hfile), "hint": row}

    # pin_candidate
    commit = str(body.get("commit") or "").strip()
    if not commit or ".." in commit or commit.startswith("-") or not _COMMIT_REF_RE.match(commit):
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Action 'pin_candidate' requires valid 'commit' ref (got {commit!r})"}
    pin_file = cdir / "pinned_candidate.json"
    rec = {
        "schema": "nnharness.pinned_candidate/v1",
        "campaign": cname,
        "commit": commit,
        "pinned_at": now_iso,
        "pinned_ts": now_ts,
        "source": "nn-ui-interactive",
        "note": note,
    }
    _atomic_write_json(pin_file, rec)
    return HTTPStatus.OK, {"ok": True, "action": action, "campaign": cname, "path": str(pin_file), "pinned": rec}


_MAX_SSE_CLIENTS = 16
_MAX_CONCURRENT_REQUESTS = 64
_MAX_OTLP_POSTS_PER_MIN = 120
_SSE_HISTORY_MAXLEN = 64
_MAX_OTLP_BODY_BYTES = 4 * 1024 * 1024


def _is_loopback_client_ip(ip: Any) -> bool:
    """Verify remote client IP is strictly loopback (`127.0.0.0/8` or `::1`)."""
    s = str(ip or "").strip().lower()
    if not s:
        return False
    if s in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        return True
    if s.startswith("127.") or s.startswith("::ffff:127."):
        return True
    return False


def _build_project_roots_map(root: Path, extra_roots: Optional[Sequence[Path]] = None) -> Tuple[str, Dict[str, Path]]:
    """Build deterministic allowlisted `{project_id: resolved_Path}` map for Mission Control `--roots`."""
    ordered: List[Path] = []
    seen_paths = set()
    for p in [root] + list(extra_roots or []):
        rp = Path(p).resolve()
        if str(rp) not in seen_paths:
            seen_paths.add(str(rp))
            ordered.append(rp)
    roots_map: Dict[str, Path] = {}
    default_id = ""
    for idx, rp in enumerate(ordered):
        base = re.sub(r"[^A-Za-z0-9._-]+", "-", rp.name or f"project-{idx}").strip("-") or f"project-{idx}"
        pid = base
        suffix = 2
        while pid in roots_map:
            pid = f"{base}-{suffix}"
            suffix += 1
        roots_map[pid] = rp
        if idx == 0:
            default_id = pid
    return default_id, roots_map


class _DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        handler_cls: Any,
        root: Path,
        verbose: bool = False,
        interactive: bool = False,
        control_token: Optional[str] = None,
        max_sse_clients: int = _MAX_SSE_CLIENTS,
        extra_roots: Optional[Sequence[Path]] = None,
        collect_traces: bool = False,
        max_sse_history: int = _SSE_HISTORY_MAXLEN,
    ):
        self.project_root = Path(root).resolve()
        self.default_project_id, self.project_roots = _build_project_roots_map(self.project_root, extra_roots=extra_roots)
        self.bound_host = str(server_address[0])
        self.stop_event = threading.Event()
        self.verbose = verbose
        self.interactive = bool(interactive)
        self.collect_traces = bool(collect_traces)
        self.max_sse_clients = max(1, int(max_sse_clients))
        self.max_sse_history = max(8, min(512, int(max_sse_history)))
        self._sse_lock = threading.Lock()
        self._sse_clients = 0
        self._sse_history_lock = threading.Lock()
        self._sse_seq = 0
        self._sse_history: "collections.OrderedDict[str, collections.deque]" = collections.OrderedDict()
        self._req_sem = threading.BoundedSemaphore(_MAX_CONCURRENT_REQUESTS)
        self._otlp_rate_lock = threading.Lock()
        self._otlp_post_ts: "collections.deque[float]" = collections.deque()
        self.max_otlp_posts_per_min = _MAX_OTLP_POSTS_PER_MIN
        # In-memory-only 256-bit CSPRNG token when interactive=True (NEVER written to disk/logs/env)
        if self.interactive:
            tok = str(control_token).strip() if isinstance(control_token, str) and control_token.strip() else secrets.token_urlsafe(32)
            self._control_token: Optional[str] = tok
        else:
            self._control_token = None
        super().__init__(server_address, handler_cls)

    def allow_otlp_post(self) -> bool:
        """Sliding 60s window rate limiter for `POST /v1/traces` (120 POSTs/min)."""
        now = time.monotonic()
        cutoff = now - 60.0
        with self._otlp_rate_lock:
            while self._otlp_post_ts and self._otlp_post_ts[0] < cutoff:
                self._otlp_post_ts.popleft()
            if len(self._otlp_post_ts) >= self.max_otlp_posts_per_min:
                return False
            self._otlp_post_ts.append(now)
            return True

    def _get_history_deque_locked(self, root_key: str) -> "collections.deque":
        dq = self._sse_history.get(root_key)
        if dq is None:
            while len(self._sse_history) >= 64:
                self._sse_history.popitem(last=False)
            dq = collections.deque(maxlen=self.max_sse_history)
            self._sse_history[root_key] = dq
        else:
            self._sse_history.move_to_end(root_key)
        return dq

    def record_sse_state(self, root: Path, digest: str, payload_json: str) -> Tuple[int, bool]:
        """Record a state transition in the bounded SSE history ring buffer (never blocks writers)."""
        rkey = str(Path(root).resolve())
        with self._sse_history_lock:
            dq = self._get_history_deque_locked(rkey)
            if dq and dq[-1][2] == "state" and dq[-1][1] == digest:
                return int(dq[-1][0]), False
            self._sse_seq += 1
            eid = self._sse_seq
            dq.append((eid, digest, "state", payload_json))
            return eid, True

    def publish_sse_event(self, root: Path, event_name: str, payload_obj: Dict[str, Any], digest: Optional[str] = None) -> int:
        """Append a custom bounded SSE event to the ring buffer without blocking slow viewers."""
        rkey = str(Path(root).resolve())
        payload_json = json.dumps(payload_obj, separators=(",", ":"), default=str)
        dig = digest or hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        with self._sse_history_lock:
            dq = self._get_history_deque_locked(rkey)
            self._sse_seq += 1
            eid = self._sse_seq
            dq.append((eid, dig, str(event_name or "state"), payload_json))
            return eid

    def get_sse_replay(self, root: Path, last_event_id: int) -> Tuple[List[Tuple[int, str, str, str]], int]:
        """Return buffered events with `event_id > last_event_id` plus the latest recorded ID for `root`."""
        rkey = str(Path(root).resolve())
        with self._sse_history_lock:
            dq = self._sse_history.get(rkey)
            if not dq:
                return [], 0
            latest_id = int(dq[-1][0])
            events = [item for item in dq if int(item[0]) > int(last_event_id)]
            return events, latest_id

    def resolve_project_root(self, project_id: Optional[str]) -> Tuple[Optional[Path], Optional[str]]:
        if not project_id:
            return self.project_root, None
        pid = str(project_id).strip()
        if pid in self.project_roots:
            return self.project_roots[pid], None
        return None, f"Unknown project {pid!r}; allowlisted projects: {sorted(self.project_roots)}"

    def acquire_sse_slot(self) -> bool:
        with self._sse_lock:
            if self._sse_clients >= self.max_sse_clients:
                return False
            self._sse_clients += 1
            return True

    def release_sse_slot(self) -> None:
        with self._sse_lock:
            self._sse_clients = max(0, self._sse_clients - 1)

    @property
    def control_token(self) -> Optional[str]:
        return self._control_token

    def shutdown(self) -> None:
        self.stop_event.set()
        super().shutdown()


class _DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 15.0  # Slowloris defense (RT-P2-08)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if getattr(self.server, "verbose", False):
            super().log_message(format, *args)

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'",
        )

    def _send_bytes(self, status: int, content_type: str, body: bytes, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self._security_headers()
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, obj: Dict[str, Any], extra_headers: Optional[Dict[str, str]] = None) -> None:
        data = (json.dumps(obj, indent=2, default=str) + "\n").encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", data, extra_headers=extra_headers)

    def _send_sandboxed_artifact(self, content_type: str, body: bytes) -> None:
        """Send an allowlisted visual artifact with strict sandboxed CSP (`default-src 'none'; sandbox`)."""
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _check_host_header(self) -> bool:
        bound_host = getattr(self.server, "bound_host", "127.0.0.1")
        if not _is_allowed_host_header(self.headers.get("Host"), bound_host=bound_host):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "Forbidden Host header (loopback access only; DNS rebinding blocked)"},
            )
            return False
        return True

    def _run_bounded(self, fn: Any) -> None:
        """Enforce bounded concurrent request handlers (returning 503 if saturated)."""
        sem: Optional[threading.BoundedSemaphore] = getattr(self.server, "_req_sem", None)
        if sem is not None:
            if not sem.acquire(blocking=False):
                self.close_connection = True
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "error": f"Server busy (max {_MAX_CONCURRENT_REQUESTS} concurrent requests)"},
                    extra_headers={"Retry-After": "2", "Connection": "close"},
                )
                return
            try:
                fn()
            finally:
                sem.release()
            return
        fn()

    def _method_not_allowed(self) -> None:
        self._run_bounded(self._do_method_not_allowed)

    def _do_method_not_allowed(self) -> None:
        if not self._check_host_header():
            return
        self._send_json(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {"ok": False, "error": "nn ui is strictly read-only; only GET requests are permitted"},
        )

    def _handle_otlp_traces_post(self, qs: Dict[str, List[str]]) -> None:
        """Accept opt-in loopback-only OTLP/HTTP JSON trace ingestion (`POST /v1/traces`, 4 MiB cap)."""
        client_ip = self.client_address[0] if isinstance(self.client_address, tuple) and self.client_address else ""
        if not _is_loopback_client_ip(client_ip):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "OTLP /v1/traces collector is strictly loopback-only"},
            )
            return
        # CSRF defense: reject cross-origin Origin headers on POST /v1/traces
        origin_hdr = self.headers.get("Origin")
        if origin_hdr is not None:
            bound_host = getattr(self.server, "bound_host", "127.0.0.1")
            srv_addr = self.server.server_address
            bound_port: Optional[int] = int(srv_addr[1]) if isinstance(srv_addr, tuple) and len(srv_addr) >= 2 else None
            if not _is_allowed_origin_header(origin_hdr, bound_host=bound_host, bound_port=bound_port):
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": "Forbidden cross-origin Origin header on POST /v1/traces"},
                )
                return
        # Require application/json Content-Type (blocks HTML form / text/plain CSRF)
        ctype = (self.headers.get("Content-Type") or "").strip().lower()
        if not (ctype == "application/json" or ctype.startswith("application/json;")):
            self._send_json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                {"ok": False, "error": "POST /v1/traces requires Content-Type: application/json"},
            )
            return
        # Per-minute rate limit (120 POSTs/min)
        allow_fn = getattr(self.server, "allow_otlp_post", None)
        if callable(allow_fn) and not allow_fn():
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"ok": False, "error": "Rate limit exceeded on POST /v1/traces (120/min)"},
                extra_headers={"Retry-After": "60"},
            )
            return
        target_root = self._resolve_active_root(qs)
        if target_root is None:
            return
        try:
            clen = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid Content-Length header"})
            return
        if clen <= 0:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Request body is required"})
            return
        if clen > _MAX_OTLP_BODY_BYTES:
            self.close_connection = True
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"ok": False, "error": f"OTLP payload exceeds {_MAX_OTLP_BODY_BYTES} byte (4 MiB) cap"},
                extra_headers={"Connection": "close"},
            )
            return
        try:
            raw_body = self.rfile.read(clen)
            if (self.headers.get("Content-Encoding") or "").strip().lower() == "gzip":
                try:
                    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    out_bytes = decomp.decompress(raw_body, _MAX_OTLP_BODY_BYTES + 1)
                    if len(out_bytes) <= _MAX_OTLP_BODY_BYTES and not decomp.unconsumed_tail:
                        out_bytes += decomp.flush(_MAX_OTLP_BODY_BYTES + 1 - len(out_bytes))
                except zlib.error as ze:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid gzip OTLP payload: {ze}"})
                    return
                if decomp.unconsumed_tail or len(out_bytes) > _MAX_OTLP_BODY_BYTES:
                    self.close_connection = True
                    self._send_json(
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                        {"ok": False, "error": f"Decompressed OTLP payload exceeds {_MAX_OTLP_BODY_BYTES} byte (4 MiB) cap"},
                        extra_headers={"Connection": "close"},
                    )
                    return
                raw_body = out_bytes
            body_obj = _safe_json_loads(raw_body, max_bytes=_MAX_OTLP_BODY_BYTES)
        except (OSError, UnicodeDecodeError, ValueError, RecursionError, EOFError) as e:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid OTLP JSON payload: {e}"})
            return
        if not isinstance(body_obj, dict) or "resourceSpans" not in body_obj:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "Expected OTLP ExportTraceServiceRequest JSON object with 'resourceSpans'"},
            )
            return
        from .genai_traces import ingest_otlp_traces_json
        res = ingest_otlp_traces_json(target_root, body_obj)
        self._send_json(HTTPStatus.OK, res)

    def do_POST(self) -> None:  # noqa: N802
        self._run_bounded(self._do_post_impl)

    def _do_post_impl(self) -> None:
        if not self._check_host_header():
            return
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

        if route == "/v1/traces":
            if not bool(getattr(self.server, "collect_traces", False)):
                self._send_json(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    {"ok": False, "error": "OTLP /v1/traces collector is disabled; launch with --collect-traces to enable"},
                )
                return
            self._handle_otlp_traces_post(qs)
            return

        interactive = bool(getattr(self.server, "interactive", False))
        expected_tok: Optional[str] = getattr(self.server, "_control_token", None)

        if not interactive or route != "/api/control":
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"ok": False, "error": "nn ui is strictly read-only unless launched with --interactive (POST /api/control)"},
            )
            return

        # Strict loopback Origin validation with pinned server port (RT-P3-05)
        bound_host = getattr(self.server, "bound_host", "127.0.0.1")
        srv_addr = self.server.server_address
        bound_port: Optional[int] = int(srv_addr[1]) if isinstance(srv_addr, tuple) and len(srv_addr) >= 2 else None
        if not _is_allowed_origin_header(self.headers.get("Origin"), bound_host=bound_host, bound_port=bound_port):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "Forbidden Origin header (exact loopback Origin + port required)"},
            )
            return

        # Constant-time Bearer token check
        auth_hdr = self.headers.get("Authorization") or ""
        provided_tok = auth_hdr[7:].strip() if auth_hdr.startswith("Bearer ") else ""
        if not expected_tok or not provided_tok or not hmac.compare_digest(
            provided_tok.encode("utf-8"), expected_tok.encode("utf-8")
        ):
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "Missing or invalid Authorization: Bearer <token>"},
                extra_headers={"WWW-Authenticate": 'Bearer realm="nn-ui-control"'},
            )
            return

        try:
            clen = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid Content-Length header"})
            return
        if clen <= 0 or clen > _MAX_CONTROL_BODY_BYTES:
            status_code: int = HTTPStatus.REQUEST_ENTITY_TOO_LARGE if clen > _MAX_CONTROL_BODY_BYTES else HTTPStatus.BAD_REQUEST
            hdrs = {"Connection": "close"} if clen > _MAX_CONTROL_BODY_BYTES else None
            if clen > _MAX_CONTROL_BODY_BYTES:
                self.close_connection = True
            self._send_json(
                status_code,
                {"ok": False, "error": f"Request body size must be between 1 and {_MAX_CONTROL_BODY_BYTES} bytes"},
                extra_headers=hdrs,
            )
            return
        try:
            raw_body = self.rfile.read(clen)
            body_obj = _safe_json_loads(raw_body, max_bytes=_MAX_CONTROL_BODY_BYTES)
        except (OSError, UnicodeDecodeError, ValueError, RecursionError) as e:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid JSON body: {e}"})
            return
        if not isinstance(body_obj, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "JSON body must be an object"})
            return

        proj_param = body_obj.get("project")
        target_root, perr = self.server.resolve_project_root(str(proj_param) if proj_param else None)  # type: ignore[attr-defined]
        if perr or target_root is None:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": perr or "Unknown project"})
            return
        status_code, resp_obj = _apply_control_action(target_root, body_obj)
        self._send_json(status_code, resp_obj)

    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed

    def _qs_first(self, qs: Dict[str, List[str]], *keys: str) -> Optional[str]:
        for k in keys:
            vals = qs.get(k)
            if vals:
                return vals[0]
        return None

    def _resolve_active_root(self, qs: Dict[str, List[str]]) -> Optional[Path]:
        proj_vals = qs.get("project") or []
        proj_id = proj_vals[0] if proj_vals else None
        root_p, perr = self.server.resolve_project_root(proj_id)  # type: ignore[attr-defined]
        if perr or root_p is None:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": perr or "Unknown project"})
            return None
        return root_p

    def do_GET(self) -> None:  # noqa: N802
        self._run_bounded(self._do_get_impl)

    def _do_get_impl(self) -> None:
        if not self._check_host_header():
            return
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

        if route == "/api/roots":
            default_id = getattr(self.server, "default_project_id", "default")
            roots_map: Dict[str, Path] = getattr(self.server, "project_roots", {default_id: self.server.project_root})  # type: ignore[attr-defined]
            items = [
                {"id": pid, "name": p.name, "is_default": pid == default_id}
                for pid, p in roots_map.items()
            ]
            self._send_json(HTTPStatus.OK, {"ok": True, "default": default_id, "roots": items})
            return

        if route == "/api/control/verify":
            interactive = bool(getattr(self.server, "interactive", False))
            expected_tok: Optional[str] = getattr(self.server, "_control_token", None)
            if not interactive:
                self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "Interactive mode not enabled"})
                return
            bound_host = getattr(self.server, "bound_host", "127.0.0.1")
            srv_addr = self.server.server_address
            bound_port: Optional[int] = int(srv_addr[1]) if isinstance(srv_addr, tuple) and len(srv_addr) >= 2 else None
            if not _is_allowed_origin_header(self.headers.get("Origin"), bound_host=bound_host, bound_port=bound_port):
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden Origin header"})
                return
            auth_hdr = self.headers.get("Authorization") or ""
            provided_tok = auth_hdr[7:].strip() if auth_hdr.startswith("Bearer ") else ""
            if not expected_tok or not provided_tok or not hmac.compare_digest(
                provided_tok.encode("utf-8"), expected_tok.encode("utf-8")
            ):
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {"ok": False, "error": "Invalid bearer token"},
                    extra_headers={"WWW-Authenticate": 'Bearer realm="nn-ui-control"'},
                )
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "verified": True})
            return

        root = self._resolve_active_root(qs)
        if root is None:
            return

        if route in ("/", "/index.html"):
            interactive = bool(getattr(self.server, "interactive", False))
            doc = render_dashboard_html(root, static_snapshot=None, interactive=interactive).encode("utf-8")
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", doc)
            return

        if route == "/api/state":
            self._send_json(HTTPStatus.OK, collect_dashboard_state(root))
            return

        if route == "/api/runs":
            lim_raw = self._qs_first(qs, "limit")
            off_raw = self._qs_first(qs, "offset")
            lim_i: Optional[int] = None
            off_i = 0
            if lim_raw is not None:
                try:
                    lim_i = int(lim_raw)
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid integer 'limit'"})
                    return
                if lim_i < 1:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "'limit' must be >= 1"})
                    return
            if off_raw is not None:
                try:
                    off_i = int(off_raw)
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid integer 'offset'"})
                    return
                if off_i < 0:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "'offset' must be >= 0"})
                    return
            self._send_json(HTTPStatus.OK, collect_runs_payload(root, limit=lim_i, offset=off_i))
            return

        if route == "/api/lineage":
            self._send_json(HTTPStatus.OK, collect_lineage_payload(root))
            return

        if route == "/api/rounds":
            camp_raw = self._qs_first(qs, "campaign")
            camp_clean: Optional[str] = None
            if camp_raw is not None and str(camp_raw).strip():
                camp_clean, cerr = _validate_campaign_name_param(camp_raw)
                if cerr or not camp_clean:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": cerr or "Invalid campaign name"})
                    return
            st_val = self._qs_first(qs, "status")
            lim_raw = self._qs_first(qs, "limit")
            lim_val = 200
            if lim_raw is not None:
                try:
                    lim_val = int(lim_raw)
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid integer 'limit'"})
                    return
                if lim_val < 1:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "'limit' must be >= 1"})
                    return
            self._send_json(
                HTTPStatus.OK,
                collect_campaign_rounds(root, campaign=camp_clean, status=st_val, limit=lim_val),
            )
            return

        if route.startswith("/api/campaign/") and route.endswith("/rounds") and len(route) >= len("/api/campaign/") + len("/rounds"):
            raw_camp = route[len("/api/campaign/") : -len("/rounds")]
            camp_clean, cerr = _validate_campaign_name_param(raw_camp)
            if cerr or not camp_clean:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": cerr or "Invalid campaign name"})
                return
            st_val = self._qs_first(qs, "status")
            lim_raw = self._qs_first(qs, "limit")
            lim_val = 200
            if lim_raw is not None:
                try:
                    lim_val = int(lim_raw)
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid integer 'limit'"})
                    return
                if lim_val < 1:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "'limit' must be >= 1"})
                    return
            self._send_json(
                HTTPStatus.OK,
                collect_campaign_rounds(root, campaign=camp_clean, status=st_val, limit=lim_val),
            )
            return

        if route == "/api/diff":
            a_vals = qs.get("a") or []
            b_vals = qs.get("b") or []
            if not a_vals or not b_vals:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Query parameters 'a' and 'b' are required"})
                return
            cfg = load_config(root)
            try:
                res = compute_run_diff(root, cfg, a_vals[0], b_vals[0])
                self._send_json(HTTPStatus.OK, res)
            except _RpcError as e:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": e.message})
            return

        if route.startswith("/api/run/"):
            raw_rid = route[len("/api/run/"):]
            status_code, resp_obj = collect_run_detail(root, raw_rid)
            self._send_json(status_code, resp_obj)
            return

        if route.startswith("/api/curve/"):
            raw_rid = route[len("/api/curve/"):]
            metric_p = self._qs_first(qs, "metric")
            try:
                pts_p = int((qs.get("points") or ["120"])[0])
            except ValueError:
                pts_p = 120
            status_code, resp_obj = collect_run_curve_payload(root, raw_rid, metric=metric_p, points=pts_p)
            self._send_json(status_code, resp_obj)
            return

        if route == "/api/compare":
            a_vals = qs.get("a") or []
            b_vals = qs.get("b") or []
            if not a_vals or not b_vals:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Query parameters 'a' and 'b' are required"})
                return
            status_code, resp_obj = collect_compare_payload(root, a_vals[0], b_vals[0])
            self._send_json(status_code, resp_obj)
            return

        if route == "/api/traces":
            q_val = (qs.get("q") or [""])[0]
            camp_val = self._qs_first(qs, "campaign")
            st_val = self._qs_first(qs, "verdict", "status")
            rx_val = (qs.get("regex") or ["0"])[0].lower() in ("1", "true", "yes")
            try:
                lim_val = int((qs.get("limit") or ["30"])[0])
            except ValueError:
                lim_val = 30
            status_code, resp_obj = collect_traces_payload(
                root, query=q_val, campaign=camp_val, verdict=st_val, regex=rx_val, limit=lim_val
            )
            self._send_json(status_code, resp_obj)
            return

        if route == "/api/compliance":
            self._send_json(HTTPStatus.OK, collect_compliance_payload(root))
            return

        if route == "/api/radar":
            self._send_json(HTTPStatus.OK, collect_radar_payload(root))
            return

        if route == "/api/query":
            q_val = (qs.get("q") or [""])[0]
            lim_raw = self._qs_first(qs, "limit")
            lim_i = None
            if lim_raw is not None:
                try:
                    lim_i = int(lim_raw)
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid integer 'limit'"})
                    return
            status_code, resp_obj = collect_query_payload(root, q_val, limit=lim_i)
            self._send_json(status_code, resp_obj)
            return

        if route == "/api/models":
            rid_val = self._qs_first(qs, "run", "run_id")
            ver_val = (qs.get("verified_only") or ["0"])[0].lower() in ("1", "true", "yes")
            self._send_json(HTTPStatus.OK, collect_models_payload(root, run_id=rid_val, verified_only=ver_val))
            return

        if route == "/api/tables":
            rid_val = self._qs_first(qs, "run", "run_id")
            cmp_val = self._qs_first(qs, "compare")
            tbl_val = self._qs_first(qs, "table")
            status_code, resp_obj = collect_tables_payload(root, run_id=rid_val, compare_run_id=cmp_val, table=tbl_val)
            self._send_json(status_code, resp_obj)
            return

        if route == "/api/sysmetrics":
            rid_val = self._qs_first(qs, "run", "run_id")
            try:
                pts_val = int((qs.get("max_points") or qs.get("points") or ["400"])[0])
            except ValueError:
                pts_val = 400
            status_code, resp_obj = collect_sysmetrics_payload(root, run_id=rid_val, max_points=pts_val)
            self._send_json(status_code, resp_obj)
            return

        if route == "/api/sweeps":
            sid_val = self._qs_first(qs, "id", "sweep_id")
            try:
                quantile_val = float((qs.get("quantile") or ["0.25"])[0])
            except ValueError:
                quantile_val = 0.25
            status_code, resp_obj = collect_sweeps_payload(root, sweep_id=sid_val, baseline_quantile=quantile_val)
            self._send_json(status_code, resp_obj)
            return

        if route == "/api/genai-traces":
            tid_val = self._qs_first(qs, "id", "trace_id")
            rid_val = self._qs_first(qs, "run", "run_id")
            try:
                lim_val = int((qs.get("limit") or ["50"])[0])
            except ValueError:
                lim_val = 50
            status_code, resp_obj = collect_genai_traces_payload(root, trace_id=tid_val, run_id=rid_val, limit=lim_val)
            self._send_json(status_code, resp_obj)
            return

        if route == "/api/events":
            self._handle_sse(root, qs)
            return

        if route.startswith("/api/artifact/"):
            suffix = route[len("/api/artifact/"):]
            if "/" not in suffix:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Expected /api/artifact/<run_id>/<filename>"})
                return
            raw_run_id, raw_rel = suffix.split("/", 1)
            cfg = load_config(root)
            status_code, mime, body_bytes, err = _resolve_registered_visual_artifact(root, cfg, raw_run_id, raw_rel)
            if status_code != HTTPStatus.OK or not mime or body_bytes is None:
                self._send_json(status_code, {"ok": False, "error": err or "Artifact unavailable"})
                return
            self._send_sandboxed_artifact(mime, body_bytes)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown endpoint: {route}"})

    def _sse_client_disconnected(self, wait_s: float, stop_ev: threading.Event) -> bool:
        """Sleep up to `wait_s` while polling socket EOF via `selectors.DefaultSelector` (no POSIX 1024 FD cap)."""
        deadline = time.monotonic() + max(0.05, float(wait_s))
        conn = self.connection
        try:
            sel = selectors.DefaultSelector()
        except OSError:
            return True
        try:
            try:
                sel.register(conn, selectors.EVENT_READ)
            except (OSError, ValueError, KeyError):
                return True
            while not stop_ev.is_set():
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    return False
                slice_s = min(0.25, rem)
                try:
                    events = sel.select(timeout=slice_s)
                except (OSError, ValueError):
                    return True
                if events:
                    try:
                        peeked = conn.recv(1, socket.MSG_PEEK)
                        if not peeked:
                            return True
                        # Drain unexpected client bytes if any without blocking
                        conn.recv(256)
                    except BlockingIOError:
                        pass
                    except OSError:
                        return True
            return True
        finally:
            try:
                sel.close()
            except OSError:
                pass

    def _handle_sse(self, root: Path, qs: Dict[str, List[str]]) -> None:
        once = (qs.get("once") or [""])[0] in ("1", "true", "yes")
        try:
            interval = float((qs.get("interval") or ["1.5"])[0])
            interval = max(0.5, min(interval, 30.0))
        except ValueError:
            interval = 1.5

        raw_lei = self.headers.get("Last-Event-ID") or self._qs_first(qs, "last_event_id")
        last_event_id: Optional[int] = None
        if raw_lei is not None:
            try:
                lei_i = int(str(raw_lei).strip())
                if lei_i >= 0:
                    last_event_id = lei_i
            except ValueError:
                last_event_id = None

        if not self.server.acquire_sse_slot():  # type: ignore[attr-defined]
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "error": f"Too many concurrent SSE clients (cap={self.server.max_sse_clients})"},  # type: ignore[attr-defined]
                extra_headers={"Retry-After": "5"},
            )
            return

        def _snapshot_and_record() -> Tuple[int, str, str]:
            snap = collect_dashboard_state(root)
            sig_view = {k: v for k, v in snap.items() if k not in ("timestamp", "ts")}
            cur_digest = hashlib.sha256(
                json.dumps(sig_view, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
            ).hexdigest()
            payload_str = json.dumps(snap, separators=(",", ":"), default=str)
            eid, _ = self.server.record_sse_state(root, cur_digest, payload_str)  # type: ignore[attr-defined]
            return eid, cur_digest, payload_str

        try:
            self.send_response(HTTPStatus.OK)
            self._security_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close" if once else "keep-alive")
            self.end_headers()

            stop_ev: threading.Event = self.server.stop_event  # type: ignore[attr-defined]
            last_sent_id = 0
            last_state_digest: Optional[str] = None
            first_tick = True

            while not stop_ev.is_set():
                eid, cur_digest, payload_str = _snapshot_and_record()
                chunks: List[bytes] = []

                if first_tick:
                    first_tick = False
                    if last_event_id is not None:
                        replay, latest_id = self.server.get_sse_replay(root, last_event_id)  # type: ignore[attr-defined]
                        if last_event_id > latest_id:
                            # Client holds stale ID from a prior server process -> send current snapshot
                            chunks.append(f"id: {eid}\nevent: state\ndata: {payload_str}\n\n".encode("utf-8"))
                            last_sent_id = eid
                            last_state_digest = cur_digest
                        elif replay:
                            for r_id, r_dig, r_ev, r_pay in replay:
                                chunks.append(f"id: {r_id}\nevent: {r_ev}\ndata: {r_pay}\n\n".encode("utf-8"))
                                last_sent_id = r_id
                                if r_ev == "state":
                                    last_state_digest = r_dig
                        else:
                            # Viewer is already caught up to latest event
                            last_sent_id = latest_id
                            last_state_digest = cur_digest
                            chunks.append(b": keepalive\n\n")
                    else:
                        chunks.append(f"id: {eid}\nevent: state\ndata: {payload_str}\n\n".encode("utf-8"))
                        last_sent_id = eid
                        last_state_digest = cur_digest
                else:
                    replay, _latest_id = self.server.get_sse_replay(root, last_sent_id)  # type: ignore[attr-defined]
                    if replay:
                        for r_id, r_dig, r_ev, r_pay in replay:
                            chunks.append(f"id: {r_id}\nevent: {r_ev}\ndata: {r_pay}\n\n".encode("utf-8"))
                            last_sent_id = r_id
                            if r_ev == "state":
                                last_state_digest = r_dig
                    elif last_state_digest != cur_digest:
                        chunks.append(f"id: {eid}\nevent: state\ndata: {payload_str}\n\n".encode("utf-8"))
                        last_sent_id = eid
                        last_state_digest = cur_digest
                    else:
                        # Emit SSE comment keepalive when state is unchanged (eliminates DOM flicker)
                        chunks.append(b": keepalive\n\n")

                try:
                    for ch in chunks:
                        self.wfile.write(ch)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    break
                if once:
                    break
                if self._sse_client_disconnected(interval, stop_ev):
                    break
        finally:
            self.server.release_sse_slot()  # type: ignore[attr-defined]


def create_server(
    root: Path,
    host: str = "127.0.0.1",
    port: int = 0,
    *,
    verbose: bool = False,
    interactive: bool = False,
    control_token: Optional[str] = None,
    max_sse_clients: int = _MAX_SSE_CLIENTS,
    extra_roots: Optional[Sequence[Path]] = None,
    collect_traces: bool = False,
    max_sse_history: int = _SSE_HISTORY_MAXLEN,
) -> _DashboardServer:
    """Create a ThreadingHTTPServer bound to `host` (default `127.0.0.1`).

    Strictly read-only by default (`interactive=False`, `collect_traces=False`). When `interactive=True`,
    generates an in-memory-only 256-bit CSPRNG bearer token guarding `POST /api/control`. When
    `collect_traces=True`, enables loopback-only OTLP/HTTP JSON trace ingestion at `POST /v1/traces` (4 MiB cap).
    Optional `extra_roots` enables multi-project Mission Control switching via `GET /api/roots`.
    """
    norm_host = str(host or "127.0.0.1").strip().lower().strip("[]")
    if interactive and norm_host not in _LOOPBACK_HOSTS:
        sys.stderr.write(
            f"WARNING: nn ui --interactive bound to non-loopback host {host!r} over cleartext HTTP! "
            f"Use 127.0.0.1 or an SSH tunnel to protect the bearer token in transit.\n"
        )
        sys.stderr.flush()
    if collect_traces and norm_host not in _LOOPBACK_HOSTS:
        sys.stderr.write(
            f"WARNING: nn ui --collect-traces bound to non-loopback host {host!r}; "
            f"POST /v1/traces remains strictly restricted to loopback clients.\n"
        )
        sys.stderr.flush()
    return _DashboardServer(
        (host, int(port)),
        _DashboardHandler,
        Path(root).resolve(),
        verbose=verbose,
        interactive=interactive,
        control_token=control_token,
        max_sse_clients=max_sse_clients,
        extra_roots=extra_roots,
        collect_traces=collect_traces,
        max_sse_history=max_sse_history,
    )


def serve_dashboard(
    root: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    verbose: bool = False,
    interactive: bool = False,
    control_token: Optional[str] = None,
    extra_roots: Optional[Sequence[Path]] = None,
    open_browser: bool = False,
    collect_traces: bool = False,
) -> int:
    """Launch and serve the local WebUI dashboard (blocking until Ctrl+C)."""
    srv = create_server(
        root,
        host=host,
        port=port,
        verbose=verbose,
        interactive=interactive,
        control_token=control_token,
        extra_roots=extra_roots,
        collect_traces=collect_traces,
    )
    srv_addr = srv.server_address
    bind_host_raw = srv_addr[0] if isinstance(srv_addr, tuple) and len(srv_addr) >= 2 else host
    bind_host = (
        bind_host_raw.decode("utf-8", errors="replace")
        if isinstance(bind_host_raw, (bytes, bytearray))
        else str(bind_host_raw)
    )
    bind_port = int(srv_addr[1]) if isinstance(srv_addr, tuple) and len(srv_addr) >= 2 else int(port)
    url = f"http://{bind_host}:{bind_port}/"
    n_roots = len(getattr(srv, "project_roots", {}))
    roots_note = f" ({n_roots} projects)" if n_roots > 1 else ""
    otlp_note = " + OTLP /v1/traces" if collect_traces else ""
    if interactive:
        print(f"nn ui: serving INTERACTIVE local dashboard{otlp_note} for {root}{roots_note} at {url} (Ctrl+C to stop)", flush=True)
        print(f"nn ui: HUMAN-ONLY control bearer token (memory-only, paste in browser drawer): {srv.control_token}", flush=True)
    else:
        print(f"nn ui: serving read-only dashboard{otlp_note} for {root}{roots_note} at {url} (Ctrl+C to stop)", flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass
    try:
        srv.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        srv.server_close()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn ui",
        description="Zero-dependency live local dashboard (SSE + inline SVG) and offline HTML exporter.",
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument(
        "--roots",
        default=None,
        help="Optional comma-separated list of additional project roots for multi-project Mission Control",
    )
    ap.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8765, help="Port to bind (0 selects a free ephemeral port; default: 8765)")
    ap.add_argument("--export", dest="export_path", default=None, help="Export a frozen standalone offline HTML report and exit")
    ap.add_argument(
        "--export-pages",
        dest="export_pages",
        default=None,
        help="Export a zero-cost GitHub Pages static bundle directory (index.html + snapshot.json + .nojekyll) and exit",
    )
    ap.add_argument(
        "--export-hf-space",
        dest="export_hf_space",
        default=None,
        help="Export a zero-cost Hugging Face Static Space directory (with README.md YAML frontmatter) and exit",
    )
    ap.add_argument("--open", action="store_true", dest="open_browser", help="Open the local dashboard in the default browser")
    ap.add_argument(
        "--interactive",
        action="store_true",
        help="Opt-in human-only interactive controls (POST /api/control protected by an in-memory 256-bit Bearer token)",
    )
    ap.add_argument(
        "--collect-traces",
        action="store_true",
        dest="collect_traces",
        help="Opt-in loopback-only OTLP/HTTP JSON trace collector on POST /v1/traces (4 MiB cap)",
    )
    ap.add_argument("--verbose", action="store_true", help="Log HTTP requests to stderr")
    args = ap.parse_args(argv)

    parsed_roots: List[Path] = []
    if args.roots:
        for item in str(args.roots).split(","):
            s = item.strip()
            if s:
                parsed_roots.append(Path(s).resolve())
    root = parsed_roots[0] if (args.roots and args.root == ".") else Path(args.root).resolve()
    extra_roots = [p for p in parsed_roots if p != root]

    if args.export_path:
        res = export_static_html(root, Path(args.export_path))
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.export_pages:
        res = export_static_site(root, Path(args.export_pages), hf_space=False)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.export_hf_space:
        res = export_static_site(root, Path(args.export_hf_space), hf_space=True)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    return serve_dashboard(
        root,
        host=args.host,
        port=args.port,
        verbose=args.verbose,
        interactive=args.interactive,
        extra_roots=extra_roots,
        open_browser=args.open_browser,
        collect_traces=args.collect_traces,
    )


if __name__ == "__main__":
    sys.exit(main())
