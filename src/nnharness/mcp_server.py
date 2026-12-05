"""Strictly read-only MCP (Model Context Protocol) server over JSON-RPC 2.0 stdio (`nn mcp`).

Hard security invariants:
- ZERO write, edit, execute, shell, or state-mutation tools.
- NEVER writes any file to disk during request handling.
- NEVER returns contents or diff hunks of any path matching `sealed_paths`, `.env*`,
  or configured `sealed_tokens`.
- Auto-detects both `Content-Length` framed JSON-RPC and newline-delimited JSON-RPC
  over stdio (matching both standard MCP clients and test harnesses).

Exposes exactly 12 strictly read-only tools:
  1. nn_status
  2. nn_leaderboard
  3. nn_run_curve
  4. nn_run_diff
  5. nn_alerts
  6. nn_failure_memory
  7. nn_verify_integrity
  8. nn_evolve_blocks
  9. nn_search_traces
  10. nn_audit_stack
  11. nn_mfu_report
  12. nn_capsule_status

Python 3.8+, pure standard library only.
"""
from __future__ import annotations

import argparse
import fnmatch
import io
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ._common import is_finite_num as _is_finite_num
from ._scrub import (
    extract_unified_hdr_path as _extract_minus_plus_path,  # noqa: F401
    is_sensitive_path,
    parse_diff_git_paths as _parse_diff_header_paths,  # noqa: F401
    path_or_suffix_sensitive,
    scrub_diff_text,
    scrub_obj,
    scrub_text,
)
from .alerts import (
    extract_manifest_commit,
    get_val_budget_report,
    load_config,
    path_is_sealed,
    read_json_safe,
    read_remote_spend,
    safe_git,
    scan_alerts,
    unescape_git_path,
    verify_chain_readonly,
)
from .audit_stack import AUDIT_STATE_REL, audit_stack
from .compliance import evaluate_compliance_scorecard
from .integrity import read_tamper
from .protection import detect_protection_level, protection_banner
from .search import FailureMemory
from .telemetry import summarize_project_telemetry
from .traces import search_traces
from .version import VERSION

PROTOCOL_VERSION = "2024-11-05"

# JSON-RPC 2.0 standard error codes
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603

_READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

_RUN_STATE_ENUM = [
    "starting",
    "running",
    "stalled",
    "completed",
    "failed",
    "pruned",
    "timeout",
    "interrupted",
    "unknown",
]
_TRACE_VERDICT_ENUM = [
    "keep",
    "keep_simpler",
    "discard",
    "reject",
    "reject_bloat",
    "crash",
    "invalid",
    "duplicate",
    "no_change",
    "unfinished",
    "baseline",
]
_FAILURE_CLASS_ENUM = [
    "clean",
    "oom",
    "nan",
    "shape_error",
    "syntax_error",
    "timeout",
    "constraint_violation",
    "runtime_error",
]

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "nn_status",
        "description": "Read-only project overview: Protection Level (0-4), tamper status, validation budget, active/recent runs, campaigns, and remote spend cap.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Max recent runs to return (default 15)."},
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "nn_leaderboard",
        "description": "Ranked experiment runs preferring independent score.json over result.json, with constraint status and evaluator delta.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "Max runs to return (default 20)."},
                "state": {"type": "string", "enum": list(_RUN_STATE_ENUM), "description": "Optional run state filter."},
                "only_scored": {"type": "boolean", "description": "If true, include only independently scored runs."},
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "nn_run_curve",
        "description": "Downsampled metric trajectory and summary statistics from a run's metrics.jsonl.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string", "minLength": 1, "maxLength": 128, "description": "Run ID under runs_dir."},
                "keys": {"type": "array", "items": {"type": "string", "maxLength": 80}, "maxItems": 32, "description": "Optional metric keys to include."},
                "points": {"type": "integer", "minimum": 2, "maximum": 500, "description": "Max downsampled points per series (default 50)."},
                "since_step": {"type": "number", "minimum": 0, "description": "Optional minimum step filter."},
            },
            "required": ["run_id"],
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "nn_run_diff",
        "description": "Read-only diffstat and bounded unified diff between two runs or commits (strictly excludes sealed_paths and .env*).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "string", "minLength": 1, "maxLength": 128, "description": "Baseline run ID or git commit SHA."},
                "b": {"type": "string", "minLength": 1, "maxLength": 128, "description": "Candidate run ID or git commit SHA."},
                "max_chars": {"type": "integer", "minimum": 200, "maximum": 60000, "description": "Max patch characters returned (default 12000)."},
            },
            "required": ["a", "b"],
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "nn_alerts",
        "description": "Structured health, integrity, divergence, throughput, stagnation, cache-TTL, and budget alerts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string", "minLength": 1, "maxLength": 128, "description": "Optional run ID to scope alerts."},
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "nn_failure_memory",
        "description": "Query negative results from FailureMemory and distilled cross-campaign lessons from LessonStore.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "maxLength": 400, "description": "Optional keyword query."},
                "tags": {"type": "array", "items": {"type": "string", "maxLength": 64}, "maxItems": 20, "description": "Optional tag filters."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Max rows per store (default 10)."},
                "campaign": {"type": "string", "minLength": 1, "maxLength": 80, "description": "Optional campaign name filter."},
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "nn_verify_integrity",
        "description": "Read-only hash-chain, frozen-file, and trajectory verification status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "campaign": {"type": "string", "minLength": 1, "maxLength": 80, "description": "Optional campaign name for trajectory verification."},
                "run_id": {"type": "string", "minLength": 1, "maxLength": 128, "description": "Optional run ID to check."},
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "nn_evolve_blocks",
        "description": "List editable # EVOLVE-BLOCK spans in region_locked_paths (excludes sealed_paths and .env*).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "minLength": 1, "maxLength": 260, "description": "Optional relative path substring filter."},
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "nn_search_traces",
        "description": "Search zero-leakage filesystem iteration traces via BM25 or regex (strictly read-only, sealed-path and secret scrubbed).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "maxLength": 400, "description": "Keyword query or regex pattern."},
                "campaign": {"type": "string", "minLength": 1, "maxLength": 80, "description": "Optional campaign name filter."},
                "verdict": {"type": "string", "enum": list(_TRACE_VERDICT_ENUM), "description": "Optional iteration verdict filter."},
                "failure_class": {"type": "string", "enum": list(_FAILURE_CLASS_ENUM), "description": "Optional failure class filter."},
                "regex": {"type": "boolean", "description": "If true, treat query as case-insensitive regex (default false)."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Max trace matches to return (default 10)."},
                "max_snippet_chars": {"type": "integer", "minimum": 80, "maximum": 4000, "description": "Max snippet chars per match (default 600)."},
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "nn_audit_stack",
        "description": "Read-only OSPO 4-rule license firewall, ML stack CVE, and signed-waiver audit report (reads cached audit-stack.json or evaluates offline with write_state=False).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "policy": {
                    "type": "string",
                    "enum": ["commercial", "research", "internal"],
                    "description": "Optional OSPO policy override (default commercial or cached policy).",
                },
                "refresh": {
                    "type": "boolean",
                    "description": "If true, recompute read-only dev-fast audit instead of returning cached .claude/state/audit-stack.json.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "nn_mfu_report",
        "description": "Read-only hardware efficiency telemetry summary: MFU/HFU, Goodput, bottleneck classification, and grad-norm spikes across recent runs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_runs": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "description": "Max recent runs to scan (default 40).",
                },
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "nn_capsule_status",
        "description": "Read-only automated compliance scorecard across ISO/IEC 42001, OWASP AISVS, HarnessRisk, and RH-Detect.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
]

