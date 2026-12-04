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
  GET /api/runs                     Ranked runs, downsampled curves, Pareto frontier, visual artifacts
  GET /api/lineage                  Linear / branch-on-stall / MAP-Elites / UCT tree + FailureMemory/DEAD_ENDS
  GET /api/diff?a=..&b=..           Bounded sealed-path-safe unified diff between two runs/commits
  GET /api/artifact/<run>/<file>    Sandboxed allowlisted visual artifact (PNG/JPEG/WebP/sanitized SVG)
  GET /api/events                   Server-Sent Events (`text/event-stream`) emitting `event: state`
                                    (supports `?once=1` for instant deterministic testing)
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import json
import math
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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
from .version import VERSION


def _is_finite_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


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


def _read_jsonl_safe(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    try:
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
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
    """Compute Pareto frontier over `(metric_value, cost)` where cost is duration_s (or vram_gb)."""
    candidates: List[Tuple[Dict[str, Any], float, float, str]] = []
    for r in runs:
        if r.get("constraints_ok") is False:
            continue
        mv = r.get("metric_value")
        if not _is_finite_num(mv):
            continue
        cost_key = "duration_s"
        cost = r.get("duration_s")
        if not _is_finite_num(cost):
            cost_key = "vram_gb"
            cost = r.get("vram_gb")
        if not _is_finite_num(cost):
            continue
        candidates.append((r, float(mv), float(cost), cost_key))

    frontier: List[Dict[str, Any]] = []
    for r, q, c, ckey in candidates:
        dominated = False
        for r2, q2, c2, _ in candidates:
            if r2["run_id"] == r["run_id"]:
                continue
            better_or_eq_q = (q2 >= q) if maximize else (q2 <= q)
            better_or_eq_c = c2 <= c
            strict = ((q2 > q) if maximize else (q2 < q)) or (c2 < c)
            if better_or_eq_q and better_or_eq_c and strict:
                dominated = True
                break
        if not dominated:
            frontier.append({
                "run_id": r["run_id"],
                "name": r["name"],
                "metric_value": q,
                "cost": c,
                "cost_key": ckey,
                "independently_scored": bool(r.get("independently_scored")),
            })
    frontier.sort(key=lambda x: x["cost"])
    return frontier


_INTEGRITY_CACHE_LOCK = threading.Lock()
_INTEGRITY_CACHE: Dict[Tuple[str, bool], Tuple[Any, Dict[str, Any]]] = {}


def _stat_sig(path: Path) -> Tuple[bool, int, int]:
    try:
        st = path.stat()
        return (True, int(st.st_size), int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))))
    except OSError:
        return (False, 0, 0)


def _integrity_cache_sig(root: Path, cfg: Dict[str, Any]) -> Any:
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    score_sigs: List[Tuple[str, int, int]] = []
    if runs_dir.is_dir():
        for sp in sorted(runs_dir.glob("*/score.json")):
            ex, sz, mt = _stat_sig(sp)
            if ex:
                score_sigs.append((sp.parent.name, sz, mt))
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
) -> Dict[str, Any]:
    """Stat-cached read-only integrity check avoiding GB-checkpoint re-hashing on SSE ticks."""
    key = (str(root), bool(verify_checkpoints))
    sig = _integrity_cache_sig(root, cfg)
    with _INTEGRITY_CACHE_LOCK:
        hit = _INTEGRITY_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            return dict(hit[1])
    res = verify_chain_readonly(root, cfg, verify_checkpoints=verify_checkpoints)
    with _INTEGRITY_CACHE_LOCK:
        if len(_INTEGRITY_CACHE) > 64:
            _INTEGRITY_CACHE.clear()
        _INTEGRITY_CACHE[key] = (sig, dict(res))
    return res


def collect_dashboard_state(root: Path, *, verify_checkpoints: bool = False) -> Dict[str, Any]:
    """Collect the primary live state snapshot for `GET /api/state` and `GET /api/events`."""
    root = Path(root).resolve()
    cfg = load_config(root)
    pinfo = detect_protection_level(root, cfg)
    tamper = read_tamper(root)
    integrity = _cached_verify_integrity(root, cfg, verify_checkpoints=verify_checkpoints)
    alerts_res = scan_alerts(root, cfg, verify_checkpoints=verify_checkpoints, precomputed_integrity=integrity)
    runs = collect_runs(root, cfg)
    spend = read_remote_spend(root, cfg)

    mcfg = cfg.get("metric") if isinstance(cfg.get("metric"), dict) else {}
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
            st = read_json_safe(cdir / "state.json")
            if not st:
                continue
            ctrs = st.get("counters") if isinstance(st.get("counters"), dict) else {}
            lims = st.get("limits") if isinstance(st.get("limits"), dict) else {}
            usd = float(ctrs.get("usd") or 0.0)
            toks = int(ctrs.get("tokens") or 0)
            gpuh = float(ctrs.get("gpu_s") or 0.0) / 3600.0
            total_usd += usd
            total_tokens += toks
            total_gpu_hours += gpuh
            start_m = st.get("start_mean")
            cur_m = (st.get("baseline") or {}).get("mean")
            gain = None
            if _is_finite_num(start_m) and _is_finite_num(cur_m):
                sign = 1.0 if (st.get("direction") or m_dir) == "maximize" else -1.0
                gain = round(sign * (float(cur_m) - float(start_m)), 6)
                if gain > 0:
                    total_gain += gain
            campaigns.append({
                "name": cdir.name,
                "status": st.get("status") or "unknown",
                "topology": st.get("topology") or "linear",
                "start_mean": start_m,
                "best_mean": cur_m,
                "gain": gain,
                "stall": int(st.get("stall") or 0),
                "runs_used": int(ctrs.get("runs") or 0),
                "usd": round(usd, 4),
                "tokens": toks,
                "gpu_hours": round(gpuh, 4),
                "limits": lims,
                "confirm_status": (st.get("confirm") or {}).get("status"),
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

    return {
        "ok": True,
        "harness_version": VERSION,
        "project_name": root.name,
        "timestamp": _iso(),
        "ts": round(time.time(), 3),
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
        "campaigns": campaigns,
        "alerts": {
            "count": alerts_res["alert_count"],
            "has_critical": alerts_res["has_critical"],
            "has_warning": alerts_res["has_warning"],
            "counts_by_severity": alerts_res["counts_by_severity"],
            "items": alerts_res["alerts"],
        },
    }


def collect_runs_payload(root: Path, *, max_curves: int = 12, curve_points: int = 60) -> Dict[str, Any]:
    """Collect ranked runs, downsampled curves, Pareto frontier, and evaluator-vs-trainer deltas."""
    root = Path(root).resolve()
    cfg = load_config(root)
    mcfg = cfg.get("metric") if isinstance(cfg.get("metric"), dict) else {}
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

    # Attach downsampled metric curves for top + newest runs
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

    return {
        "ok": True,
        "metric": {"name": m_name, "direction": m_dir},
        "total_runs": len(runs),
        "runs": runs,
        "pareto_frontier": pareto,
        "curves": curves,
        "discrepancies": discrepancies,
    }


def collect_lineage_payload(root: Path) -> Dict[str, Any]:
    """Collect campaign search topologies (linear, branch-on-stall, MAP-Elites, UCT tree) + FailureMemory/DEAD_ENDS."""
    root = Path(root).resolve()
    campaigns_out: List[Dict[str, Any]] = []
    loop_root = root / "experiments" / "loop"
    if loop_root.is_dir():
        for cdir in sorted(d for d in loop_root.iterdir() if d.is_dir()):
            st = read_json_safe(cdir / "state.json") or {}
            led = _read_jsonl_safe(cdir / "ledger.jsonl")
            me_data = read_json_safe(cdir / "map_elites.json") or st.get("map_elites")
            uct_data = read_json_safe(cdir / "uct_tree.json") or st.get("uct_tree")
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
                    "label": str(row.get("title") or f"iter {it}")[:60],
                    "status": status,
                    "commit": commit[:10] if isinstance(commit, str) else None,
                    "score": row.get("mean") if row.get("mean") is not None else row.get("score"),
                    "delta": row.get("delta"),
                    "parent": parent_id,
                    "why": str(row.get("why") or "")[:160],
                })
                edges.append({"from": parent_id, "to": nid, "status": status})

            camp_dead_ends = ""
            de_p = cdir / "DEAD_ENDS.md"
            if de_p.is_file():
                try:
                    camp_dead_ends = de_p.read_text(encoding="utf-8", errors="replace")[:8000]
                except OSError:
                    pass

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
    dead_ends_candidates: List[Path] = [root / "DEAD_ENDS.md", root / "experiments" / "DEAD_ENDS.md"]
    if loop_root.is_dir():
        dead_ends_candidates.extend(sorted(loop_root.glob("*/DEAD_ENDS.md")))

    dead_ends_parts: List[str] = []
    dead_ends_files: List[str] = []
    for cand in dead_ends_candidates:
        if not cand.is_file():
            continue
        try:
            txt = cand.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not txt:
            continue
        try:
            rel = cand.relative_to(root).as_posix()
        except ValueError:
            rel = cand.as_posix()
        dead_ends_files.append(rel)
        dead_ends_parts.append(txt if len(dead_ends_candidates) == 1 else f"<!-- {rel} -->\n{txt}")
    dead_ends_md = "\n\n".join(dead_ends_parts)[:12000]

    return {
        "ok": True,
        "campaigns": campaigns_out,
        "failure_memory": fm["failures"],
        "lessons": fm["lessons"],
        "total_failures": fm["total_failures"],
        "total_lessons": fm["total_lessons"],
        "dead_ends_files": dead_ends_files,
        "dead_ends_md": dead_ends_md,
    }


