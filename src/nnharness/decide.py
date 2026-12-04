"""Unified pure-function statistical decision engine (`nnharness.decide`, `expctl decide`, `nn decide`).

Replaces divergent math between `expctl compare` and `nnloop` keep rules with ONE pure-function
stdlib library supporting:
- Paired-by-seed and Welch unpaired t-tests + exact permutation test
- Seed correlation & variance-share diagnostic (pairing recommended when seed variance share >= 0.3)
- Robust MAD noise floor option (`robust_scale=True` for heavy-tailed distributions)
- Multiple-testing adjustment (`tried >= 1`) & staged error spending (up to 3 stages, Pocock/OBF)
- MDE (Minimum Detectable Effect at 80% power) & required seed count calculator
- Quality-at-fixed-budget AND Time-to-fixed-quality objectives + hard constraint feasibility gating
- Equal-score / discrete tie uncertainty awareness (Codex Rank 6)
"""
from __future__ import annotations

import argparse
import calendar
import datetime
import itertools
import json
import math
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


def t_tail(x: float, df: int) -> float:
    """P(T > x) for Student's t with integer df (Abramowitz & Stegun 26.7.3-4)."""
    if df < 1:
        return 0.5
    th = math.atan(x / math.sqrt(df))
    c, odd = math.cos(th), df % 2
    term = total = (c if odd else 1.0) if df > 1 else 0.0
    for j in range(odd + 2, df - 1, 2):
        term *= (j - 1) / j * c * c
        total += term
    a = math.sin(th) * total
    return max(0.0, (1.0 - (2.0 / math.pi * (th + a) if odd else a)) / 2.0)


def t_quant(p: float, df: int) -> float:
    """Upper quantile x such that P(T_df > x) = p (0 < p < 0.5)."""
    lo, hi = 0.0, 2.0
    while t_tail(hi, df) > p and hi < 1e12:
        hi *= 2.0
    for _ in range(80):
        mid = (lo + hi) / 2.0
        lo, hi = (mid, hi) if t_tail(mid, df) > p else (lo, mid)
    return hi


def t_mult(z: float, df: int) -> float:
    """Multiplier giving a t-test with `df` the same one-sided tail rate as normal `z`."""
    if z <= 0 or df < 1:
        return z
    p = statistics.NormalDist().cdf(-z)
    return t_quant(p, df)


def mad_scale(xs: Sequence[float]) -> float:
    """Consistent robust scale estimate: 1.4826 * median(|x - median(x)|)."""
    if len(xs) < 2:
        return 0.0
    med = statistics.median(xs)
    devs = [abs(x - med) for x in xs]
    return 1.4826 * statistics.median(devs)


def effective_sd(xs: Sequence[float], robust: bool = False) -> float:
    """Sample SD, optionally floored by robust MAD scale for heavy-tailed distributions."""
    if len(xs) < 2:
        return 0.0
    sd = statistics.stdev(xs)
    if robust:
        # For heavy tails, MAD avoids outlier collapse; take max(sd, mad) when guarding false keeps,
        # or blend conservatively via median-scale floor
        ms = mad_scale(xs)
        return max(sd, ms) if ms > 0 else sd
    return sd


def seed_variance_share(a: Sequence[float], b: Sequence[float]) -> Optional[float]:
    """Estimate correlation r and variance share r^2 explained by shared seeds (paired vectors)."""
    if len(a) != len(b) or len(a) < 2:
        return None
    ma, mb = statistics.fmean(a), statistics.fmean(b)
    sa = sum((x - ma) ** 2 for x in a)
    sb = sum((y - mb) ** 2 for y in b)
    den = math.sqrt(sa * sb)
    if den <= 0:
        return None
    r = sum((x - ma) * (y - mb) for x, y in zip(a, b)) / den
    return round(r, 4)


def mde_power(sd: float, n_seeds: int, alpha: float = 0.05, power: float = 0.80,
              paired: bool = False, two_sided: bool = True) -> Dict[str, Any]:
    """Compute Minimum Detectable Effect (MDE) at target power (default 80%) before launching a campaign."""
    n = max(2, int(n_seeds))
    z = statistics.NormalDist()
    za = z.inv_cdf(1.0 - (alpha / 2.0 if two_sided else alpha))
    zb = z.inv_cdf(power)
    df = (n - 1) if paired else (2 * n - 2)
    ta = t_quant(alpha / 2.0 if two_sided else alpha, df)
    factor = math.sqrt(1.0 / n) if paired else math.sqrt(2.0 / n)
    mde = (ta + zb) * sd * factor if sd > 0 else 0.0
    return {
        "n_seeds": n,
        "sd": round(sd, 6),
        "alpha": alpha,
        "power": power,
        "paired": paired,
        "mde": round(mde, 6),
        "mde_in_sd": round(mde / sd, 3) if sd > 0 else None,
        "z_approx_mde": round((za + zb) * sd * factor, 6) if sd > 0 else 0.0,
    }


def staged_alpha_spending(alpha: float, stage: int, total_stages: int = 2,
                          family: str = "obf") -> float:
    """Cumulative alpha spent by stage (1..total_stages) using O'Brien-Fleming or Pocock spending."""
    t = max(1e-6, min(1.0, float(stage) / float(max(1, total_stages))))
    if family == "pocock":
        return alpha * math.log(1.0 + (math.e - 1.0) * t)
    # O'Brien-Fleming conservative early spending (preserves almost full alpha for final stage)
    z = statistics.NormalDist()
    za = z.inv_cdf(1.0 - alpha / 2.0)
    return min(alpha, 2.0 * (1.0 - z.cdf(za / math.sqrt(t))))


def _check_finite(xs: Sequence[float], label: str) -> List[float]:
    out = [float(x) for x in xs]
    if any(not math.isfinite(x) for x in out):
        raise ValueError(f"{label} must contain only finite numbers (got NaN/Inf)")
    return out


