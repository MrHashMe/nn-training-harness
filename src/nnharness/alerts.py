"""Pure-stdlib training run & campaign health analyzer (`nn alerts`, `expctl alerts`).

Scans active/completed runs, campaign ledgers, integrity state, and spending caps
to emit structured JSON alerts without mutating any project state:
  - TAMPER_LOCKOUT   : `.claude/state/tamper.json` present or broken integrity chain
  - NAN_INF_LOSS     : non-finite (NaN / Inf) metric value in `metrics.jsonl` or records
  - LOSS_DIVERGENCE  : loss > 2.5x best observed or sustained monotonic rise
  - THROUGHPUT_DROP  : throughput (`tok/s`, `samples/s`, etc.) drops > 35% below baseline
  - STAGNATION       : N consecutive non-keeps in campaign/runs or flat metric plateau
  - BUDGET_WARNING   : remote spending cap or campaign budget utilization > 80%

Python 3.8+, pure standard library only. Strictly read-only.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import math
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .integrity import FREEZE_REL, INTEGRITY_REL, read_tamper, tripwire_check, verify_integrity

SEVERITIES = ("info", "warning", "critical")

LOSS_KEY_RE = re.compile(r"(loss|bpb|ppl|perplexity|nll|mse|mae|rmse|ce|cross_entropy)", re.I)
THROUGHPUT_KEY_RE = re.compile(
    r"(tok(?:en)?s?[_/\-]?p?e?r?[_/\-]?s(?:ec)?|samples?[_/\-]?p?e?r?[_/\-]?s(?:ec)?|"
    r"steps?[_/\-]?p?e?r?[_/\-]?s(?:ec)?|it(?:er)?s?[_/\-]?p?e?r?[_/\-]?s(?:ec)?|"
    r"throughput|mfu)",
    re.I,
)
STEP_TIME_KEY_RE = re.compile(r"(ms[_/\-]?per[_/\-]?step|step[_/\-]?time[_/\-]?ms|sec[_/\-]?per[_/\-]?step)", re.I)
NON_FINITE_STRINGS = frozenset({"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"})


def _iso(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() if ts is None else ts))


def load_config(root: Path) -> Dict[str, Any]:
    """Read `.claude/nn-training.json` cleanly, returning `{}` if absent or unreadable."""
    p = Path(root).resolve() / ".claude" / "nn-training.json"
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8") or "{}")
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read_json_safe(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def _is_finite_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _is_non_finite(v: Any) -> bool:
    if isinstance(v, float):
        return not math.isfinite(v)
    if isinstance(v, str):
        return v.strip().lower() in NON_FINITE_STRINGS
    return False


def safe_git(cwd: Path, *args: str, timeout: float = 10.0) -> Tuple[int, str, str]:
    """Run a read-only git command with hooks, fsmonitor, quotepath, and custom diff prefixes disabled."""
    cmd = [
        "git",
        "-c", "core.fsmonitor=",
        "-c", "core.hooksPath=" + os.devnull,
        "-c", "core.quotepath=false",
        "-c", "diff.noprefix=false",
        "-c", "diff.mnemonicPrefix=false",
        "-C", str(cwd),
        *args,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except (OSError, subprocess.SubprocessError) as e:
        return 127, "", str(e)


_GIT_SIMPLE_ESCAPES = {
    "a": 0x07,
    "b": 0x08,
    "t": 0x09,
    "n": 0x0A,
    "v": 0x0B,
    "f": 0x0C,
    "r": 0x0D,
    '"': 0x22,
    "\\": 0x5C,
}


def unescape_git_path(raw: str) -> str:
    """Unquote and unescape a git C-quoted path (including octal UTF-8 sequences like `\\303\\251`)."""
    s = str(raw or "")
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        buf = bytearray()
        i = 0
        n = len(inner)
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if nxt in "01234567" and i + 3 < n and all(c in "01234567" for c in inner[i + 1:i + 4]):
                    buf.append(int(inner[i + 1:i + 4], 8) & 0xFF)
                    i += 4
                    continue
                if nxt in _GIT_SIMPLE_ESCAPES:
                    buf.append(_GIT_SIMPLE_ESCAPES[nxt])
                    i += 2
                    continue
                buf.extend(nxt.encode("utf-8"))
                i += 2
                continue
            buf.extend(ch.encode("utf-8"))
            i += 1
        return buf.decode("utf-8", errors="replace")
    return s


def extract_manifest_commit(man: Optional[Dict[str, Any]]) -> Optional[str]:
    """Extract recorded git commit SHA from a run `manifest.json` (`snapshot.git.commit` preferred)."""
    if not isinstance(man, dict):
        return None
    snap = man.get("snapshot") if isinstance(man.get("snapshot"), dict) else {}
    snap_git = snap.get("git") if isinstance(snap.get("git"), dict) else {}
    git_info = man.get("git") if isinstance(man.get("git"), dict) else {}
    for cand in (
        snap_git.get("commit"),
        snap_git.get("head"),
        git_info.get("head"),
        git_info.get("commit"),
        man.get("git_commit"),
        man.get("commit"),
    ):
        if isinstance(cand, str) and cand.strip():
            return cand.strip()
    return None


def verify_chain_readonly(
    root: Path,
    cfg: Dict[str, Any],
    *,
    campaign_dir: Optional[Path] = None,
    run_id: Optional[str] = None,
    verify_checkpoints: bool = True,
) -> Dict[str, Any]:
    """Verify integrity chain/trajectory strictly read-only.

    Uses `nnharness.integrity.verify_trajectory` when available (Phase 1 v3.0.0),
    gracefully falling back to `verify_chain` or `verify_integrity`.
    """
    root = Path(root).resolve()
    try:
        from . import integrity as _intmod  # type: ignore
    except Exception:  # noqa: BLE001
        _intmod = None

    chain_tip = ""
    chain_path = root / INTEGRITY_REL
    events_count = 0
    if chain_path.is_file():
        try:
            for ln in chain_path.read_text(encoding="utf-8", errors="replace").splitlines():
                s = ln.strip()
                if not s:
                    continue
                events_count += 1
                try:
                    row = json.loads(s)
                    if isinstance(row, dict) and isinstance(row.get("hash"), str):
                        chain_tip = row["hash"]
                except ValueError:
                    pass
        except OSError:
            pass

    freeze_hash = ""
    fz = read_json_safe(root / FREEZE_REL)
    if isinstance(fz, dict) and isinstance(fz.get("bundle_hash"), str):
        freeze_hash = fz["bundle_hash"]

    tampered_marker = read_tamper(root) is not None

    if _intmod is not None and hasattr(_intmod, "verify_trajectory"):
        res = None
        for call_kwargs in (
            {"campaign_dir": campaign_dir, "run_id": run_id, "verify_checkpoints": verify_checkpoints},
            {"campaign_dir": campaign_dir, "run_id": run_id},
            {},
        ):
            try:
                res = _intmod.verify_trajectory(root, **call_kwargs)
                break
            except TypeError:
                continue
            except Exception:  # noqa: BLE001
                res = None
                break
        if isinstance(res, dict):
            out = dict(res)
            out.setdefault("chain_tip", chain_tip)
            out.setdefault("freeze_hash", freeze_hash)
            out.setdefault("tampered", tampered_marker or not out.get("ok", False))
            out.setdefault("events", events_count)
            return out

    if _intmod is not None and hasattr(_intmod, "verify_chain"):
        try:
            res = _intmod.verify_chain(root)
            if isinstance(res, dict):
                out = dict(res)
                out.setdefault("chain_tip", chain_tip)
                out.setdefault("freeze_hash", freeze_hash)
                out.setdefault("tampered", tampered_marker)
                out.setdefault("events", events_count)
                return out
        except Exception:  # noqa: BLE001
            pass

    # Fallback: verify_integrity (always present)
    vi = verify_integrity(root, cfg)
    chain_ok = all(
        c.get("ok", False)
        for c in (vi.get("checks") or [])
        if c.get("check") in ("integrity_chain_exists", "integrity_chain_valid")
    )
    return {
        "ok": bool(vi.get("ok")),
        "chain_ok": bool(chain_ok),
        "tampered": bool(tampered_marker or not tripwire_check(root, cfg, record_tamper=False, full_hash=True).get("ok", True)),
        "chain_tip": chain_tip,
        "freeze_hash": freeze_hash,
        "events": int(vi.get("events", events_count)),
        "runs_checked": int(vi.get("claims_checked", 0)),
        "issues": list(vi.get("issues") or []),
        "checks": list(vi.get("checks") or []),
        "details": {"fallback": "verify_integrity"},
    }


def _strip_rel_prefix(path_str: str) -> str:
    """Normalize slashes and strip leading `./` or `/` WITHOUT stripping dotfiles like `.env`."""
    s = str(path_str or "").replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def path_is_sealed(
    rel_path: str,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    case_insensitive: Optional[bool] = None,
) -> bool:
    """Return True if `rel_path` matches configured `sealed_paths` or any `.env*` secret file.

    Uses case-insensitive matching on Windows and macOS (case-insensitive filesystems by default).
    """
    norm = _strip_rel_prefix(unescape_git_path(rel_path))
    if not norm:
        return False
    parts = [p.lower() for p in norm.split("/") if p]
    # Always treat .env and .env.* anywhere in tree as sealed
    for part in parts:
        if part == ".env" or part.startswith(".env.") or part.endswith(".env"):
            return True
    ci = (sys.platform in ("win32", "darwin")) if case_insensitive is None else bool(case_insensitive)
    norm_cmp = norm.lower() if ci else norm
    patterns = list((cfg or {}).get("sealed_paths") or [])
    for raw_pat in patterns:
        pat = _strip_rel_prefix(raw_pat)
        if not pat:
            continue
        pat_cmp = pat.lower() if ci else pat
        if pat_cmp.endswith("/**"):
            base = pat_cmp[:-3].rstrip("/")
            if norm_cmp == base or norm_cmp.startswith(base + "/"):
                return True
        if "**/" in pat_cmp:
            tail = pat_cmp.split("**/", 1)[1]
            if fnmatch.fnmatchcase(norm_cmp, tail) or fnmatch.fnmatchcase(norm_cmp, pat_cmp):
                return True
        if fnmatch.fnmatchcase(norm_cmp, pat_cmp):
            return True
        # Literal directory prefix match (e.g. sealed_paths: ["data/test"])
        lit = pat_cmp.rstrip("/")
        if "*" not in lit and "?" not in lit and "[" not in lit:
            if norm_cmp == lit or norm_cmp.startswith(lit + "/"):
                return True
    return False


def read_remote_spend(root: Path, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Read remote spending ledger (git common dir or `.claude/state/remote-ledger.jsonl`)."""
    root = Path(root).resolve()
    remote_cfg = cfg.get("remote") if isinstance(cfg.get("remote"), dict) else {}
    cap_raw = remote_cfg.get("cap_usd")
    cap_usd = float(cap_raw) if _is_finite_num(cap_raw) and float(cap_raw) > 0 else None

    candidates: List[Path] = []
    rc, common, _ = safe_git(root, "rev-parse", "--git-common-dir")
    if rc == 0 and common.strip():
        p_shared = (root / common.strip() / "nn-training-remote-ledger.jsonl").resolve()
        if p_shared.is_file():
            candidates.append(p_shared)
    p_legacy = root / ".claude" / "state" / "remote-ledger.jsonl"
    if p_legacy.is_file() and p_legacy.resolve() not in {c.resolve() for c in candidates}:
        candidates.append(p_legacy)

    per_run: Dict[str, float] = {}
    settled = set()
    rows_count = 0
    for lp in candidates:
        try:
            for ln in lp.read_text(encoding="utf-8", errors="replace").splitlines():
                s = ln.strip()
                if not s:
                    continue
                try:
                    row = json.loads(s)
                except ValueError:
                    continue
                if not (isinstance(row, dict) and _is_finite_num(row.get("usd")) and float(row["usd"]) >= 0 and row.get("run")):
                    continue
                rows_count += 1
                rid = str(row["run"])
                usd = float(row["usd"])
                if row.get("event") == "settle":
                    if rid not in settled:
                        per_run[rid] = usd
                        settled.add(rid)
                elif rid not in settled:
                    per_run.setdefault(rid, usd)
        except OSError:
            continue

    committed_usd = round(sum(per_run.values()), 6)
    ratio = (committed_usd / cap_usd) if (cap_usd and cap_usd > 0) else None
    return {
        "cap_usd": cap_usd,
        "committed_usd": committed_usd,
        "ratio": round(ratio, 4) if ratio is not None else None,
        "runs_tracked": len(per_run),
        "rows": rows_count,
    }