# ------------------------------------------------------------------ Self-Contained Offline HTML Dashboard

_DASHBOARD_TEMPLATE = r"""<!doctype html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
  :root {
    --bg: #0f141c;
    --surface: #171e29;
    --surface2: #1f2937;
    --border: #2e3b4e;
    --text: #e6edf3;
    --muted: #93a4b8;
    --accent: #38bdf8;
    --ok: #22c55e;
    --warn: #f59e0b;
    --crit: #ef4444;
    --info: #60a5fa;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    --sans: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
  }
  [data-theme="light"] {
    --bg: #f4f6f9;
    --surface: #ffffff;
    --surface2: #eef2f6;
    --border: #d0d7de;
    --text: #111827;
    --muted: #4b5563;
    --accent: #0284c7;
    --ok: #15803d;
    --warn: #b45309;
    --crit: #b91c1c;
    --info: #1d4ed8;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: var(--sans); background: var(--bg); color: var(--text); line-height: 1.45; }
  header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; padding: 14px 20px; background: var(--surface); border-bottom: 1px solid var(--border); position: sticky; top: 0; z-index: 10; }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 1.05rem; }
  .pills { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .pill { display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 999px; font-size: 0.78rem; font-weight: 600; border: 1px solid var(--border); background: var(--surface2); }
  .pill.ok { border-color: var(--ok); color: var(--ok); }
  .pill.warn { border-color: var(--warn); color: var(--warn); }
  .pill.crit { border-color: var(--crit); color: var(--crit); }
  .pill.info { border-color: var(--info); color: var(--info); }
  button.btn { background: var(--surface2); color: var(--text); border: 1px solid var(--border); padding: 5px 11px; border-radius: 6px; cursor: pointer; font-size: 0.82rem; font-weight: 600; }
  button.btn:hover { border-color: var(--accent); color: var(--accent); }
  main { max-width: 1440px; margin: 0 auto; padding: 16px 20px 40px; display: grid; gap: 16px; }
  #alert-banner { display: none; border-radius: 8px; padding: 12px 14px; border: 1px solid var(--warn); background: rgba(245,158,11,0.12); }
  #alert-banner.crit { border-color: var(--crit); background: rgba(239,68,68,0.14); }
  .grid-4 { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; }
  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(460px, 1fr)); gap: 16px; }
  .card { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
  .card h2 { margin: 0 0 10px; font-size: 0.96rem; display: flex; justify-content: space-between; align-items: center; color: var(--text); }
  .kpi { font-size: 1.55rem; font-weight: 700; font-family: var(--mono); }
  .muted { color: var(--muted); font-size: 0.82rem; }
  .meter { height: 8px; background: var(--surface2); border-radius: 999px; overflow: hidden; margin-top: 8px; border: 1px solid var(--border); }
  .meter > span { display: block; height: 100%; background: var(--accent); transition: width 0.25s ease; }
  .meter > span.warn { background: var(--warn); }
  .meter > span.crit { background: var(--crit); }
  table { width: 100%; border-collapse: collapse; font-size: 0.84rem; }
  th, td { text-align: left; padding: 7px 8px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.03em; }
  code, pre { font-family: var(--mono); }
  .svg-box { width: 100%; overflow-x: auto; position: relative; }
  .tooltip { position: absolute; pointer-events: none; background: var(--surface2); border: 1px solid var(--accent); padding: 6px 8px; border-radius: 6px; font-size: 0.76rem; font-family: var(--mono); display: none; z-index: 20; white-space: pre; }
  .controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; }
  select, input[type="text"] { background: var(--surface2); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 5px 8px; font-size: 0.82rem; }
  .diff-box { background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 10px; max-height: 360px; overflow: auto; font-family: var(--mono); font-size: 0.78rem; white-space: pre; }
  .diff-add { color: var(--ok); }
  .diff-del { color: var(--crit); }
  .diff-hunk { color: var(--accent); font-weight: 600; }
  .island-grid { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 8px; }
  .island-card { border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; background: var(--surface2); min-width: 170px; }
  .cell-chip { display: inline-block; margin: 3px; padding: 3px 6px; border-radius: 4px; background: var(--surface); border: 1px solid var(--accent); font-family: var(--mono); font-size: 0.74rem; }
  .badge { display: inline-block; padding: 1px 6px; border-radius: 4px; font-size: 0.72rem; font-weight: 600; font-family: var(--mono); border: 1px solid var(--border); }
  .badge.keep, .badge.ok, .badge.improve { color: var(--ok); border-color: var(--ok); }
  .badge.debug, .badge.warn { color: var(--warn); border-color: var(--warn); }
  .badge.crash, .badge.pruned, .badge.crit, .badge.failed { color: var(--crit); border-color: var(--crit); }
  .badge.draft, .badge.info { color: var(--info); border-color: var(--info); }
  .dead-list { max-height: 280px; overflow: auto; display: grid; gap: 8px; }
  .dead-item { background: var(--surface2); border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px; font-size: 0.82rem; }
  .vis-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 14px; margin-top: 8px; }
  .vis-col { background: var(--surface2); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; display: grid; gap: 10px; align-content: start; }
  .vis-card { background: var(--bg); border: 1px solid var(--border); border-radius: 6px; padding: 8px; display: grid; gap: 6px; }
  .vis-img { max-width: 100%; max-height: 280px; object-fit: contain; border-radius: 4px; background: var(--surface); display: block; margin: 0 auto; }
  .vis-meta { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 6px; font-size: 0.76rem; font-family: var(--mono); color: var(--muted); }
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>nn-training-harness</span>
    <span class="muted" id="hdr-project">__PROJECT__</span>
  </div>
  <div class="pills">
    <span class="pill" id="pill-protection">Protection L?</span>
    <span class="pill" id="pill-integrity">Chain: ...</span>
    <span class="pill info" id="pill-live">__MODE_LABEL__</span>
    <button class="btn" id="btn-theme" type="button">Theme</button>
  </div>
</header>

<main>
  <section id="alert-banner" aria-live="polite"></section>

  <section class="grid-4">
    <div class="card">
      <h2><span>Best Verified Metric</span><span class="muted" id="kpi-metric-name"></span></h2>
      <div class="kpi" id="kpi-best">-</div>
      <div class="muted" id="kpi-best-sub">No scored runs yet</div>
    </div>
    <div class="card">
      <h2><span>Runs &amp; Independent Eval</span></h2>
      <div class="kpi" id="kpi-runs">0</div>
      <div class="muted" id="kpi-runs-sub">0 independently scored</div>
    </div>
    <div class="card">
      <h2><span>Spend &amp; Cap Gauge</span><span class="muted" id="kpi-cap-pct"></span></h2>
      <div class="kpi" id="kpi-spend">$0.00</div>
      <div class="meter"><span id="spend-bar" style="width:0%"></span></div>
      <div class="muted" id="kpi-spend-sub">Remote + campaign spend</div>
    </div>
    <div class="card">
      <h2><span>Compute &amp; ROI</span></h2>
      <div class="kpi" id="kpi-roi">-</div>
      <div class="muted" id="kpi-roi-sub">0 GPU-h | 0 tokens</div>
    </div>
    <div class="card" id="card-cache-pacing">
      <h2><span>Prompt Cache Pacing</span><span class="muted" id="kpi-cache-ttl">idle</span></h2>
      <div class="kpi" id="kpi-cache-hit">-</div>
      <div class="meter"><span id="cache-hit-bar" style="width:0%"></span></div>
      <div class="muted" id="kpi-cache-sub">No cache pacing telemetry yet</div>
    </div>
  </section>

  <section class="grid-2">
    <div class="card">
      <h2>
        <span>Live Training Curves (Inline SVG)</span>
        <select id="curve-metric-select" aria-label="Select curve metric"></select>
      </h2>
      <div class="svg-box" id="curve-box">
        <div class="tooltip" id="curve-tip"></div>
        <svg id="curve-svg" viewBox="0 0 640 280" width="100%" height="280" role="img" aria-label="Training curves chart"></svg>
      </div>
      <div class="muted" id="curve-legend"></div>
    </div>

    <div class="card">
      <h2>
        <span>Search Lineage / MAP-Elites / UCT Tree</span>
        <span class="muted" id="lineage-meta"></span>
      </h2>
      <div class="svg-box">
        <svg id="lineage-svg" viewBox="0 0 640 240" width="100%" height="240" role="img" aria-label="Search lineage graph"></svg>
      </div>
      <div id="lineage-extra"></div>
    </div>
  </section>

  <section class="card">
    <h2>
      <span>Ranked Runs &amp; Pareto Frontier</span>
      <span class="muted" id="runs-meta"></span>
    </h2>
    <div style="overflow-x:auto">
      <table>
        <thead>
          <tr>
            <th>Run ID</th><th>Name</th><th>State</th><th>Seed</th>
            <th>Metric</th><th>Source</th><th>Trainer Delta</th>
            <th>Constraints</th><th>Duration</th><th>Pareto</th><th>Diff</th>
          </tr>
        </thead>
        <tbody id="runs-tbody"></tbody>
      </table>
    </div>
  </section>

  <section class="grid-2">
    <div class="card">
      <h2><span>Diff Viewer (Sealed-Path Safe)</span></h2>
      <div class="controls">
        <label class="muted" for="diff-a">A:</label>
        <select id="diff-a"></select>
        <label class="muted" for="diff-b">B:</label>
        <select id="diff-b"></select>
        <button class="btn" id="btn-diff" type="button">Compare</button>
      </div>
      <div class="muted" id="diff-stat">Select two runs to compare diffs.</div>
      <div class="diff-box" id="diff-output"></div>
    </div>

    <div class="card">
      <h2><span>FailureMemory &amp; DEAD_ENDS</span><span class="muted" id="dead-meta"></span></h2>
      <div class="dead-list" id="dead-list"></div>
    </div>
  </section>

  <section class="card" id="visual-compare-panel">
    <h2>
      <span>Visual Acceptance (Before vs. After)</span>
      <span class="muted" id="vis-meta">No registered visual artifacts yet</span>
    </h2>
    <div class="controls">
      <label class="muted" for="vis-before">Before:</label>
      <select id="vis-before"></select>
      <label class="muted" for="vis-after">After:</label>
      <select id="vis-after"></select>
      <span class="muted" id="vis-delta"></span>
    </div>
    <div class="vis-grid">
      <div class="vis-col" id="vis-col-before"></div>
      <div class="vis-col" id="vis-col-after"></div>
    </div>
  </section>

  <section class="card" id="human-controls-drawer" style="display:none">
    <h2>
      <span>Human Controls (Interactive Local Session)</span>
      <span class="pill warn" id="ctrl-lock-pill">Locked</span>
    </h2>
    <div id="ctrl-unlock-row" class="controls">
      <label class="muted" for="ctrl-token-input">Terminal Bearer Token:</label>
      <input id="ctrl-token-input" type="password" placeholder="Paste token from terminal stdout" autocomplete="off" style="min-width:280px">
      <button class="btn" id="btn-ctrl-unlock" type="button">Unlock Controls</button>
    </div>
    <div id="ctrl-panel" style="display:none">
      <div class="controls">
        <label class="muted" for="ctrl-campaign">Campaign:</label>
        <input id="ctrl-campaign" type="text" placeholder="campaign-name" style="min-width:180px">
        <button class="btn" id="btn-ctrl-pause" type="button">Pause</button>
        <button class="btn" id="btn-ctrl-resume" type="button">Resume</button>
        <button class="btn" id="btn-ctrl-stop" type="button">Stop</button>
        <button class="btn" id="btn-ctrl-lock" type="button">Lock</button>
      </div>
      <div class="controls">
        <input id="ctrl-hint-text" type="text" placeholder="Inject human guidance hint for next iteration" style="min-width:340px">
        <button class="btn" id="btn-ctrl-hint" type="button">Inject Hint</button>
      </div>
      <div class="controls">
        <input id="ctrl-pin-commit" type="text" placeholder="Candidate commit SHA to pin" style="min-width:260px">
        <button class="btn" id="btn-ctrl-pin" type="button">Pin Candidate</button>
      </div>
    </div>
    <div class="muted" id="ctrl-status">Paste the CSPRNG bearer token printed in your terminal to unlock human controls (stored in sessionStorage only).</div>
  </section>
</main>

<script>
(function() {
  "use strict";
  const STATIC_SNAPSHOT = __STATIC_SNAPSHOT__;
  const INTERACTIVE_ENABLED = __INTERACTIVE_ENABLED__;
  const COLORS = ["#38bdf8", "#22c55e", "#f59e0b", "#a78bfa", "#f472b6", "#2dd4bf", "#fb7185", "#facc15"];

  let curState = STATIC_SNAPSHOT ? STATIC_SNAPSHOT.state : null;
  let curRuns = STATIC_SNAPSHOT ? STATIC_SNAPSHOT.runs : null;
  let curLineage = STATIC_SNAPSHOT ? STATIC_SNAPSHOT.lineage : null;

  const $ = (id) => document.getElementById(id);

  // Theme toggle
  const btnTheme = $("btn-theme");
  btnTheme.addEventListener("click", () => {
    const htmlEl = document.documentElement;
    const next = htmlEl.getAttribute("data-theme") === "dark" ? "light" : "dark";
    htmlEl.setAttribute("data-theme", next);
  });

  function clearEl(el) {
    while (el.firstChild) el.removeChild(el.firstChild);
  }

  function svgEl(tag, attrs) {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        el.setAttribute(k, String(v));
      }
    }
    return el;
  }

  function fmtNum(v, digits) {
    if (typeof v !== "number" || !Number.isFinite(v)) return "-";
    return Number(v.toPrecision(digits || 5)).toString();
  }

  function renderState(st) {
    if (!st) return;
    curState = st;
    $("hdr-project").textContent = st.project_name + " (v" + st.harness_version + ")";

    // Protection pill
    const p = st.protection || {};
    const pPill = $("pill-protection");
    pPill.textContent = "Protection L" + (p.level != null ? p.level : 0) + "/4 [" + (p.platform || "") + "]" + (p.tampered ? " TAMPERED" : "");
    pPill.className = "pill " + (p.tampered ? "crit" : (p.level >= 2 ? "ok" : "warn"));

    // Integrity pill
    const ig = st.integrity || {};
    const iPill = $("pill-integrity");
    const tip = ig.chain_tip ? ig.chain_tip.slice(0, 12) : "none";
    iPill.textContent = "Chain: " + (ig.ok ? "PASS" : "FAIL") + " (" + tip + ")";
    iPill.className = "pill " + (ig.ok && !ig.tampered ? "ok" : "crit");

    // Alerts banner
    const al = (st.alerts && st.alerts.items) ? st.alerts.items : [];
    const banner = $("alert-banner");
    clearEl(banner);
    if (al.length > 0) {
      banner.style.display = "block";
      banner.className = st.alerts.has_critical ? "crit" : "";
      const head = document.createElement("div");
      head.style.fontWeight = "700";
      head.style.marginBottom = "6px";
      head.textContent = "Active Alerts (" + al.length + ")";
      banner.appendChild(head);
      for (const item of al.slice(0, 8)) {
        const row = document.createElement("div");
        row.style.fontSize = "0.84rem";
        const b = document.createElement("span");
        b.className = "badge " + (item.severity === "critical" ? "crit" : (item.severity === "warning" ? "warn" : "info"));
        b.textContent = "[" + String(item.severity || "warn").toUpperCase() + "] " + String(item.code || "ALERT");
        row.appendChild(b);
        const msg = document.createTextNode(" " + String(item.message || ""));
        row.appendChild(msg);
        banner.appendChild(row);
      }
    } else {
      banner.style.display = "none";
    }

    // KPIs
    const met = st.metric || {};
    $("kpi-metric-name").textContent = (met.name || "metric") + " (" + (met.direction || "minimize") + ")";
    const br = st.summary && st.summary.best_run;
    $("kpi-best").textContent = br ? fmtNum(br.metric_value, 6) : "-";
    $("kpi-best-sub").textContent = br ? (br.run_id + " [" + (br.metric_source || "?") + "]") : "No scored runs yet";

    const sum = st.summary || {};
    $("kpi-runs").textContent = String(sum.total_runs || 0);
    $("kpi-runs-sub").textContent = String(sum.independently_scored || 0) + " independently scored";

    const roi = st.roi || {};
    $("kpi-spend").textContent = "$" + Number(roi.total_usd || 0).toFixed(2);
    const bar = $("spend-bar");
    const cap = roi.remote_cap_usd;
    if (cap && cap > 0) {
      const pct = Math.min(100, Math.round(((roi.remote_committed_usd || 0) / cap) * 100));
      $("kpi-cap-pct").textContent = pct + "% of $" + cap.toFixed(2);
      bar.style.width = pct + "%";
      bar.className = pct >= 100 ? "crit" : (pct >= 80 ? "warn" : "");
      $("kpi-spend-sub").textContent = "Remote $" + Number(roi.remote_committed_usd || 0).toFixed(2) + " / $" + cap.toFixed(2);
    } else {
      $("kpi-cap-pct").textContent = "no cap";
      bar.style.width = "0%";
      bar.className = "";
      $("kpi-spend-sub").textContent = "Remote cap not configured";
    }

    $("kpi-roi").textContent = roi.gain_per_usd != null ? (fmtNum(roi.gain_per_usd, 4) + " / $") : (roi.verified_gain ? ("+" + fmtNum(roi.verified_gain, 4)) : "-");
    $("kpi-roi-sub").textContent = Number(roi.total_gpu_hours || 0).toFixed(2) + " GPU-h | " + String(roi.total_tokens || 0) + " tokens";

    // Prompt Cache Pacing gauge
    const cp = st.cache_pacing || null;
    const cBar = $("cache-hit-bar");
    if (cp && Number(cp.total_turns || 0) > 0) {
      const hitPct = Math.round(Number(cp.overall_cache_hit_ratio || 0) * 1000) / 10;
      const breaches = Number(cp.ttl_breaches || 0);
      $("kpi-cache-hit").textContent = hitPct.toFixed(1) + "%";
      $("kpi-cache-ttl").textContent = breaches + " TTL breach(es)";
      cBar.style.width = Math.min(100, Math.max(0, Math.round(hitPct))) + "%";
      cBar.className = (breaches > 0 || hitPct < 60) ? "crit" : (hitPct < 80 ? "warn" : "");
      $("kpi-cache-sub").textContent = "Saved $" + Number(cp.total_saved_usd || 0).toFixed(4) + " | Penalty $" + Number(cp.total_miss_penalty_usd || 0).toFixed(4);
    } else {
      $("kpi-cache-hit").textContent = "-";
      $("kpi-cache-ttl").textContent = "idle";
      cBar.style.width = "0%";
      cBar.className = "";
      $("kpi-cache-sub").textContent = "No cache pacing telemetry yet";
    }
  }

  function renderCurves(runsPayload) {
    const svg = $("curve-svg");
    const legend = $("curve-legend");
    const sel = $("curve-metric-select");
    clearEl(svg);
    clearEl(legend);
    if (!runsPayload || !runsPayload.curves) return;

    const curves = runsPayload.curves;
    const allKeys = new Set();
    for (const seriesMap of Object.values(curves)) {
      for (const k of Object.keys(seriesMap || {})) allKeys.add(k);
    }
    const keys = Array.from(allKeys).sort();
    const prevSel = sel.value;
    clearEl(sel);
    for (const k of keys) {
      const opt = document.createElement("option");
      opt.value = k;
      opt.textContent = k;
      sel.appendChild(opt);
    }
    if (keys.length === 0) {
      const txt = svgEl("text", {x: 320, y: 140, "text-anchor": "middle", fill: "#93a4b8", "font-size": 13});
      txt.textContent = "No metrics.jsonl series recorded yet";
      svg.appendChild(txt);
      return;
    }
    const preferred = (curState && curState.metric && curState.metric.name) || "";
    const activeKey = keys.includes(prevSel) ? prevSel : (keys.includes(preferred) ? preferred : keys[0]);
    sel.value = activeKey;

    const plotted = [];
    for (const [rid, smap] of Object.entries(curves)) {
      if (smap && smap[activeKey] && smap[activeKey].points && smap[activeKey].points.length > 0) {
        plotted.push({run_id: rid, pts: smap[activeKey].points});
      }
    }
    if (plotted.length === 0) return;

    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    for (const item of plotted) {
      for (const [x, y] of item.pts) {
        if (x < minX) minX = x;
        if (x > maxX) maxX = x;
        if (y < minY) minY = y;
        if (y > maxY) maxY = y;
      }
    }
    if (maxX === minX) maxX = minX + 1;
    if (maxY === minY) { maxY = minY + 1; minY = minY - 1; }
    const padL = 54, padR = 18, padT = 16, padB = 30, W = 640, H = 280;
    const sx = (x) => padL + ((x - minX) / (maxX - minX)) * (W - padL - padR);
    const sy = (y) => H - padB - ((y - minY) / (maxY - minY)) * (H - padT - padB);

    // Axes & gridlines
    for (let i = 0; i <= 4; i++) {
      const gy = padT + (i / 4) * (H - padT - padB);
      const val = maxY - (i / 4) * (maxY - minY);
      svg.appendChild(svgEl("line", {x1: padL, y1: gy, x2: W - padR, y2: gy, stroke: "#2e3b4e", "stroke-dasharray": "3,3"}));
      const lbl = svgEl("text", {x: padL - 6, y: gy + 4, "text-anchor": "end", fill: "#93a4b8", "font-size": 10});
      lbl.textContent = fmtNum(val, 4);
      svg.appendChild(lbl);
    }
    svg.appendChild(svgEl("line", {x1: padL, y1: H - padB, x2: W - padR, y2: H - padB, stroke: "#475569"}));
    svg.appendChild(svgEl("line", {x1: padL, y1: padT, x2: padL, y2: H - padB, stroke: "#475569"}));

    const tip = $("curve-tip");
    plotted.forEach((item, idx) => {
      const col = COLORS[idx % COLORS.length];
      const polyPts = item.pts.map(([x, y]) => sx(x).toFixed(1) + "," + sy(y).toFixed(1)).join(" ");
      svg.appendChild(svgEl("polyline", {fill: "none", stroke: col, "stroke-width": 2, points: polyPts}));
      const last = item.pts[item.pts.length - 1];
      const dot = svgEl("circle", {cx: sx(last[0]).toFixed(1), cy: sy(last[1]).toFixed(1), r: 4, fill: col});
      dot.addEventListener("mouseenter", () => {
        tip.style.display = "block";
        tip.textContent = item.run_id + "\n" + activeKey + " = " + fmtNum(last[1], 6) + " @ step " + last[0];
        tip.style.left = Math.min(440, sx(last[0]) + 10) + "px";
        tip.style.top = Math.max(8, sy(last[1]) - 18) + "px";
      });
      dot.addEventListener("mouseleave", () => { tip.style.display = "none"; });
      svg.appendChild(dot);

      const chip = document.createElement("span");
      chip.style.marginRight = "12px";
      chip.style.color = col;
      chip.textContent = "● " + item.run_id + " (" + fmtNum(last[1], 5) + ")";
      legend.appendChild(chip);
    });
  }

  $("curve-metric-select").addEventListener("change", () => renderCurves(curRuns));

  function renderRunsTable(runsPayload) {
    if (!runsPayload) return;
    curRuns = runsPayload;
    const runs = runsPayload.runs || [];
    $("runs-meta").textContent = runs.length + " run(s) | " + (runsPayload.pareto_frontier || []).length + " Pareto";
    const tbody = $("runs-tbody");
    clearEl(tbody);

    const selA = $("diff-a"), selB = $("diff-b");
    const prevA = selA.value, prevB = selB.value;
    clearEl(selA); clearEl(selB);

    for (const r of runs) {
      const optA = document.createElement("option"); optA.value = r.run_id; optA.textContent = r.run_id;
      const optB = document.createElement("option"); optB.value = r.run_id; optB.textContent = r.run_id;
      selA.appendChild(optA); selB.appendChild(optB);

      const tr = document.createElement("tr");
      const cells = [
        r.run_id,
        r.name || "-",
        r.state || "-",
        r.seed != null ? String(r.seed) : "-",
        r.metric_value != null ? fmtNum(r.metric_value, 6) : "-",
        r.metric_source || "-",
        r.discrepancy != null ? fmtNum(r.discrepancy, 4) : "-",
        r.constraints_ok === false ? "FAIL" : (r.constraints_ok === true ? "PASS" : "-"),
        r.duration_s != null ? (fmtNum(r.duration_s, 4) + "s") : "-",
        r.pareto ? "YES" : "-",
      ];
      cells.forEach((txt, i) => {
        const td = document.createElement("td");
        if (i === 0) {
          const code = document.createElement("code");
          code.textContent = txt;
          td.appendChild(code);
        } else if (i === 7 && txt !== "-") {
          const b = document.createElement("span");
          b.className = "badge " + (txt === "PASS" ? "ok" : "crit");
          b.textContent = txt;
          td.appendChild(b);
        } else {
          td.textContent = txt;
        }
        tr.appendChild(td);
      });
      const tdAct = document.createElement("td");
      const bA = document.createElement("button");
      bA.className = "btn"; bA.type = "button"; bA.textContent = "A";
      bA.addEventListener("click", () => { selA.value = r.run_id; });
      const bB = document.createElement("button");
      bB.className = "btn"; bB.type = "button"; bB.textContent = "B";
      bB.style.marginLeft = "4px";
      bB.addEventListener("click", () => { selB.value = r.run_id; loadDiff(); });
      tdAct.appendChild(bA); tdAct.appendChild(bB);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    }
    if (runs.length >= 2) {
      selA.value = prevA || runs[runs.length - 1].run_id;
      selB.value = prevB || runs[0].run_id;
    }
    renderCurves(runsPayload);
    renderVisualCompare(runsPayload);
  }

  function artifactSrcUrl(runId, filename) {
    const key = String(runId) + "/" + String(filename);
    if (STATIC_SNAPSHOT && STATIC_SNAPSHOT.static_artifacts && typeof STATIC_SNAPSHOT.static_artifacts[key] === "string") {
      const uri = STATIC_SNAPSHOT.static_artifacts[key];
      if (uri.startsWith("data:image/")) return uri;
      return "";
    }
    if (STATIC_SNAPSHOT) return "";
    const encodedRel = String(filename).split("/").map(encodeURIComponent).join("/");
    return "/api/artifact/" + encodeURIComponent(String(runId)) + "/" + encodedRel;
  }

  function renderVisualColumn(colEl, label, run) {
    clearEl(colEl);
    const hdr = document.createElement("div");
    hdr.style.display = "flex";
    hdr.style.justifyContent = "space-between";
    hdr.style.alignItems = "center";
    const strong = document.createElement("strong");
    strong.textContent = label + ": " + (run ? run.run_id : "-");
    hdr.appendChild(strong);
    const sc = document.createElement("span");
    sc.className = "badge " + (run && run.independently_scored ? "ok" : "info");
    sc.textContent = (run && run.metric_value != null) ? ("score " + fmtNum(run.metric_value, 6)) : "unscored";
    hdr.appendChild(sc);
    colEl.appendChild(hdr);

    const arts = (run && Array.isArray(run.visual_artifacts)) ? run.visual_artifacts : [];
    if (arts.length === 0) {
      const empty = document.createElement("div");
      empty.className = "muted";
      empty.textContent = "No registered visual artifacts for this run.";
      colEl.appendChild(empty);
      return;
    }
    for (const art of arts) {
      const card = document.createElement("div");
      card.className = "vis-card";
      const src = artifactSrcUrl(run.run_id, art.filename);
      if (src) {
        const img = document.createElement("img");
        img.className = "vis-img";
        img.src = src;
        img.alt = String(run.run_id) + " / " + String(art.filename);
        img.loading = "lazy";
        card.appendChild(img);
      } else {
        const na = document.createElement("div");
        na.className = "muted";
        na.textContent = "Artifact preview unavailable in static export (exceeded inline size cap).";
        card.appendChild(na);
      }
      const meta = document.createElement("div");
      meta.className = "vis-meta";
      const fn = document.createElement("span");
      fn.textContent = String(art.filename || "");
      const info = document.createElement("span");
      const shaShort = art.sha256 ? String(art.sha256).slice(0, 12) : "n/a";
      const bytesTxt = (art.size_bytes != null) ? (String(art.size_bytes) + " B") : "";
      info.textContent = String(art.mime || "") + " | " + bytesTxt + " | sha256:" + shaShort;
      meta.appendChild(fn);
      meta.appendChild(info);
      card.appendChild(meta);
      colEl.appendChild(card);
    }
  }

  function renderVisualCompare(runsPayload) {
    const selB = $("vis-before");
    const selA = $("vis-after");
    const meta = $("vis-meta");
    const deltaEl = $("vis-delta");
    const colB = $("vis-col-before");
    const colA = $("vis-col-after");
    if (!selB || !selA) return;
    const allRuns = (runsPayload && Array.isArray(runsPayload.runs)) ? runsPayload.runs : [];
    const visRuns = allRuns.filter((r) => Array.isArray(r.visual_artifacts) && r.visual_artifacts.length > 0);
    const prevB = selB.value, prevA = selA.value;
    clearEl(selB); clearEl(selA);
    if (visRuns.length === 0) {
      meta.textContent = "No registered visual artifacts yet";
      deltaEl.textContent = "";
      renderVisualColumn(colB, "Before", null);
      renderVisualColumn(colA, "After", null);
      return;
    }
    meta.textContent = visRuns.length + " run(s) with verified visual artifacts";
    for (const r of visRuns) {
      const o1 = document.createElement("option");
      o1.value = r.run_id;
      o1.textContent = r.run_id + " (" + r.visual_artifacts.length + ")";
      const o2 = document.createElement("option");
      o2.value = r.run_id;
      o2.textContent = r.run_id + " (" + r.visual_artifacts.length + ")";
      selB.appendChild(o1);
      selA.appendChild(o2);
    }
    const ids = visRuns.map((r) => r.run_id);
    selB.value = ids.includes(prevB) ? prevB : visRuns[visRuns.length - 1].run_id;
    selA.value = ids.includes(prevA) ? prevA : visRuns[0].run_id;

    const byId = {};
    for (const r of visRuns) byId[r.run_id] = r;
    const beforeRun = byId[selB.value] || visRuns[visRuns.length - 1];
    const afterRun = byId[selA.value] || visRuns[0];
    renderVisualColumn(colB, "Before", beforeRun);
    renderVisualColumn(colA, "After", afterRun);
    if (beforeRun && afterRun && typeof beforeRun.metric_value === "number" && typeof afterRun.metric_value === "number") {
      const d = afterRun.metric_value - beforeRun.metric_value;
      deltaEl.textContent = "Verified metric delta (After - Before): " + (d >= 0 ? "+" : "") + fmtNum(d, 5);
    } else {
      deltaEl.textContent = "";
    }
  }
  $("vis-before").addEventListener("change", () => renderVisualCompare(curRuns));
  $("vis-after").addEventListener("change", () => renderVisualCompare(curRuns));

  function renderLineage(lin) {
    if (!lin) return;
    curLineage = lin;
    const svg = $("lineage-svg");
    const extra = $("lineage-extra");
    clearEl(svg); clearEl(extra);

    const camps = lin.campaigns || [];
    if (camps.length === 0) {
      $("lineage-meta").textContent = "no campaigns yet";
      const t = svgEl("text", {x: 320, y: 120, "text-anchor": "middle", fill: "#93a4b8", "font-size": 13});
      t.textContent = "Run an nnloop campaign to view linear / MAP-Elites / UCT lineage";
      svg.appendChild(t);
    } else {
      const c = camps[0];
      $("lineage-meta").textContent = c.name + " [" + c.topology + "]";
      // Render UCT tree if present, else linear/branch DAG
      const uctNodes = (c.uct_tree && Array.isArray(c.uct_tree.nodes)) ? c.uct_tree.nodes : null;
      const nodes = uctNodes || (c.nodes || []);
      const pos = {};
      const cols = Math.max(1, nodes.length);
      nodes.forEach((n, idx) => {
        const nid = n.id || ("n" + idx);
        const x = 40 + (idx / Math.max(1, cols - 1)) * 560;
        const depth = (n.depth != null) ? n.depth : (n.status === "keep" || n.status === "baseline" ? 0 : 1);
        const y = 60 + Math.min(3, depth) * 52 + ((idx % 2) * 14);
        pos[nid] = {x, y, n};
      });
      // Edges
      nodes.forEach((n, idx) => {
        const nid = n.id || ("n" + idx);
        const pid = n.parent_id || n.parent;
        if (pid && pos[pid] && pos[nid]) {
          svg.appendChild(svgEl("line", {
            x1: pos[pid].x, y1: pos[pid].y, x2: pos[nid].x, y2: pos[nid].y,
            stroke: "#475569", "stroke-width": 1.6
          }));
        }
      });
      // Nodes
      Object.values(pos).forEach(({x, y, n}) => {
        const st = String(n.state || n.status || "draft");
        const fill = (st === "keep" || st === "improve" || st === "baseline") ? "#22c55e"
          : (st === "debug" ? "#f59e0b" : ((st === "crash" || st === "pruned") ? "#ef4444" : "#38bdf8"));
        svg.appendChild(svgEl("circle", {cx: x, cy: y, r: 9, fill: fill, stroke: "#0f141c", "stroke-width": 2}));
        const lbl = svgEl("text", {x: x, y: y - 14, "text-anchor": "middle", fill: "#e6edf3", "font-size": 10});
        lbl.textContent = String(n.label || n.id || st).slice(0, 14);
        svg.appendChild(lbl);
      });

      // Render MAP-Elites islands heatmap if present
      if (c.map_elites && Array.isArray(c.map_elites.islands)) {
        const grid = document.createElement("div");
        grid.className = "island-grid";
        c.map_elites.islands.forEach((island, idx) => {
          const ic = document.createElement("div");
          ic.className = "island-card";
          const h = document.createElement("div");
          h.style.fontWeight = "700"; h.style.fontSize = "0.8rem";
          h.textContent = "Island " + idx + " (" + island.length + " elites)";
          ic.appendChild(h);
          island.forEach((el) => {
            const chip = document.createElement("span");
            chip.className = "cell-chip";
            chip.textContent = "[" + (el.cell || []).join(",") + "] " + fmtNum(el.score, 4);
            ic.appendChild(chip);
          });
          grid.appendChild(ic);
        });
        extra.appendChild(grid);
      }
    }

    // FailureMemory & DEAD_ENDS
    const fm = lin.failure_memory || [];
    const ls = lin.lessons || [];
    $("dead-meta").textContent = fm.length + " dead end(s), " + ls.length + " lesson(s)";
    const dl = $("dead-list");
    clearEl(dl);
    if (fm.length === 0 && ls.length === 0) {
      const empty = document.createElement("div");
      empty.className = "muted";
      empty.textContent = "No negative results or lessons recorded yet.";
      dl.appendChild(empty);
    } else {
      fm.forEach((row) => {
        const div = document.createElement("div");
        div.className = "dead-item";
        const b = document.createElement("strong");
        b.textContent = String(row.failed_change || "dead end");
        div.appendChild(b);
        const p = document.createElement("div");
        p.className = "muted";
        p.textContent = String(row.evidence || "") + (row.condition ? (" | regime: " + row.condition) : "");
        div.appendChild(p);
        dl.appendChild(div);
      });
      ls.forEach((row) => {
        const div = document.createElement("div");
        div.className = "dead-item";
        const b = document.createElement("span");
        b.className = "badge info";
        b.textContent = "LESSON (" + String(row.failure_class || "rule") + ")";
        div.appendChild(b);
        div.appendChild(document.createTextNode(" " + String(row.rule || "")));
        dl.appendChild(div);
      });
    }
  }

  async function loadDiff() {
    const out = $("diff-output");
    const stat = $("diff-stat");
    clearEl(out);
    if (STATIC_SNAPSHOT) {
      stat.textContent = "Diff viewer requires live `nn ui` server (disabled in static offline export).";
      return;
    }
    const a = $("diff-a").value;
    const b = $("diff-b").value;
    if (!a || !b) return;
    try {
      const resp = await fetch("/api/diff?a=" + encodeURIComponent(a) + "&b=" + encodeURIComponent(b));
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        stat.textContent = "Error: " + String(data.error || resp.statusText);
        return;
      }
      stat.textContent = String(data.diffstat || "(no changes)");
      const lines = String(data.patch || "").split("\n");
      for (const ln of lines) {
        const div = document.createElement("div");
        if (ln.startsWith("+") && !ln.startsWith("+++")) div.className = "diff-add";
        else if (ln.startsWith("-") && !ln.startsWith("---")) div.className = "diff-del";
        else if (ln.startsWith("@@")) div.className = "diff-hunk";
        div.textContent = ln;
        out.appendChild(div);
      }
    } catch (err) {
      stat.textContent = "Diff fetch failed: " + String(err);
    }
  }
  $("btn-diff").addEventListener("click", loadDiff);

  async function refreshAll() {
    try {
      const [sR, rR, lR] = await Promise.all([fetch("/api/state"), fetch("/api/runs"), fetch("/api/lineage")]);
      if (sR.ok) renderState(await sR.json());
      if (rR.ok) renderRunsTable(await rR.json());
      if (lR.ok) renderLineage(await lR.json());
    } catch (_) {}
  }

  if (STATIC_SNAPSHOT) {
    renderState(STATIC_SNAPSHOT.state);
    renderRunsTable(STATIC_SNAPSHOT.runs);
    renderLineage(STATIC_SNAPSHOT.lineage);
  } else {
    refreshAll();
    if (typeof EventSource !== "undefined") {
      const es = new EventSource("/api/events");
      es.addEventListener("state", (ev) => {
        try {
          const st = JSON.parse(ev.data);
          renderState(st);
          $("pill-live").textContent = "SSE Live";
          $("pill-live").className = "pill ok";
        } catch (_) {}
      });
      es.onerror = () => {
        $("pill-live").textContent = "SSE Reconnecting";
        $("pill-live").className = "pill warn";
      };
    }
    if (INTERACTIVE_ENABLED) {
      const drawer = $("human-controls-drawer");
      const lockPill = $("ctrl-lock-pill");
      const unlockRow = $("ctrl-unlock-row");
      const panel = $("ctrl-panel");
      const statusEl = $("ctrl-status");
      const TOKEN_KEY = "nn_ui_control_token";
      drawer.style.display = "block";

      function syncLockUi() {
        const tok = window.sessionStorage.getItem(TOKEN_KEY) || "";
        const unlocked = tok.length > 0;
        unlockRow.style.display = unlocked ? "none" : "flex";
        panel.style.display = unlocked ? "block" : "none";
        lockPill.textContent = unlocked ? "Unlocked (sessionStorage)" : "Locked";
        lockPill.className = "pill " + (unlocked ? "ok" : "warn");
      }

      $("btn-ctrl-unlock").addEventListener("click", () => {
        const val = ($("ctrl-token-input").value || "").trim();
        if (!val) {
          statusEl.textContent = "Enter the terminal bearer token first.";
          return;
        }
        window.sessionStorage.setItem(TOKEN_KEY, val);
        $("ctrl-token-input").value = "";
        statusEl.textContent = "Controls unlocked for this browser tab.";
        syncLockUi();
      });

      $("btn-ctrl-lock").addEventListener("click", () => {
        window.sessionStorage.removeItem(TOKEN_KEY);
        statusEl.textContent = "Controls locked and token cleared from sessionStorage.";
        syncLockUi();
      });

      async function sendControl(payload) {
        const tok = window.sessionStorage.getItem(TOKEN_KEY) || "";
        if (!tok) {
          statusEl.textContent = "Unlock controls with your terminal bearer token first.";
          return;
        }
        const camp = ($("ctrl-campaign").value || "").trim() || ((curState && curState.campaigns && curState.campaigns[0] && curState.campaigns[0].name) || "");
        if (!camp) {
          statusEl.textContent = "Specify a campaign name first.";
          return;
        }
        try {
          const resp = await fetch("/api/control", {
            method: "POST",
            headers: {"Content-Type": "application/json", "Authorization": "Bearer " + tok},
            body: JSON.stringify(Object.assign({campaign: camp}, payload)),
          });
          const data = await resp.json();
          if (!resp.ok || !data.ok) {
            statusEl.textContent = "Control rejected (" + resp.status + "): " + String(data.error || resp.statusText);
            if (resp.status === 401) {
              window.sessionStorage.removeItem(TOKEN_KEY);
              syncLockUi();
            }
            return;
          }
          statusEl.textContent = "OK: " + String(data.action) + " applied to campaign '" + String(data.campaign) + "'.";
        } catch (err) {
          statusEl.textContent = "Control request failed: " + String(err);
        }
      }

      $("btn-ctrl-pause").addEventListener("click", () => sendControl({action: "pause"}));
      $("btn-ctrl-resume").addEventListener("click", () => sendControl({action: "resume"}));
      $("btn-ctrl-stop").addEventListener("click", () => sendControl({action: "stop"}));
      $("btn-ctrl-hint").addEventListener("click", () => {
        const txt = ($("ctrl-hint-text").value || "").trim();
        sendControl({action: "inject_hint", text: txt});
      });
      $("btn-ctrl-pin").addEventListener("click", () => {
        const sha = ($("ctrl-pin-commit").value || "").trim();
        sendControl({action: "pin_candidate", commit: sha});
      });
      syncLockUi();
    }
  }
})();
</script>
</body>
</html>
"""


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
    return (
        _DASHBOARD_TEMPLATE
        .replace("__TITLE__", title)
        .replace("__PROJECT__", proj_lbl)
        .replace("__MODE_LABEL__", mode_lbl)
        .replace("__STATIC_SNAPSHOT__", snap_js)
        .replace("__INTERACTIVE_ENABLED__", inter_js)
    )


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
    rdir = (runs_dir / run_id).resolve()
    if rdir.parent != runs_dir:
        return HTTPStatus.BAD_REQUEST, None, None, f"Run directory escapes runs_dir: {run_id!r}"
    if not rdir.is_dir():
        return HTTPStatus.NOT_FOUND, None, None, f"Run not found: {run_id!r}"

    score_data = read_json_safe(rdir / "score.json")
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