def compare_stats(
    a: Sequence[float],
    b: Sequence[float],
    *,
    direction: str = "maximize",
    alpha: float = 0.05,
    tried: int = 1,
    paired: bool = False,
    robust_scale: bool = False,
    min_margin: float = 0.0,
    effect: Optional[float] = None,
    stage: int = 1,
    total_stages: int = 1,
) -> Dict[str, Any]:
    """Shared raw statistical core used by both `decide_comparison` and `expctl compare`.

    Expects pre-validated, non-degenerate groups (at least one group with >= 2 distinct
    observations). Computes paired-by-seed or Welch / single-vs-group t-test, exact
    permutation p-values, confidence half-width, verdict (`better`), and sample-size
    estimate without intermediate rounding drift.
    """
    xa = _check_finite(a, "a")
    xb = _check_finite(b, "b")
    na, nb = len(xa), len(xb)
    if na == 0 or nb == 0 or (na < 2 and nb < 2):
        raise ValueError("compare_stats requires non-empty groups with at least one group having >= 2 observations")
    if direction not in ("maximize", "minimize"):
        raise ValueError("direction must be 'maximize' or 'minimize'")
    if not (0.0 < alpha < 1.0) or tried < 1:
        raise ValueError("alpha must lie in (0, 1) and tried >= 1")
    if total_stages < 1 or not (1 <= stage <= total_stages):
        raise ValueError("stage must satisfy 1 <= stage <= total_stages")
    if effect is not None and not math.isfinite(float(effect)):
        raise ValueError("effect must be finite")
    sign = 1.0 if direction == "maximize" else -1.0
    scale_mag = max(max(abs(x) for x in xa + xb), 1e-12)

    eff_alpha = alpha / float(tried)
    if total_stages > 1:
        eff_alpha = staged_alpha_spending(eff_alpha, stage, total_stages)
    eff_alpha = max(eff_alpha, 1e-9)

    use_paired = bool(paired and na == nb and na >= 2)

    def _shares(tot: List[float], seen: float) -> Tuple[float, float]:
        return (
            sum(t >= seen * (1.0 - 1e-9) for t in tot) / float(len(tot)),
            sum(t >= max(tot) * (1.0 - 1e-9) for t in tot) / float(len(tot)),
        )

    diffs: Optional[List[float]] = None
    if use_paired:
        diffs = [y - x for x, y in zip(xa, xb)]
        diff = statistics.fmean(diffs)
        var = (effective_sd(diffs, robust=True) ** 2) if robust_scale else statistics.variance(diffs)
        df = na - 1
        se = math.sqrt(var / na)
        how_kind = "paired"
        exact_p, exact_floor = (
            _shares([abs(sum(x if (m >> i) & 1 else -x for i, x in enumerate(diffs))) for m in range(1 << na)],
                    abs(sum(diffs)))
            if na <= 16 else (None, None)
        )
    else:
        diff = statistics.fmean(xb) - statistics.fmean(xa)
        va = ((effective_sd(xa, robust=True) ** 2) if robust_scale else statistics.variance(xa)) if na > 1 else None
        vb = ((effective_sd(xb, robust=True) ** 2) if robust_scale else statistics.variance(xb)) if nb > 1 else None
        if va is None or vb is None:
            va = vb = va if vb is None else vb
            df = max(na, nb) - 1
            how_kind = "single_vs_group"
        else:
            wa, wb = va / na, vb / nb
            df = max(1, int((wa + wb) ** 2 / (wa ** 2 / (na - 1) + wb ** 2 / (nb - 1)) + 1e-9)) if (wa + wb) > 0 else (na + nb - 2)
            how_kind = "welch"
        se = math.sqrt(va / na + vb / nb)
        var = va + vb
        comb_count = math.comb(na + nb, na)
        exact_p, exact_floor = (
            _shares([abs((sum(xa) + sum(xb) - s) / nb - s / na) for s in map(sum, itertools.combinations(xa + xb, na))],
                    abs(diff))
            if comb_count <= 50000 else (None, None)
        )

    same = se <= 1e-9 * scale_mag
    if same:
        se = 0.0
        half = 0.0
        p = max(math.ldexp(2.0, -na), 1e-15) if abs(diff) > 1e-9 * scale_mag else 1.0
    else:
        p = max(2.0 * t_tail(abs(diff) / se, df), 1e-15)
        half = t_quant(eff_alpha / 2.0, df) * se

    signed_gain = sign * diff
    margin = max(half, float(min_margin))
    beats_stat = (p < eff_alpha) and (abs(diff) >= float(min_margin))
    better = None if not beats_stat else ("b" if signed_gain > 0 else "a")

    z = statistics.NormalDist()
    zz = z.inv_cdf(1.0 - eff_alpha / 2.0)
    eff_target = abs(diff if effect is None else effect)
    seeds_needed = (
        math.ceil((zz + z.inv_cdf(0.8)) ** 2 * var / (eff_target ** 2) + zz ** 2 / (2 if use_paired else 4))
        if (eff_target > 0 and se > 0) else None
    )

    return {
        "diff": diff,
        "signed_gain": signed_gain,
        "se": se,
        "df": df,
        "var": var,
        "p": p,
        "half": half,
        "margin": margin,
        "eff_alpha": eff_alpha,
        "same": same,
        "exact_p": exact_p,
        "exact_p_floor": exact_floor,
        "better": better,
        "seeds_needed": seeds_needed,
        "eff_target": eff_target,
        "use_paired": use_paired,
        "how_kind": how_kind,
        "diffs": diffs,
    }


