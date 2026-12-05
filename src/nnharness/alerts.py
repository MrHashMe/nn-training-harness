"""Pure-stdlib training run & campaign health analyzer (`nn alerts`, `expctl alerts`).

Scans active/completed runs, campaign ledgers, integrity state, and spending caps
to emit structured JSON alerts without mutating any project state:
  - TAMPER_LOCKOUT   : `.claude/state/tamper.json` present or broken integrity chain
  - NAN_INF_LOSS     : non-finite (NaN / Inf) metric value in `metrics.jsonl` or records
  - LOSS_DIVERGENCE  : loss > 2.5x best observed or sustained monotonic rise
  - THROUGHPUT_DROP  : throughput (`tok/s`, `samples/s`, etc.) drops > 35% below baseline
  - STAGNATION       : N consecutive non-keeps in campaign/runs or flat metric plateau
  - BUDGET_WARNING   : remote spending cap or campaign budget utilization > 80%
  - GRAD_NORM_SPIKE  : rolling robust MAD pre-divergence grad_norm spike in `metrics.jsonl`
  - GOODPUT_COLLAPSE : run or campaign effective Goodput drops below 0.70
  - GREY_FAILURE_HANG: active GPU (>=80%) with collapsed tensor activity (<=15%), straggler rank (>2x), or stalled step
  - SPLIT_BRAIN_DRIFT: remote mirror state contradicts authoritative local `nn` ledger (`.claude/state/mirror-drift.json`)
  - Frontier precursor pathologies: `MOE_ROUTER_COLLAPSE`, `DEAD_EXPERTS`,
    `LAYER_UPDATE_RATIO_OUT_OF_BAND`, `ATTN_ENTROPY_COLLAPSE`, `LOGIT_Z_BLOWUP`,
    `QUANT_UNDERFLOW_SATURATION`, `RLVR_ADVANTAGE_COLLAPSE`, `RLVR_LENGTH_HACKING`

Python 3.8+, pure standard library only. Strictly read-only.
"""
from __future__ import annotations

import argparse
import collections
import inspect
import json
import logging
import math
import re
import statistics
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple

from ._common import (
    is_finite_num as _is_finite_num,
    iso_now as _iso,
    load_config,
    path_is_sealed,  # noqa: F401
    read_json_dict as read_json_safe,
    safe_git,
    strip_rel_prefix as _strip_rel_prefix,  # noqa: F401
    unescape_git_path,  # noqa: F401
)
from .integrity import FREEZE_REL, INTEGRITY_REL, read_tamper, tripwire_check, verify_integrity
from .telemetry import (
    GRAD_NORM_KEY_RE,
    classify_bottleneck,
    detect_grad_norm_spike,
    detect_training_pathologies,
)

_LOG = logging.getLogger(__name__)

MIRROR_DRIFT_REL = ".claude/state/mirror-drift.json"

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


def _is_non_finite(v: Any) -> bool:
    if isinstance(v, float):
        return not math.isfinite(v)
    if isinstance(v, str):
        return v.strip().lower() in NON_FINITE_STRINGS
    return False


_GIT_COMMON_CACHE_LOCK = threading.Lock()
_GIT_COMMON_CACHE: "collections.OrderedDict[Tuple[str, bool, int], Optional[Path]]" = collections.OrderedDict()
_MAX_GIT_COMMON_CACHE = 256


def _find_git_common_dir(root: Path) -> Optional[Path]:
    dot_git = root / ".git"
    try:
        st = dot_git.stat()
        sig = (str(root), True, int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))))
    except OSError:
        return None
    with _GIT_COMMON_CACHE_LOCK:
        if sig in _GIT_COMMON_CACHE:
            _GIT_COMMON_CACHE.move_to_end(sig)
            return _GIT_COMMON_CACHE[sig]
    rc, common, _ = safe_git(root, "rev-parse", "--git-common-dir")
    res = (root / common.strip()).resolve() if (rc == 0 and common.strip()) else None
    with _GIT_COMMON_CACHE_LOCK:
        if sig in _GIT_COMMON_CACHE:
            _GIT_COMMON_CACHE.move_to_end(sig)
        else:
            while len(_GIT_COMMON_CACHE) >= _MAX_GIT_COMMON_CACHE:
                _GIT_COMMON_CACHE.popitem(last=False)
        _GIT_COMMON_CACHE[sig] = res
    return res


def extract_manifest_commit(man: Optional[Dict[str, Any]]) -> Optional[str]:
    """Extract recorded git commit SHA from a run `manifest.json` (`snapshot.git.commit` preferred)."""
    if not isinstance(man, dict):
        return None
    _snap = man.get("snapshot")
    snap: Dict[str, Any] = _snap if isinstance(_snap, dict) else {}
    _snap_git = snap.get("git")
    snap_git: Dict[str, Any] = _snap_git if isinstance(_snap_git, dict) else {}
    _git_info = man.get("git")
    git_info: Dict[str, Any] = _git_info if isinstance(_git_info, dict) else {}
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
    _intmod: Any = None
    try:
        from . import integrity as _intmod_imp  # type: ignore
        _intmod = _intmod_imp
    except (ImportError, AttributeError) as exc:
        _LOG.warning("integrity module unavailable during verify_chain_readonly: %s", exc)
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
            except (OSError, ValueError, RuntimeError, KeyError, AttributeError) as exc:
                _LOG.warning("verify_trajectory failed; falling back: %s", exc)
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
        except (OSError, ValueError, RuntimeError, KeyError, AttributeError) as exc:
            _LOG.warning("verify_chain failed; falling back to verify_integrity: %s", exc)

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


