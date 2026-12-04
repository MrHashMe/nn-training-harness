#!/usr/bin/env python3
"""Independent frozen logit-based val_bpb scorer for autoresearch artifacts (Codex Rank 4).

Loads ONLY validated weights via the frozen `model_factory.BigramLM.load_artifact`, computes
raw logits on the held-out split, independently computes token cross-entropy loss and exact
UTF-8 byte denominator, and checks numerical parity against the native baseline if recorded.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from model_factory import (  # noqa: E402
    DEFAULT_VAL_TEXT,
    BigramLM,
    ByteTokenizer,
    compute_val_bpb_from_logits,
    dataset_fingerprint,
)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Independent logit-based val_bpb verifier.")
    ap.add_argument("--run-dir", required=True, help="run directory or isolated artifact handoff directory")
    ap.add_argument("--val-file", help="optional held-out UTF-8 evaluation text")
    ap.add_argument("--parity-tol", type=float, default=1e-5)
    a = ap.parse_args(argv)

    rdir = Path(a.run_dir)
    art = rdir / "artifact.json"
    if not art.is_file():
        sys.stderr.write(f"missing_artifact: {art} not found\n")
        return 3

    try:
        model, meta = BigramLM.load_artifact(art)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write(f"invalid_artifact: {e}\n")
        return 4

    val_text = Path(a.val_file).read_text(encoding="utf-8") if a.val_file else DEFAULT_VAL_TEXT
    tok = ByteTokenizer()
    val_ids = tok.encode(val_text)
    res = compute_val_bpb_from_logits(model, val_ids)

    native = meta.get("native_val_bpb")
    parity_diff = abs(res["val_bpb"] - float(native)) if isinstance(native, (int, float)) else None
    parity_ok = parity_diff <= a.parity_tol if parity_diff is not None else None

    out = {
        "val_bpb": res["val_bpb"],
        "score": res["val_bpb"],
        "total_bytes": res["total_bytes"],
        "tokens_evaluated": res["tokens_evaluated"],
        "tokenizer_fp": tok.fingerprint(),
        "val_fp": dataset_fingerprint(val_text),
        "seed": meta.get("seed"),
        "train_s": meta.get("train_s"),
        "wall_s": meta.get("wall_s"),
        "vram_gb": meta.get("vram_gb", 0.0),
        "native_val_bpb": native,
        "parity_diff": round(parity_diff, 10) if parity_diff is not None else None,
        "parity_ok": parity_ok,
    }
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