def decide_comparison(
    a: Sequence[float],
    b: Sequence[float],
    *,
    direction: str = "maximize",
    alpha: float = 0.05,
    tried: int = 1,
    paired: bool = False,
    robust_scale: bool = False,
    min_margin: float = 0.0,
    effect: Optional[float] = None,
    stage: int = 1,
    total_stages: int = 1,
    objective_mode: str = "quality_at_budget",
    target_quality: Optional[float] = None,
    a_times: Optional[Sequence[float]] = None,
    b_times: Optional[Sequence[float]] = None,
    a_feasible: Optional[Sequence[bool]] = None,
    b_feasible: Optional[Sequence[bool]] = None,
    queries: Optional[int] = None,
    use_evalue: bool = False,
    prior_sigma: Optional[float] = None,
    multiplicity_method: str = "holm",
    parsimony: bool = False,
    base_text: Optional[str] = None,
    cand_text: Optional[str] = None,
    parsimony_filename: str = "target.py",
    tie_epsilon: float = 0.005,
    bloat_penalty_per_100: float = 0.002,
) -> Dict[str, Any]:
    """Pure-function unified decision engine for `expctl compare`, `nn decide`, and `nnloop`.

    Returns structured verdict, interval, p-value, exact p-value, MDE, seed correlation,
    and constraint/time-to-quality gating.
    """
    xa = _check_finite(a, "a")
    xb = _check_finite(b, "b")
    na, nb = len(xa), len(xb)
    if a_times is not None:
        a_times = _check_finite(a_times, "a_times")
    if b_times is not None:
        b_times = _check_finite(b_times, "b_times")
    if direction not in ("maximize", "minimize"):
        raise ValueError("direction must be 'maximize' or 'minimize'")
    if not (0.0 < alpha < 1.0) or tried < 1:
        raise ValueError("alpha must lie in (0, 1) and tried >= 1")
    if total_stages < 1 or not (1 <= stage <= total_stages):
        raise ValueError("stage must satisfy 1 <= stage <= total_stages")
    sign = 1.0 if direction == "maximize" else -1.0

    # Feasibility check (hard constraints: VRAM, latency, lossless fidelity)
    a_ok = True if a_feasible is None else all(a_feasible)
    b_ok = True if b_feasible is None else all(b_feasible)
    if not b_ok:
        return {
            "ok": True,
            "decision": "reject",
            "better": "a" if (a_ok and a_feasible is not None) else None,
            "reason": "candidate violated one or more hard feasibility constraints",
            "objective_mode": objective_mode,
            "a": {"n": na, "mean": statistics.fmean(xa) if xa else None, "feasible": a_ok},
            "b": {"n": nb, "mean": statistics.fmean(xb) if xb else None, "feasible": False},
        }
    if not a_ok:
        return {
            "ok": True,
            "decision": "keep",
            "better": "b",
            "reason": "baseline violated hard feasibility constraints while candidate satisfied all constraints",
            "objective_mode": objective_mode,
            "a": {"n": na, "mean": statistics.fmean(xa) if xa else None, "feasible": False},
            "b": {"n": nb, "mean": statistics.fmean(xb) if xb else None, "feasible": True},
        }

    # Time-to-quality mode (Codex Rank 9 / Auto-Research Arena):
    # A faster run that FAILS to reach `target_quality` CANNOT win!
    if objective_mode == "time_to_quality":
        if target_quality is None:
            raise ValueError("target_quality is required when objective_mode='time_to_quality'")
        reached_a = [sign * (x - target_quality) >= 0 for x in xa]
        reached_b = [sign * (x - target_quality) >= 0 for x in xb]
        if not any(reached_b):
            return {
                "ok": True,
                "decision": "reject",
                "better": "a" if any(reached_a) else None,
                "reason": f"candidate never reached target_quality={target_quality:g} ({direction})",
                "objective_mode": objective_mode,
                "target_quality": target_quality,
                "a_reach_rate": round(sum(reached_a) / float(max(1, na)), 3),
                "b_reach_rate": 0.0,
            }
        if a_times is None or b_times is None:
            raise ValueError("a_times and b_times are required for time_to_quality mode")
        if len(a_times) != na or len(b_times) != nb:
            raise ValueError(f"a_times (len={len(a_times)}) and b_times (len={len(b_times)}) must match a ({na}) and b ({nb})")
        # Compare times among runs that reached target quality (lower time is better); timeouts stay in denominator!
        if sum(reached_b) < nb:
            return {
                "ok": True,
                "decision": "inconclusive",
                "better": None,
                "reason": f"candidate reached target_quality on only {sum(reached_b)}/{nb} runs (incomplete panel in denominator)",
                "objective_mode": objective_mode,
                "target_quality": target_quality,
                "b_reach_rate": round(sum(reached_b) / float(nb), 3),
            }
        # All b reached target quality: delegate to minimization of time!
        if not all(reached_a):
            return {
                "ok": True,
                "decision": "keep",
                "better": "b",
                "reason": f"candidate reached target_quality={target_quality:g} on {nb}/{nb} runs while baseline reached on {sum(reached_a)}/{na}",
                "objective_mode": objective_mode,
                "target_quality": target_quality,
                "b_mean_time": round(statistics.fmean(b_times), 4),
            }
        sub = decide_comparison(
            a_times, b_times, direction="minimize", alpha=alpha, tried=tried,
            paired=paired, robust_scale=robust_scale, min_margin=min_margin,
            stage=stage, total_stages=total_stages, objective_mode="quality_at_budget",
        )
        sub["objective_mode"] = "time_to_quality"
        sub["target_quality"] = target_quality
        return sub

    use_parsimony = bool(base_text is not None and cand_text is not None) or (
        bool(parsimony) and base_text is not None and cand_text is not None
    )

    def _apply_parsimony(out_dict: Dict[str, Any], margin_ref: float) -> Dict[str, Any]:
        if not use_parsimony or base_text is None or cand_text is None:
            return out_dict
        from .parsimony import parsimony_decision

        pd = parsimony_decision(
            xa,
            xb,
            base_text=base_text,
            cand_text=cand_text,
            direction=direction,
            base_margin=max(0.0, float(margin_ref)),
            tie_epsilon=tie_epsilon,
            bloat_penalty_per_100=bloat_penalty_per_100,
            filename=parsimony_filename,
        )
        out_dict["parsimony"] = pd
        cur_dec = out_dict.get("decision")
        if cur_dec in ("keep", "inconclusive", "undecided") and pd["decision"] == "reject_bloat":
            out_dict["decision"] = "reject_bloat"
            out_dict["better"] = None
            out_dict["reason"] = pd["reason"]
        elif cur_dec in ("inconclusive", "undecided", "discard") and out_dict.get("better") != "a" and pd["decision"] == "keep_simpler":
            out_dict["decision"] = "keep_simpler"
            out_dict["better"] = "b"
            out_dict["reason"] = pd["reason"]
        return out_dict

    if na == 0 or nb == 0:
        return {"ok": True, "decision": "undecided", "better": None, "reason": "empty group"}
    if na < 2 and nb < 2:
        return _apply_parsimony(
            {
                "ok": True, "decision": "undecided", "better": None,
                "reason": f"single run per side ({xb[0] - xa[0]:+.4g}) shows no run-to-run spread",
                "a": {"n": na, "mean": xa[0], "sd": None},
                "b": {"n": nb, "mean": xb[0], "sd": None},
            },
            float(min_margin),
        )

    # Check degenerate zero-variance across both arms
    scale_mag = max(max(abs(x) for x in xa + xb), 1e-12)
    zero_spread_a = na < 2 or (max(xa) - min(xa) <= 1e-9 * scale_mag)
    zero_spread_b = nb < 2 or (max(xb) - min(xb) <= 1e-9 * scale_mag)
    if zero_spread_a and zero_spread_b:
        return _apply_parsimony(
            {
                "ok": True, "decision": "undecided", "better": None,
                "reason": "zero run-to-run spread on both sides (check seed propagation or tied discrete scores)",
                "a": {"n": na, "mean": statistics.fmean(xa), "sd": 0.0},
                "b": {"n": nb, "mean": statistics.fmean(xb), "sd": 0.0},
            },
            float(min_margin),
        )

    corr = seed_variance_share(xa, xb) if (na == nb and na >= 2) else None
    eff_tried = max(int(tried), int(queries)) if (queries is not None and int(queries) > 1) else int(tried)
    adj_info: Optional[Dict[str, Any]] = None
    eff_min_margin = float(min_margin)
    if queries is not None and int(queries) >= 1:
        adj_info = adjusted_keep_margin(eff_min_margin, int(queries), alpha=alpha, method=multiplicity_method)
        eff_min_margin = float(adj_info["adjusted_margin"])
    st = compare_stats(
        xa, xb,
        direction=direction,
        alpha=alpha,
        tried=eff_tried,
        paired=paired,
        robust_scale=robust_scale,
        min_margin=eff_min_margin,
        effect=effect,
        stage=stage,
        total_stages=total_stages,
    )
    use_paired = st["use_paired"]
    diff = st["diff"]
    signed_gain = st["signed_gain"]
    se = st["se"]
    df = st["df"]
    var = st["var"]
    p = st["p"]
    half = st["half"]
    margin = st["margin"]
    eff_alpha = st["eff_alpha"]
    exact_p = st["exact_p"]
    exact_floor = st["exact_p_floor"]
    better = st["better"]
    seeds_needed = st["seeds_needed"]
    if st["how_kind"] == "paired":
        how = "paired by seed" + (" (robust MAD floor)" if robust_scale else "")
    elif st["how_kind"] == "single_vs_group":
        how = "single run vs group"
    else:
        how = "independent groups (Welch)" + (" (robust MAD floor)" if robust_scale else "")

    if better == "b":
        decision = "keep"
    elif total_stages > 1 and stage < total_stages and signed_gain > (2.0 / 3.0) * margin:
        decision = "second_stage"
    elif signed_gain <= 0:
        decision = "discard"
    else:
        decision = "inconclusive"

    pooled_sd = math.sqrt(var / (1.0 if use_paired else 2.0)) if var > 0 else 0.0
    mde_info = mde_power(pooled_sd, min(na, nb), alpha=eff_alpha, paired=use_paired)

    out: Dict[str, Any] = {
        "ok": True,
        "decision": decision,
        "better": better,
        "direction": direction,
        "objective_mode": objective_mode,
        "how": how,
        "diff": round(diff, 8),
        "signed_gain": round(signed_gain, 8),
        "se": round(se, 8),
        "df": df,
        "p": float(f"{p:.6g}"),
        "alpha_effective": float(f"{eff_alpha:.6g}"),
        "interval": [round(diff - half, 8), round(diff + half, 8)],
        "margin": round(margin, 8),
        "exact_p": float(f"{exact_p:.6g}") if exact_p is not None else None,
        "exact_p_floor": float(f"{exact_floor:.6g}") if exact_floor is not None else None,
        "seed_correlation": corr,
        "pairing_recommended": bool(corr is not None and corr ** 2 >= 0.3),
        "mde_80pct": mde_info["mde"],
        "seeds_needed": seeds_needed,
        "a": {"n": na, "mean": round(statistics.fmean(xa), 8), "sd": round(statistics.stdev(xa), 8) if na > 1 else None},
        "b": {"n": nb, "mean": round(statistics.fmean(xb), 8), "sd": round(statistics.stdev(xb), 8) if nb > 1 else None},
    }
    if adj_info is not None:
        out["multiplicity_adjustment"] = adj_info
    if use_evalue:
        # Avoid double multiplicity penalty: `compare_stats` + `adjusted_keep_margin` already
        # adjusted for `queries`; the sequential t-LR e-value is anytime-valid at nominal `alpha`.
        ev = e_value_test(xa, xb, direction=direction, alpha=alpha, prior_sigma=prior_sigma)
        ev["multiplicity_applied_once"] = True
        out["e_value"] = ev
        if out["decision"] == "keep" and not ev["reject_null"]:
            out["decision"] = "inconclusive"
            out["better"] = None
    return _apply_parsimony(out, margin)