TOOL_NAMES = frozenset(t["name"] for t in TOOLS)
_TOOL_SCHEMA_MAP: Dict[str, Dict[str, Any]] = {t["name"]: t["inputSchema"] for t in TOOLS}

RESOURCES: List[Dict[str, Any]] = [
    {"uri": "nn://status", "name": "Project Status", "mimeType": "application/json",
     "description": "Read-only protection level, runs, campaigns, and spend summary."},
    {"uri": "nn://leaderboard", "name": "Run Leaderboard", "mimeType": "application/json",
     "description": "Ranked experiment runs with independent score.json provenance."},
    {"uri": "nn://alerts", "name": "Active Alerts", "mimeType": "application/json",
     "description": "Structured health, integrity, throughput, stagnation, cache-TTL, and budget alerts."},
    {"uri": "nn://integrity", "name": "Integrity Verification", "mimeType": "application/json",
     "description": "Hash-chain and trajectory verification report."},
    {"uri": "nn://failure-memory", "name": "Failure Memory & Lessons", "mimeType": "application/json",
     "description": "Recorded negative results and distilled cross-campaign lessons."},
    {"uri": "nn://evolve-blocks", "name": "Evolve Blocks", "mimeType": "application/json",
     "description": "Editable # EVOLVE-BLOCK regions inside region_locked_paths."},
    {"uri": "nn://traces", "name": "Iteration Traces", "mimeType": "application/json",
     "description": "Recent sealed-scrubbed filesystem iteration traces."},
    {"uri": "nn://audit-stack", "name": "Stack CVE & OSPO Audit", "mimeType": "application/json",
     "description": "Offline ML stack CVE, OSPO 4-rule license firewall, and signed-waiver report."},
    {"uri": "nn://mfu-report", "name": "MFU/HFU & Telemetry Report", "mimeType": "application/json",
     "description": "Project-wide MFU/HFU, Goodput, bottleneck taxonomy, and grad-norm spike summary."},
    {"uri": "nn://capsule-status", "name": "Compliance Scorecard", "mimeType": "application/json",
     "description": "Automated ISO/IEC 42001, OWASP AISVS, HarnessRisk, and RH-Detect scorecard."},
]

_EVOLVE_START_RE = re.compile(r"^\s*(?:#|//)\s*EVOLVE-BLOCK-START(?::([A-Za-z0-9_.\-/]+))?\s*$")
_EVOLVE_END_RE = re.compile(r"^\s*(?:#|//)\s*EVOLVE-BLOCK-END\s*$")
_REV_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-^~]{0,120}$")


