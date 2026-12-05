#!/usr/bin/env python3
"""Autoresearch-compatible trainer adapter (Codex Rank 4).

Key guarantees over stock upstream `train.py`:
1. Reproduces seed=42 baseline by default, AND propagates explicit `--seed` / `$EXP_SEED`
   into both weight initialization and mini-batch data order.
2. Tracks DUAL clocks:
   - `train_s`: upstream-compatible accumulator advancing ONLY when `step > warmup_steps` (default 10)
   - `wall_s`: full end-to-end wall-clock from launch through warmup, training, and artifact export
3. Exports a schema-validated checkpoint (`artifact.json`) to `$EXP_RUN_DIR` (or `--output-dir`)
   so `independent_eval.py` / `expctl score` independently rescores the saved artifact!
4. Supports pure-Python CPU mode (default, zero deps) AND PyTorch CUDA/CPU mode (`--backend torch`).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
KIT_ROOT = HERE.parents[1]
SCRIPTS = KIT_ROOT / ".claude" / "skills" / "nn-training" / "scripts"
for p in (str(HERE), str(SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from model_factory import (  # noqa: E402
    DEFAULT_TRAIN_TEXT,
    DEFAULT_VAL_TEXT,
    UPSTREAM_REV,
    BigramLM,
    ByteTokenizer,
    compute_val_bpb_from_logits,
    dataset_fingerprint,
)
from runlog import RunLog  # noqa: E402


def train_pure_python(model: BigramLM, tokens: list, steps: int, lr: float, seed: int, warmup_steps: int) -> dict:
    rng = random.Random(seed + 10007)
    n = len(tokens) - 1
    train_s = 0.0
    batch_size = min(32, max(1, n))
    for step in range(1, steps + 1):
        t_step = time.perf_counter()
        indices = [rng.randrange(0, n) for _ in range(batch_size)]
        scale = lr / float(batch_size)
        for idx in indices:
            x, y = tokens[idx], tokens[idx + 1]
            logits = model.logits_for(x)
            m = max(logits)
            exps = [math.exp(v - m) for v in logits]
            s = sum(exps)
            row = model.weights[x]
            b = model.bias
            for j in range(model.vocab_size):
                grad = exps[j] / s - (1.0 if j == y else 0.0)
                delta = scale * grad
                row[j] -= delta
                b[j] -= 0.1 * delta
        dt = time.perf_counter() - t_step
        if step > warmup_steps:
            train_s += dt
    return {"steps": steps, "train_s": round(train_s, 4), "backend": "stdlib-cpu", "device": "cpu", "vram_gb": 0.0}


def select_device(torch_mod=None, force_device=None):
    """Select best available PyTorch accelerator: cuda -> mps -> xpu -> cpu."""
    if torch_mod is None:
        import torch as torch_mod  # type: ignore
    if force_device:
        return torch_mod.device(force_device)
    cuda = getattr(torch_mod, "cuda", None)
    if cuda is not None and getattr(cuda, "is_available", lambda: False)():
        return torch_mod.device("cuda")
    backends = getattr(torch_mod, "backends", None)
    mps = getattr(backends, "mps", None) if backends is not None else None
    if mps is not None and getattr(mps, "is_available", lambda: False)():
        return torch_mod.device("mps")
    xpu = getattr(torch_mod, "xpu", None)
    if xpu is not None and getattr(xpu, "is_available", lambda: False)():
        return torch_mod.device("xpu")
    return torch_mod.device("cpu")


def train_torch(model: BigramLM, tokens: list, steps: int, lr: float, seed: int, warmup_steps: int,
                force_device=None) -> dict:
    import torch  # type: ignore

    torch.manual_seed(seed)
    device = select_device(torch, force_device=force_device)
    if device.type == "cuda":
        torch.cuda.manual_seed_all(seed)
        torch.cuda.reset_peak_memory_stats()
    elif device.type == "mps":
        mps_mod = getattr(torch, "mps", None)
        if mps_mod is not None and hasattr(mps_mod, "manual_seed"):
            mps_mod.manual_seed(seed)
    elif device.type == "xpu":
        xpu_mod = getattr(torch, "xpu", None)
        if xpu_mod is not None and hasattr(xpu_mod, "manual_seed_all"):
            xpu_mod.manual_seed_all(seed)
        if xpu_mod is not None and hasattr(xpu_mod, "reset_peak_memory_stats"):
            xpu_mod.reset_peak_memory_stats()

    w = torch.tensor(model.weights, dtype=torch.float32, device=device, requires_grad=True)
    b = torch.tensor(model.bias, dtype=torch.float32, device=device, requires_grad=True)
    tok = torch.tensor(tokens, dtype=torch.long, device=device)
    n = len(tokens) - 1
    batch_size = min(64, max(1, n))
    gen = torch.Generator(device="cpu").manual_seed(seed + 10007)
    train_s = 0.0

    for step in range(1, steps + 1):
        t_step = time.perf_counter()
        idx = torch.randint(0, n, (batch_size,), generator=gen).to(device)
        x = tok[idx]
        y = tok[idx + 1]
        logits = w[x] + b
        loss = torch.nn.functional.cross_entropy(logits, y)
        loss.backward()
        with torch.no_grad():
            w -= lr * w.grad
            b -= (0.1 * lr) * b.grad
            w.grad.zero_()
            b.grad.zero_()
        if device.type == "cuda":
            torch.cuda.synchronize()
        elif device.type == "mps":
            mps_mod = getattr(torch, "mps", None)
            if mps_mod is not None and hasattr(mps_mod, "synchronize"):
                mps_mod.synchronize()
        elif device.type == "xpu":
            xpu_mod = getattr(torch, "xpu", None)
            if xpu_mod is not None and hasattr(xpu_mod, "synchronize"):
                xpu_mod.synchronize()
        dt = time.perf_counter() - t_step
        if step > warmup_steps:
            train_s += dt

    model.weights = w.detach().cpu().tolist()
    model.bias = b.detach().cpu().tolist()
    if device.type == "cuda":
        vram_gb = round(torch.cuda.max_memory_allocated() / 1e9, 4)
        dev_name = torch.cuda.get_device_name(0)
    elif device.type == "mps":
        mps_mod = getattr(torch, "mps", None)
        vram_gb = round(float(mps_mod.current_allocated_memory()) / 1e9, 4) if (mps_mod and hasattr(mps_mod, "current_allocated_memory")) else 0.0
        dev_name = "apple-mps"
    elif device.type == "xpu":
        xpu_mod = getattr(torch, "xpu", None)
        vram_gb = round(float(xpu_mod.max_memory_allocated()) / 1e9, 4) if (xpu_mod and hasattr(xpu_mod, "max_memory_allocated")) else 0.0
        dev_name = str(xpu_mod.get_device_name(0)) if (xpu_mod and hasattr(xpu_mod, "get_device_name")) else "intel-xpu"
    else:
        vram_gb = 0.0
        dev_name = "cpu"
    return {"steps": steps, "train_s": round(train_s, 4), "backend": "torch", "device": dev_name, "vram_gb": vram_gb}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Autoresearch-compatible trainer with dual clocks & artifact export.")
    ap.add_argument("--seed", type=int, default=None, help="RNG seed (default: $EXP_SEED or 42)")
    ap.add_argument("--steps", type=int, default=40)
    ap.add_argument("--lr", type=float, default=1.5)
    ap.add_argument("--warmup-steps", type=int, default=10, help="steps excluded from upstream train_s clock")
    ap.add_argument("--backend", choices=("auto", "stdlib", "torch"), default="stdlib")
    ap.add_argument("--device", default=None, help="override PyTorch device (e.g. cuda, mps, xpu, or cpu)")
    ap.add_argument("--output-dir", help="run artifact directory (defaults to $EXP_RUN_DIR)")
    ap.add_argument("--train-file", help="optional external UTF-8 training text")
    ap.add_argument("--val-file", help="optional external UTF-8 validation text")
    a = ap.parse_args(argv)

    t_wall0 = time.perf_counter()
    seed = a.seed if a.seed is not None else int(os.environ.get("EXP_SEED") or 42)
    train_text = Path(a.train_file).read_text(encoding="utf-8") if a.train_file else DEFAULT_TRAIN_TEXT
    val_text = Path(a.val_file).read_text(encoding="utf-8") if a.val_file else DEFAULT_VAL_TEXT

    tok = ByteTokenizer()
    train_ids = tok.encode(train_text)
    val_ids = tok.encode(val_text)
    model = BigramLM(vocab_size=tok.vocab_size, seed=seed)

    use_torch = a.backend == "torch"
    if a.backend == "auto":
        try:
            import torch  # noqa: F401
            use_torch = True
        except ImportError:
            use_torch = False

    run_dir = Path(a.output_dir) if a.output_dir else None
    with RunLog(
        run_dir=run_dir,
        name="autoresearch",
        config={"seed": seed, "steps": a.steps, "lr": a.lr, "backend": "torch" if use_torch else "stdlib",
                "upstream_rev": UPSTREAM_REV, "tokenizer_fp": tok.fingerprint(),
                "train_fp": dataset_fingerprint(train_text), "val_fp": dataset_fingerprint(val_text)},
        seed=seed,
        total_steps=a.steps,
        metric="val_bpb",
        direction="minimize",
    ) as rl:
        stats = (
            train_torch(model, train_ids, a.steps, a.lr, seed, a.warmup_steps, force_device=a.device)
            if use_torch else
            train_pure_python(model, train_ids, a.steps, a.lr, seed, a.warmup_steps)
        )
        native_eval = compute_val_bpb_from_logits(model, val_ids)
        wall_s = round(time.perf_counter() - t_wall0, 4)
        ckpt_path = rl.path("artifact.json")
        model.save_artifact(ckpt_path, {
            "upstream_rev": UPSTREAM_REV,
            "seed": seed,
            "steps": a.steps,
            "lr": a.lr,
            "train_s": stats["train_s"],
            "wall_s": wall_s,
            "backend": stats["backend"],
            "device": stats["device"],
            "vram_gb": stats["vram_gb"],
            "tokenizer_fp": tok.fingerprint(),
            "train_fp": dataset_fingerprint(train_text),
            "val_fp": dataset_fingerprint(val_text),
            "native_val_bpb": native_eval["val_bpb"],
        })
        rl.log(a.steps, val_bpb=native_eval["val_bpb"], train_s=stats["train_s"], wall_s=wall_s)
        rl.checkpoint(ckpt_path, step=a.steps, value=native_eval["val_bpb"], is_best=True, metric="val_bpb")
        print(json.dumps({
            "run_dir": str(rl.dir),
            "artifact": str(ckpt_path),
            "seed": seed,
            "val_bpb": native_eval["val_bpb"],
            "train_s": stats["train_s"],
            "wall_s": wall_s,
            "backend": stats["backend"],
            "device": stats["device"],
            "vram_gb": stats["vram_gb"],
        }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