def loop_keep_decision(
    base_mean: float,
    cand_scores: Sequence[float],
    *,
    direction: str,
    pooled_ss: float,
    pooled_df: int,
    z_mult: float = 2.0,
    min_margin: float = 0.0,
    n_base: int = 3,
    robust_scale: bool = False,
) -> Dict[str, Any]:
    """Pure-function keep rule matching nnloop's pooled-noise t-margin (used by both nnloop & simulator)."""
    xs = [float(x) for x in cand_scores]
    n = len(xs)
    cand_mean = statistics.fmean(xs)
    sign = 1.0 if direction == "maximize" else -1.0
    delta = sign * (cand_mean - base_mean)
    own_var = (effective_sd(xs, robust=robust_scale) ** 2) if n > 1 else 0.0
    df = pooled_df + max(0, n - 1)
    ss = pooled_ss + own_var * max(0, n - 1)
    sd = math.sqrt(ss / df) if df > 0 else 0.0
    se = sd * math.sqrt(1.0 / max(1, n_base) + 1.0 / max(1, n))
    margin = max(float(min_margin), t_mult(z_mult, df) * se) if df > 0 else float(min_margin)
    if delta > margin:
        status = "keep"
    elif delta > (2.0 / 3.0) * margin:
        status = "second_look"
    elif delta > 0:
        status = "inconclusive"
    else:
        status = "discard"
    return {
        "status": status,
        "delta": round(delta, 8),
        "margin": round(margin, 8),
        "pooled_sd": round(sd, 8),
        "df": df,
        "cand_mean": round(cand_mean, 8),
    }


