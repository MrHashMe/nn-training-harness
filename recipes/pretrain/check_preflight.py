#!/usr/bin/env python3
"""Pretrain recipe helper: verifies 4-pillar NVFP4 config, tensor-geometry optimizer partitioning
(2D hidden -> Muon/NorMuon, 1D/embed/lm_head -> AdamW), and RunLog `preflight_check`."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List


def partition_params_by_geometry(param_shapes: Dict[str, List[int]]) -> Dict[str, List[str]]:
    """Route hidden 2D matrices to Muon/NorMuon; keep embeddings, lm_head, and 1D norms on AdamW."""
    muon_2d, adamw_other = [], []
    for name, shape in sorted(param_shapes.items()):
        low = name.lower()
        if len(shape) == 2 and not any(k in low for k in ("embed", "wte", "wpe", "lm_head", "head")):
            muon_2d.append(name)
        else:
            adamw_other.append(name)
    return {"muon_or_normuon": muon_2d, "adamw": adamw_other}


def validate_nvfp4_four_pillars(cfg: Dict[str, object]) -> Dict[str, object]:
    """Assert all 4 required pillars for stable NVFP4 pretraining (arXiv:2509.25149)."""
    missing = []
    if not cfg.get("rht_16x16_wgrad"):
        missing.append("rht_16x16_wgrad (16x16 Random Hadamard Transform on Wgrad)")
    if not cfg.get("weight_2d_16x16_block"):
        missing.append("weight_2d_16x16_block (square 2D weight block scaling)")
    if cfg.get("stochastic_rounding") != "gradients_only":
        missing.append("stochastic_rounding='gradients_only' (never SR on forward activations)")
    if float(cfg.get("high_precision_linear_pct", 0.0)) < 12.0:
        missing.append("high_precision_linear_pct >= 12% (~15% sensitive layers in MXFP8/BF16)")
    return {"ok": len(missing) == 0, "missing_pillars": missing}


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
    ok = bool(
        nvfp4["ok"]
        and preflight.get("ok") is True
        and len(part.get("muon_or_normuon") or []) >= 1
        and len(part.get("adamw") or []) >= 1
        and isinstance(val_bpb, (int, float))
        and val_bpb > 0
    )
    return {
        "ok": ok,
        "val_bpb": round(float(val_bpb), 6) if isinstance(val_bpb, (int, float)) else None,
        "preflight_ok": bool(preflight.get("ok")),
        "mutated_tensors": preflight.get("mutated_tensors"),
        "checked_tensors": preflight.get("checked_tensors"),
        "nvfp4_ok": bool(nvfp4["ok"]),
        "muon_2d_count": len(part.get("muon_or_normuon") or []),
        "adamw_other_count": len(part.get("adamw") or []),
        "vram_gb": float(data.get("vram_gb") or 0.0),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--eval", dest="eval_dir", help="run directory containing artifact.json to evaluate")
    a = ap.parse_args(argv)
    if a.eval_dir:
        out = evaluate_run_artifact(Path(a.eval_dir))
        print(json.dumps(out, indent=2))
        return 0 if out.get("ok") else 1
    part = partition_params_by_geometry({
        "tok_embeddings.weight": [50257, 768],
        "layers.0.attn.qkv.weight": [2304, 768],
        "layers.0.mlp.gate_up.weight": [4096, 768],
        "layers.0.norm.weight": [768],
        "lm_head.weight": [50257, 768],
    })
    nvfp4 = validate_nvfp4_four_pillars({
        "rht_16x16_wgrad": True,
        "weight_2d_16x16_block": True,
        "stochastic_rounding": "gradients_only",
        "high_precision_linear_pct": 15.0,
    })
    out = {"ok": bool(nvfp4["ok"] and len(part["muon_or_normuon"]) == 2), "partition": part, "nvfp4": nvfp4}
    print(json.dumps(out, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
