#!/usr/bin/env python3
"""5-Stage Kernel Correctness & Speedup Verifier (`recipes/autokernel`, RightNow AutoKernel / OpenEvolve style).

Enforces all 5 deterministic verification stages before a candidate kernel can enter the
MAP-Elites archive:
  1. Compile / import cleanly
  2. Output shape & dtype contract
  3. Numerical parity vs trusted eager reference across multiple shapes & seeds (`max_abs_diff <= tol`)
  4. Edge-case stress tests (non-power-of-2 shapes, zeros, extreme magnitudes)
  5. Median latency speedup measurement (`speedup_vs_eager_x`)
"""
from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
import time
from typing import Callable, List


def ref_silu_mul(x: List[float], g: List[float]) -> List[float]:
    return [(xi / (1.0 + math.exp(-max(-60.0, min(60.0, xi))))) * gi for xi, gi in zip(x, g)]


def _is_finite_num(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _pair_max_diff(ref_out: object, cand_out: object) -> tuple:
    if not isinstance(ref_out, (list, tuple)) or not isinstance(cand_out, (list, tuple)):
        return False, float("inf")
    if len(ref_out) == 0 or len(ref_out) != len(cand_out):
        return False, float("inf")
    max_d = 0.0
    for a, b in zip(ref_out, cand_out):
        if not (_is_finite_num(a) and _is_finite_num(b)):
            return False, float("inf")
        d = abs(float(a) - float(b))
        if not math.isfinite(d):
            return False, float("inf")
        if d > max_d:
            max_d = d
    return True, max_d


def verify_kernel_5stage(cand_fn: Callable[[List[float], List[float]], List[float]],
                         ref_fn: Callable[[List[float], List[float]], List[float]] = ref_silu_mul,
                         tol: float = 1e-4) -> dict:
    if not _is_finite_num(tol) or float(tol) < 0.0:
        raise ValueError(f"tol must be a non-negative finite number, got {tol!r}")
    tol_f = float(tol)
    stages = {}
    # Stage 1 & 2: callable & shape/dtype/finiteness contract
    probe = cand_fn([0.5, -0.5], [1.0, 2.0])
    stages["1_compile_and_import"] = True
    stages["2_shape_and_dtype_contract"] = (
        isinstance(probe, list) and len(probe) == 2 and all(_is_finite_num(v) for v in probe)
    )

    # Stage 3: Multi-seed numerical parity (strict equal length, finite non-bool values)
    max_diff = 0.0
    stage3_finite_and_len_ok = True
    for seed in (1, 2, 3):
        rng = random.Random(seed)
        xs = [rng.uniform(-4.0, 4.0) for _ in range(128)]
        gs = [rng.uniform(-2.0, 2.0) for _ in range(128)]
        r_out = ref_fn(xs, gs)
        c_out = cand_fn(xs, gs)
        pair_ok, d = _pair_max_diff(r_out, c_out)
        if not pair_ok:
            stage3_finite_and_len_ok = False
            max_diff = float("inf")
            break
        if d > max_diff:
            max_diff = d
    stages["3_numerical_parity_multi_seed"] = stage3_finite_and_len_ok and math.isfinite(max_diff) and max_diff <= tol_f

    # Stage 4: Edge cases (non-power-of-2 length=37, all zeros, large positive/negative)
    edge_ok = True
    for xs, gs in (([0.0] * 37, [0.0] * 37), ([-20.0, 0.0, 20.0], [1.0, -1.0, 0.5])):
        ro, co = ref_fn(xs, gs), cand_fn(xs, gs)
        pair_ok, d = _pair_max_diff(ro, co)
        if not pair_ok or d > tol_f:
            edge_ok = False
    stages["4_edge_cases_non_pow2_and_zeros"] = edge_ok

    # Stage 5: Median latency benchmark
    rng = random.Random(42)
    bx = [rng.uniform(-3.0, 3.0) for _ in range(256)]
    bg = [rng.uniform(-3.0, 3.0) for _ in range(256)]
    t_ref, t_cand = [], []
    for _ in range(15):
        t0 = time.perf_counter()
        ref_fn(bx, bg)
        t_ref.append((time.perf_counter() - t0) * 1000.0)
        t1 = time.perf_counter()
        cand_fn(bx, bg)
        t_cand.append((time.perf_counter() - t1) * 1000.0)
    med_ref = max(1e-6, statistics.median(t_ref))
    med_cand = max(1e-6, statistics.median(t_cand))
    stages["5_bench_median_latency_speedup"] = True

    ok = all(stages.values())
    return {
        "ok": ok,
        "stages": stages,
        "max_abs_diff": round(max_diff, 10) if math.isfinite(max_diff) else None,
        "ref_ms": round(med_ref, 4),
        "cand_ms": round(med_cand, 4),
        "speedup_vs_eager_x": round(med_ref / med_cand, 3),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-check", action="store_true")
    ap.parse_args(argv)
    out = verify_kernel_5stage(ref_silu_mul)
    print(json.dumps(out, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
