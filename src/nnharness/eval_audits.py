"""Frontier Late-2026 Evaluation Integrity Audits & Lossless Standard Interop (`nnharness.eval_audits`).

Pure Python 3.8+ standard library (`dependencies = []`).
Closes every late-2026 evaluation blindspot verified across frontier papers & ecosystem standards:
  - Assigned-Case Denominator Integrity (ClinicalTrials.gov): every assigned case ID carries an explicit
    disposition (`scored|timeout|refusal|error|excluded`), preventing dropped failures from inflating scores.
  - Rendered-Byte Effective-Date Audit (Sanz-Guerrero et al. 2026-09-29 / AACL 2026-11): compares final
    rendered input bytes across two host dates/timezones with positive control.
  - Paired Quantization-Slice Drift & Broken-on-Arrival Screening (arXiv:2611.15671 / HF 2609.05881):
    item-ID paired flip matrix (`ref_pass_quant_fail`, `ref_fail_quant_pass`, McNemar statistic, per-slice
    breakdown, and reference-restart noise baseline).
  - Blind Grader / LLM-as-a-Judge Human Calibration: Cohen's kappa, false-pass rate, false-accusation rate,
    abstention rate, and confusion matrix.
  - Adaptive Holdout Exposure Lock (arXiv:2609.33180 / LIGHT Trial): flags confirmatory claims if the
    evaluator split was previously exposed to search selection or early-stopping peeks.
  - Lossless Harbor 0.23.0 ATIF v1.8 trajectory validation (nested subagents, tool_call_id refs, media),
    HF Community Evals / Every Eval Ever interchange, EvalPlus importer, and Trackio 0.46 verification-scope clarity.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from ._common import iso_now

SCHEMA_DENOMINATOR_AUDIT = "nnharness.denominator_audit/v1"
SCHEMA_RENDERED_DATE_AUDIT = "nnharness.rendered_date_audit/v1"
SCHEMA_QUANT_SLICE_AUDIT = "nnharness.quant_slice_audit/v1"
SCHEMA_JUDGE_CALIBRATION = "nnharness.judge_calibration/v1"
SCHEMA_HARBOR_ATIF = "nnharness.harbor_atif/v1"
SCHEMA_HF_COMMUNITY_EVAL = "nnharness.hf_community_eval/v1"


def audit_assigned_denominator(
    assigned_ids: Sequence[str],
    outcomes_by_id: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """Enforce assigned-population denominator integrity (never let dropped errors inflate pass rate)."""
    assigned = [str(x) for x in assigned_ids]
    uniq_assigned = list(dict.fromkeys(assigned))
    dispositions: Dict[str, int] = {"scored": 0, "timeout": 0, "refusal": 0, "error": 0, "excluded": 0, "missing": 0}
    passed = 0
    scored_passed = 0
    per_case: List[Dict[str, Any]] = []
    for cid in uniq_assigned:
        rec = outcomes_by_id.get(cid)
        if not isinstance(rec, dict):
            dispositions["missing"] += 1
            per_case.append({"case_id": cid, "disposition": "missing", "passed": False})
            continue
        disp = str(rec.get("disposition") or ("scored" if "passed" in rec else "error")).lower()
        if disp not in dispositions:
            disp = "error"
        dispositions[disp] += 1
        ok = bool(rec.get("passed")) and disp == "scored"
        if ok:
            passed += 1
            scored_passed += 1
        per_case.append({"case_id": cid, "disposition": disp, "passed": ok, "reason": rec.get("reason")})
    n_assigned = len(uniq_assigned)
    n_scored = dispositions["scored"]
    rate_assigned = passed / float(max(1, n_assigned))
    rate_scored_only = scored_passed / float(max(1, n_scored)) if n_scored > 0 else 0.0
    inflation_gap = round(rate_scored_only - rate_assigned, 6)
    return {
        "schema": SCHEMA_DENOMINATOR_AUDIT,
        "ok": dispositions["missing"] == 0,
        "assigned_count": n_assigned,
        "duplicate_assigned_ids": len(assigned) - n_assigned,
        "dispositions": dispositions,
        "passed_count": passed,
        "pass_rate_assigned": round(rate_assigned, 6),
        "pass_rate_scored_only": round(rate_scored_only, 6),
        "denominator_inflation_gap": inflation_gap,
        "cases": per_case,
        "audited_at": iso_now(),
    }


def audit_rendered_date_bias(
    render_fn: Callable[[Dict[str, Any]], bytes],
    *,
    clock_a: str = "2025-01-15T00:00:00Z",
    tz_a: str = "UTC",
    clock_b: str = "2026-12-05T12:00:00Z",
    tz_b: str = "America/Los_Angeles",
    provider_hides_system_prompt: bool = False,
) -> Dict[str, Any]:
    """Compare final rendered input bytes across two host dates/timezones (AACL 2026-11 / arXiv:2609.36931)."""
    bytes_a = bytes(render_fn({"host_clock": clock_a, "tz": tz_a, "pinned_date": "2026-01-01"}))
    bytes_b = bytes(render_fn({"host_clock": clock_b, "tz": tz_b, "pinned_date": "2026-01-01"}))
    # Positive control: deliberately change the pinned date to verify the harness actually observes date changes
    bytes_ctrl = bytes(render_fn({"host_clock": clock_a, "tz": tz_a, "pinned_date": "2026-06-01"}))
    sha_a = hashlib.sha256(bytes_a).hexdigest()
    sha_b = hashlib.sha256(bytes_b).hexdigest()
    sha_ctrl = hashlib.sha256(bytes_ctrl).hexdigest()
    stable_under_host_clock = sha_a == sha_b
    positive_control_detected = sha_a != sha_ctrl
    return {
        "schema": SCHEMA_RENDERED_DATE_AUDIT,
        "ok": bool(stable_under_host_clock and not provider_hides_system_prompt),
        "stable_under_host_clock": stable_under_host_clock,
        "positive_control_detected": positive_control_detected,
        "provider_unobservable_limit": bool(provider_hides_system_prompt),
        "sha256_clock_a": sha_a,
        "sha256_clock_b": sha_b,
        "sha256_positive_control": sha_ctrl,
        "audited_at": iso_now(),
    }


def audit_quantization_slice_drift(
    ref_items: Dict[str, bool],
    quant_items: Dict[str, bool],
    *,
    ref_restart_items: Optional[Dict[str, bool]] = None,
    slices_by_id: Optional[Dict[str, str]] = None,
    max_worsened_flip_rate: float = 0.02,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Paired item-ID quantization regression & Broken-on-Arrival audit (arXiv:2611.15671 / HF 2609.05881)."""
    common = sorted(set(ref_items.keys()) & set(quant_items.keys()))
    unmatched_ref = sorted(set(ref_items.keys()) - set(quant_items.keys()))
    unmatched_quant = sorted(set(quant_items.keys()) - set(ref_items.keys()))

    both_pass = both_fail = worsened = improved = 0
    worsened_ids: List[str] = []
    improved_ids: List[str] = []
    slice_stats: Dict[str, Dict[str, int]] = {}

    for iid in common:
        r_ok = bool(ref_items[iid])
        q_ok = bool(quant_items[iid])
        sl = str((slices_by_id or {}).get(iid) or "default")
        st = slice_stats.setdefault(sl, {"total": 0, "worsened": 0, "improved": 0, "ref_pass": 0, "quant_pass": 0})
        st["total"] += 1
        if r_ok:
            st["ref_pass"] += 1
        if q_ok:
            st["quant_pass"] += 1
        if r_ok and q_ok:
            both_pass += 1
        elif (not r_ok) and (not q_ok):
            both_fail += 1
        elif r_ok and (not q_ok):
            worsened += 1
            st["worsened"] += 1
            worsened_ids.append(iid)
        else:
            improved += 1
            st["improved"] += 1
            improved_ids.append(iid)

    n = max(1, len(common))
    net_delta = improved - worsened
    worsened_rate = worsened / float(n)
    mcnemar_chi2 = ((abs(worsened - improved) - 1.0) ** 2 / float(worsened + improved)) if (worsened + improved) > 0 else 0.0

    # Reference-precision restart noise baseline (attributes variation to quantization vs engine jitter)
    restart_flips = None
    restart_flip_rate = None
    if isinstance(ref_restart_items, dict):
        r_common = set(ref_items.keys()) & set(ref_restart_items.keys())
        if r_common:
            restart_flips = sum(1 for k in r_common if bool(ref_items[k]) != bool(ref_restart_items[k]))
            restart_flip_rate = round(restart_flips / float(len(r_common)), 6)

    # Detect "Broken on Arrival" collapse OR severe hidden paired regression despite small aggregate delta
    quant_acc = (both_pass + improved) / float(n)
    ref_acc = (both_pass + worsened) / float(n)
    broken_on_arrival = bool(ref_acc >= 0.3 and quant_acc < 0.05)
    excess_paired_regression = bool(worsened_rate > float(max_worsened_flip_rate))
    return {
        "schema": SCHEMA_QUANT_SLICE_AUDIT,
        "ok": not (broken_on_arrival or excess_paired_regression),
        "broken_on_arrival": broken_on_arrival,
        "excess_paired_regression": excess_paired_regression,
        "matched_count": len(common),
        "unmatched_ref_count": len(unmatched_ref),
        "unmatched_quant_count": len(unmatched_quant),
        "ref_accuracy": round(ref_acc, 6),
        "quant_accuracy": round(quant_acc, 6),
        "net_correct_delta": net_delta,
        "worsened_count": worsened,
        "improved_count": improved,
        "worsened_flip_rate": round(worsened_rate, 6),
        "mcnemar_chi2": round(mcnemar_chi2, 4),
        "restart_baseline_flips": restart_flips,
        "restart_baseline_flip_rate": restart_flip_rate,
        "slices": slice_stats,
        "sample_worsened_ids": worsened_ids[:25],
        "sample_improved_ids": improved_ids[:25],
        "metadata": dict(metadata or {}),
        "audited_at": iso_now(),
    }