def export_static_html(root: Path, out_path: Path) -> Dict[str, Any]:
    """Export a frozen, self-contained offline HTML dashboard artifact to `out_path`."""
    root = Path(root).resolve()
    cfg = load_config(root)
    out_p = Path(out_path)
    if not out_p.is_absolute():
        out_p = (root / out_p).resolve()
    runs_payload = collect_runs_payload(root)
    static_artifacts = _collect_static_visual_artifacts(root, cfg, runs_payload.get("runs") or [])
    snapshot = {
        "state": collect_dashboard_state(root),
        "runs": runs_payload,
        "lineage": collect_lineage_payload(root),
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
        "alerts": snapshot["state"]["alerts"]["count"],
        "embedded_artifacts": len(static_artifacts),
    }


# ------------------------------------------------------------------ Pure-Stdlib ThreadingHTTPServer

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_CAMPAIGN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_COMMIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{0,120}$")
_CONTROL_ACTIONS = frozenset({"pause", "resume", "stop", "inject_hint", "pin_candidate"})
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
    if bh and bh not in ("0.0.0.0", "::"):
        allowed.add(bh)
    return hostname in allowed


def _is_allowed_origin_header(origin_header: Optional[str], bound_host: str = "127.0.0.1") -> bool:
    """Validate optional `Origin` header for CSRF defense on interactive POST `/api/control`."""
    if origin_header is None:
        return True
    raw = str(origin_header).strip()
    if not raw or raw.lower() == "null":
        return False
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    return _is_allowed_host_header(parsed.netloc, bound_host=bound_host)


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


