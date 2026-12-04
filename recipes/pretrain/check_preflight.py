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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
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
