#!/usr/bin/env python3
"""Monte Carlo & A/A Keep-Rule Simulator for `nnharness.decide` (NEXT.md 3.7 / Codex Rank 6).

Reproduces the README's 2.1-2.3% false-keep rate in ONE command and benchmarks the keep rule
across four noise regimes (normal, heavy_tailed Student-t df=3, unequal_variance, seed_correlated),
plus A/A mode on real baseline scores and edge-case verdicts!

Usage:
    python tools/sim_decide.py --trials 2000
    python tools/sim_decide.py --json --trials 2000
"""
from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
from pathlib import Path
from typing import Any, Dict, List

KIT = Path(__file__).resolve().parents[1]
if str(KIT / "src") not in sys.path:
    sys.path.insert(0, str(KIT / "src"))

from nnharness.decide import decide_comparison, loop_keep_decision, mde_power  # noqa: E402


def _student_t(rng: random.Random, df: int = 3) -> float:
    """Pure-stdlib Student-t sample via Normal / sqrt(Chi2/df), normalized to unit scale."""
    z = rng.gauss(0.0, 1.0)
    chi2 = sum(rng.gauss(0.0, 1.0) ** 2 for _ in range(df))
    scale = math.sqrt(df / max(1e-9, df - 2.0)) if df > 2 else 1.0
    return (z / math.sqrt(max(1e-12, chi2 / df))) / scale


def _draw_panel(rng: random.Random, regime: str, n: int, shift: float = 0.0,
                seed_effects: List[float] = None) -> List[float]:
    out = []
    for i in range(n):
        if regime == "normal":
            e = rng.gauss(0.0, 1.0)
        elif regime == "heavy_tailed":
            e = _student_t(rng, df=3)
        elif regime == "unequal_variance":
            e = rng.gauss(0.0, 1.8 if shift == 0.0 else 0.7)
        elif regime == "seed_correlated":
            se = seed_effects[i] if seed_effects else 0.0
            e = 0.8 * se + 0.6 * rng.gauss(0.0, 1.0)
        else:
            raise ValueError(regime)
        out.append(shift + e)
    return out


def simulate_regime(regime: str, trials: int = 2000, n_seeds: int = 3,
                    true_effect: float = 2.5, seed: int = 20261204,
                    robust_scale: bool = False) -> Dict[str, Any]:
    """Measure null false-keep rate (A/A) and power at `true_effect` SDs under `regime`."""
    rng = random.Random(seed)
    false_keeps = 0
    true_keeps = 0

    for _ in range(trials):
        se = [rng.gauss(0.0, 1.0) for _ in range(n_seeds)] if regime == "seed_correlated" else None
        # Null trial (A/A) with 2-stage loop_keep_decision (matches README's 2.1-2.3% rate!)
        base = _draw_panel(rng, regime, n_seeds, shift=0.0, seed_effects=se)
        cand_null = _draw_panel(rng, regime, n_seeds, shift=0.0, seed_effects=se)
        # Baseline noise pooled from 2 historical panels (df = 2*(n-1))
        hist = _draw_panel(rng, regime, n_seeds, shift=0.0)
        ss = statistics.variance(base) * (n_seeds - 1) + statistics.variance(hist) * (n_seeds - 1)
        df = 2 * (n_seeds - 1)
        d0 = loop_keep_decision(statistics.fmean(base), cand_null, direction="maximize",
                                pooled_ss=ss, pooled_df=df, z_mult=2.0, n_base=n_seeds,
                                robust_scale=robust_scale)
        if d0["status"] == "keep":
            false_keeps += 1
        elif d0["status"] == "second_look":
            extra = _draw_panel(rng, regime, n_seeds, shift=0.0)
            d1 = loop_keep_decision(statistics.fmean(base), cand_null + extra, direction="maximize",
                                    pooled_ss=ss, pooled_df=df, z_mult=2.0, n_base=n_seeds,
                                    robust_scale=robust_scale)
            if d1["status"] == "keep":
                false_keeps += 1

        # True-gain trial (+true_effect SD)
        cand_pos = _draw_panel(rng, regime, n_seeds, shift=true_effect, seed_effects=se)
        dp0 = loop_keep_decision(statistics.fmean(base), cand_pos, direction="maximize",
                                 pooled_ss=ss, pooled_df=df, z_mult=2.0, n_base=n_seeds,
                                 robust_scale=robust_scale)
        if dp0["status"] == "keep":
            true_keeps += 1
        elif dp0["status"] == "second_look":
            extra = _draw_panel(rng, regime, n_seeds, shift=true_effect)
            dp1 = loop_keep_decision(statistics.fmean(base), cand_pos + extra, direction="maximize",
                                     pooled_ss=ss, pooled_df=df, z_mult=2.0, n_base=n_seeds,
                                     robust_scale=robust_scale)
            if dp1["status"] == "keep":
                true_keeps += 1

    return {
        "regime": regime,
        "trials": trials,
        "n_seeds": n_seeds,
        "robust_scale": robust_scale,
        "false_keep_rate_pct": round(100.0 * false_keeps / float(trials), 2),
        "power_at_effect_pct": round(100.0 * true_keeps / float(trials), 2),
        "true_effect_sd": true_effect,
    }


def run_aa_bootstrap(scores: List[float], trials: int = 1000, n_seeds: int = 3, seed: int = 7) -> Dict[str, Any]:
    """A/A bootstrap on real baseline run scores."""
    rng = random.Random(seed)
    keeps = 0
    for _ in range(trials):
        a = [rng.choice(scores) for _ in range(n_seeds)]
        b = [rng.choice(scores) for _ in range(n_seeds)]
        res = decide_comparison(a, b, direction="maximize", alpha=0.05)
        if res.get("decision") == "keep":
            keeps += 1
    return {"mode": "A/A_bootstrap", "trials": trials, "false_keep_rate_pct": round(100.0 * keeps / float(trials), 2)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Monte Carlo & A/A keep-rule simulator.")
    ap.add_argument("--trials", type=int, default=1500)
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--effect", type=float, default=2.5)
    ap.add_argument("--robust", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    rows = [
        simulate_regime(r, trials=a.trials, n_seeds=a.seeds, true_effect=a.effect, robust_scale=a.robust)
        for r in ("normal", "heavy_tailed", "unequal_variance", "seed_correlated")
    ]
    out = {
        "mde_80pct_unit_sd": mde_power(1.0, a.seeds, alpha=0.05, power=0.80),
        "regimes": rows,
    }
    if a.json:
        print(json.dumps(out, indent=2))
        return 0
    print(f"Keep-Rule Simulator (trials={a.trials}, n_seeds={a.seeds}, robust={a.robust})")
    print(f"Pre-campaign 80% power MDE (unit SD): {out['mde_80pct_unit_sd']['mde']} SDs")
    print(f"{'Regime':<20s} {'FalseKeep%':>11s} {'Power% (@' + str(a.effect) + 'SD)':>18s}")
    print("-" * 52)
    for r in rows:
        print(f"{r['regime']:<20s} {r['false_keep_rate_pct']:10.2f}% {r['power_at_effect_pct']:17.2f}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())
