"""Depth-transferable scaling & spectral optimizer validator (`nnharness.scaling`).

Pure Python 3.8+ standard library ONLY (zero external packages).

Validates late-2026 hyperparameter transfer & geometry partitioning before GPU runs:
1. `validate_complete_scaling(cfg, *, mode="complete_d_p")` — validates:
   - `complete_p` (`CompleteP`, NeurIPS 2025 / arXiv:2505.01618): strict `alpha == 1.0`,
     residual branch scaling $L^{-\\alpha}$, depth-scaled LayerNorm/bias LR and AdamW $\\epsilon$.
   - `complete_d_p` (`Complete(d)P`, arXiv:2512.22382): `0.5 <= alpha <= 1.0`, QK-Norm stability,
     per-module LR transfer, and batch-size scaling consistency.
   - `complete_scion` (`Complete Scion`, arXiv:2611.15291): constrained spectral/operator-norm
     depth-wise LR transfer and LMO ball consistency.
2. `partition_params_by_geometry(param_shapes)` — routes hidden 2D matrices to Muon/MuonH/Dion3
   while keeping embeddings (`wte`/`wpe`/`embed`), `lm_head`, and 1D norms/biases on AdamW.
3. `validate_dion_muon_config(cfg, param_shapes=None)` — validates RMS-matching (`0.2` band or
   `adjust_lr_fn`), `muonh` Frobenius-sphere weight-decay removal (`weight_decay == 0`),
   `dion3` fractional submatrix + mandatory error-feedback, and embedding/`lm_head` routing.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import statistics
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ._common import is_finite_num
from .version import VERSION

SCALING_SCHEMA = "nnharness.scaling/v1"
SCALING_MODES = ("complete_p", "complete_d_p", "complete_scion")
SPECTRAL_OPTIMIZERS = ("muon", "muonh", "dion3", "scion")

_EMBED_OR_HEAD_RE = re.compile(
    r"(?:^|[._/])(?:wte|wpe|embed|embeddings|embedding|tok_emb|token_emb|"
    r"pos_emb|position_emb|word_emb|lm_head|output_head|unembed|classifier|cls_head)(?:$|[._/])|"
    r"(?:^|\.)output\.weight$",
    re.I,
)
_VALID_ADJUST_LR_FNS = frozenset({
    "match_rms_adamw",
    "spectral_norm",
    "rms_0.2",
    "moonlight",
    "original",
    "auto",
})
_VALID_SCION_NORMS = frozenset({
    "spectral",
    "operator",
    "lmo",
    "scion",
    "rms_to_rms",
})


def _rel_close(actual: float, expected: float, rel_tol: float) -> bool:
    if expected == 0.0:
        return abs(actual) <= 1e-12
    return abs(actual - expected) / abs(expected) <= rel_tol


def validate_complete_scaling(
    cfg: Dict[str, Any],
    *,
    mode: str = "complete_d_p",
    rel_tol: float = 0.15,
) -> Dict[str, Any]:
    """Validate CompleteP / Complete(d)P / Complete Scion depth & width transfer hyperparameters.

    Computes expected target-depth scaled residual factor, per-module learning rates, and
    AdamW epsilon from proxy depth `L0` (`base_depth`) to target depth `L1` (`target_depth`),
    and flags out-of-spec configurations.
    """
    mode_norm = str(mode or "complete_d_p").strip().lower()
    if mode_norm not in SCALING_MODES:
        raise ValueError(f"mode must be one of {SCALING_MODES}, got {mode!r}")
    if not isinstance(cfg, dict):
        raise TypeError(f"cfg must be a dict, got {type(cfg).__name__}")

    issues: List[str] = []
    warnings: List[str] = []

    l0: Any = cfg.get("base_depth", cfg.get("L0", cfg.get("proxy_depth", 2)))
    l1: Any = cfg.get("target_depth", cfg.get("L1", cfg.get("depth", l0)))
    n0: Any = cfg.get("base_width", cfg.get("N0", cfg.get("proxy_width", 256)))
    n1: Any = cfg.get("target_width", cfg.get("N1", cfg.get("width", n0)))

    for label, val in (("base_depth", l0), ("target_depth", l1), ("base_width", n0), ("target_width", n1)):
        if not is_finite_num(val) or float(val) <= 0.0:
            issues.append(f"{label} must be a positive finite number (got {val!r})")

    if issues:
        return {
            "schema": SCALING_SCHEMA,
            "harness_version": VERSION,
            "check": "complete_scaling",
            "mode": mode_norm,
            "ok": False,
            "expected_target": {},
            "issues": issues,
            "warnings": warnings,
        }

    l0_f = float(l0)
    l1_f = float(l1)
    n0_f = float(n0)
    n1_f = float(n1)
    r_l = l1_f / l0_f
    r_n = n1_f / n0_f

    alpha_raw = cfg.get("alpha", 1.0)
    if not is_finite_num(alpha_raw):
        issues.append(f"alpha must be a finite float (got {alpha_raw!r})")
        alpha = 1.0
    else:
        alpha = float(alpha_raw)

    # Mode-specific alpha & architectural invariants
    if mode_norm == "complete_p":
        if abs(alpha - 1.0) > 1e-6:
            issues.append(f"CompleteP requires alpha == 1.0 (got {alpha})")
    elif mode_norm == "complete_d_p":
        if not (0.5 - 1e-9 <= alpha <= 1.0 + 1e-9):
            issues.append(f"Complete(d)P requires 0.5 <= alpha <= 1.0 (got {alpha})")
        qk_norm = cfg.get("qk_norm")
        if qk_norm is False:
            issues.append("Complete(d)P requires QK-Norm (qk_norm=True) for deep attention logit stability")
        elif qk_norm is None and l1_f >= 16:
            warnings.append("qk_norm not explicitly enabled for target_depth >= 16; recommend qk_norm=True")
    else:  # complete_scion
        if not (0.5 - 1e-9 <= alpha <= 1.0 + 1e-9):
            issues.append(f"Complete Scion requires 0.5 <= alpha <= 1.0 (got {alpha})")
        norm_type = str(cfg.get("norm_type") or cfg.get("operator_norm") or "").strip().lower()
        if norm_type and norm_type not in _VALID_SCION_NORMS:
            issues.append(
                f"Complete Scion requires spectral/operator norm ({sorted(_VALID_SCION_NORMS)}), got {norm_type!r}"
            )
        elif not norm_type:
            issues.append("Complete Scion requires explicit spectral/operator norm_type (e.g. 'spectral' or 'lmo')")
        constrained = cfg.get("constrained", True)
        wd = cfg.get("weight_decay", 0.0)
        if constrained is True and is_finite_num(wd) and float(wd) > 0.0:
            issues.append(
                f"Complete Scion with constrained LMO norm ball must not apply extra decoupled weight_decay={wd}"
            )
        if "radius" in cfg and (not is_finite_num(cfg["radius"]) or float(cfg["radius"]) <= 0.0):
            issues.append(f"Complete Scion spectral radius must be > 0 (got {cfg['radius']!r})")

    # Batch-size transfer factor (Complete(d)P sqrt/linear batch scaling check)
    b0 = cfg.get("base_batch_size")
    b1 = cfg.get("target_batch_size")
    batch_lr_scale = 1.0
    if b0 is not None or b1 is not None:
        if not (b0 is not None and b1 is not None and is_finite_num(b0) and is_finite_num(b1) and float(b0) > 0 and float(b1) > 0):
            issues.append(f"base_batch_size and target_batch_size must be positive numbers (got {b0!r}, {b1!r})")
        else:
            r_b = float(b1) / float(b0)
            batch_rule = str(cfg.get("batch_scaling") or "sqrt").strip().lower()
            batch_lr_scale = r_b if batch_rule == "linear" else math.sqrt(r_b)
            if r_b > 16.0 and "target_hidden_lr" not in cfg:
                warnings.append(
                    f"large batch-size jump ({r_b:.2f}x) — verify target_batch_size remains below critical batch size"
                )

    # Expected target values from proxy (L0, N0) -> target (L1, N1)
    raw_base_hidden: Any = cfg.get("base_hidden_lr", cfg.get("base_lr", 1e-3))
    raw_base_ln: Any = cfg.get("base_ln_lr", cfg.get("base_bias_lr", raw_base_hidden))
    raw_base_embed: Any = cfg.get("base_embed_lr", raw_base_hidden)
    raw_base_head: Any = cfg.get("base_lm_head_lr", raw_base_hidden)
    raw_base_eps: Any = cfg.get("base_adam_eps", 1e-8)

    if not is_finite_num(rel_tol) or float(rel_tol) < 0.0:
        issues.append(f"rel_tol must be finite and >= 0 (got {rel_tol!r})")
        rel_tol = 0.15

    base_ok = True
    for label, raw_v in (
        ("base_hidden_lr", raw_base_hidden),
        ("base_ln_lr", raw_base_ln),
        ("base_embed_lr", raw_base_embed),
        ("base_lm_head_lr", raw_base_head),
        ("base_adam_eps", raw_base_eps),
    ):
        if not is_finite_num(raw_v) or float(raw_v) <= 0.0:
            issues.append(f"{label} must be a positive finite number (got {raw_v!r})")
            base_ok = False

    if not base_ok:
        return {
            "schema": SCALING_SCHEMA,
            "harness_version": VERSION,
            "check": "complete_scaling",
            "mode": mode_norm,
            "ok": False,
            "expected_target": {},
            "issues": issues,
            "warnings": warnings,
        }

    base_hidden_lr = float(raw_base_hidden)
    base_ln_lr = float(raw_base_ln)
    base_embed_lr = float(raw_base_embed)
    base_head_lr = float(raw_base_head)
    base_eps = float(raw_base_eps)

    res_scale_l0 = l0_f ** (-alpha)
    res_scale_l1 = l1_f ** (-alpha)
    res_ratio = r_l ** (-alpha)

    if mode_norm == "complete_scion":
        # Operator-norm LMO absorbs width fan-in/fan-out scaling; depth transfers via L^(alpha - 1)
        exp_hidden_lr = base_hidden_lr * (r_l ** (alpha - 1.0)) * batch_lr_scale
        exp_ln_lr = base_ln_lr * (r_l ** (alpha - 1.0)) * batch_lr_scale
        exp_head_lr = base_head_lr * (r_n ** -1.0) * batch_lr_scale
        exp_embed_lr = base_embed_lr * batch_lr_scale
        exp_eps = base_eps * (r_l ** (-alpha))
    else:
        # CompleteP / Complete(d)P: hidden LR ~ N^-1 * L^(alpha-1); LN/bias LR ~ L^(alpha-1); eps ~ N^-1 * L^-alpha
        exp_hidden_lr = base_hidden_lr * (r_n ** -1.0) * (r_l ** (alpha - 1.0)) * batch_lr_scale
        exp_ln_lr = base_ln_lr * (r_l ** (alpha - 1.0)) * batch_lr_scale
        exp_embed_lr = base_embed_lr * batch_lr_scale
        exp_head_lr = base_head_lr * (r_n ** -1.0) * batch_lr_scale
        exp_eps = base_eps * (r_n ** -1.0) * (r_l ** (-alpha))

    expected_target: Dict[str, Any] = {
        "alpha": alpha,
        "depth_ratio": round(r_l, 6),
        "width_ratio": round(r_n, 6),
        "batch_lr_scale": round(batch_lr_scale, 6),
        "proxy_residual_scale": round(res_scale_l0, 8),
        "target_residual_scale": round(res_scale_l1, 8),
        "residual_scale_ratio": round(res_ratio, 8),
        "target_hidden_lr": exp_hidden_lr,
        "target_ln_lr": exp_ln_lr,
        "target_embed_lr": exp_embed_lr,
        "target_lm_head_lr": exp_head_lr,
        "target_adam_eps": exp_eps,
    }

    # Check any user-provided target values against expected scaling transfer laws
    comparisons = (
        ("target_residual_scale", res_scale_l1, "residual branch scale L^(-alpha)"),
        ("target_hidden_lr", exp_hidden_lr, "hidden matrix LR"),
        ("target_ln_lr", exp_ln_lr, "LayerNorm/bias LR"),
        ("target_embed_lr", exp_embed_lr, "embedding LR"),
        ("target_lm_head_lr", exp_head_lr, "lm_head LR"),
        ("target_adam_eps", exp_eps, "depth/width-scaled AdamW epsilon"),
    )
    for key, expected_val, desc in comparisons:
        if key in cfg and cfg[key] is not None:
            actual = cfg[key]
            if not is_finite_num(actual) or float(actual) <= 0.0:
                issues.append(f"{key} ({desc}) must be positive finite (got {actual!r})")
            elif not _rel_close(float(actual), expected_val, rel_tol):
                issues.append(
                    f"{key} ({desc}) out of spec: got {float(actual):.6g}, expected ~{expected_val:.6g} "
                    f"(rel_tol={rel_tol:.0%})"
                )

    return {
        "schema": SCALING_SCHEMA,
        "harness_version": VERSION,
        "check": "complete_scaling",
        "mode": mode_norm,
        "ok": len(issues) == 0,
        "expected_target": expected_target,
        "issues": issues,
        "warnings": warnings,
    }


# ------------------------------------------------------------------ Geometry Parameter Partitioning

def _is_embed_or_head_name(name: str) -> bool:
    return bool(_EMBED_OR_HEAD_RE.search(str(name or "")))


def _parse_positive_shape(name: str, raw_shape: Any) -> Tuple[int, ...]:
    if not isinstance(raw_shape, (list, tuple)):
        raise ValueError(f"parameter {name!r} shape must be a sequence of positive ints (got {raw_shape!r})")
    dims: List[int] = []
    for d in raw_shape:
        if isinstance(d, bool) or not isinstance(d, int) or d <= 0:
            raise ValueError(f"parameter {name!r} has invalid shape dimension {d!r} (expected positive int)")
        dims.append(int(d))
    return tuple(dims)


def _matches_moe_3d_patterns(name: str, patterns: Sequence[str]) -> bool:
    for pat in patterns:
        ps = str(pat or "").strip()
        if not ps:
            continue
        try:
            if re.search(ps, name, re.I):
                return True
        except re.error:
            if ps.lower() in name.lower():
                return True
    return False


def partition_params_by_geometry(
    param_shapes: Dict[str, Sequence[int]],
    *,
    moe_3d_expert_patterns: Optional[Sequence[str]] = None,
) -> Dict[str, List[str]]:
    """Partition model parameters into hidden 2D matrices (Muon/MuonH/Dion3) vs AdamW groups.

    - `matrix_2d` / `muon_params`: 2D hidden linear matrices (`len(shape) == 2`, `min(shape) > 1`),
      strictly excluding embeddings (`wte`/`wpe`/`embed`), `lm_head`/`output.weight`, and 1D norms/biases.
    - `muon_expert_3d`: 3D grouped-GEMM MoE expert tensors `(E, out, in)` matching `moe_3d_expert_patterns`
      (routed to 3D expert Muon/Dion3 instead of AdamW when configured).
    - `embed_head`: embedding tables and output `lm_head` / `output.weight` / classifier heads (MUST use AdamW).
    - `vector_1d`: 0D/1D norms, biases, scalar gates (MUST use AdamW).
    - `higher_dim`: >=3D tensors (convs/unmatched experts; routed to AdamW unless matched by `moe_3d_expert_patterns`).
    - `adamw_params`: union of `embed_head`, `vector_1d`, and `higher_dim`.
    """
    if not isinstance(param_shapes, dict):
        raise TypeError(f"param_shapes must be a dict, got {type(param_shapes).__name__}")
    moe_pats = [str(p) for p in (moe_3d_expert_patterns or ()) if str(p or "").strip()]

    matrix_2d: List[str] = []
    muon_expert_3d: List[str] = []
    embed_head: List[str] = []
    vector_1d: List[str] = []
    higher_dim: List[str] = []

    for name in sorted(param_shapes.keys()):
        shape = _parse_positive_shape(str(name), param_shapes[name])
        if _is_embed_or_head_name(name):
            embed_head.append(name)
        elif len(shape) == 2 and min(shape) > 1:
            matrix_2d.append(name)
        elif len(shape) == 3 and shape[1] > 1 and shape[2] > 1 and moe_pats and _matches_moe_3d_patterns(str(name), moe_pats):
            muon_expert_3d.append(name)
        elif len(shape) <= 1 or (len(shape) == 2 and min(shape) <= 1):
            vector_1d.append(name)
        else:
            higher_dim.append(name)

    adamw_params = sorted(embed_head + vector_1d + higher_dim)
    return {
        "matrix_2d": matrix_2d,
        "muon_expert_3d": muon_expert_3d,
        "embed_head": embed_head,
        "vector_1d": vector_1d,
        "higher_dim": higher_dim,
        "muon_params": list(matrix_2d),
        "adamw_params": adamw_params,
    }


# ------------------------------------------------------------------ Dion3 / Muon / MuonH Validator

def validate_dion_muon_config(
    cfg: Dict[str, Any],
    param_shapes: Optional[Dict[str, Sequence[int]]] = None,
) -> Dict[str, Any]:
    """Validate Muon / MuonH / Dion3 optimizer configuration and tensor-geometry routing."""
    if not isinstance(cfg, dict):
        raise TypeError(f"cfg must be a dict, got {type(cfg).__name__}")

    opt = str(cfg.get("optimizer") or "muon").strip().lower()
    issues: List[str] = []
    warnings: List[str] = []

    if opt not in SPECTRAL_OPTIMIZERS:
        issues.append(f"optimizer must be one of {SPECTRAL_OPTIMIZERS}, got {opt!r}")

    # 1. RMS-matching check (Moonlight 0.2 band or explicit adjust_lr_fn)
    rms_scale = cfg.get("rms_scale")
    adjust_lr_fn = cfg.get("adjust_lr_fn")
    has_valid_adjust = isinstance(adjust_lr_fn, str) and adjust_lr_fn.strip().lower() in _VALID_ADJUST_LR_FNS
    if rms_scale is not None:
        if not is_finite_num(rms_scale) or not (0.15 <= float(rms_scale) <= 0.25):
            issues.append(
                f"rms_scale={rms_scale!r} outside recommended Moonlight RMS-matching band [0.15, 0.25] (target 0.2)"
            )
    elif not has_valid_adjust:
        if adjust_lr_fn is not None:
            issues.append(
                f"unrecognized adjust_lr_fn={adjust_lr_fn!r} (expected one of {sorted(_VALID_ADJUST_LR_FNS)})"
            )
        elif opt in ("muon", "muonh", "dion3"):
            issues.append(
                f"{opt} requires explicit RMS-matching: set rms_scale (~0.2) or adjust_lr_fn='match_rms_adamw'"
            )

    # 2. MuonH Frobenius-sphere consistency (no decoupled weight decay on sphere-constrained weights)
    wd = cfg.get("weight_decay", 0.0)
    if not is_finite_num(wd) or float(wd) < 0.0:
        issues.append(f"weight_decay must be a non-negative finite number (got {wd!r})")
    elif opt == "muonh" and float(wd) > 0.0:
        issues.append(
            f"muonh keeps weights on the Frobenius sphere and must drop decoupled weight_decay (got weight_decay={wd})"
        )

    # 3. Dion3 fractional submatrix / low-rank & error-feedback invariants
    if opt == "dion3":
        rfrac = cfg.get("rank_fraction", cfg.get("submatrix_fraction"))
        if rfrac is None:
            issues.append("dion3 requires explicit rank_fraction/submatrix_fraction in (0.0, 1.0]")
        elif not is_finite_num(rfrac) or not (0.0 < float(rfrac) <= 1.0):
            issues.append(f"dion3 rank_fraction must lie in (0.0, 1.0] (got {rfrac!r})")
        ef = cfg.get("error_feedback")
        if ef is not True:
            issues.append(
                f"dion3 requires error_feedback=True to preserve full-rank convergence (got {ef!r})"
            )
        oversamp = cfg.get("oversampling", 0)
        if not is_finite_num(oversamp) or float(oversamp) < 0:
            issues.append(f"dion3 oversampling must be >= 0 (got {oversamp!r})")

    # 4. Geometry / parameter routing check (embeddings, lm_head, 1D norms/biases MUST stay on AdamW)
    moe_pats = cfg.get("moe_3d_expert_patterns")
    moe_pats_list = list(moe_pats) if isinstance(moe_pats, (list, tuple)) else []
    partition: Optional[Dict[str, List[str]]] = None
    if param_shapes is not None:
        try:
            partition = partition_params_by_geometry(param_shapes, moe_3d_expert_patterns=moe_pats_list or None)
        except (TypeError, ValueError) as exc:
            issues.append(f"invalid param_shapes: {exc}")

    assigned_spectral = cfg.get("muon_params")
    if assigned_spectral is None:
        assigned_spectral = cfg.get("dion_params")
    if assigned_spectral is None:
        assigned_spectral = cfg.get("spectral_params")

    misrouted: List[str] = []
    if isinstance(assigned_spectral, (list, tuple)):
        for pname in assigned_spectral:
            ps = str(pname)
            if _is_embed_or_head_name(ps):
                misrouted.append(f"{ps} (embedding/lm_head must use AdamW)")
            elif param_shapes is not None and ps in param_shapes:
                try:
                    sh = _parse_positive_shape(ps, param_shapes[ps])
                except ValueError as exc:
                    misrouted.append(f"{ps} ({exc})")
                    continue
                is_valid_2d = (len(sh) == 2 and min(sh) > 1)
                is_valid_3d_moe = (
                    len(sh) == 3 and sh[1] > 1 and sh[2] > 1
                    and bool(moe_pats_list) and _matches_moe_3d_patterns(ps, moe_pats_list)
                )
                if not (is_valid_2d or is_valid_3d_moe):
                    misrouted.append(f"{ps} (shape {sh} is not a hidden 2D matrix; must use AdamW)")
    if misrouted:
        issues.append(
            f"forbidden parameter(s) routed to {opt} instead of AdamW: {', '.join(misrouted[:8])}"
        )

    return {
        "schema": SCALING_SCHEMA,
        "harness_version": VERSION,
        "check": "dion_muon_config",
        "optimizer": opt,
        "ok": len(issues) == 0,
        "misrouted_params": misrouted,
        "partition": partition,
        "issues": issues,
        "warnings": warnings,
    }


# ------------------------------------------------------------------ Empirical Scaling Law Fitter (Opp #21)

def _lse3(x: float, y: float, z: float) -> float:
    m = max(x, y, z)
    return m + math.log(math.exp(x - m) + math.exp(y - m) + math.exp(z - m))


def _huber_loss_1d(r: float, delta: float) -> float:
    ar = abs(r)
    if ar <= delta:
        return 0.5 * ar * ar
    return delta * (ar - 0.5 * delta)


def _nelder_mead(
    fn: Any,
    x0: Sequence[float],
    *,
    step: Sequence[float],
    max_iter: int = 350,
    tol: float = 1e-9,
) -> Tuple[List[float], float]:
    """Pure-stdlib Nelder-Mead simplex optimizer for small-dimensional continuous fitting."""
    n = len(x0)
    simplex: List[List[float]] = [list(x0)]
    for i in range(n):
        v = list(x0)
        v[i] += step[i]
        simplex.append(v)
    fvals = [float(fn(v)) for v in simplex]

    for _ in range(max_iter):
        order = sorted(range(n + 1), key=lambda idx: fvals[idx])
        simplex = [simplex[idx] for idx in order]
        fvals = [fvals[idx] for idx in order]
        if fvals[-1] - fvals[0] <= tol:
            break
        centroid = [sum(simplex[i][j] for i in range(n)) / float(n) for j in range(n)]
        worst = simplex[-1]

        # Reflection
        xr = [centroid[j] + (centroid[j] - worst[j]) for j in range(n)]
        fr = float(fn(xr))
        if fvals[0] <= fr < fvals[-2]:
            simplex[-1], fvals[-1] = xr, fr
            continue
        if fr < fvals[0]:
            # Expansion
            xe = [centroid[j] + 2.0 * (xr[j] - centroid[j]) for j in range(n)]
            fe = float(fn(xe))
            if fe < fr:
                simplex[-1], fvals[-1] = xe, fe
            else:
                simplex[-1], fvals[-1] = xr, fr
            continue
        # Contraction
        xc = [centroid[j] + 0.5 * (worst[j] - centroid[j]) for j in range(n)]
        fc = float(fn(xc))
        if fc < fvals[-1]:
            simplex[-1], fvals[-1] = xc, fc
            continue
        # Shrink
        best = simplex[0]
        for i in range(1, n + 1):
            simplex[i] = [best[j] + 0.5 * (simplex[i][j] - best[j]) for j in range(n)]
            fvals[i] = float(fn(simplex[i]))

    best_idx = min(range(n + 1), key=lambda i: fvals[i])
    return simplex[best_idx], fvals[best_idx]


def _extract_scaling_observations(runs: Sequence[Dict[str, Any]]) -> Tuple[List[Tuple[float, float, float]], List[str]]:
    """Flatten run records (including optional WSD decay trajectories) into valid `(N, D, loss)` triples."""
    obs: List[Tuple[float, float, float]] = []
    warnings: List[str] = []
    for idx, r in enumerate(runs):
        if not isinstance(r, dict):
            continue
        raw_n = r.get("N", r.get("params", r.get("num_params")))
        traj = r.get("trajectory")
        if isinstance(traj, list) and traj and raw_n is not None and is_finite_num(raw_n) and float(raw_n) > 0.0:
            nv = float(raw_n)
            for pt in traj:
                if not isinstance(pt, dict):
                    continue
                rd = pt.get("D", pt.get("tokens", pt.get("num_tokens")))
                rl = pt.get("loss", pt.get("val_loss", pt.get("eval_loss", pt.get("L"))))
                if rd is not None and rl is not None and is_finite_num(rd) and is_finite_num(rl) and float(rd) > 0.0 and float(rl) > 0.0:
                    obs.append((nv, float(rd), float(rl)))
            continue
        raw_d = r.get("D", r.get("tokens", r.get("num_tokens")))
        raw_l = r.get("loss", r.get("val_loss", r.get("eval_loss", r.get("L"))))
        if raw_n is not None and raw_d is not None and raw_l is not None and is_finite_num(raw_n) and is_finite_num(raw_d) and is_finite_num(raw_l):
            nv, dv, lv = float(raw_n), float(raw_d), float(raw_l)
            if nv > 0.0 and dv > 0.0 and lv > 0.0:
                obs.append((nv, dv, lv))
            else:
                warnings.append(f"skipped non-positive observation at index {idx}")
        else:
            warnings.append(f"skipped incomplete/non-finite observation at index {idx}")
    return obs, warnings


def _fit_chinchilla_once(
    log_n: Sequence[float],
    log_d: Sequence[float],
    log_l: Sequence[float],
    *,
    huber_delta: float,
    init_theta: Optional[Sequence[float]] = None,
    max_iter: int = 350,
) -> Tuple[List[float], float]:
    """Fit `log(E + A*N^-alpha + B*D^-beta)` via Huber loss in log-space."""
    min_ll = min(log_l)
    max_ll = max(log_l)

    def _obj(th: Sequence[float]) -> float:
        e_p, a_p, alpha, b_p, beta = th
        # Soft barrier keeping exponents in physical [0.05, 1.5] and E below min(L)
        pen = 0.0
        if alpha < 0.05:
            pen += 100.0 * (0.05 - alpha) ** 2
        elif alpha > 1.5:
            pen += 100.0 * (alpha - 1.5) ** 2
        if beta < 0.05:
            pen += 100.0 * (0.05 - beta) ** 2
        elif beta > 1.5:
            pen += 100.0 * (beta - 1.5) ** 2
        if e_p > min_ll - 1e-4:
            pen += 50.0 * (e_p - (min_ll - 1e-4)) ** 2
        if e_p < min_ll - 8.0:
            pen += 10.0 * ((min_ll - 8.0) - e_p) ** 2
        if a_p < -20.0 or a_p > 40.0 or b_p < -20.0 or b_p > 40.0:
            pen += 50.0
        # Tiny ridge breaks flat degeneracies without biasing identifiable curves
        pen += 1e-7 * ((alpha - 0.34) ** 2 + (beta - 0.28) ** 2)
        tot = pen
        for ln_i, ld_i, ll_i in zip(log_n, log_d, log_l):
            pred = _lse3(e_p, a_p - alpha * ln_i, b_p - beta * ld_i)
            tot += _huber_loss_1d(pred - ll_i, huber_delta)
        return tot

    if init_theta is not None:
        return _nelder_mead(_obj, init_theta, step=(0.08, 0.25, 0.04, 0.25, 0.04), max_iter=max_iter)

    mean_ln = statistics.fmean(log_n)
    mean_ld = statistics.fmean(log_d)
    mid_loss = math.exp(0.5 * (min_ll + max_ll))
    min_loss = math.exp(min_ll)
    starts: List[List[float]] = []
    for e_frac, al0, be0 in (
        (0.75, 0.34, 0.28),
        (0.60, 0.45, 0.40),
        (0.85, 0.25, 0.25),
        (0.50, 0.30, 0.50),
        (0.70, 0.55, 0.25),
    ):
        e0 = math.log(max(1e-6, min_loss * e_frac))
        rem = max(1e-4, mid_loss - math.exp(e0))
        a0 = math.log(0.5 * rem) + al0 * mean_ln
        b0 = math.log(0.5 * rem) + be0 * mean_ld
        starts.append([e0, a0, al0, b0, be0])

    best_th: List[float] = starts[0]
    best_val = float("inf")
    for st in starts:
        th, fv = _nelder_mead(_obj, st, step=(0.25, 0.8, 0.12, 0.8, 0.12), max_iter=max_iter)
        if fv < best_val:
            best_th, best_val = th, fv
    # Local polish pass around global winner
    best_th, best_val = _nelder_mead(_obj, best_th, step=(0.05, 0.15, 0.03, 0.15, 0.03), max_iter=max_iter)
    return best_th, best_val


def _predict_chinchilla(theta: Sequence[float], n_val: float, d_val: float) -> float:
    e_p, a_p, alpha, b_p, beta = theta
    return math.exp(_lse3(e_p, a_p - alpha * math.log(n_val), b_p - beta * math.log(d_val)))


def _solve_isoflop(theta: Sequence[float], flops: float) -> Dict[str, float]:
    e_p, a_p, alpha, b_p, beta = theta
    E = math.exp(e_p)
    A = math.exp(a_p)
    B = math.exp(b_p)
    al = max(1e-4, float(alpha))
    be = max(1e-4, float(beta))
    a_exp = be / (al + be)
    b_exp = al / (al + be)
    G = ((al * A) / max(1e-300, be * B)) ** (1.0 / (al + be))
    c_div_6 = max(1.0, float(flops) / 6.0)
    n_opt = G * (c_div_6 ** a_exp)
    d_opt = (c_div_6 ** b_exp) / max(1e-300, G)
    pred_l = E + A * (n_opt ** -al) + B * (d_opt ** -be)
    return {
        "optimal_N": n_opt,
        "optimal_D": d_opt,
        "tokens_per_param": d_opt / max(1e-300, n_opt),
        "predicted_loss": pred_l,
        "a_exponent": a_exp,
        "b_exponent": b_exp,
    }


def _quantile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    pos = max(0.0, min(float(len(sorted_vals) - 1), q * float(len(sorted_vals) - 1)))
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - float(lo)
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def fit_scaling_law(
    runs: Sequence[Dict[str, Any]],
    *,
    target_N: Optional[float] = None,
    target_D: Optional[float] = None,
    target_flops: Optional[float] = None,
    n_bootstrap: int = 300,
    huber_delta: float = 1e-3,
    seed: int = 20261205,
) -> Dict[str, Any]:
    """Fit Chinchilla parametric scaling law `L(N, D) = E + A*N^-alpha + B*D^-beta` in pure stdlib (Opp #21).

    Supports Huber-loss multi-start log-space Nelder-Mead, WSD decay trajectories (`run["trajectory"]`),
    95% bootstrap prediction intervals, closed-form IsoFLOP `(N*, D*)` solver, and lever-arm warnings.
    """
    obs, warnings = _extract_scaling_observations(runs)
    if len(obs) < 5:
        return {
            "schema": SCALING_SCHEMA,
            "harness_version": VERSION,
            "check": "scaling_law_forecast",
            "ok": False,
            "error": f"need at least 5 valid (N, D, loss) observations to fit 5-parameter scaling law (got {len(obs)})",
            "n_observations": len(obs),
            "warnings": warnings,
        }

    ns = [o[0] for o in obs]
    ds = [o[1] for o in obs]
    ls = [o[2] for o in obs]
    log_n = [math.log(x) for x in ns]
    log_d = [math.log(x) for x in ds]
    log_l = [math.log(x) for x in ls]

    # Lever-arm span checks
    n_span = max(ns) / max(1e-12, min(ns))
    d_span = max(ds) / max(1e-12, min(ds))
    if n_span < 2.0:
        warnings.append(f"narrow parameter lever-arm (N span={n_span:.2f}x < 2x); alpha estimate may be ill-conditioned")
    if d_span < 2.0:
        warnings.append(f"narrow token lever-arm (D span={d_span:.2f}x < 2x); beta estimate may be ill-conditioned")

    theta, huber_val = _fit_chinchilla_once(log_n, log_d, log_l, huber_delta=float(huber_delta), max_iter=400)
    preds = [_predict_chinchilla(theta, n_i, d_i) for n_i, d_i in zip(ns, ds)]
    errs = [p - y for p, y in zip(preds, ls)]
    rmse = math.sqrt(sum(e * e for e in errs) / float(len(errs)))
    mae = sum(abs(e) for e in errs) / float(len(errs))
    mean_l = statistics.fmean(ls)
    ss_tot = sum((y - mean_l) ** 2 for y in ls)
    ss_res = sum(e * e for e in errs)
    r2 = (1.0 - ss_res / ss_tot) if ss_tot > 1e-18 else 1.0

    # Extrapolation lever-arm warnings
    max_n_obs = max(ns)
    max_d_obs = max(ds)
    max_c_obs = max(6.0 * n_i * d_i for n_i, d_i in zip(ns, ds))
    if target_N is not None and is_finite_num(target_N) and float(target_N) > 0.0:
        if float(target_N) / max_n_obs > 30.0:
            warnings.append(
                f"high lever-arm N extrapolation ({float(target_N) / max_n_obs:.1f}x beyond max observed N={max_n_obs:.3g})"
            )
    if target_D is not None and is_finite_num(target_D) and float(target_D) > 0.0:
        if float(target_D) / max_d_obs > 30.0:
            warnings.append(
                f"high lever-arm D extrapolation ({float(target_D) / max_d_obs:.1f}x beyond max observed D={max_d_obs:.3g})"
            )
    if target_flops is not None and is_finite_num(target_flops) and float(target_flops) > 0.0:
        if float(target_flops) / max_c_obs > 100.0:
            warnings.append(
                f"high lever-arm compute extrapolation ({float(target_flops) / max_c_obs:.1f}x beyond max observed FLOPs={max_c_obs:.3g})"
            )

    # Point predictions & IsoFLOP solution
    forecast: Optional[Dict[str, Any]] = None
    has_nd_target = (
        target_N is not None and target_D is not None
        and is_finite_num(target_N) and is_finite_num(target_D)
        and float(target_N) > 0.0 and float(target_D) > 0.0
    )
    has_flops_target = (
        target_flops is not None and is_finite_num(target_flops) and float(target_flops) > 0.0
    )
    isoflop: Optional[Dict[str, Any]] = None
    if has_flops_target and target_flops is not None:
        isoflop = _solve_isoflop(theta, float(target_flops))
    if has_nd_target and target_N is not None and target_D is not None:
        forecast = {
            "target_N": float(target_N),
            "target_D": float(target_D),
            "target_flops": 6.0 * float(target_N) * float(target_D),
            "predicted_loss": round(_predict_chinchilla(theta, float(target_N), float(target_D)), 6),
        }

    # Bootstrap 95% intervals
    nb = max(0, int(n_bootstrap))
    boot_alphas: List[float] = []
    boot_betas: List[float] = []
    boot_Es: List[float] = []
    boot_nd_preds: List[float] = []
    boot_iso_preds: List[float] = []
    boot_iso_n: List[float] = []
    boot_iso_d: List[float] = []

    if nb > 0:
        rng = random.Random(int(seed))
        m_obs = len(obs)
        for _ in range(nb):
            idxs = [rng.randrange(m_obs) for _ in range(m_obs)]
            b_ln = [log_n[i] for i in idxs]
            b_ld = [log_d[i] for i in idxs]
            b_ll = [log_l[i] for i in idxs]
            b_th, _ = _fit_chinchilla_once(
                b_ln, b_ld, b_ll, huber_delta=float(huber_delta), init_theta=theta, max_iter=120
            )
            boot_Es.append(math.exp(b_th[0]))
            boot_alphas.append(b_th[2])
            boot_betas.append(b_th[4])
            if has_nd_target:
                boot_nd_preds.append(_predict_chinchilla(b_th, float(target_N), float(target_D)))  # type: ignore[arg-type]
            if has_flops_target:
                bi = _solve_isoflop(b_th, float(target_flops))  # type: ignore[arg-type]
                boot_iso_preds.append(bi["predicted_loss"])
                boot_iso_n.append(bi["optimal_N"])
                boot_iso_d.append(bi["optimal_D"])

        boot_Es.sort()
        boot_alphas.sort()
        boot_betas.sort()
        if forecast is not None and boot_nd_preds:
            boot_nd_preds.sort()
            forecast["ci_95"] = [round(_quantile(boot_nd_preds, 0.025), 6), round(_quantile(boot_nd_preds, 0.975), 6)]
        if isoflop is not None and boot_iso_preds:
            boot_iso_preds.sort()
            boot_iso_n.sort()
            boot_iso_d.sort()
            isoflop["loss_ci_95"] = [round(_quantile(boot_iso_preds, 0.025), 6), round(_quantile(boot_iso_preds, 0.975), 6)]
            isoflop["optimal_N_ci_95"] = [_quantile(boot_iso_n, 0.025), _quantile(boot_iso_n, 0.975)]
            isoflop["optimal_D_ci_95"] = [_quantile(boot_iso_d, 0.025), _quantile(boot_iso_d, 0.975)]

    params_out: Dict[str, Any] = {
        "E": round(math.exp(theta[0]), 6),
        "A": float(f"{math.exp(theta[1]):.6g}"),
        "alpha": round(theta[2], 6),
        "B": float(f"{math.exp(theta[3]):.6g}"),
        "beta": round(theta[4], 6),
    }
    if boot_alphas:
        params_out["E_ci_95"] = [round(_quantile(boot_Es, 0.025), 6), round(_quantile(boot_Es, 0.975), 6)]
        params_out["alpha_ci_95"] = [round(_quantile(boot_alphas, 0.025), 6), round(_quantile(boot_alphas, 0.975), 6)]
        params_out["beta_ci_95"] = [round(_quantile(boot_betas, 0.025), 6), round(_quantile(boot_betas, 0.975), 6)]

    return {
        "schema": SCALING_SCHEMA,
        "harness_version": VERSION,
        "check": "scaling_law_forecast",
        "ok": True,
        "n_observations": len(obs),
        "n_bootstrap": nb,
        "params": params_out,
        "fit": {
            "r2": round(r2, 6),
            "rmse": round(rmse, 6),
            "mae": round(mae, 6),
            "huber_loss": round(huber_val, 8),
        },
        "forecast": forecast,
        "isoflop": isoflop,
        "warnings": warnings,
    }


# ------------------------------------------------------------------ Empirical muP / CompleteP Coordinate Check (Opp #21)

def _ols_slope(xs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    n = len(xs)
    if n < 2:
        return None
    mx = sum(xs) / float(n)
    my = sum(ys) / float(n)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 1e-18:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / sxx


def verify_coordinate_check(
    proxy_stats: Any,
    *,
    tol: float = 0.15,
) -> Dict[str, Any]:
    """Verify empirical muP / CompleteP coordinate check via log-log activation & update RMS slopes (Opp #21).

    Under valid muP/CompleteP parameterization, per-layer activation RMS and update RMS (`||Delta h||`)
    remain O(1) across width `N` (and depth `L` when varied), yielding log-log slope `|gamma| <= tol`.
    Standard parameterization exhibits `|gamma| >= 0.5` (exploding or vanishing across width).
    """
    if not is_finite_num(tol) or float(tol) <= 0.0:
        raise ValueError(f"tol must be finite and > 0 (got {tol!r})")
    tol_f = float(tol)

    # Normalize supported shapes into `series[series_key] = [(axis_val, rms_val), ...]`
    series: Dict[str, List[Tuple[float, float]]] = {}
    if isinstance(proxy_stats, list):
        for rec in proxy_stats:
            if not isinstance(rec, dict):
                continue
            w_val = rec.get("width", rec.get("N"))
            if w_val is None or not is_finite_num(w_val) or float(w_val) <= 0.0:
                continue
            wf = float(w_val)
            for group_key in ("activations", "updates", "layers"):
                grp = rec.get(group_key)
                if isinstance(grp, dict):
                    for lname, val in grp.items():
                        if is_finite_num(val) and float(val) > 0.0:
                            series.setdefault(f"{group_key}:{lname}", []).append((wf, float(val)))
            if "layer" in rec:
                lname = str(rec["layer"])
                for metric_k in ("rms", "activation_rms", "update_rms"):
                    mv = rec.get(metric_k)
                    if mv is not None and is_finite_num(mv) and float(mv) > 0.0:
                        series.setdefault(f"{metric_k}:{lname}", []).append((wf, float(mv)))
    elif isinstance(proxy_stats, dict):
        for lname, pts in proxy_stats.items():
            if not isinstance(pts, list):
                continue
            for pt in pts:
                if not isinstance(pt, dict):
                    continue
                w_val = pt.get("width", pt.get("N", pt.get("depth", pt.get("L"))))
                if w_val is None or not is_finite_num(w_val) or float(w_val) <= 0.0:
                    continue
                wf = float(w_val)
                for metric_k in ("rms", "activation_rms", "update_rms", "value"):
                    mv = pt.get(metric_k)
                    if mv is not None and is_finite_num(mv) and float(mv) > 0.0:
                        key = str(lname) if metric_k in ("rms", "value") else f"{lname}:{metric_k}"
                        series.setdefault(key, []).append((wf, float(mv)))
    else:
        return {
            "schema": SCALING_SCHEMA,
            "harness_version": VERSION,
            "check": "coordinate_check",
            "ok": False,
            "tol": tol_f,
            "layers": {},
            "failing_layers": [],
            "issues": [f"proxy_stats must be a list or dict, got {type(proxy_stats).__name__}"],
            "warnings": [],
        }

    issues: List[str] = []
    warnings: List[str] = []
    layers_out: Dict[str, Dict[str, Any]] = {}
    failing: List[str] = []

    if not series:
        issues.append("no valid positive (width, rms) coordinate-check measurements found")

    for skey in sorted(series.keys()):
        pts = series[skey]
        # Aggregate duplicate widths by geometric mean (log-space mean)
        by_x: Dict[float, List[float]] = {}
        for x, y in pts:
            by_x.setdefault(x, []).append(math.log(y))
        uniq_xs = sorted(by_x.keys())
        if len(uniq_xs) < 2:
            warnings.append(f"{skey}: fewer than 2 distinct widths ({len(uniq_xs)}); cannot fit slope")
            continue
        lx = [math.log(x) for x in uniq_xs]
        ly = [statistics.fmean(by_x[x]) for x in uniq_xs]
        slope = _ols_slope(lx, ly)
        if slope is None:
            continue
        passed = abs(slope) <= tol_f
        regime = "stable" if passed else ("exploding" if slope > 0.0 else "vanishing")
        layers_out[skey] = {
            "n_widths": len(uniq_xs),
            "log_log_slope": round(slope, 4),
            "abs_slope": round(abs(slope), 4),
            "regime": regime,
            "ok": passed,
        }
        if not passed:
            failing.append(skey)
            issues.append(
                f"{skey} violates muP/CompleteP coordinate check ({regime}: log-log slope={slope:+.4f}, |slope| > tol={tol_f:g})"
            )

    if series and not layers_out:
        issues.append("no layer had >=2 distinct widths to verify coordinate-check scaling slope")

    return {
        "schema": SCALING_SCHEMA,
        "harness_version": VERSION,
        "check": "coordinate_check",
        "ok": len(issues) == 0 and len(layers_out) > 0,
        "tol": tol_f,
        "layers": layers_out,
        "failing_layers": failing,
        "issues": issues,
        "warnings": warnings,
    }


# ------------------------------------------------------------------ CLI (`nn scaling`)

def _load_runs_file(path: Path) -> List[Dict[str, Any]]:
    raw = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".jsonl", ".ndjson"):
        rows: List[Dict[str, Any]] = []
        for ln in raw.splitlines():
            s = ln.strip()
            if not s:
                continue
            obj = json.loads(s)
            if isinstance(obj, dict):
                rows.append(obj)
        return rows
    obj = json.loads(raw)
    if isinstance(obj, list):
        return [r for r in obj if isinstance(r, dict)]
    if isinstance(obj, dict) and isinstance(obj.get("runs"), list):
        return [r for r in obj["runs"] if isinstance(r, dict)]
    raise ValueError("runs file must be a JSON array, JSONL file, or object with 'runs' list")


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    # Subcommand dispatch: `nn scaling forecast ...` | `nn scaling coord-check ...` | default validate
    if raw_argv and raw_argv[0] == "forecast":
        ap = argparse.ArgumentParser(
            prog="nn scaling forecast",
            description="Fit Chinchilla scaling law L(N, D) = E + A*N^-alpha + B*D^-beta with bootstrap CIs & IsoFLOP solver.",
        )
        ap.add_argument("--runs", required=True, help="JSON/JSONL file of scaling runs with N, D, loss (or trajectory).")
        ap.add_argument("--target-n", type=float, default=None, help="Target parameter count N for loss forecast.")
        ap.add_argument("--target-d", type=float, default=None, help="Target token count D for loss forecast.")
        ap.add_argument("--target-flops", type=float, default=None, help="Target FLOPs C=6ND for IsoFLOP (N*, D*) solver.")
        ap.add_argument("--bootstrap", type=int, default=300, help="Bootstrap resamples for 95%% CIs (default 300).")
        ap.add_argument("--json", action="store_true")
        a = ap.parse_args(raw_argv[1:])
        try:
            runs = _load_runs_file(Path(a.runs))
            out = fit_scaling_law(
                runs,
                target_N=a.target_n,
                target_D=a.target_d,
                target_flops=a.target_flops,
                n_bootstrap=a.bootstrap,
            )
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            sys.stderr.write(f"nn scaling forecast: {exc}\n")
            return 2
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0 if out.get("ok") else 1

    if raw_argv and raw_argv[0] == "coord-check":
        ap = argparse.ArgumentParser(
            prog="nn scaling coord-check",
            description="Verify empirical muP / CompleteP activation & update RMS width-invariance slopes.",
        )
        ap.add_argument("--stats", required=True, help="JSON file containing proxy width/layer RMS stats.")
        ap.add_argument("--tol", type=float, default=0.15, help="Max allowed |log-log slope| (default 0.15).")
        ap.add_argument("--json", action="store_true")
        a = ap.parse_args(raw_argv[1:])
        try:
            proxy_stats = json.loads(Path(a.stats).read_text(encoding="utf-8"))
            out = verify_coordinate_check(proxy_stats, tol=a.tol)
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            sys.stderr.write(f"nn scaling coord-check: {exc}\n")
            return 2
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0 if out.get("ok") else 1

    if raw_argv and raw_argv[0] == "validate":
        raw_argv = raw_argv[1:]

    ap = argparse.ArgumentParser(
        prog="nn scaling",
        description="Validate CompleteP/Complete(d)P/Complete Scion depth transfer, Muon/MuonH/Dion3 geometry, or run `forecast` / `coord-check`.",
    )
    ap.add_argument("--config", required=True, help="Path to JSON config file")
    ap.add_argument("--mode", choices=SCALING_MODES, default="complete_d_p")
    ap.add_argument("--check-optimizer", action="store_true", help="Also run validate_dion_muon_config")
    ap.add_argument("--param-shapes", default=None, help="Optional JSON file mapping param_name -> shape list")
    ap.add_argument("--rel-tol", type=float, default=0.15)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(raw_argv)

    try:
        cfg = json.loads(Path(a.config).read_text(encoding="utf-8"))
        ps = json.loads(Path(a.param_shapes).read_text(encoding="utf-8")) if a.param_shapes else None
        sc_res = validate_complete_scaling(cfg, mode=a.mode, rel_tol=a.rel_tol)
        out = {"scaling": sc_res, "ok": sc_res["ok"]}
        if a.check_optimizer or (isinstance(cfg, dict) and "optimizer" in cfg):
            opt_res = validate_dion_muon_config(cfg, param_shapes=ps)
            out["optimizer"] = opt_res
            out["ok"] = bool(out["ok"] and opt_res["ok"])
        elif ps is not None:
            moe_pats = cfg.get("moe_3d_expert_patterns") if isinstance(cfg, dict) else None
            out["partition"] = partition_params_by_geometry(ps, moe_3d_expert_patterns=moe_pats)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        sys.stderr.write(f"nn scaling: {exc}\n")
        return 2

    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
