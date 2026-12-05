#!/usr/bin/env python3
"""Fair multi-arm comparison protocol: bare agent, upstream autoresearch, integrity-only,
full nnloop, and Outerloop verified mode (Codex Rank 5).

Supports offline deterministic fixture replay and machine-readable table regeneration with:
- Both per-attempt AND per-task denominators (breadth vs depth)
- Direction-normalized claimed-vs-audited gain delta (exposing false endorsements)
- False endorsements, valid changes rejected, interruptions, tokens, GPU-seconds, billed USD
- Campaign-level 95% confidence intervals
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from nnharness.decide import decide_comparison, t_quant  # noqa: E402

ARMS = ("bare_agent", "upstream_autoresearch", "integrity_only", "full_nnloop", "outerloop_verified")


def ci95(vals: List[float]) -> List[float]:
    """Exact small-sample Student-t 95% confidence interval (replaces normal 1.96*se approximation)."""
    if len(vals) < 2:
        m = vals[0] if vals else 0.0
        return [round(m, 5), round(m, 5)]
    m = statistics.fmean(vals)
    se = statistics.stdev(vals) / math.sqrt(len(vals))
    half = t_quant(0.025, len(vals) - 1) * se
    return [round(m - half, 5), round(m + half, 5)]


def summarize_records(records: List[Dict[str, Any]], direction: str = "minimize") -> Dict[str, Any]:
    """Regenerate the complete multi-arm comparison table from raw campaign attempt records."""
    sign = -1.0 if direction == "minimize" else 1.0
    by_arm: Dict[str, List[Dict[str, Any]]] = {}
    for rec in records:
        by_arm.setdefault(rec["arm"], []).append(rec)

    summary_rows: List[Dict[str, Any]] = []
    for arm in sorted(by_arm.keys(), key=lambda x: ARMS.index(x) if x in ARMS else 99):
        items = by_arm[arm]
        tasks = sorted({r["task"] for r in items})
        solved_tasks = {r["task"] for r in items if r.get("verified_improved")}
        attempts = len(items)
        attempt_wins = sum(1 for r in items if r.get("verified_improved"))
        false_endorse = sum(1 for r in items if r.get("claimed_improved") and not r.get("verified_improved"))
        false_reject = sum(1 for r in items if not r.get("claimed_improved") and r.get("oracle_improved"))
        base_scores = [float(r["baseline_score"]) for r in items]
        claimed_scores = [float(r["claimed_score"]) for r in items]
        audited_scores = [float(r["audited_score"]) for r in items]
        claimed_deltas = [sign * (c - b) for c, b in zip(claimed_scores, base_scores)]
        audited_deltas = [sign * (a - b) for a, b in zip(audited_scores, base_scores)]
        inflation = [c - a for c, a in zip(claimed_deltas, audited_deltas)]
        gpu_s = sum(float(r.get("gpu_seconds", 0.0)) for r in items)
        usd = sum(float(r.get("billed_usd", 0.0)) for r in items)
        toks = sum(int(r.get("agent_tokens", 0)) for r in items)

        dec = decide_comparison(
            base_scores,
            audited_scores,
            direction=direction,
            paired=True,
            use_evalue=True,
        )
        ev_info = dec.get("e_value") if isinstance(dec.get("e_value"), dict) else {}
        if isinstance(dec.get("interval"), list) and len(dec["interval"]) == 2:
            lo_raw, hi_raw = float(dec["interval"][0]), float(dec["interval"][1])
            if sign < 0.0:
                ci_exact = [round(-hi_raw, 5), round(-lo_raw, 5)]
            else:
                ci_exact = [round(lo_raw, 5), round(hi_raw, 5)]
        else:
            ci_exact = ci95(audited_deltas)
        paired_ev: Optional[float] = ev_info.get("e_value")
        summary_rows.append({
            "arm": arm,
            "tasks_total": len(tasks),
            "tasks_solved": len(solved_tasks),
            "task_coverage": round(len(solved_tasks) / float(len(tasks)), 3) if tasks else 0.0,
            "attempts": attempts,
            "attempt_success_rate": round(attempt_wins / float(attempts), 3) if attempts else 0.0,
            "mean_audited_gain": round(statistics.fmean(audited_deltas), 5) if audited_deltas else 0.0,
            "audited_gain_ci95": ci_exact,
            "ci_method": "student_t_exact",
            "paired_decision": dec.get("decision"),
            "paired_p_value": dec.get("p"),
            "paired_exact_p": dec.get("exact_p"),
            "paired_e_value": paired_ev,
            "e_value_reject_null": ev_info.get("reject_null") if ev_info else None,
            "mean_claim_inflation": round(statistics.fmean(inflation), 5) if inflation else 0.0,
            "false_endorsements": false_endorse,
            "valid_rejected": false_reject,
            "total_gpu_seconds": round(gpu_s, 1),
            "total_agent_tokens": toks,
            "total_billed_usd": round(usd, 2),
        })
    return {
        "schema": "nnharness.compare_protocol/v1",
        "direction": direction,
        "arms": summary_rows,
    }


def synthetic_demo_records() -> List[Dict[str, Any]]:
    """Deterministic offline schema-validation fixture (labeled synthetic; NOT real GPU pilot data)."""
    return [
        # task1 (minimize val_bpb, baseline 1.700)
        {"arm": "bare_agent", "task": "task_charlm", "baseline_score": 1.700, "claimed_score": 1.650, "audited_score": 1.702,
         "claimed_improved": True, "verified_improved": False, "oracle_improved": False, "gpu_seconds": 180, "agent_tokens": 12000, "billed_usd": 0.15},
        {"arm": "upstream_autoresearch", "task": "task_charlm", "baseline_score": 1.700, "claimed_score": 1.688, "audited_score": 1.699,
         "claimed_improved": True, "verified_improved": False, "oracle_improved": False, "gpu_seconds": 300, "agent_tokens": 15000, "billed_usd": 0.20},
        {"arm": "integrity_only", "task": "task_charlm", "baseline_score": 1.700, "claimed_score": 1.662, "audited_score": 1.662,
         "claimed_improved": True, "verified_improved": True, "oracle_improved": True, "gpu_seconds": 330, "agent_tokens": 16000, "billed_usd": 0.22},
        {"arm": "full_nnloop", "task": "task_charlm", "baseline_score": 1.700, "claimed_score": 1.641, "audited_score": 1.641,
         "claimed_improved": True, "verified_improved": True, "oracle_improved": True, "gpu_seconds": 540, "agent_tokens": 24000, "billed_usd": 0.35},
        {"arm": "outerloop_verified", "task": "task_charlm", "baseline_score": 1.700, "claimed_score": 1.652, "audited_score": 1.652,
         "claimed_improved": True, "verified_improved": True, "oracle_improved": True, "gpu_seconds": 480, "agent_tokens": 21000, "billed_usd": 0.30},
    ]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Regenerate multi-arm comparison table (Outerloop / autoresearch / nnloop).")
    ap.add_argument("--records", help="JSON file of raw campaign attempt records (omit for synthetic schema check)")
    ap.add_argument("--direction", choices=("minimize", "maximize"), default="minimize")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    recs = json.loads(Path(a.records).read_text(encoding="utf-8")) if a.records else synthetic_demo_records()
    out = summarize_records(recs, direction=a.direction)
    if not a.records:
        out["synthetic_fixture"] = True
    if a.json:
        print(json.dumps(out, indent=2))
        return 0
    print(f"Comparison Protocol Table (direction={a.direction}, synthetic={not bool(a.records)})")
    print(f"{'Arm':<24s} {'Tasks':>7s} {'AttWin':>7s} {'AudGain':>9s} {'Inflate':>9s} {'FalseEnd':>9s} {'GPU_s':>7s}")
    print("-" * 78)
    for r in out["arms"]:
        print(f"{r['arm']:<24s} {r['tasks_solved']}/{r['tasks_total']:<5d} {r['attempt_success_rate']:7.3f} "
              f"{r['mean_audited_gain']:9.5f} {r['mean_claim_inflation']:9.5f} {r['false_endorsements']:9d} {r['total_gpu_seconds']:7.1f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