# 16-node Gauss-Legendre positive half-abscissas and weights on [-1, 1] (32-point symmetric rule, exact to deg 63)
_GL32_POS_NODES = (
    0.048307665687738316, 0.14447196158279649, 0.23928736225213707, 0.33186860228212765,
    0.42135127613063535, 0.50689990893222939, 0.58771575724076233, 0.66304426693021520,
    0.73218211874028968, 0.79448379596794241, 0.84936761373256997, 0.89632115576605212,
    0.93490607593773969, 0.96476225558750643, 0.98561151154526834, 0.99726386184948156,
)
_GL32_POS_WEIGHTS = (
    0.096540088514727801, 0.095638720079274859, 0.093844399080804565, 0.091173878695763885,
    0.087652093004403811, 0.083311924226946755, 0.078193895787070306, 0.072345794108848506,
    0.065822222776361847, 0.058684093478535547, 0.050998059262376176, 0.042835898022226681,
    0.034273862913021433, 0.025392065309262059, 0.016274394730905671, 0.0070186100094700966,
)
_GL32_PAIRS = tuple(
    [(-x, w) for x, w in zip(reversed(_GL32_POS_NODES), reversed(_GL32_POS_WEIGHTS))]
    + [(x, w) for x, w in zip(_GL32_POS_NODES, _GL32_POS_WEIGHTS)]
)


def _log_norm_cdf(x: float) -> float:
    """Numerically stable log(Phi(x)) across all finite x (avoids underflow for x << 0)."""
    if x >= -6.0:
        return math.log(max(0.5 * math.erfc(-x / math.sqrt(2.0)), 1e-300))
    ax = -x
    inv2 = 1.0 / (ax * ax)
    # Asymptotic Mill's ratio: Phi(-ax) ~ phi(ax) / ax * (1 - 1/ax^2 + 3/ax^4 - 15/ax^6)
    series = max(1e-12, 1.0 - inv2 + 3.0 * inv2 * inv2 - 15.0 * inv2 * inv2 * inv2)
    return -0.5 * ax * ax - 0.5 * math.log(2.0 * math.pi) - math.log(ax) + math.log(series)


def _log_chi_expected_phi(c: float, df_chi: float) -> float:
    """Compute log(E_{S ~ chi_{df_chi}}[Phi(c * S)]) via 32-point Gauss-Legendre quadrature in log space."""
    m = max(1.0, float(df_chi))
    log_norm = ((m / 2.0) - 1.0) * math.log(2.0) + math.lgamma(m / 2.0)
    mode = math.sqrt(max(0.0, m - 1.0))
    # chi_m concentrates tightly within +/- 10 around sqrt(m - 1) (SD <= 0.71 for all m >= 2)
    lo = max(0.0, mode - 10.0)
    hi = mode + 12.0
    half_span = 0.5 * (hi - lo)
    mid = 0.5 * (hi + lo)
    log_terms: List[float] = []
    for node, weight in _GL32_PAIRS:
        s = mid + half_span * node
        if s <= 0.0:
            continue
        log_f = (m - 1.0) * math.log(s) - 0.5 * s * s - log_norm
        log_terms.append(math.log(weight * half_span) + log_f + _log_norm_cdf(c * s))
    if not log_terms:
        return math.log(0.5)
    m_max = max(log_terms)
    return m_max + math.log(sum(math.exp(lt - m_max) for lt in log_terms))