def read_remote_spend(root: Path, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Read remote spending ledger (git common dir or `.claude/state/remote-ledger.jsonl`)."""
    root = Path(root).resolve()
    _remote_cfg = cfg.get("remote")
    remote_cfg: Dict[str, Any] = _remote_cfg if isinstance(_remote_cfg, dict) else {}
    cap_raw = remote_cfg.get("cap_usd")
    cap_usd = float(cap_raw) if (cap_raw is not None and _is_finite_num(cap_raw) and float(cap_raw) > 0) else None

    candidates: List[Path] = []
    common_dir = _find_git_common_dir(root)
    if common_dir is not None:
        p_shared = (common_dir / "nn-training-remote-ledger.jsonl").resolve()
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


_STREAM_HEAD_ROWS = 256
_STREAM_TAIL_ROWS = 2048
_STREAM_THRESHOLD_BYTES = 512 * 1024


def _read_metrics_jsonl(path: Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Stream `metrics.jsonl` line-by-line with bounded memory for huge logs, returning `(rows, non_finite_hits)`."""
    non_finite: List[Dict[str, Any]] = []
    try:
        st = path.stat()
    except OSError:
        return [], non_finite
    large = st.st_size > _STREAM_THRESHOLD_BYTES
    head_rows: List[Dict[str, Any]] = []
    tail_rows: Deque[Dict[str, Any]] = collections.deque(maxlen=_STREAM_TAIL_ROWS)
    all_rows: List[Dict[str, Any]] = []
    # Track earliest best finite value per key on large logs so global-best spike checks stay exact
    min_row_by_key: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for idx, ln in enumerate(f, 1):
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
                        if len(non_finite) < 50:
                            non_finite.append({"metric": str(k), "step": step, "value": str(v), "line": idx})
                    elif large and _is_finite_num(v) and LOSS_KEY_RE.search(str(k)):
                        fv = float(v)
                        prev_m = min_row_by_key.get(str(k))
                        if prev_m is None or fv < prev_m[0]:
                            min_row_by_key[str(k)] = (fv, obj)
                if not large:
                    all_rows.append(obj)
                elif len(head_rows) < _STREAM_HEAD_ROWS:
                    head_rows.append(obj)
                else:
                    tail_rows.append(obj)
    except OSError:
        return [], non_finite

    if not large:
        return all_rows, non_finite

    # Combine head + global min loss rows + bounded tail in monotonic step order
    combined: List[Dict[str, Any]] = list(head_rows)
    seen_ids = {id(r) for r in combined}
    for _fv, mrow in min_row_by_key.values():
        if id(mrow) not in seen_ids:
            seen_ids.add(id(mrow))
            combined.append(mrow)
    for r in tail_rows:
        if id(r) not in seen_ids:
            seen_ids.add(id(r))
            combined.append(r)
    return combined, non_finite


_RUN_ALERT_CACHE_LOCK = threading.Lock()
_RUN_ALERT_CACHE: "collections.OrderedDict[Tuple[Any, ...], Tuple[Tuple[Any, ...], Dict[str, Any]]]" = collections.OrderedDict()
_MAX_RUN_ALERT_CACHE = 4096


def _file_stat_sig(path: Path) -> Tuple[bool, int, int, int]:
    try:
        st = path.stat()
        return (
            True,
            int(getattr(st, "st_ino", 0)),
            int(st.st_size),
            int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))),
        )
    except OSError:
        return (False, 0, 0, 0)


def _run_stat_sig(rdir: Path) -> Tuple[Any, ...]:
    return (
        _file_stat_sig(rdir / "metrics.jsonl"),
        _file_stat_sig(rdir / "result.json"),
        _file_stat_sig(rdir / "heartbeat.json"),
        _file_stat_sig(rdir / "score.json"),
    )


def _check_run_grad_norm_spike(
    rows: Sequence[Dict[str, Any]],
    *,
    window: int = 20,
    z_thresh: float = 5.0,
) -> Optional[Dict[str, Any]]:
    """Run rolling MAD grad-norm spike detection across `grad_norm` / `grad/norm` series in `rows`."""
    by_key: Dict[str, List[Dict[str, Any]]] = {}
    for idx, row in enumerate(rows):
        step = row.get("step", idx)
        bid = row.get("batch_id")
        for k, v in row.items():
            ks = str(k)
            if GRAD_NORM_KEY_RE.search(ks):
                by_key.setdefault(ks, []).append({"step": step, "grad_norm": v, "batch_id": bid})
    for key in sorted(by_key):
        det = detect_grad_norm_spike(by_key[key], window=window, z_thresh=z_thresh)
        if det.get("spiked") and det.get("first_spike"):
            first = det["first_spike"]
            sev = "critical" if (first.get("non_finite") or float(det.get("max_z") or 0.0) >= 12.0) else "warning"
            return {
                "metric": key,
                "severity": sev,
                "spike_count": det["spike_count"],
                "max_z": det["max_z"],
                "first_spike": first,
                "latest_spike": det["latest_spike"],
                "recommended_action": "Run `nn rollback <run> --k-steps 100` to restore pre-spike checkpoint and quarantine toxic batch",
            }
    return None