def _resolve_safe_campaign_dir(root: Path, campaign: Any) -> Tuple[Optional[Path], Optional[str]]:
    """Validate `campaign` against path traversal and resolve `<root>/experiments/loop/<campaign>`."""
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
    cdir = (loop_root / cname).resolve()
    if cdir.parent != loop_root:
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
    ):
        self.project_root = Path(root).resolve()
        self.bound_host = str(server_address[0])
        self.stop_event = threading.Event()
        self.verbose = verbose
        self.interactive = bool(interactive)
        # In-memory-only 256-bit CSPRNG token when interactive=True (NEVER written to disk/logs/env)
        if self.interactive:
            tok = str(control_token).strip() if isinstance(control_token, str) and control_token.strip() else secrets.token_urlsafe(32)
            self._control_token: Optional[str] = tok
        else:
            self._control_token = None
        super().__init__(server_address, handler_cls)

    @property
    def control_token(self) -> Optional[str]:
        return self._control_token

    def shutdown(self) -> None:
        self.stop_event.set()
        super().shutdown()


class _DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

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

    def _method_not_allowed(self) -> None:
        if not self._check_host_header():
            return
        self._send_json(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {"ok": False, "error": "nn ui is strictly read-only; only GET requests are permitted"},
        )

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_host_header():
            return
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path
        interactive = bool(getattr(self.server, "interactive", False))
        expected_tok: Optional[str] = getattr(self.server, "_control_token", None)

        if not interactive or route != "/api/control":
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"ok": False, "error": "nn ui is strictly read-only unless launched with --interactive (POST /api/control)"},
            )
            return

        # Strict loopback Origin validation (blocks cross-origin browser CSRF even if token were guessed)
        bound_host = getattr(self.server, "bound_host", "127.0.0.1")
        if not _is_allowed_origin_header(self.headers.get("Origin"), bound_host=bound_host):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "Forbidden Origin header (loopback Origin required)"},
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
            status_code = HTTPStatus.REQUEST_ENTITY_TOO_LARGE if clen > _MAX_CONTROL_BODY_BYTES else HTTPStatus.BAD_REQUEST
            self._send_json(status_code, {"ok": False, "error": f"Request body size must be between 1 and {_MAX_CONTROL_BODY_BYTES} bytes"})
            return
        raw_body = self.rfile.read(clen)
        try:
            body_obj = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid JSON body: {e}"})
            return
        if not isinstance(body_obj, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "JSON body must be an object"})
            return

        root: Path = self.server.project_root  # type: ignore[attr-defined]
        status_code, resp_obj = _apply_control_action(root, body_obj)
        self._send_json(status_code, resp_obj)

    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed

    def do_GET(self) -> None:  # noqa: N802
        if not self._check_host_header():
            return
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        root: Path = self.server.project_root  # type: ignore[attr-defined]

        if route in ("/", "/index.html"):
            interactive = bool(getattr(self.server, "interactive", False))
            doc = render_dashboard_html(root, static_snapshot=None, interactive=interactive).encode("utf-8")
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", doc)
            return

        if route == "/api/state":
            self._send_json(HTTPStatus.OK, collect_dashboard_state(root))
            return

        if route == "/api/runs":
            self._send_json(HTTPStatus.OK, collect_runs_payload(root))
            return

        if route == "/api/lineage":
            self._send_json(HTTPStatus.OK, collect_lineage_payload(root))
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

    def _handle_sse(self, root: Path, qs: Dict[str, List[str]]) -> None:
        once = (qs.get("once") or [""])[0] in ("1", "true", "yes")
        try:
            interval = float((qs.get("interval") or ["1.5"])[0])
            interval = max(0.2, min(interval, 30.0))
        except ValueError:
            interval = 1.5

        self.send_response(HTTPStatus.OK)
        self._security_headers()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close" if once else "keep-alive")
        self.end_headers()

        stop_ev: threading.Event = self.server.stop_event  # type: ignore[attr-defined]
        seq = 0
        while not stop_ev.is_set():
            seq += 1
            snap = collect_dashboard_state(root)
            payload = json.dumps(snap, separators=(",", ":"), default=str)
            chunk = f"id: {seq}\nevent: state\ndata: {payload}\n\n".encode("utf-8")
            try:
                self.wfile.write(chunk)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                break
            if once:
                break
            if stop_ev.wait(interval):
                break