def e_value_test(
    base_vals: Sequence[float],
    cand_vals: Sequence[float],
    *,
    direction: str = "minimize",
    alpha: float = 0.05,
    prior_sigma: Optional[float] = None,
) -> Dict[str, Any]:
    """Scale-invariant sequential one-sided t-likelihood-ratio e-value test (`H0: mu <= 0` vs `H1: mu > 0`).

    Implements the exact right-Haar maximal-invariant t-test likelihood ratio (Perez-Ortiz et al.,
    Annals of Statistics 2024) mixed over a one-sided half-normal standardized effect prior
    `delta = mu / sigma ~ N_+(0, tau_0^2)` via 32-point Gauss-Legendre quadrature:
      `E_n = 2 / (sqrt(1 + w^2) * (1 - gamma^2 r^2)^((df+1)/2)) * E_{S ~ chi_{df+1}}[Phi(c * S)]`
    where `r = t / sqrt(t^2 + df)`, `w^2 = n_eff * tau_0^2`, `gamma^2 = w^2 / (1 + w^2)`.
    Satisfies exact supermartingale property `E_H0[E_tau] <= 1` for every stopping time `tau`
    and unknown `sigma > 0`, with a `1e-9` discrete-metric variance floor against quantization artifacts.
    """
    if direction not in ("maximize", "minimize"):
        raise ValueError("direction must be 'maximize' or 'minimize'")
    if not (0.0 < float(alpha) < 1.0):
        raise ValueError("alpha must lie in (0, 1)")
    if prior_sigma is not None:
        ps = float(prior_sigma)
        if not math.isfinite(ps) or ps <= 0.0:
            raise ValueError("prior_sigma must be a finite positive number")
    xa = _check_finite(base_vals, "base_vals")
    xb = _check_finite(cand_vals, "cand_vals")
    na, nb = len(xa), len(xb)
    threshold = 1.0 / float(alpha)
    if na == 0 or nb == 0:
        return {
            "ok": False,
            "e_value": 1.0,
            "log_e": 0.0,
            "threshold": round(threshold, 6),
            "alpha": float(alpha),
            "reject_null": False,
            "anytime_valid": True,
            "method": "sequential_t_lr_gauss_legendre",
            "direction": direction,
            "n_base": na,
            "n_cand": nb,
            "signed_gain": 0.0,
            "se": 0.0,
            "prior_sigma": float(prior_sigma) if prior_sigma is not None else None,
            "error": "empty group",
        }

    sign = 1.0 if direction == "maximize" else -1.0
    scale_mag = max(max(abs(x) for x in xa + xb), 1e-12)
    paired = (na == nb and na >= 2)
    # Scale-invariant variance floor guarding against discrete/quantized metric zero-variance blowup
    # without crushing small-scale metrics (e.g. 1e-5 -> 1e-6 MSE losses).
    var_floor = max(1e-30, (1e-6 * scale_mag) ** 2)
    se = 0.0
    df = 0
    sigma_hat = 0.0

    if paired:
        diffs = [sign * (y - x) for x, y in zip(xa, xb)]
        mean_gain = statistics.fmean(diffs)
        n_eff = float(na)
        sd_d = statistics.stdev(diffs)
        if sd_d > 1e-12 * scale_mag:
            se = math.sqrt((sd_d * sd_d) / n_eff + var_floor)
            sigma_hat = se * math.sqrt(n_eff)
            df = na - 1
        else:
            va = statistics.variance(xa)
            vb = statistics.variance(xb)
            se_u_sq = va / na + vb / nb
            if se_u_sq > (1e-12 * scale_mag) ** 2:
                se = math.sqrt(se_u_sq + var_floor)
                sigma_hat = se * math.sqrt(n_eff)
                df = na + nb - 2
    else:
        mean_gain = sign * (statistics.fmean(xb) - statistics.fmean(xa))
        n_eff = (na * nb) / float(na + nb)
        va = statistics.variance(xa) if na > 1 else None
        vb = statistics.variance(xb) if nb > 1 else None
        if va is not None or vb is not None:
            if va is None or vb is None:
                va = vb = va if vb is None else vb
                df = max(na, nb) - 1
            else:
                wa, wb = va / na, vb / nb
                df = (
                    max(1, int((wa + wb) ** 2 / (wa ** 2 / (na - 1) + wb ** 2 / (nb - 1)) + 1e-9))
                    if (wa + wb) > 0 else (na + nb - 2)
                )
            se_u_sq = va / na + vb / nb
            if se_u_sq > (1e-12 * scale_mag) ** 2:
                se = math.sqrt(se_u_sq + var_floor)
                sigma_hat = se * math.sqrt(n_eff)

    tau_used: Optional[float] = None
    if sigma_hat > 0.0 and df >= 1:
        t_stat = mean_gain / se
        r = t_stat / math.sqrt(t_stat * t_stat + float(df))
        # Scale-invariant default prior delta ~ N_+(0, 1); if prior_sigma supplied, standardize safely
        if prior_sigma is not None:
            tau_0 = max(0.05, min(20.0, float(prior_sigma) / sigma_hat))
            tau_used = float(prior_sigma)
        else:
            tau_0 = 1.0
            tau_used = sigma_hat
        w2 = max(1e-9, n_eff * tau_0 * tau_0)
        gamma2 = w2 / (1.0 + w2)
        gamma = math.sqrt(gamma2)
        one_minus = max(1e-300, 1.0 - gamma2 * r * r)
        c_val = (gamma * r) / math.sqrt(one_minus)
        log_e = (
            math.log(2.0)
            - 0.5 * math.log(1.0 + w2)
            - 0.5 * (float(df) + 1.0) * math.log(one_minus)
            + _log_chi_expected_phi(c_val, float(df) + 1.0)
        )
    elif prior_sigma is not None:
        # Exact known-variance one-sided normal-mixture e-value when sample variance is identically zero
        tau_used = float(prior_sigma)
        se = math.sqrt((tau_used * tau_used) / n_eff + var_floor)
        z = mean_gain / se
        v = max(1e-9, n_eff)
        k = v / (1.0 + v)
        u = math.sqrt(k) * z
        log_e = 0.5 * math.log(1.0 - k) + 0.5 * u * u + math.log(2.0) + _log_norm_cdf(u)
    else:
        return {
            "ok": True,
            "e_value": 1.0,
            "log_e": 0.0,
            "threshold": round(threshold, 6),
            "alpha": float(alpha),
            "reject_null": False,
            "anytime_valid": True,
            "method": "sequential_t_lr_gauss_legendre",
            "direction": direction,
            "n_base": na,
            "n_cand": nb,
            "signed_gain": round(mean_gain, 8),
            "se": 0.0,
            "prior_sigma": None,
        }

    log_e_clamped = min(log_e, 700.0)
    e_val = math.exp(log_e_clamped)
    return {
        "ok": True,
        "e_value": float(f"{e_val:.8g}") if e_val < 1e12 else float(e_val),
        "log_e": round(log_e, 6),
        "threshold": round(threshold, 6),
        "alpha": float(alpha),
        "reject_null": bool(e_val >= threshold),
        "anytime_valid": True,
        "method": "sequential_t_lr_gauss_legendre",
        "direction": direction,
        "n_base": na,
        "n_cand": nb,
        "signed_gain": round(mean_gain, 8),
        "se": round(se, 8),
        "prior_sigma": round(tau_used, 8) if tau_used is not None else None,
    }


