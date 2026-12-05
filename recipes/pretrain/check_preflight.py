#!/usr/bin/env python3
"""Pretrain recipe helper (Dec-2026): verifies 4-pillar NVFP4 + TE 2.21.0 (`UE5M3` NVFP4, SM120/121 RHT,
`nvidia-cutlass-dsl >= 4.8.0`), CompleteP / Complete(d)P / Complete Scion + Dion3 / MuonH configs,
opt-in Zephon 0.2.1 Trial elastic-determinism dataloader smoke check, and RunLog `preflight_check`."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

MIN_TE_VERSION = (2, 21, 0)
MIN_CUTLASS_DSL_VERSION = (4, 8, 0)
SUPPORTED_SM_RHT = ("sm100", "sm103", "sm120", "sm121")


def _parse_ver_tuple(raw: Any) -> Tuple[int, ...]:
    nums = re.findall(r"\d+", str(raw or ""))
    return tuple(int(x) for x in nums[:3]) if nums else ()


def partition_params_by_geometry(param_shapes: Dict[str, List[int]]) -> Dict[str, List[str]]:
    """Route hidden 2D matrices to Muon/NorMuon/MuonH/Dion3; keep embeddings, lm_head, and 1D norms on AdamW."""
    muon_2d, adamw_other = [], []
    for name, shape in sorted(param_shapes.items()):
        low = name.lower()
        if len(shape) == 2 and not any(k in low for k in ("embed", "wte", "wpe", "lm_head", "head")):
            muon_2d.append(name)
        else:
            adamw_other.append(name)
    return {"muon_or_normuon": muon_2d, "adamw": adamw_other}


def _is_finite_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def validate_nvfp4_four_pillars(cfg: Dict[str, object]) -> Dict[str, object]:
    """Assert all 4 required pillars for stable NVFP4 pretraining (arXiv:2509.25149)."""
    missing = []
    if not cfg.get("rht_16x16_wgrad"):
        missing.append("rht_16x16_wgrad (16x16 Random Hadamard Transform on Wgrad)")
    if not cfg.get("weight_2d_16x16_block"):
        missing.append("weight_2d_16x16_block (square 2D weight block scaling)")
    if cfg.get("stochastic_rounding") != "gradients_only":
        missing.append("stochastic_rounding='gradients_only' (never SR on forward activations)")
    hp_pct = cfg.get("high_precision_linear_pct", 0.0)
    if not _is_finite_num(hp_pct) or float(hp_pct) < 12.0:
        missing.append("high_precision_linear_pct >= 12% (~15% sensitive layers in MXFP8/BF16)")
    return {"ok": len(missing) == 0, "missing_pillars": missing}


def validate_te_221_nvfp4(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Validate Transformer Engine 2.21.0 NVFP4 settings (`UE5M3`, SM120/121 RHT, `nvidia-cutlass-dsl >= 4.8.0`)."""
    base = validate_nvfp4_four_pillars(cfg)
    issues: List[str] = list(base["missing_pillars"])

    te_ver_raw = cfg.get("te_version")
    te_ver = _parse_ver_tuple(te_ver_raw)
    if not te_ver or te_ver < MIN_TE_VERSION:
        issues.append(f"te_version must be >= 2.21.0 (got {te_ver_raw!r})")

    scale_fmt = str(cfg.get("block_scale_format") or "").strip().upper()
    if scale_fmt not in ("UE5M3", "UE4M3"):
        issues.append(f"block_scale_format must be 'UE5M3' (TE 2.21.0 NVFP4) or 'UE4M3' (got {scale_fmt!r})")

    sm_arch = str(cfg.get("sm_arch") or "").strip().lower().replace("_", "")
    if sm_arch and sm_arch not in SUPPORTED_SM_RHT:
        issues.append(f"sm_arch {sm_arch!r} is not in supported Blackwell/SM120-121 RHT targets {SUPPORTED_SM_RHT}")
    if sm_arch in ("sm120", "sm121") and not cfg.get("rht_16x16_wgrad"):
        issues.append(f"{sm_arch} NVFP4 requires rht_16x16_wgrad=True")

    dsl_raw = cfg.get("cutlass_dsl_version") or cfg.get("nvidia_cutlass_dsl_version")
    dsl_ver = _parse_ver_tuple(dsl_raw)
    if not dsl_ver or dsl_ver < MIN_CUTLASS_DSL_VERSION:
        issues.append(f"nvidia-cutlass-dsl version must be >= 4.8.0 (got {dsl_raw!r})")

    return {
        "ok": len(issues) == 0,
        "te_version": str(te_ver_raw or ""),
        "block_scale_format": scale_fmt,
        "sm_arch": sm_arch,
        "cutlass_dsl_version": str(dsl_raw or ""),
        "ue5m3_enabled": scale_fmt == "UE5M3",
        "issues": issues,
    }


