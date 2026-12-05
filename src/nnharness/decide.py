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
import sqlite3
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
    return min(1.0, max(0.0, (1.0 - (2.0 / math.pi * (th + a) if odd else a)) / 2.0))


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


def _nct_power(ncp: float, df: int, t_crit: float, two_sided: bool = True) -> float:
    """Exact power P(|T_{df, ncp}| > t_crit) (or one-sided P(T_{df, ncp} > t_crit)) via 32-pt Gauss-Legendre on chi_df."""
    m = max(1.0, float(df))
    sqrt_m = math.sqrt(m)
    mode = math.sqrt(max(0.0, m - 1.0))
    lo = max(1e-12, mode - 8.5)
    hi = max(mode + 9.5, 10.0)
    half = 0.5 * (hi - lo)
    mid = 0.5 * (hi + lo)
    log_norm = ((m / 2.0) - 1.0) * math.log(2.0) + math.lgamma(m / 2.0)
    c_pos = t_crit / sqrt_m
    c_neg = -c_pos
    nd = statistics.NormalDist()

    total = 0.0
    for u, w in _GL32_PAIRS:
        s = mid + half * u
        if s <= 0.0:
            continue
        log_pdf = (m - 1.0) * math.log(s) - 0.5 * s * s - log_norm
        if log_pdf < -700.0:
            continue
        pdf = math.exp(log_pdf)
        p_upper = 1.0 - nd.cdf(c_pos * s - ncp)
        p_lower = nd.cdf(c_neg * s - ncp) if two_sided else 0.0
        total += w * half * pdf * (p_upper + p_lower)
    return min(1.0, max(0.0, total))


def _solve_nct_ncp(df: int, alpha: float, power: float, two_sided: bool = True) -> float:
    """Solve for non-centrality parameter lambda >= 0 achieving exact target power under T_{df, lambda}."""
    a = min(max(float(alpha), 1e-12), 0.999999)
    pw = min(max(float(power), 1e-6), 0.999999)
    p_tail = (a / 2.0) if two_sided else a
    t_crit = t_quant(p_tail, max(1, int(df)))
    if pw <= a:
        return 0.0
    lo = 0.0
    hi = max(1.0, t_crit + statistics.NormalDist().inv_cdf(pw))
    while _nct_power(hi, df, t_crit, two_sided=two_sided) < pw and hi < 1e6:
        hi *= 2.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if _nct_power(mid, df, t_crit, two_sided=two_sided) < pw:
            lo = mid
        else:
            hi = mid
    return hi


def required_n(
    sd: float,
    target_mde: float,
    *,
    alpha: float = 0.05,
    power: float = 0.80,
    paired: bool = False,
    two_sided: bool = True,
    max_n: int = 10000,
) -> Optional[int]:
    """Compute exact minimum per-arm seed count n >= 2 via exact non-central t power iteration."""
    s = float(sd)
    eff = abs(float(target_mde))
    if not (math.isfinite(s) and math.isfinite(eff)) or s <= 0.0 or eff <= 0.0:
        return None
    if not (0.0 < float(alpha) < 1.0) or not (0.0 < float(power) < 1.0):
        raise ValueError("alpha and power must lie in (0, 1)")
    p_tail = (float(alpha) / 2.0) if two_sided else float(alpha)

    def _achieves(n: int) -> bool:
        df = (n - 1) if paired else (2 * n - 2)
        se = s * (math.sqrt(1.0 / n) if paired else math.sqrt(2.0 / n))
        ncp = eff / se
        t_crit = t_quant(p_tail, df)
        return _nct_power(ncp, df, t_crit, two_sided=two_sided) >= float(power)

    if _achieves(2):
        return 2
    lo = 2
    hi = 4
    while hi < max_n and not _achieves(hi):
        lo = hi
        hi = min(max_n, hi * 2)
    if not _achieves(hi):
        return max_n
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if _achieves(mid):
            hi = mid
        else:
            lo = mid
    return hi


def mde_power(
    sd: float,
    n_seeds: int,
    alpha: float = 0.05,
    power: float = 0.80,
    paired: bool = False,
    two_sided: bool = True,
) -> Dict[str, Any]:
    """Compute exact small-n Minimum Detectable Effect (MDE) via non-central Student-t power."""
    n = max(2, int(n_seeds))
    z = statistics.NormalDist()
    za = z.inv_cdf(1.0 - (alpha / 2.0 if two_sided else alpha))
    zb = z.inv_cdf(power)
    df = (n - 1) if paired else (2 * n - 2)
    factor = math.sqrt(1.0 / n) if paired else math.sqrt(2.0 / n)
    if sd > 0.0 and math.isfinite(sd):
        ncp = _solve_nct_ncp(df, alpha, power, two_sided=two_sided)
        mde = ncp * sd * factor
        z_mde = (za + zb) * sd * factor
    else:
        mde = 0.0
        z_mde = 0.0
    return {
        "n_seeds": n,
        "df": df,
        "sd": round(sd, 6),
        "alpha": alpha,
        "power": power,
        "paired": paired,
        "method": "exact_noncentral_t",
        "mde": round(mde, 6),
        "mde_in_sd": round(mde / sd, 3) if sd > 0 else None,
        "z_approx_mde": round(z_mde, 6),
    }