def adjusted_keep_margin(
    base_margin: float,
    n_queries: int,
    *,
    alpha: float = 0.05,
    method: str = "holm",
) -> Dict[str, Any]:
    """Compute multiplicity-adjusted keep margin multiplier (always >= 1.0, monotonically non-decreasing in n_queries)."""
    if not (0.0 < float(alpha) < 1.0):
        raise ValueError("alpha must lie in (0, 1)")
    bm = float(base_margin)
    if not math.isfinite(bm) or bm < 0.0:
        raise ValueError("base_margin must be finite and >= 0")
    k = max(1, int(n_queries))
    m = str(method or "holm").strip().lower()
    if m in ("holm", "bonferroni"):
        eff_alpha = float(alpha) / float(k)
    elif m in ("bh", "fdr"):
        eff_alpha = float(alpha) / (1.0 + math.log(float(k)))
    elif m in ("evalue", "anytime"):
        eff_alpha = float(alpha) / (float(k) * (1.0 + math.log(float(k))))
    else:
        raise ValueError(f"unsupported multiplicity method: {method!r} (expected holm|bonferroni|bh|evalue)")
    eff_alpha = max(eff_alpha, 1e-12)
    nd = statistics.NormalDist()
    z_base = nd.inv_cdf(1.0 - float(alpha) / 2.0)
    z_adj = nd.inv_cdf(1.0 - eff_alpha / 2.0)
    mult = max(1.0, z_adj / z_base) if z_base > 0.0 else 1.0
    return {
        "adjusted_margin": round(bm * mult, 8),
        "multiplier": round(mult, 6),
        "effective_alpha": float(f"{eff_alpha:.6g}"),
        "n_queries": k,
        "method": m,
    }


