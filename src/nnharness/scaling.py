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
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ._common import is_finite_num
from .version import VERSION

SCALING_SCHEMA = "nnharness.scaling/v1"
SCALING_MODES = ("complete_p", "complete_d_p", "complete_scion")
SPECTRAL_OPTIMIZERS = ("muon", "muonh", "dion3", "scion")

_EMBED_OR_HEAD_RE = re.compile(
    r"(?:^|[._/])(?:wte|wpe|embed|embeddings|embedding|tok_emb|token_emb|"
    r"pos_emb|position_emb|word_emb|lm_head|output_head|unembed|classifier|cls_head)(?:$|[._/])",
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

    l0 = cfg.get("base_depth", cfg.get("L0", cfg.get("proxy_depth", 2)))
    l1 = cfg.get("target_depth", cfg.get("L1", cfg.get("depth", l0)))
    n0 = cfg.get("base_width", cfg.get("N0", cfg.get("proxy_width", 256)))
    n1 = cfg.get("target_width", cfg.get("N1", cfg.get("width", n0)))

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
        if not (is_finite_num(b0) and is_finite_num(b1) and float(b0) > 0 and float(b1) > 0):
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
    base_hidden_lr = float(cfg.get("base_hidden_lr", cfg.get("base_lr", 1e-3)))
    base_ln_lr = float(cfg.get("base_ln_lr", cfg.get("base_bias_lr", base_hidden_lr)))
    base_embed_lr = float(cfg.get("base_embed_lr", base_hidden_lr))
    base_head_lr = float(cfg.get("base_lm_head_lr", base_hidden_lr))
    base_eps = float(cfg.get("base_adam_eps", 1e-8))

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


def partition_params_by_geometry(param_shapes: Dict[str, Sequence[int]]) -> Dict[str, List[str]]:
    """Partition model parameters into hidden 2D matrices (Muon/MuonH/Dion3) vs AdamW groups.

    - `matrix_2d` / `muon_params`: 2D hidden linear matrices (`len(shape) == 2`, `min(shape) > 1`),
      strictly excluding embeddings (`wte`/`wpe`/`embed`), `lm_head`, and 1D norms/biases.
    - `embed_head`: embedding tables and output `lm_head` / classifier heads (MUST use AdamW).
    - `vector_1d`: 0D/1D norms, biases, scalar gates (MUST use AdamW).
    - `higher_dim`: >=3D tensors (convs/experts; routed to AdamW unless explicitly flattened).
    - `adamw_params`: union of `embed_head`, `vector_1d`, and `higher_dim`.
    """
    matrix_2d: List[str] = []
    embed_head: List[str] = []
    vector_1d: List[str] = []
    higher_dim: List[str] = []

    for name in sorted(param_shapes.keys()):
        shape = tuple(int(d) for d in param_shapes[name])
        if _is_embed_or_head_name(name):
            embed_head.append(name)
        elif len(shape) == 2 and min(shape) > 1:
            matrix_2d.append(name)
        elif len(shape) <= 1 or (len(shape) == 2 and min(shape) <= 1):
            vector_1d.append(name)
        else:
            higher_dim.append(name)

    adamw_params = sorted(embed_head + vector_1d + higher_dim)
    return {
        "matrix_2d": matrix_2d,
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
        elif opt in ("muon", "muonh"):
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
    partition: Optional[Dict[str, List[str]]] = None
    if param_shapes is not None:
        partition = partition_params_by_geometry(param_shapes)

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
                sh = tuple(int(d) for d in param_shapes[ps])
                if len(sh) != 2 or min(sh) <= 1:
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


# ------------------------------------------------------------------ CLI (`nn scaling`)

def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn scaling",
        description="Validate CompleteP/Complete(d)P/Complete Scion depth transfer and Muon/MuonH/Dion3 geometry routing.",
    )
    ap.add_argument("--config", required=True, help="Path to JSON config file")
    ap.add_argument("--mode", choices=SCALING_MODES, default="complete_d_p")
    ap.add_argument("--check-optimizer", action="store_true", help="Also run validate_dion_muon_config")
    ap.add_argument("--param-shapes", default=None, help="Optional JSON file mapping param_name -> shape list")
    ap.add_argument("--rel-tol", type=float, default=0.15)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    try:
        cfg = json.loads(Path(a.config).read_text(encoding="utf-8"))
        ps = json.loads(Path(a.param_shapes).read_text(encoding="utf-8")) if a.param_shapes else None
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"nn scaling: {exc}\n")
        return 2

    sc_res = validate_complete_scaling(cfg, mode=a.mode, rel_tol=a.rel_tol)
    out: Dict[str, Any] = {"scaling": sc_res, "ok": sc_res["ok"]}
    if a.check_optimizer or "optimizer" in cfg:
        opt_res = validate_dion_muon_config(cfg, param_shapes=ps)
        out["optimizer"] = opt_res
        out["ok"] = bool(out["ok"] and opt_res["ok"])
    elif ps is not None:
        out["partition"] = partition_params_by_geometry(ps)

    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