def _read_metrics_jsonl(path: Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Read `metrics.jsonl`, returning `(rows, non_finite_hits)` without raising."""
    rows: List[Dict[str, Any]] = []
    non_finite: List[Dict[str, Any]] = []
    if not path.is_file():
        return rows, non_finite
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rows, non_finite

    for idx, ln in enumerate(text.splitlines(), 1):
        s = ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        step = obj.get("step", idx)
        for k, v in obj.items():
            if k in ("step", "t", "ts", "time", "at", "epoch"):
                continue
            if _is_non_finite(v):
                non_finite.append({"metric": str(k), "step": step, "value": str(v), "line": idx})
        rows.append(obj)
    return rows, non_finite


def _extract_series(rows: Sequence[Dict[str, Any]]) -> Dict[str, List[Tuple[float, float]]]:
    """Extract `{metric_name: [(step, finite_val), ...]}` from metric rows."""
    series: Dict[str, List[Tuple[float, float]]] = {}
    for idx, row in enumerate(rows):
        raw_step = row.get("step")
        step = float(raw_step) if _is_finite_num(raw_step) else float(idx)
        for k, v in row.items():
            if k in ("step", "t", "ts", "time", "at", "epoch"):
                continue
            if _is_finite_num(v):
                series.setdefault(str(k), []).append((step, float(v)))
    return series


def _is_loss_metric(name: str, cfg: Dict[str, Any]) -> bool:
    mcfg = cfg.get("metric") if isinstance(cfg.get("metric"), dict) else {}
    if mcfg.get("name") == name and mcfg.get("direction") == "minimize":
        return True
    return bool(LOSS_KEY_RE.search(name))


def _check_divergence(
    series: Dict[str, List[Tuple[float, float]]],
    cfg: Dict[str, Any],
    *,
    ratio_thresh: float = 2.5,
    rise_window: int = 4,
) -> Optional[Dict[str, Any]]:
    """Detect loss spike > `ratio_thresh` x best OR sustained monotonic rise over `rise_window` steps."""
    worst: Optional[Dict[str, Any]] = None
    for name, pts in sorted(series.items()):
        if not _is_loss_metric(name, cfg) or len(pts) < 3:
            continue
        # 1. Spike > ratio_thresh * running best positive loss
        best_val: Optional[float] = None
        best_step: Optional[float] = None
        for step, val in pts:
            if best_val is not None and best_val > 1e-12 and val > best_val * ratio_thresh:
                cand = {
                    "severity": "critical",
                    "reason": "spike_ratio",
                    "metric": name,
                    "best": round(best_val, 6),
                    "best_step": best_step,
                    "observed": round(val, 6),
                    "observed_step": step,
                    "ratio": round(val / best_val, 3),
                    "threshold_ratio": ratio_thresh,
                }
                if worst is None or worst["severity"] != "critical" or cand["ratio"] > worst.get("ratio", 0.0):
                    worst = cand
            if val > 1e-12 and (best_val is None or val < best_val):
                best_val = val
                best_step = step

        # 2. Sustained monotonic rise across tail `rise_window + 1` points
        if len(pts) >= rise_window + 1:
            tail = pts[-(rise_window + 1):]
            vals = [v for _, v in tail]
            strictly_rising = all(vals[i + 1] > vals[i] for i in range(len(vals) - 1))
            base_v = abs(vals[0]) if abs(vals[0]) > 1e-12 else 1.0
            rel_rise = (vals[-1] - vals[0]) / base_v
            if strictly_rising and rel_rise >= 0.15:
                cand = {
                    "severity": "warning",
                    "reason": "sustained_rise",
                    "metric": name,
                    "start_step": tail[0][0],
                    "end_step": tail[-1][0],
                    "start_value": round(vals[0], 6),
                    "end_value": round(vals[-1], 6),
                    "consecutive_increases": rise_window,
                    "relative_rise": round(rel_rise, 4),
                }
                if worst is None:
                    worst = cand
    return worst


def _extract_run_throughput(series: Dict[str, List[Tuple[float, float]]]) -> Optional[Tuple[str, List[Tuple[float, float]]]]:
    """Return `(key, [(step, higher_is_faster_val), ...])` for the primary throughput series."""
    for name, pts in sorted(series.items()):
        if THROUGHPUT_KEY_RE.search(name):
            pos = [(s, v) for s, v in pts if v > 0]
            if pos:
                return name, pos
    for name, pts in sorted(series.items()):
        if STEP_TIME_KEY_RE.search(name):
            inv = [(s, 1000.0 / v if "ms" in name.lower() else 1.0 / v) for s, v in pts if v > 0]
            if inv:
                return f"1/{name}", inv
    return None


def _check_within_run_throughput_drop(
    tp_name: str,
    pts: Sequence[Tuple[float, float]],
    *,
    drop_frac: float = 0.35,
) -> Optional[Dict[str, Any]]:
    if len(pts) < 4:
        return None
    # Skip single warmup point when enough samples exist
    usable = list(pts[1:]) if len(pts) >= 6 else list(pts)
    n = len(usable)
    split_early = max(2, n // 3)
    split_late = max(2, n // 3)
    early_vals = [v for _, v in usable[:split_early]]
    late_vals = [v for _, v in usable[-split_late:]]
    baseline = statistics.median(early_vals)
    recent = statistics.median(late_vals)
    if baseline > 0 and recent < baseline * (1.0 - drop_frac):
        pct = round((1.0 - recent / baseline) * 100.0, 2)
        return {
            "metric": tp_name,
            "mode": "within_run",
            "baseline": round(baseline, 4),
            "recent": round(recent, 4),
            "drop_pct": pct,
            "threshold_pct": round(drop_frac * 100.0, 1),
        }
    return None


def _check_run_stagnation(
    series: Dict[str, List[Tuple[float, float]]],
    cfg: Dict[str, Any],
    *,
    min_points: int = 10,
    flat_rel_tol: float = 1e-3,
) -> Optional[Dict[str, Any]]:
    """Detect flat metric slope / long no-improvement plateau inside a single run."""
    mcfg = cfg.get("metric") if isinstance(cfg.get("metric"), dict) else {}
    pref_name = mcfg.get("name")
    pref_dir = mcfg.get("direction")

    candidates: List[Tuple[str, str]] = []
    if pref_name and pref_name in series:
        candidates.append((pref_name, pref_dir or "minimize"))
    for k in sorted(series.keys()):
        if k != pref_name and _is_loss_metric(k, cfg):
            candidates.append((k, "minimize"))

    for name, direction in candidates:
        pts = series[name]
        if len(pts) < min_points:
            continue
        vals = [v for _, v in pts]
        tail_len = max(6, len(vals) // 2)
        tail = vals[-tail_len:]
        scale = max(abs(statistics.median(tail)), 1e-9)
        rel_span = (max(tail) - min(tail)) / scale
        # Check if best overall occurred before the tail window AND tail is flat / non-improving
        best_idx = 0
        for i, v in enumerate(vals):
            if (direction == "maximize" and v > vals[best_idx]) or (direction != "maximize" and v < vals[best_idx]):
                best_idx = i
        stale_points = len(vals) - 1 - best_idx
        if rel_span <= flat_rel_tol:
            return {
                "mode": "flat_curve",
                "metric": name,
                "points_checked": len(vals),
                "tail_points": tail_len,
                "relative_span": round(rel_span, 6),
                "stale_points": stale_points,
                "last_value": round(vals[-1], 6),
            }
        if stale_points >= max(6, int(0.6 * len(vals))):
            # Verify tail didn't meaningfully improve over midpoint
            first_half_best = max(vals[: len(vals) // 2]) if direction == "maximize" else min(vals[: len(vals) // 2])
            second_half_best = max(vals[len(vals) // 2:]) if direction == "maximize" else min(vals[len(vals) // 2:])
            sign = 1.0 if direction == "maximize" else -1.0
            gain = sign * (second_half_best - first_half_best)
            if gain <= flat_rel_tol * max(abs(first_half_best), 1e-9):
                return {
                    "mode": "plateau",
                    "metric": name,
                    "points_checked": len(vals),
                    "best_step": pts[best_idx][0],
                    "last_step": pts[-1][0],
                    "stale_points": stale_points,
                    "best_value": round(vals[best_idx], 6),
                    "last_value": round(vals[-1], 6),
                }
    return None


def get_val_budget_report(root: Path, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Compute cumulative validation-query budget report via `nnharness.decide.val_budget_report`.

    Falls back gracefully to an equivalent pure-stdlib calculation when running before
    `decide.val_budget_report` is available.
    """
    root = Path(root).resolve()
    cfg_eff = cfg if isinstance(cfg, dict) else load_config(root)
    try:
        from . import decide as _decide_mod  # type: ignore
        if hasattr(_decide_mod, "val_budget_report"):
            rep = _decide_mod.val_budget_report(root, cfg_eff)
            if isinstance(rep, dict):
                return dict(rep)
    except Exception:  # noqa: BLE001
        pass

    vb_cfg = cfg_eff.get("val_budget") if isinstance(cfg_eff.get("val_budget"), dict) else {}
    soft_limit = max(1, int(vb_cfg.get("soft_limit", 30)))
    hard_limit = max(soft_limit, int(vb_cfg.get("hard_limit", 80)))
    alpha = float(vb_cfg.get("alpha", 0.05))
    if not (0.0 < alpha < 1.0):
        alpha = 0.05

    runs_dir = root / (cfg_eff.get("runs_dir") or "runs")
    counted_runs = set()
    if runs_dir.is_dir():
        for d in sorted(runs_dir.iterdir()):
            if not d.is_dir() or d.name.startswith((".", "_")):
                continue
            if (d / "score.json").is_file() or (d / "result.json").is_file():
                counted_runs.add(d.name)

    extra_queries = 0
    loop_root = root / "experiments" / "loop"
    if loop_root.is_dir():
        for lp in sorted(loop_root.glob("*/ledger.jsonl")):
            try:
                for ln in lp.read_text(encoding="utf-8", errors="replace").splitlines():
                    s = ln.strip()
                    if not s:
                        continue
                    try:
                        row = json.loads(s)
                    except ValueError:
                        continue
                    if not isinstance(row, dict) or row.get("type") != "iteration":
                        continue
                    rids = [str(r) for r in (row.get("runs") or []) if r]
                    if rids:
                        for rid in rids:
                            counted_runs.add(rid)
                    elif row.get("status") not in ("unfinished", "no_change", "duplicate"):
                        extra_queries += 1
            except OSError:
                pass

    queries = len(counted_runs) + extra_queries
    eff_alpha = max(alpha / float(max(1, queries)), 1e-9)
    z = statistics.NormalDist()
    base_z = z.inv_cdf(1.0 - alpha / 2.0)
    adj_z = z.inv_cdf(1.0 - eff_alpha / 2.0)
    margin_mult = round(max(1.0, adj_z / base_z), 4) if base_z > 0 else 1.0

    if queries >= hard_limit:
        status = "exhausted"
        rec = (
            f"Validation budget exhausted ({queries}/{hard_limit} queries): adaptive overfitting risk is critical; "
            f"rotate holdout split or run single-use final-eval before keeping further changes."
        )
    elif queries >= soft_limit:
        status = "high"
        rec = (
            f"Validation budget high ({queries}/{soft_limit} soft, {hard_limit} hard): tighten keep margins "
            f"(x{margin_mult:.2f}) or confirm on a fresh seed/holdout panel."
        )
    elif queries >= max(1, int(0.5 * soft_limit)):
        status = "elevated"
        rec = f"Validation budget elevated ({queries}/{soft_limit}); monitor multiplicity (x{margin_mult:.2f})."
    else:
        status = "low"
        rec = f"Validation budget healthy ({queries}/{soft_limit})."

    return {
        "queries": queries,
        "soft_limit": soft_limit,
        "hard_limit": hard_limit,
        "status": status,
        "margin_multiplier": margin_mult,
        "effective_alpha": float(f"{eff_alpha:.6g}"),
        "recommendation": rec,
    }


def _make_alert(
    code: str,
    severity: str,
    run_id: Optional[str],
    message: str,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    sev = severity if severity in SEVERITIES else "warning"
    return {
        "code": code,
        "severity": sev,
        "run_id": run_id,
        "message": message,
        "details": details or {},
    }


def scan_alerts(
    root: Path,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    run_id: Optional[str] = None,
    verify_checkpoints: bool = True,
    precomputed_integrity: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Scan a project (or a single run) for health, integrity, throughput, stagnation, and budget alerts."""
    root = Path(root).resolve()
    cfg = cfg if isinstance(cfg, dict) else load_config(root)
    acfg = cfg.get("alerts") if isinstance(cfg.get("alerts"), dict) else {}

    div_ratio = float(acfg.get("divergence_ratio", 2.5))
    rise_window = max(2, int(acfg.get("divergence_rise_window", 4)))
    tp_drop_frac = float(acfg.get("throughput_drop_pct", 0.35))
    stag_iters = max(2, int(acfg.get("stagnation_iters", 5)))
    stag_min_pts = max(4, int(acfg.get("stagnation_min_points", 10)))
    budget_warn_ratio = float(acfg.get("budget_warn_ratio", 0.80))

    alerts: List[Dict[str, Any]] = []

    # 1. TAMPER_LOCKOUT (tamper.json or broken integrity chain)
    tamper_obj = read_tamper(root)
    has_chain_or_freeze = (root / INTEGRITY_REL).is_file() or (root / FREEZE_REL).is_file()
    chain_issues: List[str] = []
    if has_chain_or_freeze:
        vinfo = (
            precomputed_integrity
            if isinstance(precomputed_integrity, dict)
            else verify_chain_readonly(root, cfg, verify_checkpoints=verify_checkpoints)
        )
        if not vinfo.get("ok"):
            chain_issues = list(vinfo.get("issues") or [])
    if tamper_obj is not None or chain_issues:
        msg_parts: List[str] = []
        if tamper_obj is not None:
            changed = tamper_obj.get("changed") or []
            missing = tamper_obj.get("missing") or []
            msg_parts.append(
                f"Active tamper lockout (.claude/state/tamper.json): changed={changed}, missing={missing}"
            )
        if chain_issues:
            msg_parts.append("Integrity chain verification failed: " + "; ".join(chain_issues[:3]))
        alerts.append(_make_alert(
            "TAMPER_LOCKOUT",
            "critical",
            None,
            " | ".join(msg_parts),
            {"tamper": tamper_obj, "integrity_issues": chain_issues},
        ))

    # 2. Discover target run directories
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    all_run_dirs: List[Path] = []
    if runs_dir.is_dir():
        all_run_dirs = sorted(
            [d for d in runs_dir.iterdir() if d.is_dir() and not d.name.startswith((".", "_"))],
            key=lambda d: d.name,
        )
    if run_id:
        target_dirs = [d for d in all_run_dirs if d.name == run_id]
        if not target_dirs and (runs_dir / run_id).is_dir():
            target_dirs = [runs_dir / run_id]
    else:
        target_dirs = all_run_dirs

    # Collect per-run metrics & throughput for cross-run comparison
    run_throughputs: List[Tuple[str, str, float]] = []  # (run_id, metric_name, median_tp)
    run_scores_chronological: List[Tuple[str, float]] = []
    mcfg = cfg.get("metric") if isinstance(cfg.get("metric"), dict) else {}
    m_name = mcfg.get("name")
    m_dir = mcfg.get("direction") or "minimize"

    for rdir in target_dirs:
        rid = rdir.name
        rows, non_finite = _read_metrics_jsonl(rdir / "metrics.jsonl")
        res_obj = read_json_safe(rdir / "result.json") or {}
        hb_obj = read_json_safe(rdir / "heartbeat.json") or {}
        sc_obj = read_json_safe(rdir / "score.json") or {}

        # Also inspect result.json / heartbeat.json / score.json for non-finite values
        for src_name, src_obj in (("result.json", res_obj), ("heartbeat.json", hb_obj), ("score.json", sc_obj)):
            for container_key in ("metrics", "latest"):
                sub = src_obj.get(container_key)
                if isinstance(sub, dict):
                    for k, v in sub.items():
                        if _is_non_finite(v):
                            non_finite.append({"metric": str(k), "step": src_obj.get("final_step"), "value": str(v), "source": src_name})
            best = src_obj.get("best")
            if isinstance(best, dict) and _is_non_finite(best.get("value")):
                non_finite.append({"metric": str(best.get("metric") or "best"), "step": best.get("step"), "value": str(best.get("value")), "source": src_name})
            if _is_non_finite(src_obj.get("value")):
                non_finite.append({"metric": str(src_obj.get("metric") or "score"), "step": None, "value": str(src_obj.get("value")), "source": src_name})

        # 2a. NAN_INF_LOSS
        if non_finite:
            first = non_finite[0]
            alerts.append(_make_alert(
                "NAN_INF_LOSS",
                "critical",
                rid,
                f"Run {rid} logged non-finite value for '{first['metric']}' ({first['value']}) at step {first.get('step')}",
                {"first": first, "non_finite_count": len(non_finite), "samples": non_finite[:5]},
            ))

        series = _extract_series(rows)

        # 2b. LOSS_DIVERGENCE
        div = _check_divergence(series, cfg, ratio_thresh=div_ratio, rise_window=rise_window)
        if div is not None:
            if div["reason"] == "spike_ratio":
                msg = (
                    f"Run {rid} loss '{div['metric']}' diverged to {div['observed']} "
                    f"({div['ratio']}x best {div['best']}, threshold {div['threshold_ratio']}x)"
                )
            else:
                msg = (
                    f"Run {rid} loss '{div['metric']}' rose monotonically over {div['consecutive_increases']} steps "
                    f"({div['start_value']} -> {div['end_value']}, +{round(div['relative_rise'] * 100.0, 1)}%)"
                )
            alerts.append(_make_alert("LOSS_DIVERGENCE", div["severity"], rid, msg, div))

        # 2c. THROUGHPUT_DROP (within-run)
        tp_info = _extract_run_throughput(series)
        within_drop_emitted = False
        if tp_info is not None:
            tp_name, tp_pts = tp_info
            drop = _check_within_run_throughput_drop(tp_name, tp_pts, drop_frac=tp_drop_frac)
            if drop is not None:
                within_drop_emitted = True
                alerts.append(_make_alert(
                    "THROUGHPUT_DROP",
                    "warning",
                    rid,
                    f"Run {rid} throughput '{tp_name}' dropped {drop['drop_pct']}% "
                    f"({drop['baseline']} -> {drop['recent']})",
                    drop,
                ))
            med_tp = statistics.median([v for _, v in tp_pts])
            run_throughputs.append((rid, tp_name, med_tp))
        else:
            # Check summary metrics in result.json / heartbeat.json for cross-run throughput comparison
            for src in (res_obj.get("metrics"), hb_obj.get("metrics"), hb_obj.get("latest")):
                if isinstance(src, dict):
                    for k, v in src.items():
                        if THROUGHPUT_KEY_RE.search(str(k)) and _is_finite_num(v) and float(v) > 0:
                            run_throughputs.append((rid, str(k), float(v)))
                            break
                    else:
                        continue
                    break

        # Also check explicit configured baseline throughput if provided
        cfg_base_tp = acfg.get("baseline_throughput")
        if not within_drop_emitted and _is_finite_num(cfg_base_tp) and float(cfg_base_tp) > 0:
            matching_tp = [t for t in run_throughputs if t[0] == rid]
            if matching_tp:
                _, tname, tval = matching_tp[-1]
                base_v = float(cfg_base_tp)
                if tval < base_v * (1.0 - tp_drop_frac):
                    pct = round((1.0 - tval / base_v) * 100.0, 2)
                    alerts.append(_make_alert(
                        "THROUGHPUT_DROP",
                        "warning",
                        rid,
                        f"Run {rid} throughput '{tname}' ({tval:.4g}) is {pct}% below configured baseline ({base_v:.4g})",
                        {"metric": tname, "mode": "configured_baseline", "baseline": base_v, "observed": round(tval, 4), "drop_pct": pct},
                    ))

        # 2d. Run-level STAGNATION (flat curve / plateau)
        stag = _check_run_stagnation(series, cfg, min_points=stag_min_pts)
        if stag is not None:
            alerts.append(_make_alert(
                "STAGNATION",
                "warning",
                rid,
                f"Run {rid} metric '{stag['metric']}' stagnated ({stag['mode']}: stale for {stag.get('stale_points')} points)",
                stag,
            ))

        # Collect score for cross-run stagnation check
        score_val = None
        if _is_finite_num(sc_obj.get("value")):
            score_val = float(sc_obj["value"])
        elif isinstance(res_obj.get("best"), dict) and _is_finite_num(res_obj["best"].get("value")):
            score_val = float(res_obj["best"]["value"])
        elif m_name and isinstance(res_obj.get("metrics"), dict) and _is_finite_num(res_obj["metrics"].get(m_name)):
            score_val = float(res_obj["metrics"][m_name])
        if score_val is not None:
            run_scores_chronological.append((rid, score_val))

    # 2e. Cross-run THROUGHPUT_DROP (when scanning all runs and later run drops > 35% below earlier baseline)
    already_tp_runs = {a["run_id"] for a in alerts if a["code"] == "THROUGHPUT_DROP"}
    if len(run_throughputs) >= 2:
        by_metric: Dict[str, List[Tuple[str, float]]] = {}
        for rid, tname, med_tp in run_throughputs:
            by_metric.setdefault(tname, []).append((rid, med_tp))
        for tname, items in by_metric.items():
            if len(items) < 2:
                continue
            baseline_tp = items[0][1]
            if baseline_tp <= 0:
                continue
            for rid, med_tp in items[1:]:
                if rid in already_tp_runs:
                    continue
                if med_tp < baseline_tp * (1.0 - tp_drop_frac):
                    pct = round((1.0 - med_tp / baseline_tp) * 100.0, 2)
                    alerts.append(_make_alert(
                        "THROUGHPUT_DROP",
                        "warning",
                        rid,
                        f"Run {rid} throughput '{tname}' ({med_tp:.4g}) dropped {pct}% below baseline run {items[0][0]} ({baseline_tp:.4g})",
                        {
                            "metric": tname,
                            "mode": "cross_run",
                            "baseline_run": items[0][0],
                            "baseline": round(baseline_tp, 4),
                            "observed": round(med_tp, 4),
                            "drop_pct": pct,
                        },
                    ))
                    already_tp_runs.add(rid)

    # 3. Campaign STAGNATION & Campaign BUDGET_WARNING (when not restricted to a single run_id)
    loop_root = root / "experiments" / "loop"
    saw_campaign_stagnation = False
    if run_id is None and loop_root.is_dir():
        for cdir in sorted(d for d in loop_root.iterdir() if d.is_dir()):
            st = read_json_safe(cdir / "state.json") or {}
            cname = cdir.name
            # Count consecutive non-keep iterations from ledger.jsonl
            consec_non_keep = 0
            ledger_p = cdir / "ledger.jsonl"
            if ledger_p.is_file():
                try:
                    iter_rows = []
                    for ln in ledger_p.read_text(encoding="utf-8", errors="replace").splitlines():
                        s = ln.strip()
                        if not s:
                            continue
                        try:
                            r = json.loads(s)
                        except ValueError:
                            continue
                        if isinstance(r, dict) and r.get("type") == "iteration":
                            iter_rows.append(r)
                    for r in reversed(iter_rows):
                        if r.get("status") == "keep":
                            break
                        consec_non_keep += 1
                except OSError:
                    pass
            stall_val = max(consec_non_keep, int(st.get("stall") or 0))
            if stall_val >= stag_iters:
                saw_campaign_stagnation = True
                alerts.append(_make_alert(
                    "STAGNATION",
                    "warning",
                    None,
                    f"Campaign '{cname}' has {stall_val} consecutive non-keep iterations (threshold {stag_iters})",
                    {"mode": "campaign", "campaign": cname, "consecutive_non_keeps": stall_val, "threshold": stag_iters},
                ))

            # Campaign budget limits check (> 80%)
            limits = st.get("limits") if isinstance(st.get("limits"), dict) else {}
            counters = st.get("counters") if isinstance(st.get("counters"), dict) else {}
            used_map = {
                "runs": counters.get("runs"),
                "hours": (float(counters["elapsed_s"]) / 3600.0) if _is_finite_num(counters.get("elapsed_s")) else None,
                "gpu_hours": (float(counters["gpu_s"]) / 3600.0) if _is_finite_num(counters.get("gpu_s")) else None,
                "usd": counters.get("usd"),
                "tokens": counters.get("tokens"),
            }
            for lk, lim_v in limits.items():
                if not (_is_finite_num(lim_v) and float(lim_v) > 0):
                    continue
                uv = used_map.get(lk)
                if not _is_finite_num(uv):
                    continue
                ratio = float(uv) / float(lim_v)
                if ratio >= budget_warn_ratio:
                    sev = "critical" if ratio >= 1.0 else "warning"
                    alerts.append(_make_alert(
                        "BUDGET_WARNING",
                        sev,
                        None,
                        f"Campaign '{cname}' {lk} usage at {round(ratio * 100.0, 1)}% ({float(uv):.4g} / {float(lim_v):.4g})",
                        {
                            "source": "campaign",
                            "campaign": cname,
                            "limit_key": lk,
                            "used": round(float(uv), 4),
                            "limit": round(float(lim_v), 4),
                            "ratio": round(ratio, 4),
                        },
                    ))

    # Cross-run STAGNATION (when scanning project without campaign stagnation and >= stag_iters+1 scored runs)
    if run_id is None and not saw_campaign_stagnation and len(run_scores_chronological) >= stag_iters + 1:
        sign = 1.0 if m_dir == "maximize" else -1.0
        best_so_far = run_scores_chronological[0][1]
        best_rid = run_scores_chronological[0][0]
        consec_no_gain = 0
        for rid, val in run_scores_chronological[1:]:
            if sign * (val - best_so_far) > 1e-12:
                best_so_far = val
                best_rid = rid
                consec_no_gain = 0
            else:
                consec_no_gain += 1
        if consec_no_gain >= stag_iters:
            alerts.append(_make_alert(
                "STAGNATION",
                "warning",
                None,
                f"No metric improvement over the last {consec_no_gain} consecutive runs (best={best_so_far:.5g} in {best_rid})",
                {
                    "mode": "cross_run",
                    "consecutive_non_improving": consec_no_gain,
                    "best_run": best_rid,
                    "best_value": round(best_so_far, 6),
                    "threshold": stag_iters,
                },
            ))

    # 4. Remote Spending Cap BUDGET_WARNING (> 80% of cap_usd)
    spend = read_remote_spend(root, cfg)
    if spend["cap_usd"] is not None and spend["ratio"] is not None and spend["ratio"] >= budget_warn_ratio:
        sev = "critical" if spend["ratio"] >= 1.0 else "warning"
        alerts.append(_make_alert(
            "BUDGET_WARNING",
            sev,
            None,
            f"Remote spending at {round(spend['ratio'] * 100.0, 1)}% of cap "
            f"(${spend['committed_usd']:.2f} / ${spend['cap_usd']:.2f})",
            {"source": "remote_cap", **spend, "threshold_ratio": budget_warn_ratio},
        ))

    # 5. Adaptive-Overfitting Validation Budget Alerts (`VAL_BUDGET_HIGH` / `VAL_BUDGET_EXHAUSTED`)
    val_budget = get_val_budget_report(root, cfg)
    if run_id is None:
        vb_status = str(val_budget.get("status") or "low").lower()
        vb_q = int(val_budget.get("queries") or 0)
        vb_soft = int(val_budget.get("soft_limit") or 30)
        vb_hard = int(val_budget.get("hard_limit") or 80)
        if vb_status == "exhausted" or vb_q >= vb_hard:
            alerts.append(_make_alert(
                "VAL_BUDGET_EXHAUSTED",
                "critical",
                None,
                val_budget.get("recommendation")
                or f"Validation query budget exhausted ({vb_q}/{vb_hard} queries; adaptive overfitting risk)",
                val_budget,
            ))
        elif vb_status == "high" or vb_q >= vb_soft:
            alerts.append(_make_alert(
                "VAL_BUDGET_HIGH",
                "warning",
                None,
                val_budget.get("recommendation")
                or f"Validation query budget high ({vb_q}/{vb_soft} soft limit, {vb_hard} hard limit)",
                val_budget,
            ))

    # 6. Prompt-Cache-TTL & Compaction Risk Alerts (`CACHE_TTL_EXCEEDED` / `CACHE_COMPACTION_RISK`)
    cache_pacing: Dict[str, Any] = {
        "ok": True,
        "campaigns": [],
        "campaign_count": 0,
        "total_turns": 0,
        "ttl_breaches": 0,
        "overall_cache_hit_ratio": 0.0,
        "total_saved_usd": 0.0,
        "total_miss_penalty_usd": 0.0,
        "ttl_exceeded_campaigns": [],
        "compaction_risk_campaigns": [],
    }
    try:
        from .cache_pacing import analyze_campaign_cache
        cache_pacing = analyze_campaign_cache(root, cfg)
    except Exception:  # noqa: BLE001
        pass

    if run_id is None:
        ttl_breaches = int(cache_pacing.get("ttl_breaches") or 0)
        if ttl_breaches > 0:
            ttl_camps = list(cache_pacing.get("ttl_exceeded_campaigns") or [])
            pen_usd = float(cache_pacing.get("total_miss_penalty_usd") or 0.0)
            alerts.append(_make_alert(
                "CACHE_TTL_EXCEEDED",
                "warning",
                None,
                f"Prompt-cache TTL exceeded {ttl_breaches} time(s) across {', '.join(ttl_camps) or 'campaign'} "
                f"(est. miss penalty ${pen_usd:.4f}; keep eval_s < {cache_pacing.get('recommended_max_eval_s', 260.0)}s)",
                {
                    "ttl_breaches": ttl_breaches,
                    "campaigns": ttl_camps,
                    "total_miss_penalty_usd": round(pen_usd, 6),
                    "overall_cache_hit_ratio": cache_pacing.get("overall_cache_hit_ratio", 0.0),
                    "recommended_max_eval_s": cache_pacing.get("recommended_max_eval_s", 260.0),
                },
            ))
        comp_camps = list(cache_pacing.get("compaction_risk_campaigns") or [])
        if comp_camps:
            alerts.append(_make_alert(
                "CACHE_COMPACTION_RISK",
                "warning",
                None,
                f"Session approaching context-compaction boundary on {', '.join(comp_camps)}; "
                f"rotate cleanly via staged HANDOFF.md to preserve prompt-cache efficiency",
                {
                    "campaigns": comp_camps,
                    "recommended_action": "rotate session with staged <=15-line HANDOFF.md",
                },
            ))

    counts_sev = {s: 0 for s in SEVERITIES}
    counts_code: Dict[str, int] = {}
    for a in alerts:
        counts_sev[a["severity"]] = counts_sev.get(a["severity"], 0) + 1
        counts_code[a["code"]] = counts_code.get(a["code"], 0) + 1

    return {
        "ok": True,
        "root": str(root),
        "run_id": run_id,
        "alert_count": len(alerts),
        "has_critical": counts_sev["critical"] > 0,
        "has_warning": counts_sev["warning"] > 0,
        "counts_by_severity": counts_sev,
        "counts_by_code": counts_code,
        "alerts": alerts,
        "scanned_runs": len(target_dirs),
        "remote_spend": spend,
        "val_budget": val_budget,
        "cache_pacing": cache_pacing,
        "scanned_at": _iso(),
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nn alerts", description="Scan runs, campaigns, integrity, and spend caps for alerts.")
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--run", dest="run_id", default=None, help="Limit scan to a specific run ID")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON")
    ap.add_argument("--fail-on-critical", action="store_true", help="Exit with code 1 if any critical alert is present")
    args = ap.parse_args(argv)

    res = scan_alerts(Path(args.root), run_id=args.run_id)
    if args.as_json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        if not res["alerts"]:
            print(f"OK: 0 alerts across {res['scanned_runs']} run(s).")
        else:
            for a in res["alerts"]:
                rid_tag = f" [{a['run_id']}]" if a.get("run_id") else ""
                print(f"[{a['severity'].upper()}] {a['code']}{rid_tag}: {a['message']}")
    return 1 if (args.fail_on_critical and res["has_critical"]) else 0


if __name__ == "__main__":
    sys.exit(main())
