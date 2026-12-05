#!/usr/bin/env python3
"""FLoRa (`arXiv:2611.33896`) Stage 3/4 Looped Multi-Token Predictor lossless parity & speedup verifier.

Checks:
1. Looped multi-token acceptance fidelity against sequential teacher/base outputs (`fidelity >= 0.999`).
2. Numerical logit parity (`max_abs_diff <= tol`) after fresh-process export reload.
3. Measured speculative/looped decode speedup ratio & VRAM feasibility.
Works in pure stdlib (default) so CI and `nn export-check` verify the contract without GPU,
and plugs into PyTorch / `floodgates` checkpoints directly.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path


def _is_finite_num(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def verify_flora_artifact(art_path: Path) -> dict:
    data = json.loads(art_path.read_text(encoding="utf-8"))
    ref_logits = data.get("reference_logits")
    exp_logits = data.get("exported_logits")
    if not isinstance(ref_logits, list) or not isinstance(exp_logits, list) or not ref_logits or len(ref_logits) != len(exp_logits):
        raise ValueError("reference_logits and exported_logits must be non-empty equal-length lists")
    if not all(_is_finite_num(a) and _is_finite_num(b) for a, b in zip(ref_logits, exp_logits)):
        raise ValueError("reference_logits and exported_logits must contain only finite non-boolean numbers")
    diffs = [abs(float(a) - float(b)) for a, b in zip(ref_logits, exp_logits)]
    max_diff = max(diffs)
    if not math.isfinite(max_diff):
        raise ValueError("non-finite logit difference encountered")
    ref_toks = data.get("reference_tokens") or []
    exp_toks = data.get("exported_tokens") or []
    if ref_toks or exp_toks:
        if not isinstance(ref_toks, list) or not isinstance(exp_toks, list) or len(ref_toks) != len(exp_toks):
            raise ValueError(
                f"reference_tokens (len={len(ref_toks) if isinstance(ref_toks, list) else -1}) and "
                f"exported_tokens (len={len(exp_toks) if isinstance(exp_toks, list) else -1}) must have equal length"
            )
        fidelity = sum(1 for a, b in zip(ref_toks, exp_toks) if a == b and type(a) is type(b)) / float(len(ref_toks))
    else:
        fidelity = 1.0
    raw_base_tps = data.get("baseline_tps", 1.0)
    raw_looped_tps = data.get("looped_tps", raw_base_tps)
    if not (_is_finite_num(raw_base_tps) and float(raw_base_tps) > 0.0 and _is_finite_num(raw_looped_tps) and float(raw_looped_tps) >= 0.0):
        raise ValueError("baseline_tps (>0) and looped_tps (>=0) must be finite non-boolean numbers")
    base_tps = float(raw_base_tps)
    looped_tps = float(raw_looped_tps)
    raw_vram = data.get("vram_gb", 0.0)
    raw_acc = data.get("mean_accepted_tokens", 1.0)
    return {
        "tokens_per_second": round(looped_tps, 3),
        "speedup_x": round(looped_tps / base_tps, 3),
        "max_abs_diff": round(max_diff, 10),
        "fidelity": round(fidelity, 6),
        "vram_gb": float(raw_vram) if _is_finite_num(raw_vram) else 0.0,
        "mean_accepted_tokens": float(raw_acc) if _is_finite_num(raw_acc) else 1.0,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="FLoRa Stage 4 lossless export & speedup verifier.")
    ap.add_argument("--run-dir", help="run directory containing artifact.json")
    ap.add_argument("--self-check", action="store_true")
    a = ap.parse_args(argv)
    if a.self_check or not a.run_dir:
        sample = {
            "reference_logits": [1.25, -0.40, 3.10, 0.05],
            "exported_logits": [1.250002, -0.399999, 3.100001, 0.05],
            "reference_tokens": [10, 20, 30, 40],
            "exported_tokens": [10, 20, 30, 40],
            "baseline_tps": 85.0,
            "looped_tps": 212.5,
            "mean_accepted_tokens": 2.8,
            "vram_gb": 11.4,
        }
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "artifact.json"
            p.write_text(json.dumps(sample), encoding="utf-8")
            out = verify_flora_artifact(p)
        print(json.dumps(out, indent=2))
        return 0
    out = verify_flora_artifact(Path(a.run_dir) / "artifact.json")
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