def optimal_seed_panel(
    pilot_var: float,
    seed_corr: float,
    target_mde: float,
    alpha: float = 0.05,
    power: float = 0.80,
    *,
    two_sided: bool = True,
) -> Dict[str, Any]:
    """Recommend paired vs. unpaired seed panel size using exact small-n non-central t power."""
    pv = float(pilot_var)
    rho = float(seed_corr)
    mde = abs(float(target_mde))
    if not (math.isfinite(pv) and pv > 0.0):
        raise ValueError("pilot_var must be finite and > 0")
    if not (math.isfinite(rho) and -1.0 < rho < 1.0):
        raise ValueError("seed_corr must lie strictly in (-1, 1)")
    if not (math.isfinite(mde) and mde > 0.0):
        raise ValueError("target_mde must be finite and > 0")

    sd_single = math.sqrt(pv)
    sd_paired_diff = math.sqrt(max(1e-18, 2.0 * pv * (1.0 - rho)))
    n_unpaired = required_n(sd_single, mde, alpha=alpha, power=power, paired=False, two_sided=two_sided)
    n_paired = required_n(sd_paired_diff, mde, alpha=alpha, power=power, paired=True, two_sided=two_sided)
    use_paired = bool(n_paired is not None and (n_unpaired is None or n_paired <= n_unpaired))
    rec_n = n_paired if use_paired else n_unpaired
    rec_df = (rec_n - 1) if (use_paired and rec_n) else ((2 * rec_n - 2) if rec_n else 1)
    p_tail = (float(alpha) / 2.0) if two_sided else float(alpha)
    achieved = 0.0
    if rec_n:
        rec_se = (sd_paired_diff / math.sqrt(rec_n)) if use_paired else (sd_single * math.sqrt(2.0 / rec_n))
        achieved = _nct_power(mde / rec_se, rec_df, t_quant(p_tail, rec_df), two_sided=two_sided)
    return {
        "ok": True,
        "recommended_design": "paired" if use_paired else "unpaired",
        "recommended_n": rec_n,
        "n_paired": n_paired,
        "n_unpaired": n_unpaired,
        "seed_savings": (int(n_unpaired) - int(n_paired)) if (n_unpaired and n_paired) else 0,
        "pilot_sd": round(sd_single, 6),
        "effective_paired_sd": round(sd_paired_diff, 6),
        "seed_corr": round(rho, 4),
        "target_mde": round(mde, 6),
        "alpha": float(alpha),
        "target_power": float(power),
        "achieved_power": round(achieved, 4),
    }


def tost_equivalence(
    a: Sequence[float],
    b: Sequence[float],
    rope: float,
    *,
    alpha: float = 0.05,
    paired: bool = True,
    direction: str = "maximize",
) -> Dict[str, Any]:
    """Exact Student-t Two One-Sided Tests (TOST / ROPE) for equivalence and non-inferiority.

    Tests H0_lower: signed_gain <= -rope  and  H0_upper: signed_gain >= +rope.
    `non_inferior=True` iff `p_lower < alpha`; `equivalent=True` iff `max(p_lower, p_upper) < alpha`.
    """
    xa = _check_finite(a, "a")
    xb = _check_finite(b, "b")
    na, nb = len(xa), len(xb)
    if na == 0 or nb == 0:
        raise ValueError("a and b must be non-empty")
    if direction not in ("maximize", "minimize"):
        raise ValueError("direction must be 'maximize' or 'minimize'")
    delta = float(rope)
    if not math.isfinite(delta) or delta <= 0.0:
        raise ValueError("rope must be finite and > 0")
    a_lvl = float(alpha)
    if not (0.0 < a_lvl < 0.5):
        raise ValueError("alpha must lie strictly in (0, 0.5)")

    sign = 1.0 if direction == "maximize" else -1.0
    scale_mag = max(max(abs(x) for x in xa + xb), 1e-12)
    xa_s = [x / scale_mag for x in xa]
    xb_s = [x / scale_mag for x in xb]
    use_paired = bool(paired and na == nb and na >= 2)

    if use_paired:
        diffs_s = [sign * (y - x) for x, y in zip(xa_s, xb_s)]
        gain_s = statistics.fmean(diffs_s)
        var_s = statistics.variance(diffs_s)
        se_s = math.sqrt(var_s / float(na))
        df = na - 1
    else:
        gain_s = sign * (statistics.fmean(xb_s) - statistics.fmean(xa_s))
        va_s = statistics.variance(xa_s) if na > 1 else None
        vb_s = statistics.variance(xb_s) if nb > 1 else None
        if va_s is None and vb_s is None:
            se_s = 0.0
            df = 0
        elif va_s is None or vb_s is None:
            v_use = va_s if va_s is not None else (vb_s if vb_s is not None else 0.0)
            se_s = math.sqrt(float(v_use) / float(na) + float(v_use) / float(nb))
            df = max(na, nb) - 1
        else:
            wa, wb = va_s / float(na), vb_s / float(nb)
            se_s = math.sqrt(wa + wb)
            w_max = max(wa, wb)
            if w_max > 0.0:
                ua, ub = wa / w_max, wb / w_max
                df = max(1, int((ua + ub) ** 2 / (ua ** 2 / (na - 1) + ub ** 2 / (nb - 1)) + 1e-9))
            else:
                df = na + nb - 2

    signed_gain = gain_s * scale_mag
    se = se_s * scale_mag
    if se_s <= 1e-12 or df < 1:
        p_lower = 0.0 if signed_gain > -delta else 1.0
        p_upper = 0.0 if signed_gain < delta else 1.0
        ci_90 = [round(signed_gain, 8), round(signed_gain, 8)]
    else:
        t_lower = (signed_gain + delta) / se
        t_upper = (delta - signed_gain) / se
        p_lower = t_tail(t_lower, df)
        p_upper = t_tail(t_upper, df)
        half_90 = t_quant(a_lvl, df) * se
        ci_90 = [round(signed_gain - half_90, 8), round(signed_gain + half_90, 8)]

    p_tost = max(p_lower, p_upper)
    non_inferior = bool(p_lower < a_lvl)
    equivalent = bool(p_tost < a_lvl)
    return {
        "ok": True,
        "equivalent": equivalent,
        "non_inferior": non_inferior,
        "p_lower": float(f"{p_lower:.6g}"),
        "p_upper": float(f"{p_upper:.6g}"),
        "p_tost": float(f"{p_tost:.6g}"),
        "ci_90": ci_90,
        "rope": delta,
        "signed_gain": round(signed_gain, 8),
        "se": round(se, 8),
        "df": df,
        "alpha": a_lvl,
        "paired": use_paired,
        "direction": direction,
    }


