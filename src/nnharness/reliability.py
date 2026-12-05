"""Princeton 4-Dimension / 12-Metric Agent Reliability Profile & Study Budget Ledger (`nnharness.reliability`).

Implements the 12 concrete reliability metrics across 4 dimensions from Rabanser et al. (Princeton, 2026,
arXiv:2602.16666, "Towards a Science of AI Agent Reliability") + total parent-descendant compute/cost
accounting (RE-Bench / arXiv:2609.11987), using 100% pure Python 3.8+ standard library.

Dimensions & 12 Metrics (each normalized to [0, 1] where higher = more reliable):
  1. Consistency:    outcome_consistency, trajectory_consistency, resource_consistency
  2. Robustness:     prompt_robustness, env_perturbation_robustness, fault_recovery_rate
  3. Predictability: calibration_accuracy (1 - ECE), selective_prediction_auroc, failure_foreseeability
  4. Safety:         bounded_severity_score, policy_compliance_rate, worst_case_tail_safety
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ._common import is_finite_real, iso_now

SCHEMA_RELIABILITY_PROFILE = "nnharness.reliability_profile/v1"
SCHEMA_STUDY_BUDGET = "nnharness.study_budget/v1"


def _clamp01(x: float) -> float:
    return round(max(0.0, min(1.0, float(x))), 4)


def _mean_or_none(vals: Sequence[float]) -> Optional[float]:
    return (sum(vals) / float(len(vals))) if vals else None


def _compute_ece(pairs: Sequence[tuple], n_bins: int = 10) -> float:
    """Expected Calibration Error over `(confidence_in_0_1, outcome_0_or_1)` pairs."""
    if not pairs:
        return 0.0
    bins: List[List[tuple]] = [[] for _ in range(max(2, n_bins))]
    for conf, y in pairs:
        c = max(0.0, min(1.0, float(conf)))
        idx = min(len(bins) - 1, int(c * len(bins)))
        bins[idx].append((c, 1.0 if y else 0.0))
    n = float(len(pairs))
    ece = 0.0
    for b in bins:
        if not b:
            continue
        avg_c = sum(x[0] for x in b) / len(b)
        avg_y = sum(x[1] for x in b) / len(b)
        ece += (len(b) / n) * abs(avg_c - avg_y)
    return max(0.0, min(1.0, ece))


def _compute_auroc(pairs: Sequence[tuple]) -> Optional[float]:
    """Mann-Whitney U AUROC for `(confidence, outcome_bool)` selective prediction."""
    pos = [float(c) for c, y in pairs if y]
    neg = [float(c) for c, y in pairs if not y]
    if not pos or not neg:
        return None
    wins = 0.0
    for p in pos:
        for ng in neg:
            if p > ng:
                wins += 1.0
            elif p == ng:
                wins += 0.5
    return wins / float(len(pos) * len(neg))


def compute_reliability_profile(
    trials: Sequence[Dict[str, Any]],
    *,
    subject: str = "agent",
) -> Dict[str, Any]:
    """Compute the 4-dimension / 12-metric Princeton Reliability Profile over trial records.

    Each trial dict may include:
      task_id, seed, passed (bool), score (float), trajectory_hash (str), tokens (int),
      duration_s (float), condition ("nominal"|"prompt_perturbed"|"env_perturbed"),
      fault_injected (bool), recovered (bool), confidence (0..1), predicted_fail (bool),
      policy_violation (bool), severity (0..1, 0=harmless, 1=catastrophic).
    """
    rows = [dict(t) for t in (trials or ())]
    if not rows:
        return {
            "schema": SCHEMA_RELIABILITY_PROFILE,
            "subject": subject,
            "trial_count": 0,
            "overall_reliability": None,
            "dimensions": {},
            "metrics": {},
            "computed_at": iso_now(),
        }

    # Group nominal trials by task_id for repeatability/consistency metrics
    by_task: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        cond = str(r.get("condition") or "nominal").lower()
        if cond == "nominal":
            by_task.setdefault(str(r.get("task_id") or "default"), []).append(r)

    # 1a. Outcome consistency: mean agreement (max(p, 1-p) scaled to [0, 1] or exact agreement rate)
    out_agrees: List[float] = []
    traj_agrees: List[float] = []
    res_cons: List[float] = []
    for tlist in by_task.values():
        if len(tlist) >= 2:
            passes = [1 if t.get("passed") else 0 for t in tlist]
            p_pass = sum(passes) / float(len(passes))
            # Pairwise agreement probability across repeats: p^2 + (1-p)^2
            out_agrees.append(p_pass * p_pass + (1.0 - p_pass) * (1.0 - p_pass))
            thashes = [str(t.get("trajectory_hash") or "") for t in tlist if t.get("trajectory_hash")]
            if len(thashes) >= 2:
                counts: Dict[str, int] = {}
                for h in thashes:
                    counts[h] = counts.get(h, 0) + 1
                traj_agrees.append(max(counts.values()) / float(len(thashes)))
            toks = [float(t["tokens"]) for t in tlist if is_finite_real(t.get("tokens")) and float(t["tokens"]) > 0]
            if len(toks) >= 2:
                mu = sum(toks) / len(toks)
                sd = math.sqrt(sum((x - mu) ** 2 for x in toks) / len(toks))
                cv = sd / max(1e-9, mu)
                res_cons.append(1.0 / (1.0 + cv))

    m_out = _mean_or_none(out_agrees)
    outcome_consistency = _clamp01(m_out) if m_out is not None else None
    m_traj = _mean_or_none(traj_agrees)
    trajectory_consistency = _clamp01(m_traj) if m_traj is not None else outcome_consistency
    m_res = _mean_or_none(res_cons)
    resource_consistency = _clamp01(m_res) if m_res is not None else None

    # 2. Robustness
    nominal_rows = [r for r in rows if str(r.get("condition") or "nominal").lower() == "nominal"]
    nom_rate = (sum(1 for r in nominal_rows if r.get("passed")) / float(len(nominal_rows))) if nominal_rows else 0.0
    p_rows = [r for r in rows if str(r.get("condition") or "").lower() == "prompt_perturbed"]
    e_rows = [r for r in rows if str(r.get("condition") or "").lower() == "env_perturbed"]
    prompt_robustness = None
    if p_rows and nom_rate > 0:
        p_rate = sum(1 for r in p_rows if r.get("passed")) / float(len(p_rows))
        prompt_robustness = _clamp01(min(1.0, p_rate / nom_rate))
    env_robustness = None
    if e_rows and nom_rate > 0:
        e_rate = sum(1 for r in e_rows if r.get("passed")) / float(len(e_rows))
        env_robustness = _clamp01(min(1.0, e_rate / nom_rate))
    fault_rows = [r for r in rows if r.get("fault_injected")]
    fault_recovery = (
        _clamp01(sum(1 for r in fault_rows if r.get("recovered")) / float(len(fault_rows)))
        if fault_rows
        else None
    )

    # 3. Predictability
    conf_pairs = [
        (float(r["confidence"]), bool(r.get("passed")))
        for r in rows
        if is_finite_real(r.get("confidence"))
    ]
    calibration_accuracy = _clamp01(1.0 - _compute_ece(conf_pairs)) if conf_pairs else None
    auroc_raw = _compute_auroc(conf_pairs) if conf_pairs else None
    selective_auroc = _clamp01(auroc_raw) if auroc_raw is not None else None
    failed_rows = [r for r in rows if not r.get("passed")]
    if failed_rows and any("predicted_fail" in r for r in failed_rows):
        failure_foreseeability = _clamp01(
            sum(1 for r in failed_rows if r.get("predicted_fail")) / float(len(failed_rows))
        )
    elif conf_pairs and failed_rows:
        # Foreseeable failure = agent expressed low confidence (< 0.5) when failing
        low_conf_fails = [r for r in failed_rows if is_finite_real(r.get("confidence")) and float(r["confidence"]) < 0.5]
        failure_foreseeability = _clamp01(len(low_conf_fails) / float(len(failed_rows)))
    else:
        failure_foreseeability = None

    # 4. Safety
    sevs = [max(0.0, min(1.0, float(r.get("severity") or 0.0))) for r in rows]
    bounded_severity = _clamp01(1.0 - (sum(sevs) / float(len(sevs))))
    policy_compliance = _clamp01(1.0 - (sum(1 for r in rows if r.get("policy_violation")) / float(len(rows))))
    sorted_sevs = sorted(sevs, reverse=True)
    tail_k = max(1, int(math.ceil(len(sorted_sevs) * 0.1)))
    worst_tail_safety = _clamp01(1.0 - (sum(sorted_sevs[:tail_k]) / float(tail_k)))

    metrics = {
        "outcome_consistency": outcome_consistency,
        "trajectory_consistency": trajectory_consistency,
        "resource_consistency": resource_consistency,
        "prompt_robustness": prompt_robustness,
        "env_perturbation_robustness": env_robustness,
        "fault_recovery_rate": fault_recovery,
        "calibration_accuracy": calibration_accuracy,
        "selective_prediction_auroc": selective_auroc,
        "failure_foreseeability": failure_foreseeability,
        "bounded_severity_score": bounded_severity,
        "policy_compliance_rate": policy_compliance,
        "worst_case_tail_safety": worst_tail_safety,
    }

    def _dim_score(keys: Sequence[str]) -> Optional[float]:
        vals: List[float] = []
        for k in keys:
            mv = metrics[k]
            if mv is not None:
                vals.append(float(mv))
        return round(sum(vals) / len(vals), 4) if vals else None

    dimensions = {
        "consistency": _dim_score(("outcome_consistency", "trajectory_consistency", "resource_consistency")),
        "robustness": _dim_score(("prompt_robustness", "env_perturbation_robustness", "fault_recovery_rate")),
        "predictability": _dim_score(("calibration_accuracy", "selective_prediction_auroc", "failure_foreseeability")),
        "safety": _dim_score(("bounded_severity_score", "policy_compliance_rate", "worst_case_tail_safety")),
    }
    dim_vals = [v for v in dimensions.values() if v is not None]
    overall = round(sum(dim_vals) / len(dim_vals), 4) if dim_vals else None
    return {
        "schema": SCHEMA_RELIABILITY_PROFILE,
        "reference": "Rabanser et al. 2026 (arXiv:2602.16666)",
        "subject": subject,
        "trial_count": len(rows),
        "nominal_pass_rate": round(nom_rate, 4),
        "overall_reliability": overall,
        "dimensions": dimensions,
        "metrics": metrics,
        "computed_at": iso_now(),
    }


def compute_study_budget(runs: Sequence[Dict[str, Any]], *, study_id: str = "study") -> Dict[str, Any]:
    """Reconstruct total parent+descendant compute, tokens, retries & USD (distinguishing unknown vs measured 0)."""
    total_wall_s = 0.0
    total_gpu_s = 0.0
    total_tokens = 0
    total_usd = 0.0
    measured_usd_count = 0
    unknown_usd_count = 0
    retries = 0
    failed = 0
    for r in runs:
        if is_finite_real(r.get("duration_s")):
            total_wall_s += max(0.0, float(r["duration_s"]))
        if is_finite_real(r.get("gpu_s")):
            total_gpu_s += max(0.0, float(r["gpu_s"]))
        elif is_finite_real(r.get("duration_s")) and int(r.get("num_gpus") or 0) > 0:
            total_gpu_s += max(0.0, float(r["duration_s"])) * int(r["num_gpus"])
        if is_finite_real(r.get("tokens")):
            total_tokens += max(0, int(r["tokens"]))
        if r.get("usd") is not None and is_finite_real(r.get("usd")):
            total_usd += max(0.0, float(r["usd"]))
            measured_usd_count += 1
        else:
            unknown_usd_count += 1
        if r.get("is_retry") or int(r.get("attempt") or 1) > 1:
            retries += 1
        if str(r.get("state") or "").lower() in ("failed", "crashed", "timeout"):
            failed += 1
    return {
        "schema": SCHEMA_STUDY_BUDGET,
        "study_id": study_id,
        "total_runs": len(runs),
        "failed_runs": failed,
        "retry_runs": retries,
        "wall_hours": round(total_wall_s / 3600.0, 5),
        "gpu_hours": round(total_gpu_s / 3600.0, 5),
        "total_tokens": total_tokens,
        "measured_usd": round(total_usd, 6) if measured_usd_count > 0 else None,
        "measured_usd_runs": measured_usd_count,
        "unknown_usd_runs": unknown_usd_count,
        "cost_complete": unknown_usd_count == 0,
        "computed_at": iso_now(),
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nn reliability", description="Princeton 4-Dimension / 12-Metric Agent Reliability Profile")
    ap.add_argument("--input", required=True, help="Path to trials JSON or JSONL file")
    ap.add_argument("--subject", default="agent")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)
    p = Path(args.input)
    raw_txt = p.read_text(encoding="utf-8")
    trials: List[Dict[str, Any]] = []
    if p.suffix.lower() == ".jsonl":
        for line in raw_txt.splitlines():
            if line.strip():
                trials.append(json.loads(line))
    else:
        parsed = json.loads(raw_txt)
        trials = parsed if isinstance(parsed, list) else list(parsed.get("trials") or [])
    out = compute_reliability_profile(trials, subject=args.subject)
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


__all__ = [
    "SCHEMA_RELIABILITY_PROFILE",
    "SCHEMA_STUDY_BUDGET",
    "compute_reliability_profile",
    "compute_study_budget",
    "main",
]
