#!/usr/bin/env python3
"""RLVR Parity, RL-Audit (arXiv:2610.28027) & Detent/FlashInfer Batch-Invariance Verifier (`recipes/rlvr`).

Verifies:
1. Token-In-Token-Out (TITO) exact token-ID preservation (no detokenize/retokenize drift).
2. GSPO length-normalized sequence likelihood ratio w_i = exp((1/|y|) sum(logp_new - logp_old)).
3. CISPO detached importance weight never zeroes gradients on rare reflective fork tokens.
4. MAD noise confidence gate (`|best_improvement| / MAD >= 2.0`, Blueprint 2).
5. RL-audit (`arXiv:2610.28027`): loss-normalization denominator consistency, Schulman `k3` KL
   estimator sign/non-negativity, and response-only sequence masking (zero prompt-token leakage).
6. Detent / FlashInfer batch-invariance Trial check (`bs=1` vs `bs=N` zero-drift logprob parity).
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from typing import Any, Dict, List, Optional, Sequence


def _is_finite_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _is_strict_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def gspo_sequence_ratio(logp_new: Sequence[float], logp_old: Sequence[float]) -> float:
    """GSPO sequence-level length-normalized importance ratio (arXiv:2507.18071)."""
    if not logp_new or len(logp_new) != len(logp_old):
        raise ValueError("logp_new and logp_old must be non-empty equal-length sequences")
    if not all(_is_finite_num(a) and _is_finite_num(b) for a, b in zip(logp_new, logp_old)):
        raise ValueError("logp_new and logp_old must contain only finite non-boolean numbers")
    mean_diff = sum(float(a) - float(b) for a, b in zip(logp_new, logp_old)) / float(len(logp_new))
    return math.exp(mean_diff)


def cispo_clipped_weight(rho: float, eps_low: float = 0.2, eps_high: float = 0.28) -> float:
    """CISPO clips the detached IS weight while keeping log pi_theta differentiable everywhere."""
    if not (_is_finite_num(rho) and _is_finite_num(eps_low) and _is_finite_num(eps_high)):
        raise ValueError("rho, eps_low, and eps_high must be finite non-boolean numbers")
    return min(max(float(rho), 1.0 - float(eps_low)), 1.0 + float(eps_high))


def check_tito_parity(gen_token_ids: List[int], trainer_token_ids: List[int],
                      gen_logprobs: List[float], trainer_logprobs: List[float], tol: float = 1e-4) -> dict:
    if not _is_finite_num(tol) or float(tol) < 0.0:
        return {"ok": False, "ids_exact": False, "max_logprob_diff": None, "tol": tol, "error": "invalid tol"}
    tol_f = float(tol)
    ids_valid = (
        len(gen_token_ids) > 0
        and len(gen_token_ids) == len(trainer_token_ids)
        and all(_is_strict_int(a) and _is_strict_int(b) for a, b in zip(gen_token_ids, trainer_token_ids))
    )
    ids_exact = ids_valid and list(gen_token_ids) == list(trainer_token_ids)
    lps_len_ok = len(gen_logprobs) > 0 and len(gen_logprobs) == len(trainer_logprobs)
    lps_finite = lps_len_ok and all(_is_finite_num(a) and _is_finite_num(b) for a, b in zip(gen_logprobs, trainer_logprobs))
    if not lps_finite:
        return {
            "ok": False,
            "ids_exact": ids_exact,
            "max_logprob_diff": None,
            "tol": tol_f,
            "error": "logprobs must be non-empty equal-length finite non-boolean sequences",
        }
    diffs = [abs(float(a) - float(b)) for a, b in zip(gen_logprobs, trainer_logprobs)]
    max_lp_diff = max(diffs)
    ok = ids_exact and math.isfinite(max_lp_diff) and (max_lp_diff <= tol_f)
    return {"ok": ok, "ids_exact": ids_exact, "max_logprob_diff": round(max_lp_diff, 8), "tol": tol_f}


def mad_confidence(improvement: float, baseline_runs: Sequence[float]) -> float:
    if not _is_finite_num(improvement):
        raise ValueError("improvement must be a finite non-boolean number")
    if not baseline_runs or not all(_is_finite_num(x) for x in baseline_runs):
        raise ValueError("baseline_runs must be a non-empty sequence of finite non-boolean numbers")
    imp = float(improvement)
    if imp == 0.0:
        return 0.0
    runs = [float(x) for x in baseline_runs]
    med = statistics.median(runs)
    mad = statistics.median(abs(x - med) for x in runs)
    return abs(imp) / mad if mad > 0 else float("inf")


def schulman_k3_kl(logp_policy: Sequence[float], logp_ref: Sequence[float]) -> List[float]:
    """Compute Schulman's unbiased, guaranteed non-negative k3 KL estimator: exp(log_r) - log_r - 1."""
    if not logp_policy or len(logp_policy) != len(logp_ref):
        raise ValueError("logp_policy and logp_ref must be non-empty equal-length sequences")
    out: List[float] = []
    for lp, lr in zip(logp_policy, logp_ref):
        log_r = float(lr) - float(lp)
        out.append(math.exp(log_r) - log_r - 1.0)
    return out