class _RpcError(Exception):
    def __init__(self, code: int, message: str, data: Optional[Any] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def _validate_run_id(run_id: Any, runs_dir: Path) -> Path:
    if not isinstance(run_id, str) or not run_id.strip():
        raise _RpcError(ERR_INVALID_PARAMS, "run_id must be a non-empty string")
    rid = run_id.strip()
    if "/" in rid or "\\" in rid or ".." in rid or rid.startswith("."):
        raise _RpcError(ERR_INVALID_PARAMS, f"invalid run_id: {rid!r}")
    rdir = (runs_dir / rid).resolve()
    try:
        rdir.relative_to(runs_dir.resolve())
    except ValueError:
        raise _RpcError(ERR_INVALID_PARAMS, f"run_id escapes runs_dir: {rid!r}")
    if not rdir.is_dir():
        raise _RpcError(ERR_INVALID_PARAMS, f"run not found: {rid!r}")
    return rdir


def _validate_campaign_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip():
        raise _RpcError(ERR_INVALID_PARAMS, "campaign must be a non-empty string")
    cn = name.strip()
    if "/" in cn or "\\" in cn or ".." in cn or cn.startswith("."):
        raise _RpcError(ERR_INVALID_PARAMS, f"invalid campaign name: {cn!r}")
    return cn


def _redact_tokens(text: str, cfg: Dict[str, Any]) -> str:
    return scrub_text(text, cfg, redact_paths=False)


def _redact_obj(obj: Any, cfg: Dict[str, Any]) -> Any:
    """Recursively redact secrets, private keys, and configured `sealed_tokens` (literal + env) from nested payloads."""
    return scrub_obj(obj, cfg, redact_paths=False)


# ------------------------------------------------------------------ Shared Read-Only Data Collectors

def collect_runs(root: Path, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Collect read-only run summaries from `runs_dir`, preferring `score.json` over `result.json`."""
    root = Path(root).resolve()
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    if not runs_dir.is_dir():
        return []
    mcfg = cfg.get("metric") if isinstance(cfg.get("metric"), dict) else {}
    m_name = mcfg.get("name")

    out: List[Dict[str, Any]] = []
    for d in sorted(runs_dir.iterdir(), key=lambda p: p.name):
        if not d.is_dir() or d.name.startswith((".", "_")):
            continue
        man = read_json_safe(d / "manifest.json") or {}
        res = read_json_safe(d / "result.json") or {}
        sc = read_json_safe(d / "score.json") or {}
        hb = read_json_safe(d / "heartbeat.json") or {}
        ex = read_json_safe(d / "exit.json") or {}
        ec = read_json_safe(d / "export_check.json")

        # Determine state strictly read-only
        state = res.get("state")
        if not state:
            if ex:
                state = "completed" if ex.get("returncode") == 0 else "failed"
            elif hb:
                state = "running"
            elif (d / "pid.json").is_file():
                state = "running"
            else:
                state = "unknown"

        trainer_val = None
        if isinstance(res.get("best"), dict) and _is_finite_num(res["best"].get("value")):
            trainer_val = float(res["best"]["value"])
        elif m_name and isinstance(res.get("metrics"), dict) and _is_finite_num(res["metrics"].get(m_name)):
            trainer_val = float(res["metrics"][m_name])
        elif isinstance(hb.get("best"), dict) and _is_finite_num(hb["best"].get("value")):
            trainer_val = float(hb["best"]["value"])
        elif m_name and isinstance(hb.get("latest"), dict) and _is_finite_num(hb["latest"].get(m_name)):
            trainer_val = float(hb["latest"][m_name])

        metric_val = None
        metric_src = None
        independently_scored = False
        constraints_ok: Optional[bool] = None
        discrepancy = None

        if _is_finite_num(sc.get("value")):
            metric_val = float(sc["value"])
            metric_src = "evaluator"
            independently_scored = bool(sc.get("ok", True))
            if "constraints_ok" in sc:
                constraints_ok = bool(sc["constraints_ok"])
            if _is_finite_num(sc.get("discrepancy")):
                discrepancy = float(sc["discrepancy"])
            elif trainer_val is not None:
                discrepancy = round(metric_val - trainer_val, 8)
        elif trainer_val is not None:
            metric_val = trainer_val
            metric_src = "trainer"

        duration_s = res.get("duration_s")
        if not _is_finite_num(duration_s):
            duration_s = ex.get("duration_s")
        created_ts = man.get("created_ts")
        if not _is_finite_num(created_ts):
            try:
                created_ts = d.stat().st_mtime
            except OSError:
                created_ts = 0.0

        commit = extract_manifest_commit(man)

        # Extract auxiliary resource metrics (vram_gb, latency_ms) if recorded
        extra = sc.get("extra") if isinstance(sc.get("extra"), dict) else {}
        vram_gb = extra.get("vram_gb") if _is_finite_num(extra.get("vram_gb")) else None
        if vram_gb is None and isinstance(res.get("constraints"), dict) and _is_finite_num(res["constraints"].get("vram_gb")):
            vram_gb = float(res["constraints"]["vram_gb"])

        out.append({
            "run_id": man.get("run_id") or d.name,
            "name": man.get("name") or d.name,
            "state": state,
            "seed": man.get("seed"),
            "tags": man.get("tags") if isinstance(man.get("tags"), dict) else {},
            "metric_name": sc.get("metric") or m_name,
            "metric_value": metric_val,
            "metric_source": metric_src,
            "independently_scored": independently_scored,
            "trainer_reported_value": trainer_val,
            "discrepancy": discrepancy,
            "constraints_ok": constraints_ok,
            "duration_s": round(float(duration_s), 3) if _is_finite_num(duration_s) else None,
            "vram_gb": round(float(vram_gb), 3) if _is_finite_num(vram_gb) else None,
            "commit": commit,
            "source_hash": (man.get("snapshot") or {}).get("source_hash") if isinstance(man.get("snapshot"), dict) else man.get("source_hash"),
            "created_at": man.get("created_at"),
            "created_ts": float(created_ts),
            "export_ok": bool(ec.get("ok")) if isinstance(ec, dict) else None,
            "visual_artifacts": list(sc.get("visual_artifacts") or []) if isinstance(sc.get("visual_artifacts"), list) else [],
        })
    return out


def compute_run_curve(
    root: Path,
    cfg: Dict[str, Any],
    run_id: str,
    *,
    keys: Optional[Sequence[str]] = None,
    points: int = 50,
    since_step: Optional[float] = None,
) -> Dict[str, Any]:
    """Read and downsample `metrics.jsonl` for `run_id` strictly read-only."""
    root = Path(root).resolve()
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    rdir = _validate_run_id(run_id, runs_dir)
    mpath = rdir / "metrics.jsonl"
    max_pts = max(2, min(int(points), 500))
    want_keys = set(str(k) for k in keys) if keys else None

    raw_series: Dict[str, List[Tuple[float, float]]] = {}
    non_finite_count = 0
    total_rows = 0

    if mpath.exists() or mpath.is_symlink():
        try:
            real_mpath = mpath.resolve()
            real_mpath.relative_to(rdir.resolve())
        except (OSError, ValueError):
            raise _RpcError(ERR_INVALID_PARAMS, f"metrics.jsonl symlink escapes run directory for {run_id!r}")
        try:
            rel_to_root = real_mpath.relative_to(root).as_posix()
        except ValueError:
            rel_to_root = real_mpath.as_posix()
        if is_sensitive_path(rel_to_root, cfg) or path_or_suffix_sensitive(str(real_mpath), cfg):
            raise _RpcError(ERR_INVALID_PARAMS, f"access to sealed metrics target forbidden for {run_id!r}")
        if real_mpath.is_file():
            try:
                with open(real_mpath, "r", encoding="utf-8", errors="replace") as mf:
                    for idx, ln in enumerate(mf, 1):
                        s = ln.strip()
                        if not s:
                            continue
                        try:
                            row = json.loads(s)
                        except ValueError:
                            continue
                        if not isinstance(row, dict):
                            continue
                        total_rows += 1
                        raw_step = row.get("step")
                        step = float(raw_step) if _is_finite_num(raw_step) else float(idx)
                        if since_step is not None and step < float(since_step):
                            continue
                        for k, v in row.items():
                            if k in ("step", "t", "ts", "time", "at", "epoch"):
                                continue
                            if want_keys is not None and k not in want_keys:
                                continue
                            if isinstance(v, float) and not math.isfinite(v):
                                non_finite_count += 1
                                continue
                            if isinstance(v, str) and v.strip().lower() in ("nan", "inf", "-inf", "infinity", "-infinity"):
                                non_finite_count += 1
                                continue
                            if _is_finite_num(v):
                                raw_series.setdefault(str(k), []).append((step, float(v)))
            except OSError:
                pass

    series_out: Dict[str, Dict[str, Any]] = {}
    for k, pts in sorted(raw_series.items()):
        if not pts:
            continue
        vals = [v for _, v in pts]
        # Downsample evenly preserving first and last point
        if len(pts) > max_pts:
            idxs = sorted({0, len(pts) - 1} | {int(round(i * (len(pts) - 1) / float(max_pts - 1))) for i in range(max_pts)})
            sampled = [[pts[i][0], pts[i][1]] for i in idxs]
        else:
            sampled = [[s, v] for s, v in pts]

        trend = "flat"
        if len(vals) >= 5:
            tail_n = max(2, len(vals) // 5)
            head_tail = vals[-tail_n]
            end_v = vals[-1]
            scale = max(abs(head_tail), 1e-9)
            rel = (end_v - head_tail) / scale
            if rel > 0.01:
                trend = "rising"
            elif rel < -0.01:
                trend = "falling"
        else:
            trend = "short"

        series_out[k] = {
            "count": len(pts),
            "min": round(min(vals), 8),
            "max": round(max(vals), 8),
            "first": round(vals[0], 8),
            "last": round(vals[-1], 8),
            "last20pct_trend": trend,
            "points": sampled,
        }

    return {
        "ok": True,
        "run_id": rdir.name,
        "total_rows": total_rows,
        "non_finite_count": non_finite_count,
        "series": series_out,
    }


def _resolve_diff_ref(root: Path, runs_dir: Path, ref: str, cfg: Dict[str, Any]) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Resolve `ref` (run_id or git revision) -> `(git_commit_sha, run_meta_or_None)`. Rejects unsafe/sealed refs."""
    if not isinstance(ref, str) or not ref.strip():
        raise _RpcError(ERR_INVALID_PARAMS, "diff reference must be a non-empty string")
    s = ref.strip()
    if s.startswith("-") or ":" in s or ".." in s or "\x00" in s:
        raise _RpcError(ERR_INVALID_PARAMS, f"unsafe diff reference rejected: {s!r}")
    if path_is_sealed(s, cfg):
        raise _RpcError(ERR_INVALID_PARAMS, "access to sealed path is forbidden")

    # 1. Try matching a run directory
    if "/" not in s and "\\" not in s and not s.startswith("."):
        rdir = runs_dir / s
        if rdir.is_dir():
            man = read_json_safe(rdir / "manifest.json") or {}
            sha = extract_manifest_commit(man)
            if isinstance(sha, str) and _REV_SAFE_RE.match(sha):
                rc, out, _ = safe_git(root, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
                if rc == 0 and out.strip():
                    return out.strip(), man
            return None, man

    # 2. Try resolving as a git revision
    if not _REV_SAFE_RE.match(s):
        raise _RpcError(ERR_INVALID_PARAMS, f"invalid git revision or run_id: {s!r}")
    rc, out, _ = safe_git(root, "rev-parse", "--verify", "--quiet", f"{s}^{{commit}}")
    if rc == 0 and out.strip():
        return out.strip(), None
    raise _RpcError(ERR_INVALID_PARAMS, f"could not resolve run or commit: {s!r}")


def compute_run_diff(
    root: Path,
    cfg: Dict[str, Any],
    a: str,
    b: str,
    *,
    max_chars: int = 12000,
) -> Dict[str, Any]:
    """Compute strictly read-only, sealed-path-filtered diffstat & bounded patch between two runs/commits."""
    root = Path(root).resolve()
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    max_c = max(200, min(int(max_chars), 60000))

    sha_a, man_a = _resolve_diff_ref(root, runs_dir, a, cfg)
    sha_b, man_b = _resolve_diff_ref(root, runs_dir, b, cfg)

    if not sha_a or not sha_b:
        # Fallback: compare non-sensitive manifest metadata when runs lack git commits
        safe_keys = ("run_id", "name", "seed", "tags", "cmd", "frozen_hash", "source_hash")
        meta_a = _redact_obj({k: (man_a or {}).get(k) for k in safe_keys}, cfg)
        meta_b = _redact_obj({k: (man_b or {}).get(k) for k in safe_keys}, cfg)
        return {
            "ok": True,
            "mode": "metadata_only",
            "a": a,
            "b": b,
            "commit_a": sha_a,
            "commit_b": sha_b,
            "files": [],
            "redacted_files_count": 0,
            "diffstat": "(no git commits recorded on one or both runs)",
            "patch": "",
            "truncated": False,
            "metadata": {"a": meta_a, "b": meta_b},
        }

    # Fetch numstat for clean per-file stats while filtering sealed paths (core.quotepath=false in safe_git)
    rc_ns, ns_out, _ = safe_git(root, "diff", "--no-ext-diff", "--numstat", sha_a, sha_b, "--")
    files_info: List[Dict[str, Any]] = []
    redacted_paths = set()
    if rc_ns == 0:
        for ln in ns_out.splitlines():
            parts = ln.split("\t")
            if len(parts) < 3:
                continue
            ins_s, del_s, rel_raw = parts[0], parts[1], parts[2].strip()
            rel = unescape_git_path(rel_raw)
            # Handle rename format `{old => new}` or `old => new`
            check_paths = [rel]
            if " => " in rel:
                m_ren = re.sub(r"\{([^}]*?) => ([^}]*?)\}", r"\1", rel)
                m_ren2 = re.sub(r"\{([^}]*?) => ([^}]*?)\}", r"\2", rel)
                if m_ren == rel and " => " in rel:
                    left_r, right_r = rel.split(" => ", 1)
                    check_paths = [unescape_git_path(left_r.strip()), unescape_git_path(right_r.strip())]
                else:
                    check_paths = [unescape_git_path(m_ren), unescape_git_path(m_ren2)]
            if any(is_sensitive_path(p, cfg) for p in check_paths):
                redacted_paths.add(rel)
                continue
            files_info.append({
                "path": _redact_tokens(rel, cfg),
                "added": int(ins_s) if ins_s.isdigit() else None,
                "deleted": int(del_s) if del_s.isdigit() else None,
            })

    # Fetch unified diff and scrub every file hunk via canonical `_scrub.scrub_diff_text`
    rc_df, df_out, err_df = safe_git(root, "diff", "--no-ext-diff", sha_a, sha_b, "--")
    if rc_df != 0:
        raise _RpcError(ERR_INTERNAL, f"git diff failed: {err_df.strip()[:200]}")

    full_patch, redacted_in_patch = scrub_diff_text(df_out, cfg, redact_paths=False)
    truncated = len(full_patch) > max_c
    bounded_patch = full_patch[:max_c] + ("\n... [truncated]" if truncated else "")

    stat_lines = [
        f"{f['path']} | +{f['added'] if f['added'] is not None else '?'} -{f['deleted'] if f['deleted'] is not None else '?'}"
        for f in files_info
    ]
    redacted_total = max(len(redacted_paths), redacted_in_patch)
    if redacted_total:
        stat_lines.append(f"[{redacted_total} sealed/.env file(s) excluded]")

    return {
        "ok": True,
        "mode": "git_diff",
        "a": a,
        "b": b,
        "commit_a": sha_a,
        "commit_b": sha_b,
        "files": files_info,
        "redacted_files_count": redacted_total,
        "diffstat": "\n".join(stat_lines) if stat_lines else "(no changes)",
        "patch": bounded_patch,
        "truncated": truncated,
    }


def query_failure_memory_and_lessons(
    root: Path,
    *,
    query: str = "",
    tags: Optional[Sequence[str]] = None,
    limit: int = 10,
    campaign: Optional[str] = None,
) -> Dict[str, Any]:
    """Query `FailureMemory` across campaigns and `LessonStore` (`.nnharness/lessons.jsonl`)."""
    root = Path(root).resolve()
    lim = max(1, min(int(limit), 100))
    paths: List[Tuple[str, Path]] = []
    if campaign:
        cn = _validate_campaign_name(campaign)
        paths.append((cn, root / "experiments" / "loop" / cn / "failure-memory.jsonl"))
    else:
        loop_root = root / "experiments" / "loop"
        if loop_root.is_dir():
            for p in sorted(loop_root.glob("*/failure-memory.jsonl")):
                paths.append((p.parent.name, p))
        paths.append(("global", root / ".nnharness" / "failure-memory.jsonl"))

    all_failures: List[Dict[str, Any]] = []
    total_failures = 0
    for src_label, fp in paths:
        if not fp.is_file():
            continue
        fm = FailureMemory(fp)
        total_failures += len(fm.all_rows())
        for r in fm.query(query, tags=tags, limit=lim):
            row = dict(r)
            row.setdefault("campaign", src_label)
            all_failures.append(row)
    all_failures.sort(key=lambda r: float(r.get("ts") or 0.0), reverse=True)
    failures_out = all_failures[:lim]

    # Query LessonStore (Phase 4 search.py) with pure-stdlib JSONL fallback
    lessons_path = root / ".nnharness" / "lessons.jsonl"
    lessons_out: List[Dict[str, Any]] = []
    total_lessons = 0
    if lessons_path.is_file():
        try:
            from . import search as _search_mod  # type: ignore
            if hasattr(_search_mod, "LessonStore"):
                ls = _search_mod.LessonStore(lessons_path)
                total_lessons = len(ls.all_rows())
                lessons_out = list(ls.query(query, tags=tags, limit=lim))
            else:
                raise AttributeError("LessonStore not yet available")
        except Exception:  # noqa: BLE001
            # Graceful stdlib fallback when reading .nnharness/lessons.jsonl directly
            raw_lessons: List[Dict[str, Any]] = []
            try:
                for ln in lessons_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    s = ln.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                        if isinstance(obj, dict):
                            raw_lessons.append(obj)
                    except ValueError:
                        pass
            except OSError:
                raw_lessons = []
            total_lessons = len(raw_lessons)
            q_toks = set(re.findall(r"[a-z0-9_]+", (query or "").lower()))
            w_tags = {str(t).lower() for t in (tags or ()) if str(t).strip()}
            scored: List[Tuple[int, float, Dict[str, Any]]] = []
            for r in raw_lessons:
                blob = " ".join(str(r.get(k, "")) for k in ("condition", "failure_class", "rule", "tags")).lower()
                rtoks = set(re.findall(r"[a-z0-9_]+", blob))
                rtags = {str(t).lower() for t in (r.get("tags") or [])}
                ov = len(q_toks & rtoks) + 3 * len(w_tags & rtags)
                if not q_toks and not w_tags:
                    ov = 1
                if ov > 0:
                    scored.append((ov, float(r.get("hits") or r.get("ts") or 0.0), r))
            scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
            lessons_out = [r for _, _, r in scored[:lim]]

    return {
        "ok": True,
        "query": query,
        "total_failures": total_failures,
        "total_lessons": total_lessons,
        "failures": failures_out,
        "lessons": lessons_out,
    }


def _fallback_parse_evolve_blocks(text: str) -> Dict[str, Any]:
    blocks: List[Dict[str, Any]] = []
    open_block: Optional[Dict[str, Any]] = None
    for idx, line in enumerate(text.splitlines(), 1):
        m_start = _EVOLVE_START_RE.match(line)
        if m_start:
            if open_block is not None:
                return {"ok": False, "error": f"nested EVOLVE-BLOCK-START at line {idx}", "blocks": [], "has_blocks": False}
            open_block = {"name": m_start.group(1) or f"block_{len(blocks) + 1}", "start_line": idx}
        elif _EVOLVE_END_RE.match(line):
            if open_block is None:
                return {"ok": False, "error": f"orphan EVOLVE-BLOCK-END at line {idx}", "blocks": [], "has_blocks": False}
            open_block["end_line"] = idx
            blocks.append(open_block)
            open_block = None
    if open_block is not None:
        return {"ok": False, "error": f"unclosed EVOLVE-BLOCK-START at line {open_block['start_line']}", "blocks": [], "has_blocks": False}
    return {"ok": True, "error": None, "blocks": blocks, "has_blocks": bool(blocks)}


def list_evolve_blocks_safe(
    root: Path,
    cfg: Dict[str, Any],
    *,
    path_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """List `# EVOLVE-BLOCK` spans in `region_locked_paths`, strictly excluding sealed/.env paths."""
    root = Path(root).resolve()
    items: List[Dict[str, Any]] = []
    used_module = False

    def _realpath_is_safe(rel_p: str) -> bool:
        if not rel_p or is_sensitive_path(rel_p, cfg):
            return False
        cand = root / rel_p
        try:
            real = cand.resolve()
            real_rel = real.relative_to(root).as_posix()
        except (OSError, ValueError):
            return False
        if is_sensitive_path(real_rel, cfg) or path_or_suffix_sensitive(str(real), cfg):
            return False
        return True

    try:
        from . import evolve_blocks as _eb  # type: ignore
        if hasattr(_eb, "list_evolve_blocks"):
            raw = _eb.list_evolve_blocks(root, cfg)
            used_module = True
            for entry in raw or []:
                rel = str(entry.get("path") or "").replace("\\", "/")
                if not _realpath_is_safe(rel):
                    continue
                if path_filter and path_filter not in rel:
                    continue
                items.append(dict(entry))
    except Exception:  # noqa: BLE001
        used_module = False

    if not used_module:
        patterns = list(cfg.get("region_locked_paths") or [])
        if patterns:
            skip = {".git", "__pycache__", ".venv", "venv", "node_modules", ".claude"}
            matched: List[str] = []
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in skip]
                for fn in filenames:
                    fp = Path(dirpath) / fn
                    try:
                        rel = fp.relative_to(root).as_posix()
                    except ValueError:
                        continue
                    if not _realpath_is_safe(rel):
                        continue
                    if any(fnmatch.fnmatch(rel, pat.replace("\\", "/").lstrip("/") if not pat.startswith("./") else pat[2:]) for pat in patterns):
                        matched.append(rel)
            for rel in sorted(set(matched)):
                if path_filter and path_filter not in rel:
                    continue
                try:
                    txt = (root / rel).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                parsed = _fallback_parse_evolve_blocks(txt)
                items.append({
                    "path": rel,
                    "ok": parsed["ok"],
                    "error": parsed["error"],
                    "blocks": parsed["blocks"],
                    "has_blocks": parsed["has_blocks"],
                })

    return {
        "ok": True,
        "region_locked_paths": list(cfg.get("region_locked_paths") or []),
        "files": items,
        "file_count": len(items),
        "total_blocks": sum(len(f.get("blocks") or []) for f in items),
    }


# ------------------------------------------------------------------ 12 Read-Only Tool Dispatchers

def _tool_nn_status(root: Path, cfg: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
    limit = max(1, min(int(args.get("limit", 15)), 100))
    pinfo = detect_protection_level(root, cfg)
    tamper = read_tamper(root)
    runs = collect_runs(root, cfg)
    runs_sorted = sorted(runs, key=lambda r: r.get("created_ts") or 0.0, reverse=True)
    counts: Dict[str, int] = {}
    for r in runs:
        st = str(r.get("state") or "unknown")
        counts[st] = counts.get(st, 0) + 1
    active = [r for r in runs_sorted if r.get("state") in ("starting", "running", "stalled")]
    spend = read_remote_spend(root, cfg)
    vb = get_val_budget_report(root, cfg)
    val_budget_summary = {
        "queries": vb.get("queries", 0),
        "soft_limit": vb.get("soft_limit", 30),
        "hard_limit": vb.get("hard_limit", 80),
        "status": vb.get("status", "low"),
        "margin_multiplier": vb.get("margin_multiplier", 1.0),
        "effective_alpha": vb.get("effective_alpha"),
        "recommendation": vb.get("recommendation", ""),
    }

    campaigns: List[Dict[str, Any]] = []
    loop_root = root / "experiments" / "loop"
    if loop_root.is_dir():
        for cdir in sorted(d for d in loop_root.iterdir() if d.is_dir()):
            st = read_json_safe(cdir / "state.json")
            if st:
                campaigns.append({
                    "name": cdir.name,
                    "status": st.get("status"),
                    "topology": st.get("topology") or "linear",
                    "kept_commit": st.get("kept_commit"),
                    "base_commit": st.get("base_commit"),
                    "best_mean": (st.get("baseline") or {}).get("mean"),
                    "stall": st.get("stall", 0),
                    "counters": st.get("counters") or {},
                    "limits": st.get("limits") or {},
                    "confirm_status": (st.get("confirm") or {}).get("status"),
                })

    return {
        "ok": True,
        "harness_version": VERSION,
        "root": str(root),
        "protection": pinfo,
        "protection_banner": protection_banner(pinfo),
        "tampered": tamper is not None,
        "tamper": tamper,
        "metric": cfg.get("metric") or {},
        "total_runs": len(runs),
        "counts_by_state": counts,
        "active_runs": active[:limit],
        "recent_runs": runs_sorted[:limit],
        "remote_spend": spend,
        "val_budget": val_budget_summary,
        "campaigns": campaigns,
    }


def _tool_nn_leaderboard(root: Path, cfg: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
    limit = max(1, min(int(args.get("limit", 20)), 200))
    state_filter = args.get("state")
    only_scored = bool(args.get("only_scored", False))
    direction = (cfg.get("metric") or {}).get("direction") or "minimize"
    maximize = direction == "maximize"

    runs = collect_runs(root, cfg)
    if state_filter:
        runs = [r for r in runs if r.get("state") == str(state_filter)]
    if only_scored:
        runs = [r for r in runs if r.get("independently_scored")]

    def _rank_key(r: Dict[str, Any]) -> Tuple[int, int, float]:
        # Independently scored feasible runs rank ahead of unverified / constraint-failed runs
        has_val = 0 if _is_finite_num(r.get("metric_value")) else 1
        feasible = 0 if r.get("constraints_ok") is not False else 1
        val = float(r["metric_value"]) if has_val == 0 else 0.0
        return (has_val, feasible, -val if maximize else val)

    runs.sort(key=_rank_key)
    return {
        "ok": True,
        "metric": (cfg.get("metric") or {}).get("name"),
        "direction": direction,
        "total_matched": len(runs),
        "runs": runs[:limit],
    }


def _tool_nn_run_curve(root: Path, cfg: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
    return compute_run_curve(
        root,
        cfg,
        args.get("run_id"),
        keys=args.get("keys"),
        points=int(args.get("points", 50)),
        since_step=args.get("since_step"),
    )


def _tool_nn_run_diff(root: Path, cfg: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
    return compute_run_diff(
        root,
        cfg,
        args.get("a"),
        args.get("b"),
        max_chars=int(args.get("max_chars", 12000)),
    )


def _tool_nn_alerts(root: Path, cfg: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
    rid = args.get("run_id")
    if rid is not None:
        runs_dir = root / (cfg.get("runs_dir") or "runs")
        _validate_run_id(rid, runs_dir)
    return scan_alerts(root, cfg, run_id=rid)


def _tool_nn_failure_memory(root: Path, _cfg: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
    return query_failure_memory_and_lessons(
        root,
        query=str(args.get("query") or ""),
        tags=args.get("tags"),
        limit=int(args.get("limit", 10)),
        campaign=args.get("campaign"),
    )


def _tool_nn_verify_integrity(root: Path, cfg: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
    camp_dir = None
    if args.get("campaign"):
        cn = _validate_campaign_name(args["campaign"])
        camp_dir = root / "experiments" / "loop" / cn
    rid = args.get("run_id")
    if rid is not None:
        runs_dir = root / (cfg.get("runs_dir") or "runs")
        _validate_run_id(rid, runs_dir)
    return verify_chain_readonly(root, cfg, campaign_dir=camp_dir, run_id=rid)


def _tool_nn_evolve_blocks(root: Path, cfg: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
    pf = args.get("path")
    if pf is not None:
        if not isinstance(pf, str):
            raise _RpcError(ERR_INVALID_PARAMS, "path filter must be a string")
        if path_is_sealed(pf, cfg):
            raise _RpcError(ERR_INVALID_PARAMS, "access to sealed path is forbidden")
    return list_evolve_blocks_safe(root, cfg, path_filter=pf)


def _tool_nn_search_traces(root: Path, cfg: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
    camp = args.get("campaign")
    if camp is not None:
        camp = _validate_campaign_name(camp)
    try:
        return search_traces(
            root,
            query=str(args.get("query") or ""),
            campaign=camp,
            verdict=args.get("verdict"),
            failure_class=args.get("failure_class"),
            regex=bool(args.get("regex", False)),
            limit=int(args.get("limit", 10)),
            max_snippet_chars=int(args.get("max_snippet_chars", 600)),
            cfg=cfg,
        )
    except ValueError as e:
        raise _RpcError(ERR_INVALID_PARAMS, str(e))


def _tool_nn_audit_stack(root: Path, _cfg: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
    req_policy = args.get("policy")
    refresh = bool(args.get("refresh", False))
    state_p = root / AUDIT_STATE_REL
    if not refresh and state_p.is_file():
        cached = read_json_safe(state_p)
        if isinstance(cached, dict) and (
            req_policy is None or str(cached.get("policy") or "").lower() == str(req_policy).lower()
        ):
            out = dict(cached)
            out["source"] = "cached_state"
            return out
    eff_policy = str(req_policy or "commercial")
    res = audit_stack(root, policy=eff_policy, tier="dev-fast", write_state=False)
    out = dict(res)
    out["source"] = "live_readonly"
    return out


def _tool_nn_mfu_report(root: Path, cfg: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
    max_runs = max(1, min(int(args.get("max_runs", 40)), 200))
    return summarize_project_telemetry(root, cfg, max_runs=max_runs)


def _tool_nn_capsule_status(root: Path, cfg: Dict[str, Any], _args: Dict[str, Any]) -> Dict[str, Any]:
    return evaluate_compliance_scorecard(root, cfg)


def _validate_tool_args(tool_name: str, targs: Dict[str, Any]) -> None:
    """Enforce strict JSON-schema input validation (additionalProperties, required, types, enum, bounds)."""
    schema = _TOOL_SCHEMA_MAP.get(tool_name)
    if not isinstance(schema, dict):
        return
    props = schema.get("properties") or {}
    if schema.get("additionalProperties") is False:
        extra = sorted(k for k in targs.keys() if k not in props)
        if extra:
            raise _RpcError(ERR_INVALID_PARAMS, f"Unexpected argument(s) for {tool_name}: {', '.join(extra)}")
    for req_k in (schema.get("required") or ()):
        if req_k not in targs or targs[req_k] is None:
            raise _RpcError(ERR_INVALID_PARAMS, f"Missing required argument '{req_k}' for {tool_name}")
    for key, val in targs.items():
        if val is None:
            continue
        spec = props.get(key) or {}
        want_t = spec.get("type")
        if want_t == "integer":
            if isinstance(val, bool) or not isinstance(val, int):
                raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' must be an integer")
            if "minimum" in spec and val < spec["minimum"]:
                raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' must be >= {spec['minimum']}")
            if "maximum" in spec and val > spec["maximum"]:
                raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' must be <= {spec['maximum']}")
        elif want_t == "number":
            if not _is_finite_num(val):
                raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' must be a finite number")
            if "minimum" in spec and float(val) < float(spec["minimum"]):
                raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' must be >= {spec['minimum']}")
            if "maximum" in spec and float(val) > float(spec["maximum"]):
                raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' must be <= {spec['maximum']}")
        elif want_t == "boolean":
            if not isinstance(val, bool):
                raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' must be a boolean")
        elif want_t == "string":
            if not isinstance(val, str):
                raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' must be a string")
            if "minLength" in spec and len(val) < int(spec["minLength"]):
                raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' must have length >= {spec['minLength']}")
            if "maxLength" in spec and len(val) > int(spec["maxLength"]):
                raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' must have length <= {spec['maxLength']}")
            if "enum" in spec and val not in spec["enum"]:
                raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' must be one of {spec['enum']}")
        elif want_t == "array":
            if not isinstance(val, list):
                raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' must be an array")
            if "maxItems" in spec and len(val) > int(spec["maxItems"]):
                raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' must have <= {spec['maxItems']} items")
            item_spec = spec.get("items") or {}
            if item_spec.get("type") == "string":
                for it in val:
                    if not isinstance(it, str):
                        raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' items must be strings")
                    if "maxLength" in item_spec and len(it) > int(item_spec["maxLength"]):
                        raise _RpcError(ERR_INVALID_PARAMS, f"Argument '{key}' item exceeds maxLength {item_spec['maxLength']}")


_DISPATCH = {
    "nn_status": _tool_nn_status,
    "nn_leaderboard": _tool_nn_leaderboard,
    "nn_run_curve": _tool_nn_run_curve,
    "nn_run_diff": _tool_nn_run_diff,
    "nn_alerts": _tool_nn_alerts,
    "nn_failure_memory": _tool_nn_failure_memory,
    "nn_verify_integrity": _tool_nn_verify_integrity,
    "nn_evolve_blocks": _tool_nn_evolve_blocks,
    "nn_search_traces": _tool_nn_search_traces,
    "nn_audit_stack": _tool_nn_audit_stack,
    "nn_mfu_report": _tool_nn_mfu_report,
    "nn_capsule_status": _tool_nn_capsule_status,
}


def _read_resource(root: Path, cfg: Dict[str, Any], uri: Any) -> Dict[str, Any]:
    if not isinstance(uri, str) or not uri.strip():
        raise _RpcError(ERR_INVALID_PARAMS, "resources/read requires a string 'uri'")
    u = uri.strip()
    if u == "nn://status":
        data = _tool_nn_status(root, cfg, {})
    elif u == "nn://leaderboard":
        data = _tool_nn_leaderboard(root, cfg, {})
    elif u == "nn://alerts":
        data = _tool_nn_alerts(root, cfg, {})
    elif u == "nn://integrity":
        data = _tool_nn_verify_integrity(root, cfg, {})
    elif u == "nn://failure-memory":
        data = _tool_nn_failure_memory(root, cfg, {})
    elif u == "nn://evolve-blocks":
        data = _tool_nn_evolve_blocks(root, cfg, {})
    elif u == "nn://traces":
        data = _tool_nn_search_traces(root, cfg, {"limit": 20})
    elif u == "nn://audit-stack":
        data = _tool_nn_audit_stack(root, cfg, {})
    elif u == "nn://mfu-report":
        data = _tool_nn_mfu_report(root, cfg, {})
    elif u == "nn://capsule-status":
        data = _tool_nn_capsule_status(root, cfg, {})
    else:
        raise _RpcError(
            ERR_INVALID_PARAMS,
            f"Unsupported or forbidden resource URI {u!r}; MCP server only serves whitelisted read-only nn:// URIs",
        )
    data = _redact_obj(data, cfg)
    return {
        "contents": [
            {
                "uri": u,
                "mimeType": "application/json",
                "text": json.dumps(data, indent=2, default=str),
            }
        ]
    }


def _rpc_ok(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_err(req_id: Any, code: int, message: str, data: Optional[Any] = None) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": int(code), "message": str(message)}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def handle_request(root: Path, req: Any) -> Optional[Dict[str, Any]]:
    """Handle one parsed JSON-RPC 2.0 request dict. Returns response dict, or None for notifications."""
    root = Path(root).resolve()
    if not isinstance(req, dict):
        return _rpc_err(None, ERR_INVALID_REQUEST, "JSON-RPC request must be a JSON object")

    has_id = "id" in req
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params")

    if not isinstance(method, str) or not method:
        return _rpc_err(req_id, ERR_INVALID_REQUEST, "Missing or invalid 'method' string")
    if params is not None and not isinstance(params, dict):
        return _rpc_err(req_id, ERR_INVALID_PARAMS, "'params' must be an object when provided")
    params = params or {}

    # Notifications produce no response per JSON-RPC 2.0
    if method == "notifications/initialized" or (method.startswith("notifications/") and not has_id):
        return None

    cfg = load_config(root)
    try:
        if method == "initialize":
            client_proto = params.get("protocolVersion")
            proto = str(client_proto) if isinstance(client_proto, str) and client_proto else PROTOCOL_VERSION
            result = {
                "protocolVersion": proto,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {
                    "name": "nn-training-harness",
                    "version": VERSION,
                    "readOnly": True,
                },
            }
            return _rpc_ok(req_id, result)

        if method == "ping":
            return _rpc_ok(req_id, {})

        if method == "tools/list":
            return _rpc_ok(req_id, {"tools": TOOLS})

        if method == "tools/call":
            tname = params.get("name")
            targs = params.get("arguments")
            if not isinstance(tname, str) or not tname:
                raise _RpcError(ERR_INVALID_PARAMS, "tools/call requires a non-empty string 'name'")
            if targs is None:
                targs = {}
            if not isinstance(targs, dict):
                raise _RpcError(ERR_INVALID_PARAMS, "tools/call 'arguments' must be an object")
            if tname not in _DISPATCH:
                raise _RpcError(
                    ERR_METHOD_NOT_FOUND,
                    f"Unknown or disallowed tool {tname!r}: nn mcp is strictly read-only and exposes only {sorted(TOOL_NAMES)}",
                )
            _validate_tool_args(tname, targs)
            payload = _redact_obj(_DISPATCH[tname](root, cfg, targs), cfg)
            result = {
                "content": [{"type": "text", "text": json.dumps(payload, indent=2, default=str)}],
                "structuredContent": payload,
                "isError": False,
            }
            return _rpc_ok(req_id, result)

        if method == "resources/list":
            return _rpc_ok(req_id, {"resources": RESOURCES})

        if method == "resources/read":
            return _rpc_ok(req_id, _read_resource(root, cfg, params.get("uri")))

        return _rpc_err(req_id, ERR_METHOD_NOT_FOUND, f"Unknown JSON-RPC method: {method!r}")
    except _RpcError as e:
        return _rpc_err(req_id, e.code, e.message, e.data)
    except Exception as e:  # noqa: BLE001
        return _rpc_err(req_id, ERR_INTERNAL, f"Internal error: {type(e).__name__}: {e}")


# ------------------------------------------------------------------ Dual-Framing Stdio Transport

MAX_MESSAGE_BYTES = 4 * 1024 * 1024  # 4 MiB hard cap against OOM DoS


def _read_next_message(stream: Any, is_text: bool) -> Tuple[Optional[bytes], str]:
    """Read one JSON-RPC message from `stream`, auto-detecting Content-Length vs NDJSON framing."""
    while True:
        raw = stream.readline(MAX_MESSAGE_BYTES + 1)
        if not raw:
            return None, "ndjson"
        line = raw.encode("utf-8") if is_text else bytes(raw)
        if len(line) > MAX_MESSAGE_BYTES:
            raise _RpcError(ERR_INVALID_REQUEST, f"Message line exceeds {MAX_MESSAGE_BYTES} byte safety cap")
        if not line.strip():
            continue
        low = line.lower()
        if low.startswith(b"content-length:"):
            try:
                content_len = int(line.split(b":", 1)[1].strip())
            except ValueError:
                raise _RpcError(ERR_INVALID_REQUEST, "Invalid Content-Length header")
            # Consume remaining headers up to blank line (bounded to 64 headers)
            hdr_count = 0
            while hdr_count < 64:
                hdr_count += 1
                hline = stream.readline(16384)
                if not hline:
                    break
                hb = hline.encode("utf-8") if is_text else bytes(hline)
                if hb in (b"\r\n", b"\n") or not hb.strip():
                    break
            if content_len < 0 or content_len > MAX_MESSAGE_BYTES:
                raise _RpcError(
                    ERR_INVALID_REQUEST,
                    f"Content-Length ({content_len} bytes) out of allowed bounds [0, {MAX_MESSAGE_BYTES}]",
                )
            body_raw = stream.read(content_len)
            body = body_raw.encode("utf-8") if is_text else bytes(body_raw)
            return body, "content-length"
        return line, "ndjson"


def _write_message(stream: Any, is_text: bool, obj: Dict[str, Any], framing: str) -> None:
    payload = json.dumps(obj, separators=(",", ":"), default=str).encode("utf-8")
    if framing == "content-length":
        frame = f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload
    else:
        frame = payload + b"\n"
    if is_text:
        stream.write(frame.decode("utf-8"))
    else:
        stream.write(frame)
    stream.flush()


def serve_stdio(root: Path, stdin: Any = None, stdout: Any = None) -> int:
    """Serve JSON-RPC 2.0 MCP requests over stdio until EOF."""
    root = Path(root).resolve()
    in_stream = stdin if stdin is not None else getattr(sys.stdin, "buffer", sys.stdin)
    out_stream = stdout if stdout is not None else getattr(sys.stdout, "buffer", sys.stdout)
    in_text = isinstance(in_stream, io.TextIOBase)
    out_text = isinstance(out_stream, io.TextIOBase)

    while True:
        try:
            body, framing = _read_next_message(in_stream, in_text)
        except _RpcError as e:
            _write_message(out_stream, out_text, _rpc_err(None, e.code, e.message, e.data), "content-length")
            break
        if body is None:
            break
        try:
            req = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            _write_message(out_stream, out_text, _rpc_err(None, ERR_PARSE, f"Parse error: {e}"), framing)
            continue
        resp = handle_request(root, req)
        if resp is not None:
            _write_message(out_stream, out_text, resp, framing)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn mcp",
        description="Run the strictly read-only nn-training-harness MCP JSON-RPC 2.0 server over stdio.",
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    args = ap.parse_args(argv)
    return serve_stdio(Path(args.root))


if __name__ == "__main__":
    sys.exit(main())