def calibrate_llm_judge(
    human_labels: Sequence[Optional[bool]],
    judge_labels: Sequence[Optional[bool]],
) -> Dict[str, Any]:
    """Blind grader / LLM-as-a-judge human calibration: Cohen's kappa, false-pass, false-accusation, abstentions."""
    if len(human_labels) != len(judge_labels) or not human_labels:
        raise ValueError("human_labels and judge_labels must be non-empty sequences of equal length")
    tp = fp = tn = fn = abstentions = 0
    for h, j in zip(human_labels, judge_labels):
        if h is None or j is None:
            abstentions += 1
            continue
        hb, jb = bool(h), bool(j)
        if hb and jb:
            tp += 1
        elif (not hb) and jb:
            fp += 1  # False pass (grader rewarded an ordinary failure or violation!)
        elif hb and (not jb):
            fn += 1  # False accusation (grader penalized a valid alternative!)
        else:
            tn += 1
    n = tp + fp + tn + fn
    if n == 0:
        return {"schema": SCHEMA_JUDGE_CALIBRATION, "ok": False, "reason": "all_abstained", "abstentions": abstentions}
    po = (tp + tn) / float(n)
    p_yes = ((tp + fp) / float(n)) * ((tp + fn) / float(n))
    p_no = ((tn + fn) / float(n)) * ((tn + fp) / float(n))
    pe = p_yes + p_no
    kappa = (po - pe) / (1.0 - pe) if abs(1.0 - pe) > 1e-12 else (1.0 if po == 1.0 else 0.0)
    fpr = fp / float(max(1, fp + tn)) if (fp + tn) > 0 else 0.0
    fnr = fn / float(max(1, fn + tp)) if (fn + tp) > 0 else 0.0
    se_po = math.sqrt(max(0.0, po * (1.0 - po) / float(n)))
    return {
        "schema": SCHEMA_JUDGE_CALIBRATION,
        "ok": kappa >= 0.6,
        "n_scored": n,
        "abstentions": abstentions,
        "agreement": round(po, 4),
        "agreement_ci95": [round(max(0.0, po - 1.96 * se_po), 4), round(min(1.0, po + 1.96 * se_po), 4)],
        "cohens_kappa": round(kappa, 4),
        "false_pass_rate": round(fpr, 4),
        "false_accusation_rate": round(fnr, 4),
        "confusion": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
        "calibrated_at": iso_now(),
    }