def audit_rl_objective(
    loss_denominators: Sequence[float],
    kl_values: Sequence[float],
    response_masks: Sequence[Sequence[int]],
    *,
    prompt_lengths: Optional[Sequence[int]] = None,
    expected_norm_mode: str = "consistent",
    kl_neg_tol: float = 1e-9,
) -> Dict[str, Any]:
    """RL-audit (`arXiv:2610.28027`) invariant checker for RLVR/GRPO trainers.

    Checks:
      1. Loss-normalization denominator consistency (positive, finite, no silent mixing of
         constant global-token Dr.GRPO normalization with per-response-length normalization).
      2. KL estimator sign/non-negativity (flags negative KL caused by flipped log-ratio or k1 misuse).
      3. Response-only sequence masking (prompt positions must be 0, >=1 response token must be 1).
    """
    issues: List[str] = []

    # 1. Loss-normalization denominator consistency
    denoms = [float(d) for d in loss_denominators]
    denom_ok = True
    if not denoms:
        denom_ok = False
        issues.append("loss_denominators is empty")
    elif any((not math.isfinite(d)) or d <= 0.0 for d in denoms):
        denom_ok = False
        issues.append("loss_denominators contains non-positive or non-finite values")
    else:
        resp_counts = [sum(1 for m in seq if int(m) != 0) for seq in response_masks]
        all_constant = (max(denoms) - min(denoms)) <= 1e-9
        matches_resp = (
            len(resp_counts) == len(denoms)
            and all(abs(d - float(c)) <= 1e-6 for d, c in zip(denoms, resp_counts))
        )
        if expected_norm_mode == "constant" and not all_constant:
            denom_ok = False
            issues.append(f"loss_denominator_inconsistent: expected constant denominator, got {denoms}")
        elif expected_norm_mode == "response_tokens" and not matches_resp:
            denom_ok = False
            issues.append(f"loss_denominator_inconsistent: expected per-response token counts {resp_counts}, got {denoms}")
        elif expected_norm_mode == "consistent" and not (all_constant or matches_resp):
            denom_ok = False
            issues.append(
                f"loss_denominator_inconsistent: mixed/drifting denominators {denoms} "
                f"(neither constant nor matching response token counts {resp_counts})"
            )

    # 2. KL estimator sign / non-negativity
    kl_list = [float(k) for k in kl_values]
    kl_ok = True
    min_kl = min(kl_list) if kl_list else 0.0
    if not kl_list:
        kl_ok = False
        issues.append("kl_values is empty")
    elif any(not math.isfinite(k) for k in kl_list):
        kl_ok = False
        issues.append("kl_values contains NaN or Inf")
    elif min_kl < -abs(float(kl_neg_tol)):
        kl_ok = False
        issues.append(f"kl_estimator_negative: min_kl={min_kl:.8f} < 0 (possible inverted sign or biased k1 estimator)")

    # 3. Response-only sequence masking
    mask_ok = True
    if not response_masks:
        mask_ok = False
        issues.append("response_masks is empty")
    else:
        if prompt_lengths is not None and len(prompt_lengths) != len(response_masks):
            mask_ok = False
            issues.append("prompt_lengths length does not match response_masks")
        for idx, seq in enumerate(response_masks):
            vals = [int(v) for v in seq]
            if not vals or any(v not in (0, 1) for v in vals):
                mask_ok = False
                issues.append(f"response_mask[{idx}] must be non-empty binary 0/1 sequence")
                continue
            plen = int(prompt_lengths[idx]) if (prompt_lengths is not None and idx < len(prompt_lengths)) else 0
            if plen < 0 or plen > len(vals):
                mask_ok = False
                issues.append(f"response_mask[{idx}] prompt_length={plen} out of bounds for len={len(vals)}")
                continue
            if any(vals[j] != 0 for j in range(plen)):
                mask_ok = False
                issues.append(f"prompt_mask_leak: response_mask[{idx}] has non-zero mask on prompt tokens [0:{plen})")
            resp_slice = vals[plen:]
            if not any(v == 1 for v in resp_slice):
                mask_ok = False
                issues.append(f"empty_response_mask: response_mask[{idx}] masks out all response tokens")

    return {
        "ok": denom_ok and kl_ok and mask_ok and len(issues) == 0,
        "paper": "arXiv:2610.28027",
        "denominator_consistent": denom_ok,
        "kl_non_negative": kl_ok,
        "min_kl": round(min_kl, 8) if math.isfinite(min_kl) else None,
        "response_mask_valid": mask_ok,
        "issues": issues,
    }