def validate_complete_scaling_and_optimizer(
    cfg: Dict[str, Any],
    param_shapes: Optional[Dict[str, Sequence[int]]] = None,
) -> Dict[str, Any]:
    """Validate CompleteP / Complete(d)P / Complete Scion depth scaling + Dion3 / MuonH optimizer rules.

    Delegates cleanly to `nnharness.scaling` when available, with an equivalent pure-stdlib fallback.
    """
    mode = str(cfg.get("scaling_mode") or cfg.get("mode") or "complete_d_p").strip().lower()
    opt_name = str(cfg.get("optimizer") or "dion3").strip().lower()

    # Try delegating to nnharness.scaling when present in sys.path / installed package
    try:
        from nnharness import scaling as _nn_scaling  # type: ignore
        norm_cfg = dict(cfg)
        if "rms_match" in norm_cfg and "rms_scale" not in norm_cfg:
            norm_cfg["rms_scale"] = norm_cfg["rms_match"]
        if mode == "complete_scion" and "norm_type" not in norm_cfg and norm_cfg.get("spectral_norm_constraint") is True:
            norm_cfg["norm_type"] = "spectral"
        sc_res = _nn_scaling.validate_complete_scaling(norm_cfg, mode=mode)
        opt_res = _nn_scaling.validate_dion_muon_config(norm_cfg, param_shapes=param_shapes)
        return {
            "ok": bool(sc_res.get("ok") and opt_res.get("ok")),
            "delegated_to": "nnharness.scaling",
            "scaling": sc_res,
            "optimizer": opt_res,
            "issues": list(sc_res.get("issues") or []) + list(opt_res.get("issues") or []),
        }
    except Exception:  # noqa: BLE001
        pass

    issues: List[str] = []
    alpha = float(cfg.get("alpha", 1.0 if mode == "complete_p" else 0.75))
    l0 = int(cfg.get("proxy_depth", cfg.get("base_depth", 4)))
    l1 = int(cfg.get("target_depth", cfg.get("num_layers", 32)))
    if l0 < 1 or l1 < 1:
        issues.append(f"proxy_depth ({l0}) and target_depth ({l1}) must be >= 1")
    if mode == "complete_p":
        if abs(alpha - 1.0) > 1e-6:
            issues.append(f"CompleteP requires alpha == 1.0 (got {alpha})")
    elif mode in ("complete_d_p", "complete(d)p"):
        if not (0.5 <= alpha <= 1.0):
            issues.append(f"Complete(d)P requires 0.5 <= alpha <= 1.0 (got {alpha})")
        if cfg.get("qk_norm") is False:
            issues.append("Complete(d)P strongly requires qk_norm=True for deep attention stability")
    elif mode == "complete_scion":
        if not cfg.get("spectral_norm_constraint", True):
            issues.append("Complete Scion requires spectral_norm_constraint=True")
        if not (0.5 <= alpha <= 1.0):
            issues.append(f"Complete Scion requires 0.5 <= alpha <= 1.0 (got {alpha})")
    else:
        issues.append(f"unsupported scaling_mode {mode!r} (expected complete_p, complete_d_p, or complete_scion)")

    depth_ratio = float(l1) / float(max(1, l0))
    residual_scale = float(l1) ** (-alpha)

    # Optimizer validation (Dion3 / MuonH / Muon / NorMuon)
    opt_issues: List[str] = []
    if opt_name not in ("dion3", "muonh", "muon", "normuon"):
        opt_issues.append(f"unsupported spectral optimizer {opt_name!r}")
    rms_match = float(cfg.get("rms_match", 0.2))
    if not (0.1 <= rms_match <= 0.4) and not cfg.get("adjust_lr_fn"):
        opt_issues.append(f"rms_match ({rms_match}) outside recommended [0.1, 0.4] band without adjust_lr_fn")
    if opt_name == "muonh" and float(cfg.get("weight_decay", 0.0)) > 0.0:
        opt_issues.append("MuonH operates on the Frobenius sphere and must set decoupled weight_decay == 0.0")
    if opt_name == "dion3":
        frac = float(cfg.get("submatrix_fraction", 0.25))
        if not (0.0 < frac <= 1.0):
            opt_issues.append(f"Dion3 submatrix_fraction must be in (0, 1], got {frac}")
        if cfg.get("error_feedback") is False:
            opt_issues.append("Dion3 requires error_feedback=True for compressed low-rank updates")

    routed = list(cfg.get("muon_params") or [])
    for p in routed:
        low = str(p).lower()
        if any(k in low for k in ("embed", "wte", "wpe", "lm_head", "head")):
            opt_issues.append(f"parameter {p!r} must stay on AdamW, never routed to {opt_name}")

    part = partition_params_by_geometry({k: list(v) for k, v in (param_shapes or {}).items()}) if param_shapes else None
    all_issues = issues + opt_issues
    return {
        "ok": len(all_issues) == 0,
        "delegated_to": "builtin_fallback",
        "scaling": {
            "ok": len(issues) == 0,
            "mode": mode,
            "alpha": alpha,
            "depth_ratio": round(depth_ratio, 6),
            "expected_residual_scale": round(residual_scale, 8),
            "issues": issues,
        },
        "optimizer": {
            "ok": len(opt_issues) == 0,
            "optimizer": opt_name,
            "rms_match": rms_match,
            "partition": part,
            "issues": opt_issues,
        },
        "issues": all_issues,
    }