def _extract_run_goodput(
    rows: Sequence[Dict[str, Any]],
    res_obj: Dict[str, Any],
    hb_obj: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Extract effective Goodput ratio from run records if reported."""
    _res_extra = res_obj.get("extra")
    _res_metrics = res_obj.get("metrics")
    _hb_extra = hb_obj.get("extra")
    _hb_latest = hb_obj.get("latest")
    containers: List[Tuple[str, Dict[str, Any]]] = [
        ("result.json", res_obj),
        ("result.json:extra", _res_extra if isinstance(_res_extra, dict) else {}),
        ("result.json:metrics", _res_metrics if isinstance(_res_metrics, dict) else {}),
        ("heartbeat.json", hb_obj),
        ("heartbeat.json:extra", _hb_extra if isinstance(_hb_extra, dict) else {}),
        ("heartbeat.json:latest", _hb_latest if isinstance(_hb_latest, dict) else {}),
    ]
    for src, c in containers:
        if not c:
            continue
        for k in ("goodput_ratio", "goodput"):
            if _is_finite_num(c.get(k)):
                val = float(c[k])
                if 0.0 <= val <= 1.0:
                    return {"ratio": round(val, 6), "source": f"{src}:{k}"}
        for vk, tk in (("valid_gpu_hours", "total_gpu_hours"), ("valid_gpu_s", "gpu_s"), ("valid_steps", "total_steps")):
            if _is_finite_num(c.get(vk)) and _is_finite_num(c.get(tk)) and float(c[tk]) > 0.0:
                val = max(0.0, min(1.0, float(c[vk]) / float(c[tk])))
                return {
                    "ratio": round(val, 6),
                    "valid": float(c[vk]),
                    "total": float(c[tk]),
                    "source": f"{src}:{vk}/{tk}",
                }
    for row in reversed(rows):
        for k in ("goodput_ratio", "goodput"):
            if _is_finite_num(row.get(k)):
                val = float(row[k])
                if 0.0 <= val <= 1.0:
                    return {"ratio": round(val, 6), "step": row.get("step"), "source": f"metrics.jsonl:{k}"}
    return None


def _check_grey_failure_hang(
    rows: Sequence[Dict[str, Any]],
    res_obj: Dict[str, Any],
    hb_obj: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Detect grey-failure hangs: active GPU (>=80%) with collapsed tensor activity (<=15%),
    straggler rank (>2x median step), or stalled step progress with active GPU."""
    # 1. Per-rank straggler detection (>2x median rank step ms)
    for src, obj in (("heartbeat.json", hb_obj), ("result.json", res_obj)):
        _extra = obj.get("extra")
        extra: Dict[str, Any] = _extra if isinstance(_extra, dict) else {}
        ranks = obj.get("per_rank_step_ms") if obj.get("per_rank_step_ms") is not None else extra.get("per_rank_step_ms")
        if ranks is not None:
            bn = classify_bottleneck(obj.get("timing_split") or extra.get("timing_split"), per_rank_step_ms=ranks)
            if bn.get("straggler_ratio") is not None and float(bn["straggler_ratio"]) > 2.0:
                return {
                    "mode": "straggler_rank",
                    "source": src,
                    "straggler_rank": bn["straggler_rank"],
                    "straggler_ratio": bn["straggler_ratio"],
                    "median_rank_step_ms": bn["median_rank_step_ms"],
                    "max_rank_step_ms": bn["max_rank_step_ms"],
                    "recommendations": bn["recommendations"],
                }
    for row in reversed(rows[-64:]):
        if row.get("per_rank_step_ms") is not None:
            bn = classify_bottleneck(row.get("timing_split"), per_rank_step_ms=row.get("per_rank_step_ms"))
            if bn.get("straggler_ratio") is not None and float(bn["straggler_ratio"]) > 2.0:
                return {
                    "mode": "straggler_rank",
                    "source": "metrics.jsonl",
                    "step": row.get("step"),
                    "straggler_rank": bn["straggler_rank"],
                    "straggler_ratio": bn["straggler_ratio"],
                    "median_rank_step_ms": bn["median_rank_step_ms"],
                    "max_rank_step_ms": bn["max_rank_step_ms"],
                    "recommendations": bn["recommendations"],
                }

    # 2. Active GPU (>=80%) + collapsed Tensor Core activity (<=15%)
    low_tensor_hits: List[Dict[str, Any]] = []
    for row in rows[-64:]:
        gu = row.get("gpu_util_pct")
        ta = row.get("tensor_active_pct")
        if gu is not None and ta is not None and _is_finite_num(gu) and _is_finite_num(ta) and float(gu) >= 80.0 and float(ta) <= 15.0:
            low_tensor_hits.append({"step": row.get("step"), "gpu_util_pct": float(gu), "tensor_active_pct": float(ta)})
    if len(low_tensor_hits) >= 2:
        last = low_tensor_hits[-1]
        return {
            "mode": "active_gpu_idle_tensor",
            "source": "metrics.jsonl",
            "hits": len(low_tensor_hits),
            "gpu_util_pct": last["gpu_util_pct"],
            "tensor_active_pct": last["tensor_active_pct"],
            "step": last["step"],
        }
    for src, obj in (("heartbeat.json", hb_obj), ("result.json", res_obj)):
        _extra = obj.get("extra")
        extra = _extra if isinstance(_extra, dict) else {}
        _latest = obj.get("latest")
        _metrics = obj.get("metrics")
        latest: Dict[str, Any] = _latest if isinstance(_latest, dict) else (_metrics if isinstance(_metrics, dict) else {})
        gu = obj.get("gpu_util_pct") if obj.get("gpu_util_pct") is not None else (extra.get("gpu_util_pct") if extra.get("gpu_util_pct") is not None else latest.get("gpu_util_pct"))
        ta = obj.get("tensor_active_pct") if obj.get("tensor_active_pct") is not None else (extra.get("tensor_active_pct") if extra.get("tensor_active_pct") is not None else latest.get("tensor_active_pct"))
        if gu is not None and ta is not None and _is_finite_num(gu) and _is_finite_num(ta) and float(gu) >= 80.0 and float(ta) <= 15.0:
            return {
                "mode": "active_gpu_idle_tensor",
                "source": src,
                "gpu_util_pct": float(gu),
                "tensor_active_pct": float(ta),
                "step": obj.get("step") or obj.get("final_step"),
            }
        # Heartbeat reporting active GPU during train with zero step throughput
        if (
            src == "heartbeat.json"
            and str(obj.get("phase") or "") == "train"
            and gu is not None
            and _is_finite_num(gu)
            and float(gu) >= 80.0
            and _is_finite_num(obj.get("throughput_steps_per_s"))
            and float(obj["throughput_steps_per_s"]) == 0.0
        ):
            return {
                "mode": "stalled_step_active_gpu",
                "source": "heartbeat.json",
                "gpu_util_pct": float(gu),
                "throughput_steps_per_s": 0.0,
                "step": obj.get("step"),
            }

    # 3. Stalled step progress across >= 4 consecutive metric rows with active GPU (>=80%) and >= 60s elapsed
    if len(rows) >= 4:
        tail = rows[-4:]
        steps_f = [int(st) for r in tail for st in (r.get("step"),) if st is not None and _is_finite_num(st)]
        gpus_f = [float(g) for r in tail for g in (r.get("gpu_util_pct"),) if g is not None and _is_finite_num(g)]
        ts_f = [
            float(tv)
            for r in tail
            for tv in (r.get("t") if r.get("t") is not None else r.get("ts"),)
            if tv is not None and _is_finite_num(tv)
        ]
        if (
            len(steps_f) == 4
            and len(set(steps_f)) == 1
            and len(gpus_f) == 4
            and all(g >= 80.0 for g in gpus_f)
            and len(ts_f) == 4
            and (ts_f[-1] - ts_f[0]) >= 60.0
        ):
            return {
                "mode": "stalled_step_active_gpu",
                "source": "metrics.jsonl",
                "stalled_step": steps_f[-1],
                "elapsed_s": round(ts_f[-1] - ts_f[0], 2),
                "gpu_util_pct": gpus_f[-1],
            }
    return None


def _analyze_single_run(
    rdir: Path,
    cfg: Dict[str, Any],
    *,
    m_name: Optional[str],
    m_dir: str,
    cfg_base_tp: Any,
    div_ratio: float,
    rise_window: int,
    tp_drop_frac: float,
    stag_min_pts: int,
    grad_norm_window: int = 20,
    grad_norm_z_thresh: float = 5.0,
    goodput_min_ratio: float = 0.70,
) -> Dict[str, Any]:
    """Compute per-run alerts, median throughput, and score with `(ino, size, mtime_ns)` LRU caching."""
    pcfg = cfg.get("pathologies") if isinstance(cfg.get("pathologies"), dict) else {}
    patho_sig = json.dumps(pcfg, sort_keys=True, default=str) if pcfg else ""
    cache_key = (
        str(rdir),
        m_name,
        m_dir,
        float(cfg_base_tp) if _is_finite_num(cfg_base_tp) else None,
        div_ratio,
        rise_window,
        tp_drop_frac,
        stag_min_pts,
        grad_norm_window,
        grad_norm_z_thresh,
        goodput_min_ratio,
        patho_sig,
    )
    sig = _run_stat_sig(rdir)
    with _RUN_ALERT_CACHE_LOCK:
        hit = _RUN_ALERT_CACHE.get(cache_key)
        if hit is not None and hit[0] == sig:
            _RUN_ALERT_CACHE.move_to_end(cache_key)
            return hit[1]

    rid = rdir.name
    run_alerts: List[Dict[str, Any]] = []
    rows, non_finite = _read_metrics_jsonl(rdir / "metrics.jsonl")
    res_obj = read_json_safe(rdir / "result.json") or {}
    hb_obj = read_json_safe(rdir / "heartbeat.json") or {}
    sc_obj = read_json_safe(rdir / "score.json") or {}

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

    if non_finite:
        first = non_finite[0]
        run_alerts.append(_make_alert(
            "NAN_INF_LOSS",
            "critical",
            rid,
            f"Run {rid} logged non-finite value for '{first['metric']}' ({first['value']}) at step {first.get('step')}",
            {"first": first, "non_finite_count": len(non_finite), "samples": non_finite[:5]},
        ))

    series = _extract_series(rows)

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
        run_alerts.append(_make_alert("LOSS_DIVERGENCE", div["severity"], rid, msg, div))

    tp_info = _extract_run_throughput(series)
    within_drop_emitted = False
    run_tp: Optional[Tuple[str, str, float]] = None
    if tp_info is not None:
        tp_name, tp_pts = tp_info
        drop = _check_within_run_throughput_drop(tp_name, tp_pts, drop_frac=tp_drop_frac)
        if drop is not None:
            within_drop_emitted = True
            run_alerts.append(_make_alert(
                "THROUGHPUT_DROP",
                "warning",
                rid,
                f"Run {rid} throughput '{tp_name}' dropped {drop['drop_pct']}% "
                f"({drop['baseline']} -> {drop['recent']})",
                drop,
            ))
        med_tp = statistics.median([v for _, v in tp_pts])
        run_tp = (rid, tp_name, med_tp)
    else:
        for src in (res_obj.get("metrics"), hb_obj.get("metrics"), hb_obj.get("latest")):
            if isinstance(src, dict):
                for k, v in src.items():
                    if THROUGHPUT_KEY_RE.search(str(k)) and _is_finite_num(v) and float(v) > 0:
                        run_tp = (rid, str(k), float(v))
                        break
                else:
                    continue
                break

    if not within_drop_emitted and _is_finite_num(cfg_base_tp) and float(cfg_base_tp) > 0 and run_tp is not None:
        _, tname, tval = run_tp
        base_v = float(cfg_base_tp)
        if tval < base_v * (1.0 - tp_drop_frac):
            pct = round((1.0 - tval / base_v) * 100.0, 2)
            run_alerts.append(_make_alert(
                "THROUGHPUT_DROP",
                "warning",
                rid,
                f"Run {rid} throughput '{tname}' ({tval:.4g}) is {pct}% below configured baseline ({base_v:.4g})",
                {"metric": tname, "mode": "configured_baseline", "baseline": base_v, "observed": round(tval, 4), "drop_pct": pct},
            ))

    stag = _check_run_stagnation(series, cfg, min_points=stag_min_pts)
    if stag is not None:
        run_alerts.append(_make_alert(
            "STAGNATION",
            "warning",
            rid,
            f"Run {rid} metric '{stag['metric']}' stagnated ({stag['mode']}: stale for {stag.get('stale_points')} points)",
            stag,
        ))

    gn_spike = _check_run_grad_norm_spike(rows, window=grad_norm_window, z_thresh=grad_norm_z_thresh)
    if gn_spike is not None:
        fsp = gn_spike["first_spike"]
        run_alerts.append(_make_alert(
            "GRAD_NORM_SPIKE",
            gn_spike["severity"],
            rid,
            f"Run {rid} grad norm '{gn_spike['metric']}' spiked to {fsp.get('grad_norm')} at step {fsp.get('step')} "
            f"(z={fsp.get('robust_z')}, baseline median={fsp.get('baseline_median')})",
            gn_spike,
        ))

    gp_info = _extract_run_goodput(rows, res_obj, hb_obj)
    if gp_info is not None and float(gp_info["ratio"]) < goodput_min_ratio:
        gp_ratio = float(gp_info["ratio"])
        gp_sev = "critical" if gp_ratio < 0.50 else "warning"
        run_alerts.append(_make_alert(
            "GOODPUT_COLLAPSE",
            gp_sev,
            rid,
            f"Run {rid} effective Goodput collapsed to {round(gp_ratio * 100.0, 1)}% "
            f"(threshold {round(goodput_min_ratio * 100.0, 1)}%)",
            {**gp_info, "threshold_ratio": goodput_min_ratio},
        ))

    grey = _check_grey_failure_hang(rows, res_obj, hb_obj)
    if grey is not None:
        if grey["mode"] == "straggler_rank":
            gmsg = (
                f"Run {rid} grey-failure straggler detected on rank {grey['straggler_rank']} "
                f"({grey['straggler_ratio']}x median step {grey['median_rank_step_ms']} ms)"
            )
        elif grey["mode"] == "active_gpu_idle_tensor":
            gmsg = (
                f"Run {rid} grey-failure hang: GPU util {grey['gpu_util_pct']}% (>=80%) "
                f"with Tensor Core active {grey['tensor_active_pct']}% (<=15%)"
            )
        else:
            gmsg = f"Run {rid} grey-failure hang: step progress stalled with active GPU ({grey['gpu_util_pct']}%)"
        run_alerts.append(_make_alert("GREY_FAILURE_HANG", "critical", rid, gmsg, grey))

    # Frontier precursor training pathologies (MoE, layer update ratios, attention entropy, logit/z-loss, FP8/FP4, RLVR)
    patho_rows: List[Dict[str, Any]] = list(rows)
    for snap_obj in (res_obj, hb_obj):
        if isinstance(snap_obj, dict) and any(k in snap_obj for k in ("moe", "layers", "attn", "quant", "fp8", "fp4", "nvfp4", "rlvr", "rl")):
            patho_rows.append(snap_obj)
    if patho_rows:
        pdet = detect_training_pathologies(patho_rows, cfg=cfg)
        for pf in pdet.get("findings") or []:
            p_details = dict(pf.get("details") or {})
            if pf.get("remediation"):
                p_details["remediation"] = pf["remediation"]
            run_alerts.append(_make_alert(
                str(pf["code"]),
                str(pf.get("severity") or "warning"),
                rid,
                f"Run {rid}: {pf.get('message') or pf['code']}",
                p_details,
            ))

    score_val: Optional[float] = None
    if _is_finite_num(sc_obj.get("value")):
        score_val = float(sc_obj["value"])
    elif isinstance(res_obj.get("best"), dict) and _is_finite_num(res_obj["best"].get("value")):
        score_val = float(res_obj["best"]["value"])
    elif m_name and isinstance(res_obj.get("metrics"), dict) and _is_finite_num(res_obj["metrics"].get(m_name)):
        score_val = float(res_obj["metrics"][m_name])

    result = {
        "alerts": run_alerts,
        "tp": run_tp,
        "score": (rid, score_val) if score_val is not None else None,
    }
    with _RUN_ALERT_CACHE_LOCK:
        if cache_key in _RUN_ALERT_CACHE:
            _RUN_ALERT_CACHE.move_to_end(cache_key)
        else:
            while len(_RUN_ALERT_CACHE) >= _MAX_RUN_ALERT_CACHE:
                _RUN_ALERT_CACHE.popitem(last=False)
        _RUN_ALERT_CACHE[cache_key] = (sig, result)
    return result


def _extract_series(rows: Sequence[Dict[str, Any]]) -> Dict[str, List[Tuple[float, float]]]:
    """Extract `{metric_name: [(step, finite_val), ...]}` from metric rows."""
    series: Dict[str, List[Tuple[float, float]]] = {}
    for idx, row in enumerate(rows):
        raw_step = row.get("step")
        step = float(raw_step) if (raw_step is not None and _is_finite_num(raw_step)) else float(idx)
        for k, v in row.items():
            if k in ("step", "t", "ts", "time", "at", "epoch"):
                continue
            if _is_finite_num(v):
                series.setdefault(str(k), []).append((step, float(v)))
    return series


def _is_loss_metric(name: str, cfg: Dict[str, Any]) -> bool:
    _mcfg = cfg.get("metric")
    mcfg: Dict[str, Any] = _mcfg if isinstance(_mcfg, dict) else {}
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
    _mcfg = cfg.get("metric")
    mcfg: Dict[str, Any] = _mcfg if isinstance(_mcfg, dict) else {}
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
    except (ImportError, AttributeError, OSError, ValueError, TypeError) as exc:
        _LOG.warning("decide.val_budget_report unavailable; using built-in fallback: %s", exc)

    _vb_cfg = cfg_eff.get("val_budget")
    vb_cfg: Dict[str, Any] = _vb_cfg if isinstance(_vb_cfg, dict) else {}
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


def _resolve_alert_rule_callable(plugin_obj: Any, name: str) -> Callable[..., Any]:
    target = plugin_obj
    if isinstance(target, type):
        target = target()
    if callable(target):
        return target
    for meth in ("evaluate", "check", "scan", "run"):
        fn = getattr(target, meth, None)
        if callable(fn):
            return fn
    raise TypeError(f"Plugin nnharness.alert_rules:{name} is not callable and has no evaluate/check method")


def load_alert_rule_plugin(
    root: Path,
    plugin_name: str,
    *,
    entry_points_override: Optional[Dict[str, Sequence[Any]]] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> Callable[..., Any]:
    """Load a fail-closed SHA-256 allowlisted `nnharness.alert_rules` plugin callable."""
    from .plugins import load_plugin

    obj = load_plugin(
        Path(root).resolve(),
        "nnharness.alert_rules",
        plugin_name,
        entry_points_override=entry_points_override,
        search_paths=search_paths,
    )
    return _resolve_alert_rule_callable(obj, plugin_name)


def _invoke_extra_rule(
    rule: Callable[..., Any],
    root: Path,
    cfg: Dict[str, Any],
    run_id: Optional[str],
) -> Any:
    """Invoke a plugin alert rule using signature-aware binding so internal TypeErrors are never masked."""
    try:
        sig = inspect.signature(rule)
        params = list(sig.parameters.values())
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        has_varpos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        pos_params = [
            p for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        kw_names = {
            p.name for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }
    except (TypeError, ValueError):
        return rule(root, cfg, run_id=run_id)

    kwargs: Dict[str, Any] = {}
    if has_varkw or "run_id" in kw_names:
        kwargs["run_id"] = run_id
    if has_varpos or len(pos_params) >= 2:
        return rule(root, cfg, **kwargs)
    if len(pos_params) == 1:
        return rule(root, **kwargs)
    return rule(**kwargs)


def scan_alerts(
    root: Path,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    run_id: Optional[str] = None,
    verify_checkpoints: bool = True,
    precomputed_integrity: Optional[Dict[str, Any]] = None,
    extra_rules: Optional[Sequence[Callable[..., Any]]] = None,
    plugin_rules: Optional[Sequence[Any]] = None,
    auto_load_plugins: bool = True,
    entry_points_override: Optional[Dict[str, Sequence[Any]]] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Scan a project (or a single run) for health, integrity, throughput, stagnation, pathology, and budget alerts."""
    root = Path(root).resolve()
    cfg = cfg if isinstance(cfg, dict) else load_config(root)
    _acfg = cfg.get("alerts")
    acfg: Dict[str, Any] = _acfg if isinstance(_acfg, dict) else {}
    diagnostics: List[Dict[str, Any]] = []

    div_ratio = float(acfg.get("divergence_ratio", 2.5))
    rise_window = max(2, int(acfg.get("divergence_rise_window", 4)))
    tp_drop_frac = float(acfg.get("throughput_drop_pct", 0.35))
    stag_iters = max(2, int(acfg.get("stagnation_iters", 5)))
    stag_min_pts = max(4, int(acfg.get("stagnation_min_points", 10)))
    budget_warn_ratio = float(acfg.get("budget_warn_ratio", 0.80))
    grad_norm_window = max(5, int(acfg.get("grad_norm_window", 20)))
    grad_norm_z_thresh = float(acfg.get("grad_norm_z_thresh", 5.0))
    goodput_min_ratio = float(acfg.get("goodput_min_ratio", 0.70))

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
    _mcfg = cfg.get("metric")
    mcfg: Dict[str, Any] = _mcfg if isinstance(_mcfg, dict) else {}
    m_name = mcfg.get("name")
    m_dir = mcfg.get("direction") or "minimize"

    cfg_base_tp = acfg.get("baseline_throughput")
    for rdir in target_dirs:
        rs = _analyze_single_run(
            rdir,
            cfg,
            m_name=m_name,
            m_dir=m_dir,
            cfg_base_tp=cfg_base_tp,
            div_ratio=div_ratio,
            rise_window=rise_window,
            tp_drop_frac=tp_drop_frac,
            stag_min_pts=stag_min_pts,
            grad_norm_window=grad_norm_window,
            grad_norm_z_thresh=grad_norm_z_thresh,
            goodput_min_ratio=goodput_min_ratio,
        )
        if rs["alerts"]:
            alerts.extend(dict(a) for a in rs["alerts"])
        if rs["tp"] is not None:
            run_throughputs.append(rs["tp"])
        if rs["score"] is not None:
            run_scores_chronological.append(rs["score"])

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
            _limits = st.get("limits")
            limits: Dict[str, Any] = _limits if isinstance(_limits, dict) else {}
            _counters = st.get("counters")
            counters: Dict[str, Any] = _counters if isinstance(_counters, dict) else {}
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
                if uv is None or not _is_finite_num(uv):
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

            # Campaign-level GOODPUT_COLLAPSE (< 0.70)
            camp_gp: Optional[float] = None
            if _is_finite_num(st.get("goodput_ratio")):
                camp_gp = float(st["goodput_ratio"])
            elif _is_finite_num(counters.get("valid_gpu_s")) and _is_finite_num(counters.get("gpu_s")) and float(counters["gpu_s"]) > 0:
                camp_gp = max(0.0, min(1.0, float(counters["valid_gpu_s"]) / float(counters["gpu_s"])))
            if camp_gp is not None and camp_gp < goodput_min_ratio:
                alerts.append(_make_alert(
                    "GOODPUT_COLLAPSE",
                    "critical" if camp_gp < 0.50 else "warning",
                    None,
                    f"Campaign '{cname}' effective Goodput collapsed to {round(camp_gp * 100.0, 1)}% "
                    f"(threshold {round(goodput_min_ratio * 100.0, 1)}%)",
                    {"source": "campaign", "campaign": cname, "ratio": round(camp_gp, 6), "threshold_ratio": goodput_min_ratio},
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
    except (ImportError, AttributeError, OSError, ValueError, TypeError) as exc:
        _LOG.warning("cache_pacing.analyze_campaign_cache failed: %s", exc)
        diagnostics.append({
            "source": "cache_pacing",
            "error": f"{type(exc).__name__}: {exc}",
        })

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

    # 7. Unresolved Mirror Split-Brain Drift (`SPLIT_BRAIN_DRIFT`)
    mirror_drift = read_json_safe(root / MIRROR_DRIFT_REL)
    if isinstance(mirror_drift, dict) and not mirror_drift.get("resolved"):
        raw_findings = list(mirror_drift.get("findings") or [])
        if run_id is not None:
            matched_findings = [f for f in raw_findings if isinstance(f, dict) and f.get("run_id") == run_id]
        else:
            matched_findings = [f for f in raw_findings if isinstance(f, dict)]
        d_count = len(matched_findings) if matched_findings else (
            int(mirror_drift.get("drift_count") or 0) if (run_id is None and mirror_drift.get("has_drift")) else 0
        )
        if d_count > 0:
            affected = sorted({str(f.get("run_id")) for f in matched_findings if f.get("run_id")})
            alerts.append(_make_alert(
                "SPLIT_BRAIN_DRIFT",
                "critical",
                run_id if run_id is not None else (affected[0] if len(affected) == 1 else None),
                f"Mirror split-brain drift detected: {d_count} remote discrepancy(s) contradicting authoritative local ledger"
                + (f" (runs: {', '.join(affected[:5])})" if affected else ""),
                {
                    "drift_count": d_count,
                    "affected_runs": affected[:20],
                    "findings": matched_findings[:10],
                    "checked_at": mirror_drift.get("checked_at"),
                },
            ))

    # 8. Optional Plugin Rules (`extra_rules` + SHA-256 allowlisted `nnharness.alert_rules` plugins)
    combined_rules: List[Tuple[str, Any]] = []
    for idx, rule in enumerate(extra_rules or ()):
        combined_rules.append((getattr(rule, "__name__", f"rule_{idx}"), rule))

    loaded_plugin_rules: List[str] = []
    if plugin_rules is not None:
        # Explicit plugin_rules: fail-closed (PluginSecurityError propagates before any untrusted code runs)
        for idx, item in enumerate(plugin_rules):
            if callable(item):
                combined_rules.append((getattr(item, "__name__", f"plugin_rule_{idx}"), item))
                continue
            pname = str(item or "").strip()
            fn = load_alert_rule_plugin(
                root,
                pname,
                entry_points_override=entry_points_override,
                search_paths=search_paths,
            )
            loaded_plugin_rules.append(pname)
            combined_rules.append((f"plugin:{pname}", fn))
    elif auto_load_plugins and cfg.get("allowed_plugins"):
        from .plugins import PluginSecurityError, list_allowed_plugins_for_group

        allowed_alert_plugins = list_allowed_plugins_for_group(root, "nnharness.alert_rules")
        for entry in allowed_alert_plugins:
            pname = str(entry.get("name") or "").strip()
            if not pname:
                continue
            try:
                fn = load_alert_rule_plugin(
                    root,
                    pname,
                    entry_points_override=entry_points_override,
                    search_paths=search_paths,
                )
            except PluginSecurityError as exc:
                _LOG.warning("Allowlisted alert rule plugin %r failed verification: %s", pname, exc)
                diagnostics.append({"source": f"plugin_rule:{pname}", "error": f"PluginSecurityError: {exc}"})
                alerts.append(_make_alert(
                    "PLUGIN_VERIFICATION_FAILED",
                    "warning",
                    None,
                    f"Allowlisted alert rule plugin 'nnharness.alert_rules:{pname}' blocked fail-closed: {exc}",
                    {"group": "nnharness.alert_rules", "plugin": pname, "error": str(exc)},
                ))
                continue
            except TypeError as exc:
                _LOG.warning("Alert rule plugin %r is invalid: %s", pname, exc)
                diagnostics.append({"source": f"plugin_rule:{pname}", "error": f"{type(exc).__name__}: {exc}"})
                continue
            loaded_plugin_rules.append(pname)
            combined_rules.append((f"plugin:{pname}", fn))

    for idx, (rname, rule) in enumerate(combined_rules):
        if not callable(rule):
            msg = f"extra_rules[{idx}] is not callable ({type(rule).__name__})"
            _LOG.warning("Skipping invalid alert rule: %s", msg)
            diagnostics.append({"source": f"extra_rule:{rname}", "error": msg})
            continue
        try:
            produced = _invoke_extra_rule(rule, root, cfg, run_id)
        except Exception as exc:  # noqa: BLE001 - intentional crash-isolation boundary for user plugin rules
            _LOG.warning("Plugin alert rule %r raised %s: %s", rname, type(exc).__name__, exc)
            diagnostics.append({"source": f"extra_rule:{rname}", "error": f"{type(exc).__name__}: {exc}"})
            continue
        if produced is None:
            continue
        produced_items: List[Any] = [produced] if isinstance(produced, dict) else (list(produced) if isinstance(produced, (list, tuple)) else [])
        for item in produced_items:
            if not isinstance(item, dict) or not item.get("code"):
                continue
            item_rid = item.get("run_id")
            if run_id is not None and item_rid is not None and str(item_rid) != str(run_id):
                continue
            alerts.append(_make_alert(
                str(item["code"]),
                str(item.get("severity") or "warning"),
                str(item_rid) if item_rid is not None else None,
                str(item.get("message") or item["code"]),
                item.get("details") if isinstance(item.get("details"), dict) else {},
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
        "diagnostics": diagnostics,
        "plugin_rules_loaded": loaded_plugin_rules,
        "scanned_runs": len(target_dirs),
        "remote_spend": spend,
        "val_budget": val_budget,
        "cache_pacing": cache_pacing,
        "scanned_at": _iso(),
    }


evaluate_alerts = scan_alerts


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nn alerts", description="Scan runs, campaigns, integrity, and spend caps for alerts.")
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--run", dest="run_id", default=None, help="Limit scan to a specific run ID")
    ap.add_argument(
        "--plugin-rule",
        action="append",
        default=None,
        help="Optional SHA-256 allowlisted nnharness.alert_rules plugin name (repeatable)",
    )
    ap.add_argument(
        "--no-auto-plugins",
        action="store_true",
        help="Disable automatic loading of allowlisted nnharness.alert_rules plugins",
    )
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON")
    ap.add_argument("--fail-on-critical", action="store_true", help="Exit with code 1 if any critical alert is present")
    args = ap.parse_args(argv)

    from .plugins import PluginSecurityError

    try:
        res = scan_alerts(
            Path(args.root),
            run_id=args.run_id,
            plugin_rules=args.plugin_rule,
            auto_load_plugins=not args.no_auto_plugins,
        )
    except PluginSecurityError as exc:
        sys.stderr.write(f"nn alerts: {exc}\n")
        return 2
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
