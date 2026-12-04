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

import itertools
import math
import statistics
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

    if na == 0 or nb == 0:
        return {"ok": True, "decision": "undecided", "better": None, "reason": "empty group"}
    if na < 2 and nb < 2:
        return {
            "ok": True, "decision": "undecided", "better": None,
            "reason": f"single run per side ({xb[0] - xa[0]:+.4g}) shows no run-to-run spread",
            "a": {"n": na, "mean": xa[0], "sd": None},
            "b": {"n": nb, "mean": xb[0], "sd": None},
        }

    # Check degenerate zero-variance across both arms
    scale_mag = max(max(abs(x) for x in xa + xb), 1e-12)
    zero_spread_a = na < 2 or (max(xa) - min(xa) <= 1e-9 * scale_mag)
    zero_spread_b = nb < 2 or (max(xb) - min(xb) <= 1e-9 * scale_mag)
    if zero_spread_a and zero_spread_b:
        return {
            "ok": True, "decision": "undecided", "better": None,
            "reason": "zero run-to-run spread on both sides (check seed propagation or tied discrete scores)",
            "a": {"n": na, "mean": statistics.fmean(xa), "sd": 0.0},
            "b": {"n": nb, "mean": statistics.fmean(xb), "sd": 0.0},
        }

    corr = seed_variance_share(xa, xb) if (na == nb and na >= 2) else None
    st = compare_stats(
        xa, xb,
        direction=direction,
        alpha=alpha,
        tried=tried,
        paired=paired,
        robust_scale=robust_scale,
        min_margin=min_margin,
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

    return {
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