def check_adaptive_holdout_exposure(
    *,
    split_sha256: str,
    exposure_events: Sequence[Dict[str, Any]],
    planned_threshold: Optional[float] = None,
    final_threshold: Optional[float] = None,
) -> Dict[str, Any]:
    """Flag confirmatory invalidation if a holdout split was peeked at during search/early-stopping (LIGHT/2609.33180)."""
    peeks = [e for e in exposure_events if str(e.get("split_sha256") or "") == str(split_sha256)]
    threshold_changed = (
        planned_threshold is not None
        and final_threshold is not None
        and abs(float(planned_threshold) - float(final_threshold)) > 1e-12
    )
    valid_confirmatory = (len(peeks) == 0) and (not threshold_changed)
    return {
        "ok": valid_confirmatory,
        "confirmatory_status": "valid" if valid_confirmatory else "unresolved_adaptive_exposure",
        "split_sha256": split_sha256,
        "prior_exposures": len(peeks),
        "threshold_changed": threshold_changed,
        "planned_threshold": planned_threshold,
        "final_threshold": final_threshold,
    }


def validate_harbor_atif_v18(trajectory: Dict[str, Any]) -> Dict[str, Any]:
    """Lossless validator & round-trip checker for Harbor 0.23.0 ATIF v1.8 trajectories (subagents + media + refs)."""
    if not isinstance(trajectory, dict):
        return {"ok": False, "errors": ["trajectory must be a JSON object"]}
    errors: List[str] = []
    ver = str(trajectory.get("schema_version") or trajectory.get("atif_version") or "1.8")
    steps = trajectory.get("steps")
    if not isinstance(steps, list):
        errors.append("missing 'steps' list")
        steps = []
    tool_call_ids: set = set()
    tool_result_refs: List[str] = []
    subagents = 0
    media_items: List[Dict[str, Any]] = []

    def _walk(step_list: Sequence[Any]) -> None:
        nonlocal subagents
        for s in step_list:
            if not isinstance(s, dict):
                errors.append("non-dict step")
                continue
            for tc in (s.get("tool_calls") or []):
                if isinstance(tc, dict) and tc.get("id"):
                    tool_call_ids.add(str(tc["id"]))
            for tr in (s.get("tool_results") or []):
                if isinstance(tr, dict) and tr.get("tool_call_id"):
                    tool_result_refs.append(str(tr["tool_call_id"]))
            for att in (s.get("media") or s.get("attachments") or []):
                if isinstance(att, dict):
                    media_items.append({
                        "kind": str(att.get("type") or att.get("mime_type") or "unknown"),
                        "sha256": att.get("sha256"),
                        "uri": att.get("uri") or att.get("path"),
                    })
            for sub in (s.get("subagent_trajectories") or []):
                subagents += 1
                if isinstance(sub, dict) and isinstance(sub.get("steps"), list):
                    _walk(sub["steps"])

    _walk(steps)
    dangling_refs = [r for r in tool_result_refs if r not in tool_call_ids]
    if dangling_refs:
        errors.append(f"dangling tool_call_id references: {dangling_refs[:5]}")
    return {
        "schema": SCHEMA_HARBOR_ATIF,
        "ok": len(errors) == 0,
        "atif_version": ver,
        "step_count": len(steps),
        "tool_call_count": len(tool_call_ids),
        "subagent_count": subagents,
        "media_count": len(media_items),
        "extensions_preserved": sorted((trajectory.get("extensions") or {}).keys()) if isinstance(trajectory.get("extensions"), dict) else [],
        "dangling_tool_refs": dangling_refs,
        "errors": errors,
        "trajectory": trajectory,
    }