def _batch_digest(batch: Any) -> str:
    blob = json.dumps(batch, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def smoke_check_zephon_dataloader(
    batches_a: Sequence[Any],
    batches_b: Sequence[Any],
    *,
    world_size_a: int = 1,
    world_size_b: int = 1,
    grad_accum_a: int = 1,
    grad_accum_b: int = 1,
    micro_bs_a: int = 1,
    micro_bs_b: int = 1,
) -> Dict[str, Any]:
    """Opt-in Zephon 0.2.1 Trial elastic-determinism dataloader smoke check across world-size rescaling."""
    try:
        from nnharness import determinism as _nn_det  # type: ignore
        res = _nn_det.check_elastic_determinism(
            batches_a,
            batches_b,
            world_size_a=world_size_a,
            world_size_b=world_size_b,
            grad_accum_a=grad_accum_a,
            grad_accum_b=grad_accum_b,
            micro_bs_a=micro_bs_a,
            micro_bs_b=micro_bs_b,
        )
        res = dict(res)
        res["trial_tool"] = "zephon>=0.2.1"
        res["delegated_to"] = "nnharness.determinism"
        return res
    except Exception:  # noqa: BLE001
        pass

    gbs_a = int(world_size_a) * int(grad_accum_a) * int(micro_bs_a)
    gbs_b = int(world_size_b) * int(grad_accum_b) * int(micro_bs_b)
    issues: List[str] = []
    if gbs_a != gbs_b:
        issues.append(f"effective global batch size mismatch: {gbs_a} != {gbs_b}")
    ha = [_batch_digest(x) for x in batches_a]
    hb = [_batch_digest(x) for x in batches_b]
    first_div: Optional[int] = None
    for idx in range(min(len(ha), len(hb))):
        if ha[idx] != hb[idx]:
            first_div = idx
            break
    if first_div is None and len(ha) != len(hb):
        first_div = min(len(ha), len(hb))
    if first_div is not None:
        issues.append(f"batch_sha256 diverged at step {first_div}")
    ok = len(issues) == 0 and len(ha) > 0
    return {
        "ok": ok,
        "trial_tool": "zephon>=0.2.1",
        "delegated_to": "builtin_fallback",
        "determinism_tier": "bit_exact" if ok else "drifted",
        "global_batch_size_a": gbs_a,
        "global_batch_size_b": gbs_b,
        "steps_compared": min(len(ha), len(hb)),
        "first_divergent_step": first_div,
        "issues": issues,
    }


def evaluate_run_artifact(run_dir: Path) -> Dict[str, object]:
    """Validate an exported pretrain smoke artifact (`artifact.json`) for independent scoring."""
    art_path = run_dir / "artifact.json"
    if not art_path.is_file():
        return {"ok": False, "error": f"missing artifact.json in {run_dir}"}
    data = json.loads(art_path.read_text(encoding="utf-8"))
    shapes = data.get("param_shapes") or {}
    part = partition_params_by_geometry(shapes) if shapes else data.get("partition") or {}
    nvfp4 = validate_nvfp4_four_pillars(data.get("nvfp4_config") or {})
    preflight = data.get("preflight") or {}
    val_bpb = data.get("val_bpb")
    val_bpb_ok = _is_finite_num(val_bpb) and float(val_bpb) > 0.0
    raw_vram = data.get("vram_gb", 0.0)
    ok = bool(
        nvfp4["ok"]
        and preflight.get("ok") is True
        and len(part.get("muon_or_normuon") or []) >= 1
        and len(part.get("adamw") or []) >= 1
        and val_bpb_ok
    )
    return {
        "ok": ok,
        "val_bpb": round(float(val_bpb), 6) if _is_finite_num(val_bpb) else None,
        "preflight_ok": bool(preflight.get("ok")),
        "mutated_tensors": preflight.get("mutated_tensors"),
        "checked_tensors": preflight.get("checked_tensors"),
        "nvfp4_ok": bool(nvfp4["ok"]),
        "muon_2d_count": len(part.get("muon_or_normuon") or []),
        "adamw_other_count": len(part.get("adamw") or []),
        "vram_gb": float(raw_vram) if _is_finite_num(raw_vram) else 0.0,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--check-te", action="store_true", help="Validate TE 2.21.0 UE5M3 NVFP4 / SM120-121 RHT config")
    ap.add_argument("--check-scaling", action="store_true", help="Validate CompleteP/Complete(d)P/Complete Scion + Dion3/MuonH")
    ap.add_argument("--check-zephon", action="store_true", help="Run opt-in Zephon 0.2.1 Trial elastic dataloader smoke check")
    ap.add_argument("--eval", dest="eval_dir", help="run directory containing artifact.json to evaluate")
    a = ap.parse_args(argv)
    if a.eval_dir:
        out = evaluate_run_artifact(Path(a.eval_dir))
        print(json.dumps(out, indent=2))
        return 0 if out.get("ok") else 1

    shapes = {
        "tok_embeddings.weight": [50257, 768],
        "layers.0.attn.qkv.weight": [2304, 768],
        "layers.0.mlp.gate_up.weight": [4096, 768],
        "layers.0.norm.weight": [768],
        "lm_head.weight": [50257, 768],
    }
    part = partition_params_by_geometry(shapes)
    nvfp4 = validate_nvfp4_four_pillars({
        "rht_16x16_wgrad": True,
        "weight_2d_16x16_block": True,
        "stochastic_rounding": "gradients_only",
        "high_precision_linear_pct": 15.0,
    })
    out: Dict[str, Any] = {
        "ok": bool(nvfp4["ok"] and len(part["muon_or_normuon"]) == 2),
        "partition": part,
        "nvfp4": nvfp4,
    }
    if a.check_te:
        te_res = validate_te_221_nvfp4({
            "te_version": "2.21.0",
            "block_scale_format": "UE5M3",
            "sm_arch": "sm120",
            "cutlass_dsl_version": "4.8.0",
            "rht_16x16_wgrad": True,
            "weight_2d_16x16_block": True,
            "stochastic_rounding": "gradients_only",
            "high_precision_linear_pct": 15.0,
        })
        out["te_221"] = te_res
        out["ok"] = bool(out["ok"] and te_res["ok"])
    if a.check_scaling:
        sc_res = validate_complete_scaling_and_optimizer(
            {
                "scaling_mode": "complete_d_p",
                "alpha": 0.75,
                "proxy_depth": 4,
                "target_depth": 32,
                "qk_norm": True,
                "optimizer": "dion3",
                "rms_scale": 0.2,
                "submatrix_fraction": 0.25,
                "error_feedback": True,
            },
            param_shapes=shapes,
        )
        out["scaling_optimizer"] = sc_res
        out["ok"] = bool(out["ok"] and sc_res["ok"])
    if a.check_zephon:
        sample = [{"step": 0, "ids": [1, 2, 3, 4]}, {"step": 1, "ids": [5, 6, 7, 8]}]
        zeph_res = smoke_check_zephon_dataloader(
            sample, sample, world_size_a=2, grad_accum_a=4, micro_bs_a=2,
            world_size_b=4, grad_accum_b=2, micro_bs_b=2,
        )
        out["zephon_trial"] = zeph_res
        out["ok"] = bool(out["ok"] and zeph_res["ok"])

    print(json.dumps(out, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
