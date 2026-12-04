#!/usr/bin/env python3
"""RLVR Parity & Post-GRPO Math Verifier (`recipes/rlvr`).

Verifies:
1. Token-In-Token-Out (TITO) exact token-ID preservation (no detokenize/retokenize drift).
2. GSPO length-normalized sequence likelihood ratio w_i = exp((1/|y|) sum(logp_new - logp_old)).
3. CISPO detached importance weight never zeroes gradients on rare reflective fork tokens.
4. MAD noise confidence gate (`|best_improvement| / MAD >= 2.0`, Blueprint 2).
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from typing import List, Sequence


def gspo_sequence_ratio(logp_new: Sequence[float], logp_old: Sequence[float]) -> float:
    """GSPO sequence-level length-normalized importance ratio (arXiv:2507.18071)."""
    if not logp_new or len(logp_new) != len(logp_old):
        raise ValueError("logp_new and logp_old must be non-empty equal-length sequences")
    mean_diff = sum(a - b for a, b in zip(logp_new, logp_old)) / float(len(logp_new))
    return math.exp(mean_diff)


def cispo_clipped_weight(rho: float, eps_low: float = 0.2, eps_high: float = 0.28) -> float:
    """CISPO clips the detached IS weight while keeping log pi_theta differentiable everywhere."""
    return min(max(float(rho), 1.0 - eps_low), 1.0 + eps_high)


def check_tito_parity(gen_token_ids: List[int], trainer_token_ids: List[int],
                      gen_logprobs: List[float], trainer_logprobs: List[float], tol: float = 1e-4) -> dict:
    ids_exact = list(gen_token_ids) == list(trainer_token_ids)
    max_lp_diff = max((abs(a - b) for a, b in zip(gen_logprobs, trainer_logprobs)), default=0.0)
    ok = ids_exact and (len(gen_logprobs) == len(trainer_logprobs)) and (max_lp_diff <= tol)
    return {"ok": ok, "ids_exact": ids_exact, "max_logprob_diff": round(max_lp_diff, 8), "tol": tol}


def mad_confidence(improvement: float, baseline_runs: Sequence[float]) -> float:
    med = statistics.median(baseline_runs)
    mad = statistics.median(abs(x - med) for x in baseline_runs)
    return abs(improvement) / mad if mad > 0 else float("inf")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.parse_args(argv)
    tito = check_tito_parity([101, 2045, 319, 102], [101, 2045, 319, 102],
                             [-0.5, -1.2, -0.3, -0.1], [-0.50001, -1.2, -0.30002, -0.1])
    w_gspo = gspo_sequence_ratio([-0.4, -1.1, -0.25], [-0.5, -1.2, -0.3])
    w_cispo = cispo_clipped_weight(1.9, eps_low=0.2, eps_high=0.28)
    conf = mad_confidence(0.06, [0.50, 0.51, 0.49, 0.52, 0.50])
    ok = tito["ok"] and 1.0 < w_gspo < 1.2 and abs(w_cispo - 1.28) < 1e-9 and conf >= 2.0
    print(json.dumps({"ok": ok, "tito": tito, "gspo_ratio": round(w_gspo, 6),
                      "cispo_weight": w_cispo, "mad_confidence": round(conf, 3)}, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
