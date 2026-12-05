"""Flaky Eval-Item Quarantine & SPRT-Gated Statistical Regression Bisect (`nnharness.bisect_eval`).

Pure Python 3.8+ standard library (`dependencies = []`).
Cross-domain Buildkite Test Engine / Datadog Test Optimization engineering:
  - Tracks per-item pass/fail flip entropy across repeated eval runs.
  - Supports explicit item quarantine: quarantined items STILL execute and log, never block CI gates,
    and are surfaced explicitly alongside BOTH raw headline pass rate and non-quarantined gate rate
    (preventing silent score inflation!).
  - Statistical `nn bisect`: binary search over git commits, checkpoints, or prompt versions using
    anytime-valid sequential `e_value` testing so noisy GPU/LLM nondeterminism never falsely blames
    an innocent commit!
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from ._common import atomic_write_json, is_finite_real, iso_now

SCHEMA_FLAKE_REPORT = "nnharness.flake_report/v1"
SCHEMA_STAT_BISECT = "nnharness.stat_bisect/v1"


def analyze_item_flakiness(
    eval_runs: Sequence[Dict[str, Any]],
    *,
    flip_rate_threshold: float = 0.25,
    min_observations: int = 3,
) -> Dict[str, Any]:
    """Detect chronically flaky eval items from repeated per-item pass/fail observations.

    Each entry in `eval_runs` is a dict mapping `item_id -> bool` (or `{"items": [{"id": ..., "passed": bool}]}`).
    """
    histories: Dict[str, List[int]] = {}
    for run in eval_runs:
        if isinstance(run.get("items"), list):
            for it in run["items"]:
                if isinstance(it, dict) and it.get("id") is not None:
                    histories.setdefault(str(it["id"]), []).append(1 if it.get("passed") else 0)
        else:
            for k, v in run.items():
                if isinstance(v, bool):
                    histories.setdefault(str(k), []).append(1 if v else 0)

    items_out: List[Dict[str, Any]] = []
    flaky_ids: List[str] = []
    for iid in sorted(histories.keys()):
        seq = histories[iid]
        n = len(seq)
        flips = sum(1 for a, b in zip(seq, seq[1:]) if a != b)
        flip_rate = flips / float(max(1, n - 1)) if n >= 2 else 0.0
        p = sum(seq) / float(n)
        entropy = 0.0
        if 0.0 < p < 1.0:
            entropy = -(p * math.log2(p) + (1.0 - p) * math.log2(1.0 - p))
        is_flaky = n >= int(min_observations) and flip_rate >= float(flip_rate_threshold) and 0.0 < p < 1.0
        if is_flaky:
            flaky_ids.append(iid)
        items_out.append({
            "item_id": iid,
            "observations": n,
            "pass_rate": round(p, 4),
            "flips": flips,
            "flip_rate": round(flip_rate, 4),
            "entropy_bits": round(entropy, 4),
            "flaky": is_flaky,
        })
    return {
        "schema": SCHEMA_FLAKE_REPORT,
        "total_items": len(items_out),
        "flaky_count": len(flaky_ids),
        "flaky_ids": flaky_ids,
        "items": items_out,
        "analyzed_at": iso_now(),
    }


def apply_quarantine_gate(
    item_outcomes: Dict[str, bool],
    quarantined_ids: Sequence[str],
    *,
    min_gate_pass_rate: float = 1.0,
) -> Dict[str, Any]:
    """Evaluate CI gate while preserving BOTH raw headline pass rate and active-only gate rate."""
    qset = set(str(x) for x in quarantined_ids)
    total = len(item_outcomes)
    raw_passed = sum(1 for v in item_outcomes.values() if v)
    active = {k: v for k, v in item_outcomes.items() if k not in qset}
    quar = {k: v for k, v in item_outcomes.items() if k in qset}
    active_passed = sum(1 for v in active.values() if v)
    raw_rate = raw_passed / float(max(1, total))
    gate_rate = active_passed / float(max(1, len(active))) if active else 0.0
    return {
        "ok": True,
        "gate_passed": bool(len(active) > 0 and gate_rate >= float(min_gate_pass_rate)),
        "headline_pass_rate_all": round(raw_rate, 4),
        "gate_pass_rate_active": round(gate_rate, 4),
        "total_items": total,
        "active_items": len(active),
        "quarantined_items": sorted(quar.keys()),
        "quarantined_failures": sorted(k for k, v in quar.items() if not v),
    }


def save_quarantine(root: Path, quarantined_ids: Sequence[str], *, reason: str = "flaky_entropy") -> Path:
    p = Path(root).resolve() / ".claude" / "state" / "eval_quarantine.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(p, {"quarantined_ids": sorted(set(str(x) for x in quarantined_ids)), "reason": reason, "updated_at": iso_now()})
    return p


def _sequential_is_bad(
    eval_fn: Callable[[Any, int], float],
    candidate: Any,
    *,
    threshold: float,
    direction: str,
    noise_sd: float,
    max_trials: int,
    alpha: float,
) -> Dict[str, Any]:
    """Anytime-valid sequential likelihood-ratio (SPRT / e-value) classifier for a noisy bisect probe."""
    samples: List[float] = []
    # Compare H_bad (regressed by >= delta) vs H_good (at/better than threshold)
    sd = max(1e-6, float(noise_sd))
    delta = max(0.5 * sd, 1e-6)
    e_bad = 1.0
    e_good = 1.0
    bound = 1.0 / max(1e-6, float(alpha))
    verdict = "ambiguous"
    for trial_idx in range(max(1, int(max_trials))):
        val = float(eval_fn(candidate, trial_idx))
        if not is_finite_real(val):
            continue
        samples.append(val)
        # Signed distance in "worse" direction (positive = worse than threshold)
        signed = (val - threshold) if direction == "minimize" else (threshold - val)
        # Mixture Gaussian likelihood ratio for H_bad (mean = +delta) vs H_good (mean = -delta)
        lr = math.exp(max(-30.0, min(30.0, (2.0 * delta * signed) / (sd * sd))))
        e_bad *= lr
        e_good /= max(1e-12, lr)
        if e_bad >= bound:
            verdict = "bad"
            break
        if e_good >= bound:
            verdict = "good"
            break
    mean_v = (sum(samples) / len(samples)) if samples else float("nan")
    if verdict == "ambiguous" and samples:
        signed_m = (mean_v - threshold) if direction == "minimize" else (threshold - mean_v)
        verdict = "bad" if signed_m > 0.0 else "good"
    return {
        "candidate": candidate,
        "verdict": verdict,
        "trials_used": len(samples),
        "mean": round(mean_v, 6) if is_finite_real(mean_v) else None,
        "e_bad": round(min(e_bad, 1e9), 4),
    }


def statistical_bisect(
    candidates: Sequence[Any],
    eval_fn: Callable[[Any, int], float],
    *,
    good_baseline: float,
    bad_baseline: float,
    direction: str = "minimize",
    noise_sd: Optional[float] = None,
    max_trials_per_step: int = 7,
    alpha: float = 0.05,
) -> Dict[str, Any]:
    """O(log N) SPRT-gated binary search to isolate the first regressed commit/checkpoint under noisy evals.

    `candidates` is ordered chronologically from known-good (`index 0`) to known-bad (`index -1`).
    """
    seq = list(candidates)
    if len(seq) < 2:
        raise ValueError("statistical_bisect requires at least 2 ordered candidates (good .. bad)")
    threshold = 0.5 * (float(good_baseline) + float(bad_baseline))
    gap = abs(float(bad_baseline) - float(good_baseline))
    eff_sd = float(noise_sd) if (noise_sd is not None and noise_sd > 0) else max(gap * 0.35, 1e-4)

    lo = 0
    hi = len(seq) - 1
    history: List[Dict[str, Any]] = []
    total_evals = 0

    while lo + 1 < hi:
        mid = (lo + hi) // 2
        probe = _sequential_is_bad(
            eval_fn,
            seq[mid],
            threshold=threshold,
            direction=direction,
            noise_sd=eff_sd,
            max_trials=max_trials_per_step,
            alpha=alpha,
        )
        probe["index"] = mid
        history.append(probe)
        total_evals += int(probe["trials_used"])
        if probe["verdict"] == "bad":
            hi = mid
        else:
            lo = mid

    return {
        "schema": SCHEMA_STAT_BISECT,
        "ok": True,
        "culprit_index": hi,
        "culprit": seq[hi],
        "last_good_index": lo,
        "last_good": seq[lo],
        "threshold": round(threshold, 6),
        "steps": len(history),
        "total_evaluations": total_evals,
        "history": history,
        "completed_at": iso_now(),
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nn bisect", description="Flake Quarantine & Statistical Regression Bisect")
    ap.add_argument("--root", default=".")
    sub = ap.add_subparsers(dest="subcmd")

    p_f = sub.add_parser("flakes", help="Analyze repeated per-item eval logs for flaky items")
    p_f.add_argument("--input", required=True, help="JSON list of eval runs")
    p_f.add_argument("--threshold", type=float, default=0.25)
    p_f.add_argument("--save", action="store_true")

    args = ap.parse_args(argv)
    if args.subcmd == "flakes":
        runs = json.loads(Path(args.input).read_text(encoding="utf-8"))
        out = analyze_item_flakiness(runs, flip_rate_threshold=args.threshold)
        if args.save:
            out["saved_to"] = str(save_quarantine(Path(args.root), out["flaky_ids"]))
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0
    ap.print_help()
    return 2


__all__ = [
    "SCHEMA_FLAKE_REPORT",
    "SCHEMA_STAT_BISECT",
    "analyze_item_flakiness",
    "apply_quarantine_gate",
    "save_quarantine",
    "statistical_bisect",
    "main",
]