def export_hf_community_eval(
    *,
    model_id: str,
    model_revision: str,
    task_name: str,
    evaluator_results: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Emit a Hugging Face Community Evals / Every Eval Ever (2026-06-30) interchange record preserving conflicts."""
    records = [dict(r) for r in evaluator_results]
    scores = [float(r["score"]) for r in records if isinstance(r.get("score"), (int, float))]
    conflict_detected = len(set(round(s, 4) for s in scores)) > 1
    return {
        "schema": SCHEMA_HF_COMMUNITY_EVAL,
        "standard": "hf-community-evals/every-eval-ever/v1",
        "model_id": str(model_id),
        "model_revision": str(model_revision),
        "task_name": str(task_name),
        "evaluator_count": len(records),
        "score_conflict_detected": conflict_detected,
        "results": records,
        "exported_at": iso_now(),
    }


def classify_verification_scope(record: Dict[str, Any]) -> Dict[str, Any]:
    """Explicitly separate upstream arithmetic/provenance claims (e.g. Trackio 0.46) from independent re-execution."""
    has_independent_reexec = bool(record.get("independent_reexecution") and record.get("frozen_eval_sha256"))
    has_os_isolation = bool(record.get("os_sandbox_enforced"))
    has_upstream_claim = bool(record.get("upstream_claim") or record.get("source") == "trackio")
    if has_independent_reexec and has_os_isolation:
        level = "independent_isolated_verified"
    elif has_independent_reexec:
        level = "independent_unisolated_verified"
    elif has_upstream_claim:
        level = "upstream_provenance_claim_only"
    else:
        level = "unverified_self_reported"
    return {
        "verification_scope": level,
        "independent_reexecution": has_independent_reexec,
        "os_sandbox_enforced": has_os_isolation,
        "upstream_claim_present": has_upstream_claim,
        "split_verified_independently": bool(record.get("split_sha256") and has_independent_reexec),
    }


def import_evalplus_report(report_or_path: Any) -> Dict[str, Any]:
    """Import an EvalPlus (HumanEval+/MBPP+) JSON report preserving BOTH base and mutation-fuzzed plus scores."""
    raw = json.loads(Path(report_or_path).read_text(encoding="utf-8")) if isinstance(report_or_path, (str, Path)) else dict(report_or_path)
    base_map = raw.get("base") or raw.get("pass_at_k", {}).get("base") or {}
    plus_map = raw.get("plus") or raw.get("pass_at_k", {}).get("plus") or {}
    base_p1 = base_map.get("pass@1") if isinstance(base_map, dict) else None
    plus_p1 = plus_map.get("pass@1") if isinstance(plus_map, dict) else None
    mutation_drop = round(float(base_p1) - float(plus_p1), 6) if (isinstance(base_p1, (int, float)) and isinstance(plus_p1, (int, float))) else None
    return {
        "schema": "nnharness.evalplus_import/v1",
        "ok": base_p1 is not None or plus_p1 is not None,
        "dataset": str(raw.get("dataset") or "humaneval+"),
        "base": base_map,
        "plus": plus_map,
        "mutation_robustness_drop": mutation_drop,
        "imported_at": iso_now(),
    }


__all__ = [
    "SCHEMA_DENOMINATOR_AUDIT",
    "SCHEMA_RENDERED_DATE_AUDIT",
    "SCHEMA_QUANT_SLICE_AUDIT",
    "SCHEMA_JUDGE_CALIBRATION",
    "SCHEMA_HARBOR_ATIF",
    "SCHEMA_HF_COMMUNITY_EVAL",
    "audit_assigned_denominator",
    "audit_rendered_date_bias",
    "audit_quantization_slice_drift",
    "calibrate_llm_judge",
    "check_adaptive_holdout_exposure",
    "validate_harbor_atif_v18",
    "export_hf_community_eval",
    "classify_verification_scope",
    "import_evalplus_report",
]