def create_server(
    root: Path,
    host: str = "127.0.0.1",
    port: int = 0,
    *,
    verbose: bool = False,
    interactive: bool = False,
    control_token: Optional[str] = None,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound to `host` (default `127.0.0.1`).

    Strictly read-only by default (`interactive=False`). When `interactive=True`, generates an
    in-memory-only 256-bit CSPRNG bearer token guarding `POST /api/control`.
    """
    return _DashboardServer(
        (host, int(port)),
        _DashboardHandler,
        Path(root).resolve(),
        verbose=verbose,
        interactive=interactive,
        control_token=control_token,
    )


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn ui",
        description="Zero-dependency live local dashboard (SSE + inline SVG) and offline HTML exporter.",
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8765, help="Port to bind (0 selects a free ephemeral port; default: 8765)")
    ap.add_argument("--export", dest="export_path", default=None, help="Export a frozen standalone offline HTML report and exit")
    ap.add_argument("--open", action="store_true", dest="open_browser", help="Open the local dashboard in the default browser")
    ap.add_argument(
        "--interactive",
        action="store_true",
        help="Opt-in human-only interactive controls (POST /api/control protected by an in-memory 256-bit Bearer token)",
    )
    ap.add_argument("--verbose", action="store_true", help="Log HTTP requests to stderr")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    if args.export_path:
        res = export_static_html(root, Path(args.export_path))
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    srv = create_server(root, host=args.host, port=args.port, verbose=args.verbose, interactive=args.interactive)
    bind_host, bind_port = srv.server_address[:2]
    url = f"http://{bind_host}:{bind_port}/"
    if args.interactive:
        print(f"nn ui: serving INTERACTIVE local dashboard for {root} at {url} (Ctrl+C to stop)", flush=True)
        print(f"nn ui: HUMAN-ONLY control bearer token (memory-only, paste in browser drawer): {srv.control_token}", flush=True)
    else:
        print(f"nn ui: serving read-only dashboard for {root} at {url} (Ctrl+C to stop)", flush=True)
    if args.open_browser:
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


if __name__ == "__main__":
    sys.exit(main())