def _parse_ts(val: Any) -> Optional[float]:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
        return float(val)
    if isinstance(val, str):
        s = val.strip()
        if len(s) >= 19:
            iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
            try:
                dt = datetime.datetime.fromisoformat(iso)
                if dt.tzinfo is not None:
                    return dt.timestamp()
                return float(calendar.timegm(dt.timetuple())) + dt.microsecond / 1e6
            except ValueError:
                try:
                    return float(calendar.timegm(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")))
                except ValueError:
                    return None
    return None


def val_budget_report(
    root: Path,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    n_val: Optional[int] = None,
) -> Dict[str, Any]:
    """Scan completed/scored runs & campaign ledgers to quantify cumulative adaptive validation queries."""
    root_p = Path(root).resolve()
    if cfg is None:
        cfg_p = root_p / ".claude" / "nn-training.json"
        if cfg_p.is_file():
            try:
                loaded = json.loads(cfg_p.read_text(encoding="utf-8") or "{}")
                cfg = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                cfg = {}
        else:
            cfg = {}
    vb_cfg = cfg.get("val_budget") if isinstance(cfg.get("val_budget"), dict) else {}
    eff_n_val = n_val if n_val is not None else vb_cfg.get("n_val")
    if eff_n_val is not None:
        eff_n_val = max(1, int(eff_n_val))
    has_explicit_soft = "soft_limit" in vb_cfg
    has_explicit_hard = "hard_limit" in vb_cfg
    soft_limit = max(1, int(vb_cfg.get("soft_limit", 30)))
    hard_limit = max(soft_limit + 1, int(vb_cfg.get("hard_limit", 80)))
    if eff_n_val is not None:
        # Adaptive-query scaling (Dwork et al. / reusable-holdout worst-case sqrt(n_val) threshold)
        if not has_explicit_soft:
            soft_limit = max(5, min(soft_limit, int(round(math.sqrt(float(eff_n_val))))))
        if not has_explicit_hard:
            hard_limit = max(soft_limit + 5, min(hard_limit, int(round(0.30 * float(eff_n_val)))))
    alpha = float(vb_cfg.get("alpha", 0.05))
    method = str(vb_cfg.get("method", "holm"))
    refresh_ts = _parse_ts(vb_cfg.get("reset_ts"))

    # Check integrity.jsonl for explicit holdout/val-budget reset events
    integrity_p = root_p / ".claude" / "state" / "integrity.jsonl"
    if integrity_p.is_file():
        try:
            for ln in integrity_p.read_text(encoding="utf-8", errors="replace").splitlines():
                s = ln.strip()
                if not s:
                    continue
                try:
                    row = json.loads(s)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("event") in ("holdout_refresh", "val_budget_reset"):
                    rts = _parse_ts(row.get("ts"))
                    if rts is not None and (refresh_ts is None or rts > refresh_ts):
                        refresh_ts = rts
        except OSError:
            pass

    seen_run_ids = set()
    all_run_ts: Dict[str, Optional[float]] = {}
    runs_dir = root_p / (cfg.get("runs_dir") or "runs")
    if runs_dir.is_dir():
        for child in sorted(runs_dir.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "_")):
                continue
            score_p = child / "score.json"
            res_p = child / "result.json"
            counted = False
            q_ts: Optional[float] = None
            if score_p.is_file():
                counted = True
                try:
                    sc = json.loads(score_p.read_text(encoding="utf-8"))
                    if isinstance(sc, dict):
                        q_ts = _parse_ts(sc.get("scored_ts")) or _parse_ts(sc.get("scored_at"))
                except (OSError, ValueError):
                    pass
                if q_ts is None:
                    try:
                        q_ts = score_p.stat().st_mtime
                    except OSError:
                        pass
            elif res_p.is_file():
                try:
                    res = json.loads(res_p.read_text(encoding="utf-8"))
                    if isinstance(res, dict) and (res.get("state") == "completed" or res.get("best") is not None):
                        counted = True
                        q_ts = _parse_ts(res.get("ended_ts")) or _parse_ts(res.get("ended_at"))
                except (OSError, ValueError):
                    pass
                if counted and q_ts is None:
                    try:
                        q_ts = res_p.stat().st_mtime
                    except OSError:
                        pass
            if counted:
                all_run_ts[child.name] = q_ts
                if refresh_ts is None or q_ts is None or q_ts >= refresh_ts:
                    seen_run_ids.add(child.name)

    ledger_only = set()
    loop_root = root_p / "experiments" / "loop"
    if loop_root.is_dir():
        for lp in sorted(loop_root.glob("*/ledger.jsonl")):
            cname = lp.parent.name
            try:
                raw_lines = lp.read_text(encoding="utf-8", errors="replace").splitlines()
                lp_mtime: Optional[float] = lp.stat().st_mtime
            except OSError:
                continue
            for idx, ln in enumerate(raw_lines, start=1):
                s = ln.strip()
                if not s:
                    continue
                try:
                    row = json.loads(s)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                if row.get("type") not in ("iteration", "eval", "candidate"):
                    continue
                rid = row.get("run_id")
                rids_list = row.get("runs") if isinstance(row.get("runs"), list) else []
                lts = _parse_ts(row.get("ts")) or _parse_ts(row.get("at"))
                if lts is None:
                    if isinstance(rid, str) and rid in all_run_ts and all_run_ts[rid] is not None:
                        lts = all_run_ts[rid]
                    else:
                        lts = lp_mtime
                if refresh_ts is not None and lts is not None and lts < refresh_ts:
                    continue
                if isinstance(rid, str) and rid in seen_run_ids:
                    continue
                if rids_list and all(isinstance(r, str) and r in seen_run_ids for r in rids_list):
                    continue
                ledger_only.add((cname, row.get("iter", row.get("n", idx))))

    queries = len(seen_run_ids) + len(ledger_only)
    elevated_limit = max(1, soft_limit // 2)
    if queries >= hard_limit:
        status = "exhausted"
        rec = (
            f"Validation budget EXHAUSTED ({queries} >= {hard_limit} queries); stop tuning on this validation split "
            "and confirm on a fresh holdout split or sealed final-eval."
        )
    elif queries >= soft_limit:
        status = "high"
        rec = (
            f"Adaptive overfitting risk is HIGH ({queries} >= {soft_limit} queries); enforce multiplicity-adjusted "
            "margins (`--queries`) or anytime-valid `--evalue`, or rotate holdout data."
        )
    elif queries >= elevated_limit:
        status = "elevated"
        rec = (
            f"Validation queries are elevated ({queries}/{soft_limit} soft limit); consider enabling `--queries` "
            "or anytime-valid `--evalue` gating."
        )
    else:
        status = "low"
        rec = f"Validation query budget is healthy ({queries}/{soft_limit} soft limit)."

    adj = adjusted_keep_margin(1.0, max(1, queries), alpha=alpha, method=method)
    out_vb: Dict[str, Any] = {
        "ok": True,
        "queries": queries,
        "run_queries": len(seen_run_ids),
        "ledger_only_queries": len(ledger_only),
        "soft_limit": soft_limit,
        "hard_limit": hard_limit,
        "status": status,
        "margin_multiplier": adj["multiplier"],
        "effective_alpha": adj["effective_alpha"],
        "method": method,
        "recommendation": rec,
    }
    if eff_n_val is not None:
        out_vb["n_val"] = eff_n_val
        out_vb["sqrt_n_val_ratio"] = round(float(queries) / math.sqrt(float(eff_n_val)), 4)
    return out_vb


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn-decide",
        description="Unified statistical decision engine with multiplicity adjustment, e-values, and val-budget tracking.",
    )
    ap.add_argument("--a", nargs="+", type=float, help="Baseline metric values.")
    ap.add_argument("--b", nargs="+", type=float, help="Candidate metric values.")
    ap.add_argument("--direction", choices=("minimize", "maximize"), default="minimize")
    ap.add_argument("--alpha", type=float, default=0.05)
    ap.add_argument("--tried", type=int, default=1)
    ap.add_argument("--queries", type=int, default=None, help="Cumulative validation queries K for multiplicity adjustment.")
    ap.add_argument("--evalue", action="store_true", help="Include anytime-valid normal-mixture e-value gate.")
    ap.add_argument("--prior-sigma", type=float, default=None, help="Optional prior SD for e_value_test.")
    ap.add_argument("--method", choices=("holm", "bonferroni", "bh", "evalue"), default="holm")
    ap.add_argument("--paired", action="store_true")
    ap.add_argument("--min-margin", type=float, default=0.0)
    ap.add_argument("--parsimony", action="store_true", help="Enable Occam / parsimony ratchet (requires --base-file and --cand-file).")
    ap.add_argument("--base-file", default=None, help="Baseline source/prompt file for parsimony analysis.")
    ap.add_argument("--cand-file", default=None, help="Candidate source/prompt file for parsimony analysis.")
    ap.add_argument("--tie-epsilon", type=float, default=0.005, help="Tie tolerance for Occam keep_simpler.")
    ap.add_argument("--bloat-penalty", type=float, default=0.002, help="Extra margin required per +100 complexity score.")
    ap.add_argument("--val-budget", action="store_true", help="Report cumulative validation-query budget for --root.")
    ap.add_argument("--n-val", type=int, default=None, help="Validation set sample size n_val for adaptive budget scaling.")
    ap.add_argument("--root", default=".", help="Project root for --val-budget.")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    if args.val_budget:
        res = val_budget_report(Path(args.root), n_val=args.n_val)
    else:
        if not args.a or not args.b:
            ap.error("Provide --a and --b values, or pass --val-budget.")
        base_txt: Optional[str] = None
        cand_txt: Optional[str] = None
        p_fname = "target.py"
        if args.base_file and args.cand_file:
            bf = Path(args.base_file)
            cf = Path(args.cand_file)
            base_txt = bf.read_text(encoding="utf-8")
            cand_txt = cf.read_text(encoding="utf-8")
            p_fname = cf.name
        res = decide_comparison(
            args.a,
            args.b,
            direction=args.direction,
            alpha=args.alpha,
            tried=args.tried,
            paired=bool(args.paired),
            min_margin=args.min_margin,
            queries=args.queries,
            use_evalue=bool(args.evalue),
            prior_sigma=args.prior_sigma,
            multiplicity_method=args.method,
            parsimony=bool(args.parsimony),
            base_text=base_txt,
            cand_text=cand_txt,
            parsimony_filename=p_fname,
            tie_epsilon=args.tie_epsilon,
            bloat_penalty_per_100=args.bloat_penalty,
        )
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
