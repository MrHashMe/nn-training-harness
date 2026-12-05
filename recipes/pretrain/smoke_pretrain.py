#!/usr/bin/env python3
"""2026 SOTA Pretraining Smoke Trainer (`recipes/pretrain/smoke_pretrain.py`).

Demonstrates the full `recipes/pretrain` contract end-to-end on PyTorch (RTX 5090 CUDA or CPU)
with a clean stdlib/offline fallback (`--backend stdlib`):
  1. Tensor-geometry optimizer partitioning (`partition_params_by_geometry`):
     - 2D hidden weight matrices -> NorMuon + Cautious Weight Decay (Newton-Schulz orthogonalized
       momentum + row-wise RMS normalization + sign-aligned cautious weight decay)
     - 1D RMSNorm weights, token embeddings, and `lm_head` -> AdamW
  2. Warmup-Stable-Decay (WSD) learning-rate schedule across both optimizer groups.
  3. Mandatory `runlog.preflight_check(..., unigram_floor=7.66)` asserting finite initial loss
     and 100% mutation across every trainable `requires_grad` parameter after step 1.
  4. 4-pillar NVFP4 config validation + `RunLog` provenance + `artifact.json` export compatible
     with `recipes/pretrain/check_preflight.py --eval <run_dir>`.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
KIT_ROOT = HERE.parents[1]
SCRIPTS = KIT_ROOT / ".claude" / "skills" / "nn-training" / "scripts"
for p in (str(HERE), str(SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from check_preflight import (  # noqa: E402
    partition_params_by_geometry,
    validate_nvfp4_four_pillars,
)
from runlog import RunLog, preflight_check  # noqa: E402

SAMPLE_TRAIN_TEXT = (
    "Neural network pretraining with tensor-geometry optimizer partitioning routes two-dimensional "
    "hidden matrices to orthogonalized NorMuon with cautious weight decay while keeping token "
    "embeddings, normalization scales, and output projections on AdamW under a warmup-stable-decay "
    "learning-rate schedule. Verified checkpoints and reproducible seeds make every improvement real.\n"
) * 16

SAMPLE_VAL_TEXT = (
    "Tensor-geometry optimizer partitioning routes hidden weight matrices to NorMuon and keeps "
    "embeddings and normalization weights on AdamW under warmup-stable-decay scheduling.\n"
) * 6

DEFAULT_NVFP4_CFG = {
    "rht_16x16_wgrad": True,
    "weight_2d_16x16_block": True,
    "stochastic_rounding": "gradients_only",
    "high_precision_linear_pct": 15.0,
}


def wsd_lr_multiplier(step: int, total_steps: int, warmup_frac: float = 0.15, decay_frac: float = 0.25,
                      min_scale: float = 0.1) -> float:
    """Warmup-Stable-Decay (WSD) schedule multiplier in [min_scale, 1.0]."""
    total = max(1, int(total_steps))
    s = max(0, min(int(step), total))
    w_steps = max(1, int(round(total * warmup_frac)))
    d_steps = max(1, int(round(total * decay_frac)))
    decay_start = max(w_steps, total - d_steps)
    if s < w_steps:
        return max(min_scale, float(s + 1) / float(w_steps))
    if s < decay_start:
        return 1.0
    prog = float(s - decay_start) / float(max(1, total - decay_start))
    return min_scale + (1.0 - min_scale) * 0.5 * (1.0 + math.cos(math.pi * min(1.0, prog)))


def _encode_ascii(text: str, vocab_size: int = 128) -> List[int]:
    return [min(vocab_size - 1, b) for b in text.encode("utf-8")]


def run_stdlib_fallback(steps: int, seed: int, run_dir: Path) -> Dict[str, Any]:
    """Offline zero-PyTorch fallback exercising geometry split, WSD, NVFP4 pillars & preflight_check."""
    t0 = time.perf_counter()

    class _MockParam:
        def __init__(self, shape: List[int], val: float):
            self.shape = shape
            self.val = float(val)
            self.requires_grad = True
            self.grad = 0.0

        def numel(self) -> int:
            n = 1
            for d in self.shape:
                n *= d
            return n

        def detach(self) -> "_MockParam":
            return self

        def clone(self) -> "_MockParam":
            return _MockParam(self.shape, self.val)

        def __sub__(self, other: "_MockParam") -> "_MockParam":
            return _MockParam(self.shape, self.val - other.val)

        def abs(self) -> "_MockParam":
            return _MockParam(self.shape, abs(self.val))

        def max(self) -> float:
            return self.val

    class _MockLoss:
        def __init__(self, val: float, params: List[_MockParam]):
            self._val = val
            self._params = params

        def item(self) -> float:
            return self._val

        def backward(self) -> None:
            for i, p in enumerate(self._params):
                p.grad = 0.25 + 0.01 * (i + 1)

    class _MockLM:
        def __init__(self) -> None:
            self._params = [
                ("tok_embeddings.weight", _MockParam([128, 64], 0.1)),
                ("layers.0.attn.qkv.weight", _MockParam([192, 64], 0.2)),
                ("layers.0.attn.out_proj.weight", _MockParam([64, 64], 0.2)),
                ("layers.0.mlp.fc1.weight", _MockParam([192, 64], 0.2)),
                ("layers.0.mlp.fc2.weight", _MockParam([64, 192], 0.2)),
                ("layers.0.norm.weight", _MockParam([64], 1.0)),
                ("norm.weight", _MockParam([64], 1.0)),
                ("lm_head.weight", _MockParam([128, 64], 0.1)),
            ]
            self._step = 0

        def named_parameters(self) -> List[Tuple[str, _MockParam]]:
            return list(self._params)

        def __call__(self, _batch: Any) -> _MockLoss:
            loss_val = max(0.8, 4.8 - 0.05 * self._step)
            return _MockLoss(loss_val, [p for _, p in self._params])

    model = _MockLM()
    shapes = {n: list(p.shape) for n, p in model.named_parameters()}
    part = partition_params_by_geometry(shapes)

    class _MockDualOpt:
        def __init__(self) -> None:
            self.muon_names = set(part["muon_or_normuon"])
            self.adam_names = set(part["adamw"])
            self.lr_scale = 1.0

        def zero_grad(self) -> None:
            for _, p in model.named_parameters():
                p.grad = 0.0

        def step(self) -> None:
            model._step += 1
            for name, p in model.named_parameters():
                lr = (0.02 if name in self.muon_names else 0.003) * self.lr_scale
                p.val -= lr * p.grad

    opt = _MockDualOpt()
    pf = preflight_check(model, opt, lambda out, _b: out, [1, 2, 3], unigram_floor=7.66)
    nvfp4 = validate_nvfp4_four_pillars(DEFAULT_NVFP4_CFG)
    wsd_samples = []
    init_loss = pf["loss"]
    final_loss = init_loss
    with RunLog(run_dir=run_dir, name="pretrain-smoke", config={"backend": "stdlib", "seed": seed, "steps": steps},
                seed=seed, total_steps=steps, metric="val_bpb", direction="minimize") as rl:
        for step in range(1, steps + 1):
            mult = wsd_lr_multiplier(step, steps)
            opt.lr_scale = mult
            opt.zero_grad()
            loss_obj = model([1, 2, 3])
            loss_obj.backward()
            opt.step()
            final_loss = loss_obj.item()
            if step in (1, max(1, steps // 2), steps):
                wsd_samples.append({"step": step, "lr_mult": round(mult, 4), "loss": round(final_loss, 4)})
            if step % max(1, steps // 4) == 0 or step == steps:
                rl.log(step, train_loss=round(final_loss, 6), val_bpb=round(final_loss / math.log(2.0), 6),
                       lr_mult=round(mult, 4))
        val_bpb = round(final_loss / math.log(2.0), 6)
        wall_s = round(time.perf_counter() - t0, 4)
        art = {
            "schema": "nnharness.pretrain_smoke/v1",
            "backend": "stdlib-cpu",
            "device": "cpu",
            "seed": seed,
            "steps": steps,
            "param_shapes": shapes,
            "partition": part,
            "nvfp4_config": DEFAULT_NVFP4_CFG,
            "nvfp4": nvfp4,
            "preflight": pf,
            "wsd_samples": wsd_samples,
            "init_loss": round(init_loss, 6),
            "final_loss": round(final_loss, 6),
            "val_bpb": val_bpb,
            "vram_gb": 0.0,
            "wall_s": wall_s,
        }
        art_path = rl.path("artifact.json")
        art_path.write_text(json.dumps(art, indent=2) + "\n", encoding="utf-8")
        rl.checkpoint(art_path, step=steps, value=val_bpb, is_best=True, metric="val_bpb")
    return art


def select_device(torch_mod: Any = None, force_device: Optional[str] = None) -> Any:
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


def _sync_device(torch_mod: Any, device: Any) -> None:
    if device.type == "cuda":
        torch_mod.cuda.synchronize()
    elif device.type == "mps":
        mps_mod = getattr(torch_mod, "mps", None)
        if mps_mod is not None and hasattr(mps_mod, "synchronize"):
            mps_mod.synchronize()
    elif device.type == "xpu":
        xpu_mod = getattr(torch_mod, "xpu", None)
        if xpu_mod is not None and hasattr(xpu_mod, "synchronize"):
            xpu_mod.synchronize()


def _device_label(torch_mod: Any, device: Any) -> str:
    if device.type == "cuda":
        return str(torch_mod.cuda.get_device_name(0))
    if device.type == "mps":
        return "apple-mps"
    if device.type == "xpu":
        xpu_mod = getattr(torch_mod, "xpu", None)
        if xpu_mod is not None and hasattr(xpu_mod, "get_device_name"):
            try:
                return str(xpu_mod.get_device_name(0))
            except Exception:  # noqa: BLE001
                pass
        return "intel-xpu"
    return "cpu"


def _device_vram_gb(torch_mod: Any, device: Any) -> float:
    if device.type == "cuda":
        return round(torch_mod.cuda.max_memory_allocated() / 1e9, 4)
    if device.type == "mps":
        mps_mod = getattr(torch_mod, "mps", None)
        if mps_mod is not None and hasattr(mps_mod, "current_allocated_memory"):
            try:
                return round(float(mps_mod.current_allocated_memory()) / 1e9, 4)
            except Exception:  # noqa: BLE001
                pass
    if device.type == "xpu":
        xpu_mod = getattr(torch_mod, "xpu", None)
        if xpu_mod is not None and hasattr(xpu_mod, "max_memory_allocated"):
            try:
                return round(float(xpu_mod.max_memory_allocated()) / 1e9, 4)
            except Exception:  # noqa: BLE001
                pass
    return 0.0


def run_torch_smoke(steps: int, seed: int, run_dir: Path, force_device: Optional[str] = None) -> Dict[str, Any]:
    """Real PyTorch (CUDA / Apple MPS / Intel XPU / CPU) pretraining smoke with NorMuon+CWD, AdamW, WSD & preflight_check."""
    import torch  # type: ignore
    import torch.nn as nn  # type: ignore
    import torch.nn.functional as F  # type: ignore

    t0 = time.perf_counter()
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

    def _newton_schulz_5(g: "torch.Tensor", ns_steps: int = 5) -> "torch.Tensor":
        a, b, c = 3.4445, -4.7750, 2.0315
        x = g.float()
        transposed = x.size(0) > x.size(1)
        if transposed:
            x = x.t()
        x = x / (x.norm() + 1e-7)
        for _ in range(ns_steps):
            a_mat = x @ x.t()
            b_mat = b * a_mat + c * (a_mat @ a_mat)
            x = a * x + b_mat @ x
        if transposed:
            x = x.t()
        # NorMuon per-neuron (row-wise) RMS variance normalization on (out_features, in_features)
        row_rms = x.pow(2).mean(dim=-1, keepdim=True).add(1e-8).sqrt()
        x = x / row_rms
        return x.to(g.dtype)

    class NorMuonCWD(torch.optim.Optimizer):
        """2D hidden-matrix NorMuon + Cautious Weight Decay optimizer."""

        def __init__(self, params, lr: float = 0.02, momentum: float = 0.95, weight_decay: float = 0.01):
            super().__init__(params, dict(lr=lr, momentum=momentum, weight_decay=weight_decay))

        @torch.no_grad()
        def step(self, closure=None):
            loss = closure() if closure is not None else None
            for group in self.param_groups:
                lr = group["lr"]
                beta = group["momentum"]
                wd = group["weight_decay"]
                for p in group["params"]:
                    if p.grad is None:
                        continue
                    g = p.grad
                    st = self.state[p]
                    if "momentum_buffer" not in st:
                        st["momentum_buffer"] = torch.zeros_like(g)
                    buf = st["momentum_buffer"]
                    buf.mul_(beta).add_(g)
                    nesterov = g.add(buf, alpha=beta)
                    upd = _newton_schulz_5(nesterov, ns_steps=5) if p.ndim == 2 else nesterov
                    # Scale update by rectangular aspect ratio sqrt(max(1, rows/cols))
                    if p.ndim == 2:
                        upd = upd * math.sqrt(max(1.0, float(p.size(0)) / float(max(1, p.size(1))))) * 0.2
                    # Cautious Weight Decay: decay only where update & weight share sign
                    if wd > 0.0:
                        mask = (upd * p > 0).to(p.dtype)
                        p.add_(p * mask, alpha=-lr * wd)
                    p.add_(upd, alpha=-lr)
            return loss

    class RMSNorm(nn.Module):
        def __init__(self, dim: int, eps: float = 1e-6):
            super().__init__()
            self.weight = nn.Parameter(torch.ones(dim))
            self.eps = eps

        def forward(self, x: "torch.Tensor") -> "torch.Tensor":
            return x * torch.rsqrt(x.pow(2).mean(-1, keepdim=True) + self.eps) * self.weight

    class TransformerBlock(nn.Module):
        def __init__(self, d_model: int, n_heads: int):
            super().__init__()
            self.n_heads = n_heads
            self.head_dim = d_model // n_heads
            self.norm1 = RMSNorm(d_model)
            self.qkv = nn.Linear(d_model, 3 * d_model, bias=False)
            self.out_proj = nn.Linear(d_model, d_model, bias=False)
            self.norm2 = RMSNorm(d_model)
            self.fc1 = nn.Linear(d_model, 3 * d_model, bias=False)
            self.fc2 = nn.Linear(3 * d_model, d_model, bias=False)

        def forward(self, x: "torch.Tensor") -> "torch.Tensor":
            bsz, seqlen, dim = x.shape
            h = self.norm1(x)
            q, k, v = self.qkv(h).chunk(3, dim=-1)
            q = q.view(bsz, seqlen, self.n_heads, self.head_dim).transpose(1, 2)
            k = k.view(bsz, seqlen, self.n_heads, self.head_dim).transpose(1, 2)
            v = v.view(bsz, seqlen, self.n_heads, self.head_dim).transpose(1, 2)
            attn = F.scaled_dot_product_attention(q, k, v, is_causal=True)
            attn = attn.transpose(1, 2).contiguous().view(bsz, seqlen, dim)
            x = x + self.out_proj(attn)
            x = x + self.fc2(F.silu(self.fc1(self.norm2(x))))
            return x

    class TinyPretrainLM(nn.Module):
        def __init__(self, vocab_size: int = 128, d_model: int = 128, n_heads: int = 4, n_layers: int = 2):
            super().__init__()
            self.tok_embeddings = nn.Embedding(vocab_size, d_model)
            self.layers = nn.ModuleList([TransformerBlock(d_model, n_heads) for _ in range(n_layers)])
            self.norm = RMSNorm(d_model)
            self.lm_head = nn.Linear(d_model, vocab_size, bias=False)

        def forward(self, x: "torch.Tensor") -> "torch.Tensor":
            h = self.tok_embeddings(x)
            for layer in self.layers:
                h = layer(h)
            return self.lm_head(self.norm(h))

    model = TinyPretrainLM(vocab_size=128, d_model=128, n_heads=4, n_layers=2).to(device)
    named = dict(model.named_parameters())
    param_shapes = {n: list(p.shape) for n, p in named.items()}
    part = partition_params_by_geometry(param_shapes)
    muon_params = [named[n] for n in part["muon_or_normuon"]]
    adamw_params = [named[n] for n in part["adamw"]]

    base_muon_lr = 0.025
    base_adamw_lr = 3e-3
    muon_opt = NorMuonCWD(muon_params, lr=base_muon_lr, momentum=0.95, weight_decay=0.01)
    adamw_opt = torch.optim.AdamW(adamw_params, lr=base_adamw_lr, weight_decay=0.01)

    class DualGeometryOptimizer:
        def zero_grad(self) -> None:
            muon_opt.zero_grad(set_to_none=True)
            adamw_opt.zero_grad(set_to_none=True)

        def set_lr_scale(self, mult: float) -> None:
            for g in muon_opt.param_groups:
                g["lr"] = base_muon_lr * mult
            for g in adamw_opt.param_groups:
                g["lr"] = base_adamw_lr * mult

        def step(self) -> None:
            muon_opt.step()
            adamw_opt.step()

    opt = DualGeometryOptimizer()

    train_ids = torch.tensor(_encode_ascii(SAMPLE_TRAIN_TEXT), dtype=torch.long, device=device)
    val_ids = torch.tensor(_encode_ascii(SAMPLE_VAL_TEXT), dtype=torch.long, device=device)
    seq_len = 64
    batch_size = 16
    gen = torch.Generator(device="cpu").manual_seed(seed + 4049)

    def _sample_batch(src: "torch.Tensor", bsz: int) -> Tuple["torch.Tensor", "torch.Tensor"]:
        max_start = len(src) - seq_len - 1
        starts = torch.randint(0, max_start, (bsz,), generator=gen).tolist()
        xb = torch.stack([src[i:i + seq_len] for i in starts], dim=0)
        yb = torch.stack([src[i + 1:i + 1 + seq_len] for i in starts], dim=0)
        return xb, yb

    # Stage 2 mandatory preflight_check: verify finite loss <= unigram_floor & 100% requires_grad mutation!
    sample_x, sample_y = _sample_batch(train_ids, batch_size)
    pf_report = preflight_check(
        model,
        opt,
        lambda logits, _b: F.cross_entropy(logits.reshape(-1, logits.size(-1)), sample_y.reshape(-1)),
        sample_x,
        unigram_floor=7.66,
    )
    nvfp4 = validate_nvfp4_four_pillars(DEFAULT_NVFP4_CFG)

    # Measure validation bpb before training completes and at the end
    def _eval_val_bpb() -> float:
        model.eval()
        with torch.no_grad():
            vx, vy = _sample_batch(val_ids, 8)
            vlogits = model(vx)
            vloss = F.cross_entropy(vlogits.reshape(-1, vlogits.size(-1)), vy.reshape(-1)).item()
        model.train()
        return float(vloss) / math.log(2.0)

    init_loss = float(pf_report["loss"])
    final_loss = init_loss
    wsd_samples: List[Dict[str, Any]] = []
    train_s = 0.0
    total_tokens = 0
    dev_name = _device_label(torch, device)

    with RunLog(
        run_dir=run_dir,
        name="pretrain-smoke",
        config={
            "backend": "torch",
            "device": dev_name,
            "torch_version": torch.__version__,
            "seed": seed,
            "steps": steps,
            "muon_2d_tensors": len(muon_params),
            "adamw_other_tensors": len(adamw_params),
            "schedule": "WSD",
        },
        seed=seed,
        total_steps=steps,
        metric="val_bpb",
        direction="minimize",
    ) as rl:
        model.train()
        for step in range(1, steps + 1):
            t_step = time.perf_counter()
            mult = wsd_lr_multiplier(step, steps)
            opt.set_lr_scale(mult)
            xb, yb = _sample_batch(train_ids, batch_size)
            opt.zero_grad()
            logits = model(xb)
            loss = F.cross_entropy(logits.reshape(-1, logits.size(-1)), yb.reshape(-1))
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
            _sync_device(torch, device)
            train_s += time.perf_counter() - t_step
            total_tokens += int(xb.numel())
            final_loss = float(loss.item())
            if step in (1, max(1, steps // 2), steps):
                wsd_samples.append({"step": step, "lr_mult": round(mult, 4), "loss": round(final_loss, 4)})
            if step % max(1, steps // 5) == 0 or step == steps:
                rl.log(step, train_loss=round(final_loss, 6), lr_mult=round(mult, 4))

        val_bpb = round(_eval_val_bpb(), 6)
        vram_gb = _device_vram_gb(torch, device)
        wall_s = round(time.perf_counter() - t0, 4)
        toks_per_s = round(total_tokens / max(train_s, 1e-6), 1)
        rl.log(steps, val_bpb=val_bpb, train_loss=round(final_loss, 6), tokens_per_s=toks_per_s)
        rl.record_constraints(vram_gb=vram_gb, latency_ms=round(1000.0 * train_s / max(1, steps), 3))

        ckpt_path = rl.path("model_state.pt")
        torch.save(model.state_dict(), ckpt_path)
        art = {
            "schema": "nnharness.pretrain_smoke/v1",
            "backend": "torch",
            "torch_version": torch.__version__,
            "device": dev_name,
            "seed": seed,
            "steps": steps,
            "param_shapes": param_shapes,
            "partition": part,
            "nvfp4_config": DEFAULT_NVFP4_CFG,
            "nvfp4": nvfp4,
            "preflight": pf_report,
            "wsd_samples": wsd_samples,
            "init_loss": round(init_loss, 6),
            "final_loss": round(final_loss, 6),
            "val_bpb": val_bpb,
            "tokens_per_s": toks_per_s,
            "vram_gb": vram_gb,
            "train_s": round(train_s, 4),
            "wall_s": wall_s,
            "checkpoint": ckpt_path.name,
        }
        art_path = rl.path("artifact.json")
        art_path.write_text(json.dumps(art, indent=2) + "\n", encoding="utf-8")
        rl.checkpoint(art_path, step=steps, value=val_bpb, is_best=True, metric="val_bpb")
    return art


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="2026 SOTA Pretraining smoke trainer (NorMuon+CWD / AdamW + WSD + preflight).")
    ap.add_argument("--backend", choices=("auto", "torch", "stdlib"), default="auto")
    ap.add_argument("--device", default=None, help="override PyTorch device (e.g. cuda, mps, xpu, or cpu)")
    ap.add_argument("--steps", type=int, default=50)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--output-dir", default=None, help="run artifact directory (defaults to $EXP_RUN_DIR or temp dir)")
    a = ap.parse_args(argv)

    seed = a.seed if a.seed is not None else int(os.environ.get("EXP_SEED") or 42)
    use_torch = a.backend == "torch"
    if a.backend == "auto":
        try:
            import torch  # noqa: F401
            use_torch = True
        except ImportError:
            use_torch = False

    out_dir = a.output_dir or os.environ.get("EXP_RUN_DIR")
    if out_dir:
        run_dir = Path(out_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        res = run_torch_smoke(a.steps, seed, run_dir, a.device) if use_torch else run_stdlib_fallback(a.steps, seed, run_dir)
    else:
        with tempfile.TemporaryDirectory(prefix="nn-pretrain-smoke-") as td:
            res = run_torch_smoke(a.steps, seed, Path(td), a.device) if use_torch else run_stdlib_fallback(a.steps, seed, Path(td))

    summary = {
        "ok": bool(res["preflight"]["ok"] and res["nvfp4"]["ok"] and res["final_loss"] < res["init_loss"]),
        "backend": res["backend"],
        "device": res["device"],
        "seed": res["seed"],
        "steps": res["steps"],
        "muon_2d_tensors": len(res["partition"]["muon_or_normuon"]),
        "adamw_other_tensors": len(res["partition"]["adamw"]),
        "preflight_mutated": f"{res['preflight']['mutated_tensors']}/{res['preflight']['checked_tensors']}",
        "init_loss": res["init_loss"],
        "final_loss": res["final_loss"],
        "val_bpb": res["val_bpb"],
        "tokens_per_s": res.get("tokens_per_s"),
        "vram_gb": res["vram_gb"],
        "wall_s": res["wall_s"],
        "wsd_samples": res["wsd_samples"],
    }
    print(json.dumps(summary, indent=2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