def check_batch_invariance(
    logprobs_bs1: Sequence[float],
    logprobs_bsn: Sequence[float],
    *,
    tol: float = 0.0,
) -> Dict[str, Any]:
    """Detent / FlashInfer batch-invariance Trial check (`bs=1` vs `bs=N` zero-drift verification)."""
    if not _is_finite_num(tol) or float(tol) < 0.0:
        return {
            "ok": False,
            "trial_tool": "detent/flashinfer",
            "max_abs_diff": None,
            "tol": tol,
            "first_drift_idx": 0,
            "error": "invalid tol",
        }
    if not logprobs_bs1 or len(logprobs_bs1) != len(logprobs_bsn):
        return {
            "ok": False,
            "trial_tool": "detent/flashinfer",
            "max_abs_diff": None,
            "tol": float(tol),
            "first_drift_idx": 0,
            "error": "logprobs_bs1 and logprobs_bsn must be non-empty equal-length sequences",
        }
    if any((not _is_finite_num(x)) or (not _is_finite_num(y)) for x, y in zip(logprobs_bs1, logprobs_bsn)):
        return {
            "ok": False,
            "trial_tool": "detent/flashinfer",
            "max_abs_diff": None,
            "tol": float(tol),
            "first_drift_idx": 0,
            "error": "non-finite or boolean logprob encountered",
        }
    a = [float(x) for x in logprobs_bs1]
    b = [float(x) for x in logprobs_bsn]
    diffs = [abs(x - y) for x, y in zip(a, b)]
    max_diff = max(diffs)
    first_drift = next((i for i, d in enumerate(diffs) if d > float(tol)), None)
    ok = max_diff <= float(tol)
    return {
        "ok": ok,
        "trial_tool": "detent/flashinfer",
        "zero_drift": max_diff == 0.0,
        "max_abs_diff": round(max_diff, 12),
        "tol": float(tol),
        "tokens_checked": len(a),
        "first_drift_idx": first_drift,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.parse_args(argv)
    tito = check_tito_parity([101, 2045, 319, 102], [101, 2045, 319, 102],
                             [-0.5, -1.2, -0.3, -0.1], [-0.50001, -1.2, -0.30002, -0.1])
    w_gspo = gspo_sequence_ratio([-0.4, -1.1, -0.25], [-0.5, -1.2, -0.3])
    w_cispo = cispo_clipped_weight(1.9, eps_low=0.2, eps_high=0.28)
    conf = mad_confidence(0.06, [0.50, 0.51, 0.49, 0.52, 0.50])
    k3 = schulman_k3_kl([-0.5, -1.1, -0.2], [-0.55, -1.0, -0.25])
    rl_audit = audit_rl_objective(
        loss_denominators=[3.0, 2.0],
        kl_values=k3,
        response_masks=[[0, 0, 1, 1, 1], [0, 0, 0, 1, 1]],
        prompt_lengths=[2, 3],
    )
    batch_inv = check_batch_invariance([-0.5, -1.2, -0.3], [-0.5, -1.2, -0.3], tol=0.0)
    ok = (
        tito["ok"]
        and 1.0 < w_gspo < 1.2
        and abs(w_cispo - 1.28) < 1e-9
        and conf >= 2.0
        and rl_audit["ok"]
        and batch_inv["ok"]
    )
    print(json.dumps({
        "ok": ok,
        "tito": tito,
        "gspo_ratio": round(w_gspo, 6),
        "cispo_weight": w_cispo,
        "mad_confidence": round(conf, 3),
        "rl_audit": rl_audit,
        "batch_invariance": batch_inv,
    }, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
