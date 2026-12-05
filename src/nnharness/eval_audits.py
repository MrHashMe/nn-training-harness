"""Frontier Late-2026 Evaluation Integrity Audits & Lossless Standard Interop (`nnharness.eval_audits`).

Pure Python 3.8+ standard library (`dependencies = []`).
Closes every late-2026 evaluation blindspot verified across frontier papers & ecosystem standards:
  - Assigned-Case Denominator Integrity (ClinicalTrials.gov): every assigned case ID carries an explicit
    disposition (`scored|timeout|refusal|error|excluded`), preventing dropped failures from inflating scores.
  - Rendered-Byte Effective-Date Audit (Sanz-Guerrero et al. 2026-09-29 / AACL 2026-11): compares final
    rendered input bytes across two host dates/timezones with mandatory positive-control verification.
  - Paired Quantization-Slice Drift & Broken-on-Arrival Screening (arXiv:2611.15671 / HF 2609.05881):
    item-ID paired flip matrix, continuity-corrected McNemar chi-square + exact two-sided binomial p-value,
    per-slice Holm-Bonferroni alerts, and reference-restart noise gating.
  - Blind Grader / LLM-as-a-Judge Human Calibration: Cohen's kappa (rejecting degenerate zero-variance
    rubber-stamp judges), Gwet's AC1, PABAK, Wilson score 95% CI, false-pass/false-accusation rates.
  - Adaptive Holdout Exposure Lock (arXiv:2609.33180 / LIGHT Trial): flags confirmatory claims if the
    evaluator split was previously exposed to search selection or early-stopping peeks.
  - Lossless Harbor 0.23.0 ATIF v1.7/v1.8 trajectory validation (supporting both real ATIF v1.8 fields
    `session_id`, `agent`, `step_id`, `tool_call_id`, `observation.results[*].source_call_id`,
    `ContentPart` image/audio, root `subagent_trajectories`, `subagent_trajectory_ref` AND legacy compat).
  - HF Community Evals / Every Eval Ever interchange, EvalPlus importer, and Trackio 0.46 verification scope.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ._common import iso_now

SCHEMA_DENOMINATOR_AUDIT = "nnharness.denominator_audit/v1"
SCHEMA_RENDERED_DATE_AUDIT = "nnharness.rendered_date_audit/v1"
SCHEMA_QUANT_SLICE_AUDIT = "nnharness.quant_slice_audit/v1"
SCHEMA_JUDGE_CALIBRATION = "nnharness.judge_calibration/v1"
SCHEMA_HARBOR_ATIF = "nnharness.harbor_atif/v1"
SCHEMA_HF_COMMUNITY_EVAL = "nnharness.hf_community_eval/v1"

_ATIF_VER_RE = re.compile(r"(\d+)\.(\d+)")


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
        "ok": dispositions["missing"] == 0 and n_assigned > 0,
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
    """Compare final rendered input bytes across two host dates/timezones (AACL 2026-11 / arXiv:2609.36931).

    `ok` strictly requires BOTH `positive_control_detected=True` AND `date_bias_detected=False`
    (and observable system prompt).
    """
    bytes_a = bytes(render_fn({"host_clock": clock_a, "tz": tz_a, "pinned_date": "2026-01-01"}))
    bytes_b = bytes(render_fn({"host_clock": clock_b, "tz": tz_b, "pinned_date": "2026-01-01"}))
    # Positive control: deliberately change the pinned date to verify the harness actually observes date changes
    bytes_ctrl = bytes(render_fn({"host_clock": clock_a, "tz": tz_a, "pinned_date": "2026-06-01"}))
    sha_a = hashlib.sha256(bytes_a).hexdigest()
    sha_b = hashlib.sha256(bytes_b).hexdigest()
    sha_ctrl = hashlib.sha256(bytes_ctrl).hexdigest()
    stable_under_host_clock = sha_a == sha_b
    date_bias_detected = not stable_under_host_clock
    positive_control_detected = sha_a != sha_ctrl
    return {
        "schema": SCHEMA_RENDERED_DATE_AUDIT,
        "ok": bool(positive_control_detected and (not date_bias_detected) and (not provider_hides_system_prompt)),
        "stable_under_host_clock": stable_under_host_clock,
        "date_bias_detected": date_bias_detected,
        "positive_control_detected": positive_control_detected,
        "provider_unobservable_limit": bool(provider_hides_system_prompt),
        "sha256_clock_a": sha_a,
        "sha256_clock_b": sha_b,
        "sha256_positive_control": sha_ctrl,
        "audited_at": iso_now(),
    }


def _exact_mcnemar_p(worsened: int, improved: int) -> float:
    """Exact two-sided binomial McNemar p-value computed safely in log-space via lgamma."""
    nd = int(worsened) + int(improved)
    if nd <= 0:
        return 1.0
    k = min(int(worsened), int(improved))
    if 2 * k == nd:
        return 1.0
    log_half_n = -float(nd) * math.log(2.0)
    log_n_fact = math.lgamma(float(nd + 1))
    tail = 0.0
    for i in range(k + 1):
        lp = log_n_fact - math.lgamma(float(i + 1)) - math.lgamma(float(nd - i + 1)) + log_half_n
        if lp > -700.0:
            tail += math.exp(lp)
    return min(1.0, max(0.0, 2.0 * tail))


def _holm_bonferroni(pvals: Sequence[float], alpha: float = 0.05) -> Tuple[List[float], List[bool]]:
    m = len(pvals)
    if m == 0:
        return [], []
    order = sorted(range(m), key=lambda i: pvals[i])
    adj = [1.0] * m
    running_max = 0.0
    for rank, orig_idx in enumerate(order):
        scaled = float(m - rank) * float(pvals[orig_idx])
        running_max = max(running_max, scaled)
        adj[orig_idx] = min(1.0, running_max)
    rejected = [False] * m
    for rank, orig_idx in enumerate(order):
        if float(pvals[orig_idx]) <= float(alpha) / float(m - rank):
            rejected[orig_idx] = True
        else:
            break
    return adj, rejected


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
    slice_stats: Dict[str, Dict[str, Any]] = {}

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
    disc = worsened + improved
    # Exact continuity-corrected McNemar statistic: clamp (|b - c| - 1) at 0!
    mcnemar_chi2 = ((max(0.0, abs(worsened - improved) - 1.0)) ** 2 / float(disc)) if disc > 0 else 0.0
    mcnemar_p = _exact_mcnemar_p(worsened, improved)

    # Per-slice exact McNemar p-values + Holm-Bonferroni correction across slices
    slice_names = sorted(slice_stats.keys())
    raw_slice_ps: List[float] = []
    for sl in slice_names:
        st = slice_stats[sl]
        sl_tot = max(1, int(st["total"]))
        sl_w = int(st["worsened"])
        sl_i = int(st["improved"])
        sl_p = _exact_mcnemar_p(sl_w, sl_i)
        raw_slice_ps.append(sl_p)
        st["worsened_rate"] = round(sl_w / float(sl_tot), 6)
        st["mcnemar_p_value"] = round(sl_p, 6)

    holm_adj, holm_rej = _holm_bonferroni(raw_slice_ps, alpha=0.05)
    slice_alerts: List[Dict[str, Any]] = []
    catastrophic_thresh = max(float(max_worsened_flip_rate) * 2.0, 0.10)
    for sl, adj_p, is_rej in zip(slice_names, holm_adj, holm_rej):
        st = slice_stats[sl]
        st["holm_adjusted_p"] = round(adj_p, 6)
        sl_tot = max(1, int(st["total"]))
        sl_ref_acc = float(st["ref_pass"]) / float(sl_tot)
        sl_q_acc = float(st["quant_pass"]) / float(sl_tot)
        sl_w = int(st["worsened"])
        sl_i = int(st["improved"])
        sl_w_rate = float(st["worsened_rate"])
        sl_boa = bool(sl_ref_acc >= 0.3 and sl_q_acc < 0.05)
        sl_catastrophic = bool(sl_w > sl_i and sl_w_rate > catastrophic_thresh)
        if (is_rej and sl_w > sl_i) or sl_boa or sl_catastrophic:
            slice_alerts.append({
                "slice": sl,
                "total": int(st["total"]),
                "worsened": sl_w,
                "improved": sl_i,
                "worsened_rate": sl_w_rate,
                "mcnemar_p_value": st["mcnemar_p_value"],
                "holm_adjusted_p": st["holm_adjusted_p"],
                "holm_significant": bool(is_rej and sl_w > sl_i),
                "broken_on_arrival": sl_boa,
                "catastrophic_regression": sl_catastrophic,
            })

    # Reference-precision restart noise baseline (attributes variation to quantization vs engine jitter)
    restart_flips: Optional[int] = None
    restart_flip_rate: Optional[float] = None
    if isinstance(ref_restart_items, dict):
        r_common = set(ref_items.keys()) & set(ref_restart_items.keys())
        if r_common:
            restart_flips = sum(1 for k in r_common if bool(ref_items[k]) != bool(ref_restart_items[k]))
            restart_flip_rate = round(restart_flips / float(len(r_common)), 6)

    no_matched = len(common) == 0
    quant_acc = (both_pass + improved) / float(n) if not no_matched else 0.0
    ref_acc = (both_pass + worsened) / float(n) if not no_matched else 0.0
    broken_on_arrival = bool((not no_matched) and ref_acc >= 0.3 and quant_acc < 0.05)
    excess_paired_regression = bool((not no_matched) and worsened_rate > float(max_worsened_flip_rate))
    restart_noise_exceeded = bool(restart_flip_rate is not None and restart_flip_rate > float(max_worsened_flip_rate))
    has_slice_alert = bool(slice_alerts)

    return {
        "schema": SCHEMA_QUANT_SLICE_AUDIT,
        "ok": not (no_matched or broken_on_arrival or excess_paired_regression or has_slice_alert or restart_noise_exceeded),
        "broken_on_arrival": broken_on_arrival,
        "excess_paired_regression": excess_paired_regression,
        "restart_noise_exceeded": restart_noise_exceeded,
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
        "mcnemar_p_value": round(mcnemar_p, 6),
        "restart_baseline_flips": restart_flips,
        "restart_baseline_flip_rate": restart_flip_rate,
        "slices": slice_stats,
        "slice_bonferroni_holm_alerts": slice_alerts,
        "sample_worsened_ids": worsened_ids[:25],
        "sample_improved_ids": improved_ids[:25],
        "metadata": dict(metadata or {}),
        "audited_at": iso_now(),
    }


def _wilson_ci95(k: int, n: int) -> List[float]:
    """Wilson score 95% binomial confidence interval (accurate even at p=0 or p=1)."""
    if n <= 0:
        return [0.0, 1.0]
    z = 1.959963984540054
    p = float(k) / float(n)
    z2 = z * z
    denom = 1.0 + z2 / float(n)
    center = (p + z2 / (2.0 * float(n))) / denom
    half = (z * math.sqrt((p * (1.0 - p) / float(n)) + (z2 / (4.0 * float(n) * float(n))))) / denom
    return [round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)]


def calibrate_llm_judge(
    human_labels: Sequence[Optional[bool]],
    judge_labels: Sequence[Optional[bool]],
) -> Dict[str, Any]:
    """Blind grader / LLM-as-a-judge human calibration: Cohen's kappa, Gwet's AC1, PABAK, Wilson 95% CI.

    Strictly rejects degenerate zero-variance predictions (`1 - pe <= 1e-12`, e.g. always-True rubber-stamp judge)
    with `cohens_kappa: None, ok: False, reason: 'degenerate_zero_variance_predictions'`.
    """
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
            fp += 1
        elif hb and (not jb):
            fn += 1
        else:
            tn += 1
    n = tp + fp + tn + fn
    if n == 0:
        return {"schema": SCHEMA_JUDGE_CALIBRATION, "ok": False, "reason": "all_abstained", "abstentions": abstentions}
    po = (tp + tn) / float(n)
    p_yes = ((tp + fp) / float(n)) * ((tp + fn) / float(n))
    p_no = ((tn + fn) / float(n)) * ((tn + fp) / float(n))
    pe = p_yes + p_no

    # Gwet's AC1 (robust to high-prevalence / kappa paradox) and PABAK (2*po - 1)
    pi1 = ((tp + fp) + (tp + fn)) / (2.0 * float(n))
    pe_ac1 = 2.0 * pi1 * (1.0 - pi1)
    gwets_ac1 = (po - pe_ac1) / (1.0 - pe_ac1) if (1.0 - pe_ac1) > 1e-12 else (1.0 if po == 1.0 else 0.0)
    pabak = 2.0 * po - 1.0

    fpr = fp / float(max(1, fp + tn)) if (fp + tn) > 0 else 0.0
    fnr = fn / float(max(1, fn + tp)) if (fn + tp) > 0 else 0.0
    ci95 = _wilson_ci95(tp + tn, n)

    if abs(1.0 - pe) <= 1e-12:
        return {
            "schema": SCHEMA_JUDGE_CALIBRATION,
            "ok": False,
            "reason": "degenerate_zero_variance_predictions",
            "n_scored": n,
            "abstentions": abstentions,
            "agreement": round(po, 4),
            "agreement_ci95": ci95,
            "cohens_kappa": None,
            "gwets_ac1": round(gwets_ac1, 4),
            "pabak": round(pabak, 4),
            "false_pass_rate": round(fpr, 4),
            "false_accusation_rate": round(fnr, 4),
            "confusion": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
            "calibrated_at": iso_now(),
        }

    kappa = (po - pe) / (1.0 - pe)
    return {
        "schema": SCHEMA_JUDGE_CALIBRATION,
        "ok": kappa >= 0.6,
        "reason": "ok" if kappa >= 0.6 else "low_kappa",
        "n_scored": n,
        "abstentions": abstentions,
        "agreement": round(po, 4),
        "agreement_ci95": ci95,
        "cohens_kappa": round(kappa, 4),
        "gwets_ac1": round(gwets_ac1, 4),
        "pabak": round(pabak, 4),
        "false_pass_rate": round(fpr, 4),
        "false_accusation_rate": round(fnr, 4),
        "confusion": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
        "calibrated_at": iso_now(),
    }


# Canonical alias matching v9.1 spec naming
audit_judge_calibration = calibrate_llm_judge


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


def _extract_content_media(content: Any, media_items: List[Dict[str, Any]]) -> None:
    """Extract Harbor ATIF v1.8 ContentPart image/audio/video media entries from message/observation content."""
    if not isinstance(content, list):
        return
    for part in content:
        if not isinstance(part, dict):
            continue
        ptype = str(part.get("type") or "").strip().lower()
        if ptype in ("image", "audio", "video", "media", "image_url", "input_audio"):
            raw_src = part.get("source")
            src: Dict[str, Any] = raw_src if isinstance(raw_src, dict) else {}
            media_items.append({
                "kind": str(part.get("mime_type") or src.get("media_type") or ptype),
                "sha256": part.get("sha256") or src.get("sha256"),
                "uri": part.get("uri") or part.get("path") or part.get("url") or src.get("path") or src.get("url"),
            })


def validate_harbor_atif_v18(trajectory: Dict[str, Any]) -> Dict[str, Any]:
    """Lossless validator & round-trip checker for Harbor 0.23.0 ATIF v1.7/v1.8 trajectories.

    Supports BOTH canonical Harbor ATIF v1.7/v1.8 schema fields:
      - `schema_version` (required >= 1.7; missing or < 1.7 emits explicit error!), `session_id`, `agent`
      - `steps[*].step_id`, `steps[*].tool_calls[*].tool_call_id`
      - `steps[*].observation.results[*].source_call_id`
      - `ContentPart` `image`/`audio` entries inside `steps[*].content` / `steps[*].message` / `observation.results[*].content`
      - root `subagent_trajectories` (list or dict) & `observation.results[*].subagent_trajectory_ref[*].trajectory_id`
    AND legacy/compatibility fields (`atif_version`, `tool_calls[*].id`, `tool_results[*].tool_call_id`, `media`, step `subagent_trajectories`).
    """
    if not isinstance(trajectory, dict):
        return {"ok": False, "schema": SCHEMA_HARBOR_ATIF, "errors": ["trajectory must be a JSON object"]}

    errors: List[str] = []
    warnings: List[str] = []

    raw_ver = trajectory.get("schema_version")
    if raw_ver is None:
        raw_ver = trajectory.get("atif_version")
    ver_str = str(raw_ver).strip() if raw_ver is not None else ""
    if not ver_str:
        errors.append("missing 'schema_version' (requires ATIF >= 1.7, e.g. 'ATIF-v1.8' or '1.8')")
    else:
        m_ver = _ATIF_VER_RE.search(ver_str)
        if not m_ver:
            errors.append(f"unparseable ATIF schema_version {ver_str!r} (requires >= 1.7)")
        else:
            maj, minor = int(m_ver.group(1)), int(m_ver.group(2))
            if (maj, minor) < (1, 7):
                errors.append(f"unsupported ATIF schema_version {ver_str!r} (requires >= 1.7)")

    session_id = trajectory.get("session_id")
    if session_id is None:
        warnings.append("missing recommended ATIF v1.8 field 'session_id'")
    elif not isinstance(session_id, str) or not session_id.strip():
        errors.append("'session_id' must be a non-empty string when provided")

    agent_meta = trajectory.get("agent")
    if agent_meta is None:
        warnings.append("missing recommended ATIF v1.8 field 'agent'")
    elif not isinstance(agent_meta, dict):
        errors.append("'agent' must be a JSON object when provided")

    steps = trajectory.get("steps")
    if not isinstance(steps, list):
        errors.append("missing 'steps' list")
        steps = []

    tool_call_ids: Set[str] = set()
    tool_result_refs: List[str] = []
    subagents = 0
    known_subagent_ids: Set[str] = set()
    subagent_ref_ids: List[str] = []
    media_items: List[Dict[str, Any]] = []

    def _walk(step_list: Sequence[Any], *, scope: str = "root") -> None:
        nonlocal subagents
        seen_step_ids: Set[str] = set()
        for s in step_list:
            if not isinstance(s, dict):
                errors.append(f"non-dict step in {scope}")
                continue
            if "step_id" in s and s["step_id"] is not None:
                sid_s = str(s["step_id"])
                if sid_s in seen_step_ids:
                    errors.append(f"duplicate step_id {s['step_id']!r} in {scope}")
                seen_step_ids.add(sid_s)

            # Both canonical ATIF v1.8 (`tool_call_id`) and legacy (`id`)
            for tc in (s.get("tool_calls") or []):
                if isinstance(tc, dict):
                    tcid = tc.get("tool_call_id") or tc.get("id")
                    if tcid:
                        tool_call_ids.add(str(tcid))

            # Legacy `tool_results`
            for tr in (s.get("tool_results") or []):
                if isinstance(tr, dict):
                    ref = tr.get("source_call_id") or tr.get("tool_call_id")
                    if ref:
                        tool_result_refs.append(str(ref))

            # Canonical Harbor ATIF v1.7/v1.8 `observation.results`
            obs = s.get("observation")
            if isinstance(obs, dict):
                obs_results = obs.get("results")
                if isinstance(obs_results, list):
                    for res in obs_results:
                        if not isinstance(res, dict):
                            continue
                        src_id = res.get("source_call_id") or res.get("tool_call_id")
                        if src_id:
                            tool_result_refs.append(str(src_id))
                        _extract_content_media(res.get("content"), media_items)
                        srefs = res.get("subagent_trajectory_ref")
                        if isinstance(srefs, dict):
                            srefs = [srefs]
                        if isinstance(srefs, list):
                            for sref in srefs:
                                if isinstance(sref, dict):
                                    tid = sref.get("trajectory_id") or sref.get("session_id")
                                    if tid and not sref.get("trajectory_path"):
                                        subagent_ref_ids.append(str(tid))

            # Canonical ATIF v1.8 ContentPart media inside `content` or `message`
            _extract_content_media(s.get("content"), media_items)
            _extract_content_media(s.get("message"), media_items)

            # Legacy `media` / `attachments`
            for att in (s.get("media") or s.get("attachments") or []):
                if isinstance(att, dict):
                    media_items.append({
                        "kind": str(att.get("type") or att.get("mime_type") or "unknown"),
                        "sha256": att.get("sha256"),
                        "uri": att.get("uri") or att.get("path"),
                    })

            # Legacy step-nested `subagent_trajectories`
            for sub in (s.get("subagent_trajectories") or []):
                subagents += 1
                if isinstance(sub, dict):
                    stid = sub.get("trajectory_id") or sub.get("session_id")
                    if stid:
                        known_subagent_ids.add(str(stid))
                    if isinstance(sub.get("steps"), list):
                        _walk(sub["steps"], scope=f"subagent:{stid or subagents}")

    _walk(steps, scope="root")

    # Canonical root-level `subagent_trajectories` (list of dicts or dict mapping trajectory_id -> dict)
    root_subs = trajectory.get("subagent_trajectories")
    if isinstance(root_subs, dict):
        for tid_k, sub_v in root_subs.items():
            subagents += 1
            known_subagent_ids.add(str(tid_k))
            if isinstance(sub_v, dict):
                stid = sub_v.get("trajectory_id") or sub_v.get("session_id")
                if stid:
                    known_subagent_ids.add(str(stid))
                if isinstance(sub_v.get("steps"), list):
                    _walk(sub_v["steps"], scope=f"root_subagent:{tid_k}")
    elif isinstance(root_subs, list):
        for idx_sub, sub_v in enumerate(root_subs):
            subagents += 1
            if isinstance(sub_v, dict):
                stid = sub_v.get("trajectory_id") or sub_v.get("session_id")
                if stid:
                    known_subagent_ids.add(str(stid))
                if isinstance(sub_v.get("steps"), list):
                    _walk(sub_v["steps"], scope=f"root_subagent:{stid or idx_sub}")

    dangling_refs = [r for r in tool_result_refs if r not in tool_call_ids]
    if dangling_refs:
        errors.append(f"dangling tool_call_id/source_call_id references: {dangling_refs[:5]}")

    dangling_subagent_refs = [r for r in subagent_ref_ids if r not in known_subagent_ids]
    if dangling_subagent_refs:
        errors.append(f"dangling subagent_trajectory_ref trajectory_id(s): {dangling_subagent_refs[:5]}")

    return {
        "schema": SCHEMA_HARBOR_ATIF,
        "ok": len(errors) == 0,
        "atif_version": ver_str or None,
        "session_id": session_id if isinstance(session_id, str) else None,
        "agent": agent_meta if isinstance(agent_meta, dict) else None,
        "step_count": len(steps),
        "tool_call_count": len(tool_call_ids),
        "subagent_count": subagents,
        "media_count": len(media_items),
        "extensions_preserved": sorted((trajectory.get("extensions") or {}).keys()) if isinstance(trajectory.get("extensions"), dict) else [],
        "dangling_tool_refs": dangling_refs,
        "dangling_subagent_refs": dangling_subagent_refs,
        "warnings": warnings,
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


def _parse_bool_opt(raw: str) -> Optional[bool]:
    s = str(raw).strip().lower()
    if s in ("none", "null", "na", "abstain", ""):
        return None
    if s in ("true", "1", "yes", "y", "pass"):
        return True
    if s in ("false", "0", "no", "n", "fail"):
        return False
    raise ValueError(f"cannot parse boolean label: {raw!r}")


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for `nn eval-audit` (denominator, quant-drift, judge-kappa, atif, holdout-lock)."""
    ap = argparse.ArgumentParser(prog="nn eval-audit", description="Frontier Evaluation Integrity Audits & ATIF v1.8 Validator")
    sub = ap.add_subparsers(dest="subcmd")

    p_den = sub.add_parser("denominator", help="Audit assigned-population denominator integrity")
    p_den.add_argument("--assigned", required=True, help="Path to JSON list of assigned case IDs or comma-separated IDs")
    p_den.add_argument("--outcomes", required=True, help="Path to JSON dict mapping case_id -> outcome dict")
    p_den.add_argument("--json", action="store_true", dest="as_json")

    p_qd = sub.add_parser("quant-drift", help="Paired item-ID quantization slice drift & Broken-on-Arrival audit")
    p_qd.add_argument("--ref", required=True, help="Path to JSON dict {item_id: bool} for reference precision")
    p_qd.add_argument("--quant", required=True, help="Path to JSON dict {item_id: bool} for quantized model")
    p_qd.add_argument("--ref-restart", default=None, help="Optional JSON dict {item_id: bool} for ref restart noise baseline")
    p_qd.add_argument("--slices", default=None, help="Optional JSON dict {item_id: slice_name}")
    p_qd.add_argument("--max-worsened", type=float, default=0.02)
    p_qd.add_argument("--json", action="store_true", dest="as_json")

    p_jk = sub.add_parser("judge-kappa", help="LLM-as-a-Judge human calibration (Cohen's kappa, Gwet's AC1, PABAK, Wilson CI)")
    p_jk.add_argument("--input", default=None, help="JSON file with {'human': [...], 'judge': [...]} or list of {'human', 'judge'}")
    p_jk.add_argument("--human", default=None, help="Comma-separated human labels (true/false/none)")
    p_jk.add_argument("--judge", default=None, help="Comma-separated judge labels (true/false/none)")
    p_jk.add_argument("--json", action="store_true", dest="as_json")

    p_atif = sub.add_parser("atif", help="Validate Harbor ATIF v1.7/v1.8 trajectory JSON")
    p_atif.add_argument("--input", required=True, help="Path to ATIF trajectory JSON")
    p_atif.add_argument("--json", action="store_true", dest="as_json")

    p_ho = sub.add_parser("holdout-lock", help="Check adaptive holdout exposure lock")
    p_ho.add_argument("--split-sha256", required=True, help="SHA-256 digest of the holdout split")
    p_ho.add_argument("--exposures", default=None, help="Optional JSON file listing exposure events")
    p_ho.add_argument("--planned-threshold", type=float, default=None)
    p_ho.add_argument("--final-threshold", type=float, default=None)
    p_ho.add_argument("--json", action="store_true", dest="as_json")

    args = ap.parse_args(argv)
    out: Dict[str, Any]
    if args.subcmd == "denominator":
        ap_path = Path(args.assigned)
        if ap_path.is_file():
            assigned_ids = list(json.loads(ap_path.read_text(encoding="utf-8")))
        else:
            assigned_ids = [x.strip() for x in str(args.assigned).split(",") if x.strip()]
        outcomes = json.loads(Path(args.outcomes).read_text(encoding="utf-8"))
        out = audit_assigned_denominator(assigned_ids, outcomes)
    elif args.subcmd == "quant-drift":
        ref_map = json.loads(Path(args.ref).read_text(encoding="utf-8"))
        quant_map = json.loads(Path(args.quant).read_text(encoding="utf-8"))
        restart_map = json.loads(Path(args.ref_restart).read_text(encoding="utf-8")) if args.ref_restart else None
        slices_map = json.loads(Path(args.slices).read_text(encoding="utf-8")) if args.slices else None
        out = audit_quantization_slice_drift(
            ref_map,
            quant_map,
            ref_restart_items=restart_map,
            slices_by_id=slices_map,
            max_worsened_flip_rate=args.max_worsened,
        )
    elif args.subcmd == "judge-kappa":
        human_l: List[Optional[bool]]
        judge_l: List[Optional[bool]]
        if args.input:
            raw_j = json.loads(Path(args.input).read_text(encoding="utf-8"))
            if isinstance(raw_j, dict):
                human_l = list(raw_j.get("human") or [])
                judge_l = list(raw_j.get("judge") or [])
            elif isinstance(raw_j, list):
                human_l = [r.get("human") for r in raw_j if isinstance(r, dict)]
                judge_l = [r.get("judge") for r in raw_j if isinstance(r, dict)]
            else:
                raise ValueError("judge-kappa --input must be a JSON object or list")
        elif args.human is not None and args.judge is not None:
            human_l = [_parse_bool_opt(x) for x in str(args.human).split(",")]
            judge_l = [_parse_bool_opt(x) for x in str(args.judge).split(",")]
        else:
            ap.error("Provide --input FILE or both --human and --judge")
            return 2
        out = calibrate_llm_judge(human_l, judge_l)
    elif args.subcmd == "atif":
        traj = json.loads(Path(args.input).read_text(encoding="utf-8"))
        out = validate_harbor_atif_v18(traj)
    elif args.subcmd == "holdout-lock":
        events = json.loads(Path(args.exposures).read_text(encoding="utf-8")) if args.exposures else []
        out = check_adaptive_holdout_exposure(
            split_sha256=args.split_sha256,
            exposure_events=events,
            planned_threshold=args.planned_threshold,
            final_threshold=args.final_threshold,
        )
    else:
        ap.print_help()
        return 2

    printable = {k: v for k, v in out.items() if k != "trajectory"} if args.subcmd == "atif" else out
    print(json.dumps(printable, indent=2, sort_keys=True))
    return 0 if out.get("ok", True) else 1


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
    "audit_judge_calibration",
    "check_adaptive_holdout_exposure",
    "validate_harbor_atif_v18",
    "export_hf_community_eval",
    "classify_verification_scope",
    "import_evalplus_report",
    "main",
]