def non_inferiority_test(
    a: Sequence[float],
    b: Sequence[float],
    margin: float,
    *,
    alpha: float = 0.05,
    paired: bool = True,
    direction: str = "maximize",
) -> Dict[str, Any]:
    """One-sided Student-t non-inferiority test (H0: signed_gain <= -margin vs H1: signed_gain > -margin)."""
    res = tost_equivalence(a, b, rope=margin, alpha=alpha, paired=paired, direction=direction)
    res["margin"] = float(margin)
    res["p_value"] = res["p_lower"]
    return res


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
    out: List[float] = []
    for x in xs:
        if isinstance(x, bool):
            raise ValueError(f"{label} must contain real numbers, not bool ({x!r})")
        fx = float(x)
        if not math.isfinite(fx):
            raise ValueError(f"{label} must contain only finite numbers (got NaN/Inf)")
        out.append(fx)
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
        if not tot:
            return 1.0, 1.0
        mx = max(tot)
        seen_cut = seen * (1.0 - 1e-9)
        mx_cut = mx * (1.0 - 1e-9)
        n_tot = float(len(tot))
        return (
            sum(1 for t in tot if t >= seen_cut) / n_tot,
            sum(1 for t in tot if t >= mx_cut) / n_tot,
        )

    # Dimensionless rescaling prevents float overflow on extreme magnitudes (e.g. 1e150+)
    xa_s = [x / scale_mag for x in xa]
    xb_s = [x / scale_mag for x in xb]

    diffs: Optional[List[float]] = None
    if use_paired:
        diffs = [y - x for x, y in zip(xa, xb)]
        diffs_s = [y - x for x, y in zip(xa_s, xb_s)]
        diff_s = statistics.fmean(diffs_s)
        diff = diff_s * scale_mag
        sd_s = effective_sd(diffs_s, robust=True) if robust_scale else statistics.stdev(diffs_s)
        var_s = sd_s * sd_s
        df = na - 1
        se_s = sd_s / math.sqrt(float(na))
        se = se_s * scale_mag
        how_kind = "paired"
        if na <= 16:
            # Sign-flip symmetry halves enumeration (2^(na-1)) and avoids per-bit Python loops -> <5ms at n=16
            sums = [diffs_s[0]]
            for dx in diffs_s[1:]:
                sums = [s + dx for s in sums] + [s - dx for s in sums]
            exact_p, exact_floor = _shares([abs(s) for s in sums], abs(sum(diffs_s)))
        else:
            exact_p, exact_floor = None, None
    else:
        diff_s = statistics.fmean(xb_s) - statistics.fmean(xa_s)
        diff = diff_s * scale_mag
        va_opt = ((effective_sd(xa_s, robust=True) ** 2) if robust_scale else statistics.variance(xa_s)) if na > 1 else None
        vb_opt = ((effective_sd(xb_s, robust=True) ** 2) if robust_scale else statistics.variance(xb_s)) if nb > 1 else None
        if va_opt is None or vb_opt is None:
            v_single = va_opt if va_opt is not None else (vb_opt if vb_opt is not None else 0.0)
            va_val: float = v_single
            vb_val: float = v_single
            df = max(na, nb) - 1
            how_kind = "single_vs_group"
        else:
            va_val = va_opt
            vb_val = vb_opt
            wa, wb = va_val / float(na), vb_val / float(nb)
            w_max = max(wa, wb)
            if w_max > 0.0:
                ua, ub = wa / w_max, wb / w_max
                df = max(1, int((ua + ub) ** 2 / (ua ** 2 / (na - 1) + ub ** 2 / (nb - 1)) + 1e-9))
            else:
                df = na + nb - 2
            how_kind = "welch"
        se_s = math.sqrt(va_val / float(na) + vb_val / float(nb))
        se = se_s * scale_mag
        var_s = va_val + vb_val
        comb_count = math.comb(na + nb, na)
        if comb_count <= 50000:
            total_s = sum(xa_s) + sum(xb_s)
            exact_p, exact_floor = _shares(
                [abs((total_s - s) / float(nb) - s / float(na)) for s in map(sum, itertools.combinations(xa_s + xb_s, na))],
                abs(diff_s),
            )
        else:
            exact_p, exact_floor = None, None

    var = (var_s * (scale_mag * scale_mag)) if scale_mag < 1e150 else float("inf")
    pooled_sd = (math.sqrt(var_s / (1.0 if use_paired else 2.0)) * scale_mag) if var_s > 0.0 else 0.0

    same = se_s <= 1e-9
    if same:
        se = 0.0
        half = 0.0
        p = max(math.ldexp(2.0, -na), 1e-15) if abs(diff_s) > 1e-9 else 1.0
    else:
        p = max(2.0 * t_tail(abs(diff_s) / se_s, df), 1e-15)
        half = t_quant(eff_alpha / 2.0, df) * se

    signed_gain = sign * diff
    margin = max(half, float(min_margin))
    beats_stat = (p < eff_alpha) and (abs(diff) >= float(min_margin))
    better = None if not beats_stat else ("b" if signed_gain > 0 else "a")

    eff_target = abs(diff if effect is None else float(effect))
    eff_target_s = eff_target / scale_mag
    sd_for_n = math.sqrt(var_s) if use_paired else math.sqrt(var_s / 2.0)
    seeds_needed = (
        required_n(sd_for_n, eff_target_s, alpha=eff_alpha, power=0.80, paired=use_paired, two_sided=True)
        if (eff_target_s > 0.0 and se_s > 0.0 and sd_for_n > 0.0)
        else None
    )

    return {
        "diff": diff,
        "signed_gain": signed_gain,
        "se": se,
        "df": df,
        "var": var,
        "pooled_sd": pooled_sd,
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
    batch_k: int = 1,
    use_evalue: bool = False,
    prior_sigma: Optional[float] = None,
    multiplicity_method: str = "holm",
    parsimony: bool = False,
    base_text: Optional[str] = None,
    cand_text: Optional[str] = None,
    parsimony_filename: str = "target.py",
    tie_epsilon: Optional[float] = None,
    bloat_penalty_per_100: Optional[float] = None,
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
    bk = int(batch_k)
    if bk < 1:
        raise ValueError("batch_k must be >= 1")
    eff_k = max(int(tried), int(queries)) if (queries is not None and int(queries) > 1) else int(tried)
    total_k = eff_k * bk
    adj_info: Optional[Dict[str, Any]] = None
    eff_alpha_for_stats = float(alpha)
    eff_tried_for_stats = total_k
    if (queries is not None and int(queries) >= 1) or bk > 1:
        adj_info = adjusted_keep_margin(float(min_margin), total_k, alpha=alpha, method=multiplicity_method)
        adj_info["batch_k"] = bk
        # Apply multiplicity ONCE via method-specific effective_alpha (no double penalty on min_margin + tried!)
        eff_alpha_for_stats = float(adj_info["effective_alpha"])
        eff_tried_for_stats = 1
    st = compare_stats(
        xa, xb,
        direction=direction,
        alpha=eff_alpha_for_stats,
        tried=eff_tried_for_stats,
        paired=paired,
        robust_scale=robust_scale,
        min_margin=float(min_margin),
        effect=effect,
        stage=stage,
        total_stages=total_stages,
    )
    use_paired = st["use_paired"]
    diff = st["diff"]
    signed_gain = st["signed_gain"]
    se = st["se"]
    df = st["df"]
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

    pooled_sd = float(st.get("pooled_sd", 0.0))
    mde_info = mde_power(pooled_sd, min(na, nb), alpha=eff_alpha, paired=use_paired)

    def _safe_sd(vals: List[float]) -> Optional[float]:
        if len(vals) <= 1:
            return None
        sm = max(max(abs(v) for v in vals), 1e-12)
        return round(statistics.stdev([v / sm for v in vals]) * sm, 8)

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
        "a": {"n": na, "mean": round(statistics.fmean(xa), 8), "sd": _safe_sd(xa)},
        "b": {"n": nb, "mean": round(statistics.fmean(xb), 8), "sd": _safe_sd(xb)},
    }
    if adj_info is not None:
        out["multiplicity_adjustment"] = adj_info
    if use_evalue:
        # Sequential t-LR e-value is anytime-valid for one hypothesis stream, and scales its
        # threshold by campaign multiplicity when M > 1 distinct hypotheses/proposals are tested.
        m_tests = max(1, int(total_k))
        ev = e_value_test(xa, xb, direction=direction, alpha=alpha, prior_sigma=prior_sigma)
        if m_tests > 1:
            eff_alpha_e = (
                min(float(alpha), float(eff_alpha_for_stats))
                if adj_info is not None
                else max(1e-12, float(alpha) / float(m_tests))
            )
            eff_thresh_e = 1.0 / max(1e-12, eff_alpha_e)
            ev["effective_alpha"] = float(f"{eff_alpha_e:.6g}")
            ev["multiplicity_m"] = m_tests
            ev["effective_threshold"] = round(eff_thresh_e, 6)
            ev["threshold"] = round(eff_thresh_e, 6)
            ev["reject_null"] = bool(float(ev["e_value"]) >= eff_thresh_e)
        else:
            ev["effective_alpha"] = float(alpha)
            ev["multiplicity_m"] = 1
            ev["effective_threshold"] = ev["threshold"]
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
    if direction not in ("maximize", "minimize"):
        raise ValueError("direction must be 'maximize' or 'minimize'")
    if isinstance(base_mean, bool) or not math.isfinite(float(base_mean)):
        raise ValueError(f"base_mean must be a finite number (got {base_mean!r})")
    if isinstance(pooled_ss, bool) or not math.isfinite(float(pooled_ss)) or float(pooled_ss) < 0.0:
        raise ValueError(f"pooled_ss must be finite and >= 0 (got {pooled_ss!r})")
    if isinstance(min_margin, bool) or not math.isfinite(float(min_margin)) or float(min_margin) < 0.0:
        raise ValueError(f"min_margin must be finite and >= 0 (got {min_margin!r})")
    xs = _check_finite(cand_scores, "cand_scores")
    if not xs:
        raise ValueError("cand_scores must be non-empty")
    n = len(xs)
    cand_mean = statistics.fmean(xs)
    sign = 1.0 if direction == "maximize" else -1.0
    delta = sign * (cand_mean - float(base_mean))
    own_var = (effective_sd(xs, robust=robust_scale) ** 2) if n > 1 else 0.0
    df = int(pooled_df) + max(0, n - 1)
    ss = float(pooled_ss) + own_var * max(0, n - 1)
    sd = math.sqrt(ss / df) if df > 0 else 0.0
    se = sd * math.sqrt(1.0 / max(1, int(n_base)) + 1.0 / max(1, n))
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
    m_tests: int = 1,
) -> Dict[str, Any]:
    """Scale-invariant sequential one-sided t-likelihood-ratio e-value test (`H0: mu <= 0` vs `H1: mu > 0`).

    Implements the exact right-Haar maximal-invariant t-test likelihood ratio (Perez-Ortiz et al.,
    Annals of Statistics 2024) mixed over a fixed data-independent grid of one-sided half-normal
    standardized effect priors `delta = mu / sigma ~ N_+(0, tau_0^2)` via 32-point Gauss-Legendre
    quadrature. Satisfies exact supermartingale property `E_H0[E_tau] <= 1` for every stopping time
    `tau` and unknown `sigma > 0`, with multiplicity threshold scaling `m_tests / alpha` when `m_tests > 1`.
    """
    if direction not in ("maximize", "minimize"):
        raise ValueError("direction must be 'maximize' or 'minimize'")
    if not (0.0 < float(alpha) < 1.0):
        raise ValueError("alpha must lie in (0, 1)")
    m_mult = max(1, int(m_tests))
    if prior_sigma is not None:
        ps = float(prior_sigma)
        if not math.isfinite(ps) or ps <= 0.0:
            raise ValueError("prior_sigma must be a finite positive number")
    xa = _check_finite(base_vals, "base_vals")
    xb = _check_finite(cand_vals, "cand_vals")
    na, nb = len(xa), len(xb)
    eff_alpha = max(1e-12, float(alpha) / float(m_mult))
    threshold = 1.0 / eff_alpha
    if na == 0 or nb == 0:
        return {
            "ok": False,
            "e_value": 1.0,
            "log_e": 0.0,
            "threshold": round(threshold, 6),
            "alpha": float(alpha),
            "effective_alpha": float(f"{eff_alpha:.6g}"),
            "multiplicity_m": m_mult,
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
        va_opt2: Optional[float] = statistics.variance(xa) if na > 1 else None
        vb_opt2: Optional[float] = statistics.variance(xb) if nb > 1 else None
        if va_opt2 is not None or vb_opt2 is not None:
            if va_opt2 is None or vb_opt2 is None:
                v_s2 = va_opt2 if va_opt2 is not None else (vb_opt2 if vb_opt2 is not None else 0.0)
                va_u = v_s2
                vb_u = v_s2
                df = max(na, nb) - 1
            else:
                va_u = va_opt2
                vb_u = vb_opt2
                wa, wb = va_u / na, vb_u / nb
                df = (
                    max(1, int((wa + wb) ** 2 / (wa ** 2 / (na - 1) + wb ** 2 / (nb - 1)) + 1e-9))
                    if (wa + wb) > 0 else (na + nb - 2)
                )
            se_u_sq = va_u / na + vb_u / nb
            if se_u_sq > (1e-12 * scale_mag) ** 2:
                se = math.sqrt(se_u_sq + var_floor)
                sigma_hat = se * math.sqrt(n_eff)

    tau_used: Optional[float] = None
    if sigma_hat > 0.0 and df >= 1:
        t_stat = mean_gain / se
        r = t_stat / math.sqrt(t_stat * t_stat + float(df))
        # Strictly data-independent prior scale(s) preserve exact right-Haar anytime-validity under optional stopping.
        # Avoid peeking at sample `sigma_hat` even when `prior_sigma` is supplied (convex mixture of fixed tau_0 values).
        def _log_e_for_tau(tau_val: float) -> float:
            w2 = max(1e-9, n_eff * tau_val * tau_val)
            gamma2 = w2 / (1.0 + w2)
            gamma = math.sqrt(gamma2)
            one_minus = max(1e-300, 1.0 - gamma2 * r * r)
            c_val = (gamma * r) / math.sqrt(one_minus)
            return (
                math.log(2.0)
                - 0.5 * math.log(1.0 + w2)
                - 0.5 * (float(df) + 1.0) * math.log(one_minus)
                + _log_chi_expected_phi(c_val, float(df) + 1.0)
            )

        # Fixed data-independent 4-point scale mixture (exact convex combination of valid right-Haar e-values)
        # preserves exact E_H0[E_tau] <= 1 while avoiding artificial ceiling on high-SNR small-n effects.
        tau_used = float(prior_sigma) if prior_sigma is not None else sigma_hat
        grid_logs = [_log_e_for_tau(tv) for tv in (0.5, 1.0, 2.0, 5.0)]
        mx_l = max(grid_logs)
        log_e = mx_l + math.log(sum(math.exp(lv - mx_l) for lv in grid_logs) / float(len(grid_logs)))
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
            "effective_alpha": float(f"{eff_alpha:.6g}"),
            "multiplicity_m": m_mult,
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
        "effective_alpha": float(f"{eff_alpha:.6g}"),
        "multiplicity_m": m_mult,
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


def holm_stepdown(pvals: Sequence[float], alpha: float = 0.05) -> Dict[str, Any]:
    """True Holm-Bonferroni step-down FWER procedure (strictly more powerful than Bonferroni)."""
    a = float(alpha)
    if not (0.0 < a < 1.0):
        raise ValueError("alpha must lie in (0, 1)")
    ps = _check_finite(pvals, "pvals")
    m = len(ps)
    if m == 0:
        return {"method": "holm", "alpha": a, "m": 0, "rejected": [], "adjusted_p": [], "n_rejected": 0, "rejected_indices": []}
    for pv in ps:
        if pv < 0.0 or pv > 1.0:
            raise ValueError(f"p-values must lie in [0, 1], got {pv!r}")

    order = sorted(range(m), key=lambda i: ps[i])
    adj = [1.0] * m
    running_max = 0.0
    for rank, orig_idx in enumerate(order):
        scaled = (m - rank) * ps[orig_idx]
        running_max = max(running_max, scaled)
        adj[orig_idx] = min(1.0, running_max)

    rejected = [False] * m
    for rank, orig_idx in enumerate(order):
        if ps[orig_idx] <= a / float(m - rank):
            rejected[orig_idx] = True
        else:
            break
    rej_ids = [i for i, r in enumerate(rejected) if r]
    return {
        "method": "holm",
        "alpha": a,
        "m": m,
        "rejected": rejected,
        "adjusted_p": [float(f"{x:.6g}") for x in adj],
        "n_rejected": len(rej_ids),
        "rejected_indices": rej_ids,
    }


def bh_fdr(pvals: Sequence[float], alpha: float = 0.05) -> Dict[str, Any]:
    """True Benjamini-Hochberg step-up FDR control procedure."""
    a = float(alpha)
    if not (0.0 < a < 1.0):
        raise ValueError("alpha must lie in (0, 1)")
    ps = _check_finite(pvals, "pvals")
    m = len(ps)
    if m == 0:
        return {"method": "bh", "alpha": a, "m": 0, "rejected": [], "adjusted_p": [], "n_rejected": 0, "rejected_indices": []}
    for pv in ps:
        if pv < 0.0 or pv > 1.0:
            raise ValueError(f"p-values must lie in [0, 1], got {pv!r}")

    order = sorted(range(m), key=lambda i: ps[i])
    adj = [1.0] * m
    running_min = 1.0
    for rank_rev in range(m - 1, -1, -1):
        orig_idx = order[rank_rev]
        scaled = (float(m) / float(rank_rev + 1)) * ps[orig_idx]
        running_min = min(running_min, scaled)
        adj[orig_idx] = min(1.0, running_min)

    max_k = 0
    for rank, orig_idx in enumerate(order, start=1):
        if ps[orig_idx] <= (float(rank) / float(m)) * a:
            max_k = rank
    rejected = [False] * m
    for rank in range(max_k):
        rejected[order[rank]] = True
    rej_ids = [i for i, r in enumerate(rejected) if r]
    return {
        "method": "bh",
        "alpha": a,
        "m": m,
        "rejected": rejected,
        "adjusted_p": [float(f"{x:.6g}") for x in adj],
        "n_rejected": len(rej_ids),
        "rejected_indices": rej_ids,
    }


def ebh_fdr(evalues: Sequence[float], alpha: float = 0.05) -> Dict[str, Any]:
    """Wang & Ramdas e-BH procedure: anytime-valid FDR control at level `alpha` under arbitrary dependence."""
    a = float(alpha)
    if not (0.0 < a < 1.0):
        raise ValueError("alpha must lie in (0, 1)")
    es = _check_finite(evalues, "evalues")
    m = len(es)
    if m == 0:
        return {
            "method": "ebh",
            "alpha": a,
            "m": 0,
            "rejected": [],
            "n_rejected": 0,
            "rejected_indices": [],
            "effective_threshold": float("inf"),
            "anytime_valid": True,
        }
    for ev in es:
        if ev < 0.0:
            raise ValueError(f"e-values must be >= 0, got {ev!r}")

    order = sorted(range(m), key=lambda i: es[i], reverse=True)
    max_k = 0
    for rank, orig_idx in enumerate(order, start=1):
        if es[orig_idx] >= float(m) / (a * float(rank)):
            max_k = rank
    rejected = [False] * m
    for rank in range(max_k):
        rejected[order[rank]] = True
    rej_ids = [i for i, r in enumerate(rejected) if r]
    eff_thresh = float(m) / (a * float(max_k)) if max_k > 0 else float(m) / a
    return {
        "method": "ebh",
        "alpha": a,
        "m": m,
        "rejected": rejected,
        "n_rejected": len(rej_ids),
        "rejected_indices": rej_ids,
        "effective_threshold": round(eff_thresh, 6),
        "anytime_valid": True,
    }


class CampaignAlphaLedger:
    """Persistent campaign-wide multiplicity ledger (`experiments/val_budget.json`).

    Tracks every candidate hypothesis (with optional `batch_k` proposal-batch size for winner's-curse
    accounting) and evaluates campaign-wide discoveries via true step-down Holm, BH, or anytime-valid e-BH.
    """

    SCHEMA = "nnharness.val_budget/v1"

    def __init__(
        self,
        path: Optional[Path] = None,
        *,
        alpha: float = 0.05,
        method: str = "ebh",
    ) -> None:
        a = float(alpha)
        if not (0.0 < a < 1.0):
            raise ValueError("alpha must lie in (0, 1)")
        m = str(method or "ebh").strip().lower()
        if m not in ("holm", "bh", "ebh"):
            raise ValueError(f"unsupported ledger method: {method!r} (expected holm|bh|ebh)")
        self.path: Optional[Path] = Path(path) if path is not None else None
        self.alpha: float = a
        self.method: str = m
        self.entries: List[Dict[str, Any]] = []

    def total_queries(self) -> int:
        return sum(max(1, int(e.get("batch_k", 1))) for e in self.entries)

    def record(
        self,
        candidate_id: str,
        *,
        p_value: Optional[float] = None,
        e_value: Optional[float] = None,
        batch_k: int = 1,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        cid = str(candidate_id or "").strip()
        if not cid:
            raise ValueError("candidate_id must be non-empty")
        bk = int(batch_k)
        if bk < 1:
            raise ValueError("batch_k must be >= 1")
        pv: Optional[float] = None
        if p_value is not None:
            if isinstance(p_value, bool) or not math.isfinite(float(p_value)) or not (0.0 <= float(p_value) <= 1.0):
                raise ValueError(f"p_value must lie in [0, 1], got {p_value!r}")
            pv = float(p_value)
        ev: Optional[float] = None
        if e_value is not None:
            if isinstance(e_value, bool) or not math.isfinite(float(e_value)) or float(e_value) < 0.0:
                raise ValueError(f"e_value must be finite and >= 0, got {e_value!r}")
            ev = float(e_value)
        row: Dict[str, Any] = {
            "candidate_id": cid,
            "p_value": pv,
            "e_value": ev,
            "batch_k": bk,
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "metadata": dict(metadata) if isinstance(metadata, dict) else {},
        }
        self.entries.append(row)
        return row

    def evaluate(self, method: Optional[str] = None) -> Dict[str, Any]:
        m = str(method or self.method).strip().lower()
        if m not in ("holm", "bh", "ebh"):
            raise ValueError(f"unsupported ledger method: {m!r}")
        if not self.entries:
            return {
                "schema": self.SCHEMA,
                "method": m,
                "alpha": self.alpha,
                "total_entries": 0,
                "total_queries": 0,
                "accepted_ids": [],
                "result": ebh_fdr([], self.alpha) if m == "ebh" else (bh_fdr([], self.alpha) if m == "bh" else holm_stepdown([], self.alpha)),
            }

        # Expand proposal-batch winner's curse: each candidate picked from batch_k proposals competes against
        # (batch_k - 1) unpromoted null siblings (p=1.0 / e=0.0) so campaign-wide error control holds strictly.
        entry_indices: List[int] = []
        if m == "ebh":
            es: List[float] = []
            for idx, row in enumerate(self.entries):
                ev = row.get("e_value")
                if ev is None:
                    pv = row.get("p_value")
                    # Calibrated p-to-e fallback (Vovk-Wang kappa=0.5: e = 0.5 * p^-0.5) when only p_value stored
                    ev = (0.5 * (max(float(pv), 1e-300) ** -0.5)) if pv is not None else 0.0
                es.append(float(ev))
                entry_indices.append(idx)
                for _ in range(max(0, int(row.get("batch_k", 1)) - 1)):
                    es.append(0.0)
                    entry_indices.append(-1)
            res = ebh_fdr(es, alpha=self.alpha)
        else:
            ps: List[float] = []
            for idx, row in enumerate(self.entries):
                pv = row.get("p_value")
                if pv is None:
                    ev = row.get("e_value")
                    pv = min(1.0, 1.0 / float(ev)) if (ev is not None and float(ev) > 0.0) else 1.0
                ps.append(float(pv))
                entry_indices.append(idx)
                for _ in range(max(0, int(row.get("batch_k", 1)) - 1)):
                    ps.append(1.0)
                    entry_indices.append(-1)
            res = bh_fdr(ps, alpha=self.alpha) if m == "bh" else holm_stepdown(ps, alpha=self.alpha)

        accepted_ids = [
            self.entries[entry_indices[pos]]["candidate_id"]
            for pos, rej in enumerate(res["rejected"])
            if rej and entry_indices[pos] >= 0
        ]
        return {
            "schema": self.SCHEMA,
            "method": m,
            "alpha": self.alpha,
            "total_entries": len(self.entries),
            "total_queries": self.total_queries(),
            "accepted_ids": accepted_ids,
            "result": res,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": self.SCHEMA,
            "alpha": self.alpha,
            "method": self.method,
            "total_queries": self.total_queries(),
            "entries": [dict(e) for e in self.entries],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any], *, path: Optional[Path] = None) -> "CampaignAlphaLedger":
        obj = cls(
            path=path,
            alpha=float(data.get("alpha", 0.05)),
            method=str(data.get("method", "ebh")),
        )
        raw_entries = data.get("entries")
        if isinstance(raw_entries, list):
            for e in raw_entries:
                if isinstance(e, dict) and e.get("candidate_id"):
                    obj.entries.append(dict(e))
        return obj

    def save(self, path: Optional[Path] = None) -> Path:
        dst = Path(path) if path is not None else (self.path or Path("experiments") / "val_budget.json")
        self.path = dst
        from ._common import atomic_write_json

        atomic_write_json(dst, self.to_dict())
        return dst

    @classmethod
    def load(cls, path: Path, *, alpha: float = 0.05, method: str = "ebh") -> "CampaignAlphaLedger":
        p = Path(path)
        if not p.is_file():
            return cls(path=p, alpha=alpha, method=method)
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                return cls.from_dict(obj, path=p)
        except (OSError, ValueError):
            pass
        return cls(path=p, alpha=alpha, method=method)


def adjusted_keep_margin(
    base_margin: float,
    n_queries: int,
    *,
    alpha: float = 0.05,
    method: str = "holm",
    rank: int = 1,
) -> Dict[str, Any]:
    """Compute multiplicity-adjusted keep margin multiplier (always >= 1.0, monotonically non-decreasing in n_queries)."""
    if not (0.0 < float(alpha) < 1.0):
        raise ValueError("alpha must lie in (0, 1)")
    bm = float(base_margin)
    if not math.isfinite(bm) or bm < 0.0:
        raise ValueError("base_margin must be finite and >= 0")
    k = max(1, int(n_queries))
    r = max(1, min(k, int(rank)))
    m = str(method or "holm").strip().lower()
    if m == "bonferroni":
        eff_alpha = float(alpha) / float(k)
    elif m == "holm":
        # Step-down rank r (defaults to worst-case step 1: alpha / k; later ranks use alpha / (k - r + 1))
        eff_alpha = float(alpha) / float(max(1, k - r + 1))
    elif m in ("bh", "fdr"):
        eff_alpha = float(alpha) / (1.0 + math.log(float(k)))
    elif m in ("evalue", "anytime", "ebh"):
        eff_alpha = float(alpha) / (float(k) * (1.0 + math.log(float(k))))
    else:
        raise ValueError(f"unsupported multiplicity method: {method!r} (expected holm|bonferroni|bh|evalue|ebh)")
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
        "rank": r,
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
    vb_raw = cfg.get("val_budget")
    vb_cfg: Dict[str, Any] = vb_raw if isinstance(vb_raw, dict) else {}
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

    # Scan `.claude/state/sweeps.sqlite` strictly read-only (`?mode=ro`) to close the HPO trial blind spot
    sweep_only_trials = set()
    sweeps_db = root_p / ".claude" / "state" / "sweeps.sqlite"
    if sweeps_db.is_file() and not sweeps_db.is_symlink():
        conn_ro: Optional[sqlite3.Connection] = None
        try:
            conn_ro = sqlite3.connect(sweeps_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
            conn_ro.row_factory = sqlite3.Row
            trows = conn_ro.execute(
                "SELECT sweep_id, trial_number, state, run_id, updated_ts, created_ts "
                "FROM trials WHERE state IN ('complete', 'completed', 'pruned')"
            ).fetchall()
            for tr in trows:
                tts = _parse_ts(tr["updated_ts"]) or _parse_ts(tr["created_ts"])
                if refresh_ts is not None and tts is not None and tts < refresh_ts:
                    continue
                tr_rid = tr["run_id"]
                if isinstance(tr_rid, str) and tr_rid in seen_run_ids:
                    continue
                sweep_only_trials.add((str(tr["sweep_id"]), int(tr["trial_number"])))
        except (sqlite3.Error, OSError):
            pass
        finally:
            if conn_ro is not None:
                try:
                    conn_ro.close()
                except sqlite3.Error:
                    pass

    # Reconcile CampaignAlphaLedger files (`.claude/state/alpha-ledger.json`, `experiments/val_budget.json`, loop ledgers)
    alpha_ledger_only_queries = 0
    alpha_ledger_paths: List[Path] = [
        root_p / ".claude" / "state" / "alpha-ledger.json",
        root_p / "experiments" / "val_budget.json",
    ]
    if loop_root.is_dir():
        alpha_ledger_paths.extend(sorted(loop_root.glob("*/alpha-ledger.json")))
    seen_alpha_keys = set()
    for alp in alpha_ledger_paths:
        if not alp.is_file() or alp.is_symlink():
            continue
        try:
            al_doc = json.loads(alp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(al_doc, dict):
            continue
        al_entries = al_doc.get("entries")
        if not isinstance(al_entries, list):
            continue
        for idx_a, entry in enumerate(al_entries):
            if not isinstance(entry, dict):
                continue
            ets = _parse_ts(entry.get("recorded_at")) or _parse_ts(entry.get("ts"))
            if refresh_ts is not None and ets is not None and ets < refresh_ts:
                continue
            cid = str(entry.get("candidate_id") or "")
            ekey = (str(alp), cid or f"idx:{idx_a}")
            if ekey in seen_alpha_keys:
                continue
            seen_alpha_keys.add(ekey)
            bk_e = max(1, int(entry.get("batch_k", 1)))
            raw_meta = entry.get("metadata")
            meta: Dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            m_rid = str(meta.get("run_id") or "")
            if (cid and cid in seen_run_ids) or (m_rid and m_rid in seen_run_ids):
                # Candidate run already counted in seen_run_ids; still account for unpromoted batch_k - 1 siblings
                alpha_ledger_only_queries += max(0, bk_e - 1)
            else:
                alpha_ledger_only_queries += bk_e

    queries = len(seen_run_ids) + len(ledger_only) + len(sweep_only_trials) + alpha_ledger_only_queries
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
        "sweep_only_queries": len(sweep_only_trials),
        "alpha_ledger_queries": alpha_ledger_only_queries,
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
    ap.add_argument("--proposal-batch", type=int, default=1, dest="batch_k", help="Proposals screened per iteration (winner's-curse factor).")
    ap.add_argument("--evalue", action="store_true", help="Include anytime-valid normal-mixture e-value gate.")
    ap.add_argument("--prior-sigma", type=float, default=None, help="Optional prior SD for e_value_test.")
    ap.add_argument("--method", choices=("holm", "bonferroni", "bh", "evalue", "ebh"), default="holm")
    ap.add_argument("--paired", action="store_true")
    ap.add_argument("--min-margin", type=float, default=0.0)
    ap.add_argument("--parsimony", action="store_true", help="Enable Occam / parsimony ratchet (requires --base-file and --cand-file).")
    ap.add_argument("--base-file", default=None, help="Baseline source/prompt file for parsimony analysis.")
    ap.add_argument("--cand-file", default=None, help="Candidate source/prompt file for parsimony analysis.")
    ap.add_argument("--tie-epsilon", type=float, default=None, help="Optional absolute tie tolerance for Occam keep_simpler (auto-scales if omitted).")
    ap.add_argument("--bloat-penalty", type=float, default=None, help="Optional absolute extra margin per +100 complexity score (auto-scales if omitted).")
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
            batch_k=args.batch_k,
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
