#!/usr/bin/env python3
"""Phase 6B Reproducible Real-GPU Benchmark & Kill-Test Runner (`nn-training-harness` v3.0.0).

Pure Python 3.8+ standard library ONLY (never imports PyTorch in this driver; invokes
training and independent verification scripts as isolated subprocesses).

Executes two real empirical suites with full hardware/commit/seed/wall-clock provenance:
  1. Search Topology Head-to-Head + Explicit Kill Test (`--only topology` or `all`):
     Compares 4 strategies over an identical candidate/mutation pool on real PyTorch CUDA
     (or `--cpu-fallback`) training runs (`benchmarks/charlm` or `recipes/autoresearch`):
       - `naive_single_seed` : greedy 1-seed keep (upstream autoresearch style)
       - `linear_ratchet`    : multi-seed `nnharness.decide.loop_keep_decision` ratchet
       - `map_elites`        : `nnharness.search.MapElitesArchive` quality-diversity grid
       - `tree_novelty`      : `UctTreeSearch(debug_budget=2)` + `NoveltyFilter`
                               + `BanditModelRouter` + `extract_artifact_feedback`
     Candidate pool includes real distinct training hypotheses, planted marginal/noisy
     candidates, planted AST near-duplicates (renamed variables/comments), and planted
     shape/attribute-bugged strong candidates that fail on first run and recover under
     bounded `debug_budget=2` tree debugging.
     Evaluates the explicit Kill Test gate:
       `tree_novelty` passes ONLY if (`unique_valid_hypotheses >= +15%` OR verified held-out
       metric improves over `linear_ratchet`) AND (`false_keeps <= linear_ratchet.false_keeps`).
  2. Real SOTA Pack End-to-End Suite (`--only recipes` or `all`):
     Executes `recipes/autoresearch/`, `recipes/pretrain/`, and `recipes/flora-floodgates/`
     end-to-end with independent verification and parity diff logging.

Zero fabricated metrics: every number comes from real subprocess execution.
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
KIT_ROOT = HERE.parent
SRC_DIR = KIT_ROOT / "src"
SCRIPTS_DIR = KIT_ROOT / ".claude" / "skills" / "nn-training" / "scripts"
for _p in (str(SRC_DIR), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from nnharness.decide import decide_comparison, loop_keep_decision, t_quant  # noqa: E402
from nnharness.search import MapElitesArchive, code_fingerprint  # noqa: E402


# ------------------------------------------------------------------ Provenance & Hardware Probing

def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_cmd(
    cmd: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    timeout: int = 300,
) -> Tuple[int, str, str, float]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [str(c) for c in cmd],
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        dt = time.perf_counter() - t0
        return proc.returncode, proc.stdout, proc.stderr, dt
    except subprocess.TimeoutExpired as exc:
        dt = time.perf_counter() - t0
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return 124, out, f"{err}\nTIMEOUT after {timeout}s", dt
    except OSError as exc:
        return 127, "", str(exc), time.perf_counter() - t0


def _last_json_object(text: str) -> Optional[Dict[str, Any]]:
    """Extract the last valid JSON dict from stdout (handles multi-line pretty JSON or JSONL)."""
    stripped = (text or "").strip()
    if not stripped:
        return None
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    lines = stripped.splitlines()
    for line in reversed(lines):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                continue
    # Fallback: scan from last '{' line onward for multi-line JSON block
    for idx in range(len(lines) - 1, -1, -1):
        if lines[idx].strip().startswith("{"):
            chunk = "\n".join(lines[idx:])
            try:
                obj = json.loads(chunk)
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                continue
    return None


def probe_hardware(py_exe: str, cpu_fallback: bool) -> Dict[str, Any]:
    """Probe git SHA, nvidia-smi GPU name/VRAM, and subprocess PyTorch CUDA status without importing torch."""
    rc_sha, sha_out, _, _ = _run_cmd(["git", "-C", str(KIT_ROOT), "rev-parse", "HEAD"], timeout=15)
    commit_sha = sha_out.strip() if rc_sha == 0 else "unknown"
    rc_dirty, dirty_out, _, _ = _run_cmd(["git", "-C", str(KIT_ROOT), "status", "--porcelain"], timeout=15)
    dirty = bool(dirty_out.strip()) if rc_dirty == 0 else None

    gpus: List[Dict[str, str]] = []
    if shutil.which("nvidia-smi"):
        rc_nv, nv_out, _, _ = _run_cmd(
            ["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"],
            timeout=15,
        )
        if rc_nv == 0:
            for ln in nv_out.splitlines():
                parts = [p.strip() for p in ln.split(",")]
                if parts and parts[0]:
                    gpus.append({
                        "name": parts[0],
                        "memory_total": parts[1] if len(parts) > 1 else "",
                        "driver_version": parts[2] if len(parts) > 2 else "",
                    })

    sub_env = dict(os.environ)
    if cpu_fallback:
        sub_env["CUDA_VISIBLE_DEVICES"] = ""
    probe_code = (
        "import json, sys\n"
        "out = {'python': sys.version.split()[0], 'torch_available': False, 'cuda_available': False, "
        "'torch_version': None, 'cuda_device': None}\n"
        "try:\n"
        "    import torch\n"
        "    out['torch_available'] = True\n"
        "    out['torch_version'] = str(torch.__version__)\n"
        "    out['cuda_available'] = bool(torch.cuda.is_available())\n"
        "    if out['cuda_available']:\n"
        "        out['cuda_device'] = str(torch.cuda.get_device_name(0))\n"
        "except Exception as e:\n"
        "    out['torch_error'] = str(e)\n"
        "print(json.dumps(out))\n"
    )
    rc_t, t_out, t_err, _ = _run_cmd([py_exe, "-c", probe_code], env=sub_env, timeout=30)
    torch_info = _last_json_object(t_out) if rc_t == 0 else {"torch_available": False, "error": t_err.strip()[:300]}

    return {
        "timestamp_utc": _utc_now(),
        "commit_sha": commit_sha,
        "git_dirty": dirty,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "driver_python": sys.version.split()[0],
        "worker_python": py_exe,
        "cpu_fallback": bool(cpu_fallback),
        "nvidia_smi_gpus": gpus,
        "gpu_label": (
            "CPU (forced --cpu-fallback)"
            if cpu_fallback
            else ((torch_info or {}).get("cuda_device") or (gpus[0]["name"] if gpus else "none"))
        ),
        "torch": torch_info or {},
    }


def _ci95(vals: Sequence[float]) -> List[float]:
    xs = [float(v) for v in vals]
    if not xs:
        return [0.0, 0.0]
    if len(xs) < 2:
        return [round(xs[0], 6), round(xs[0], 6)]
    m = statistics.fmean(xs)
    crit = float(t_quant(0.025, len(xs) - 1))
    half = crit * (statistics.stdev(xs) / math.sqrt(len(xs)))
    return [round(m - half, 6), round(m + half, 6)]


# ------------------------------------------------------------------ Candidate Pool Construction

CHARLM_BOILERPLATE_HEAD = '''#!/usr/bin/env python3
"""Generated benchmark candidate for real charlm training."""
import argparse
import contextlib
import json
import math
import os
import sys
import time
from pathlib import Path

import torch
import torch.nn as nn
import torch.nn.functional as F

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from evaluate import BLOCK, EVAL_BATCH, VOCAB, encode  # noqa: E402


def uncompiled(model):
    return model._orig_mod if type(model).__module__.startswith("torch._dynamo") else model
'''

CHARLM_BOILERPLATE_TAIL = '''

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=int(os.environ.get("EXP_SEED") or 1))
    ap.add_argument("--time-budget", type=float, default=3.0)
    ap.add_argument("--out", default=os.environ.get("EXP_RUN_DIR") or "out")
    a = ap.parse_args()
    torch.manual_seed(a.seed)
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    if dev == "cuda":
        torch.cuda.manual_seed_all(a.seed)
        torch.cuda.reset_peak_memory_stats()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    data = {k: torch.tensor(encode((HERE / "data" / f"{k}.txt").read_text(encoding="utf-8")), device=dev)
            for k in ("train", "dev")}
    span = torch.arange(BLOCK, device=dev)

    def batch(split, size):
        d = data[split]
        ix = torch.randint(len(d) - BLOCK - 1, (size, 1), device=dev)
        return d[ix + span], d[ix + span + 1]

    model, opt, cfg = build_training_setup(len(VOCAB), dev)
    batch_size = int(cfg.get("batch_size", 64))
    use_bf16 = bool(cfg.get("use_bf16", False) and dev == "cuda")
    clip_norm = cfg.get("clip_norm")
    label_smoothing = float(cfg.get("label_smoothing", 0.0))
    lr_schedule = cfg.get("lr_schedule")

    @torch.no_grad()
    def dev_loss(batches=16):
        model.eval()
        gen = torch.Generator(device=dev).manual_seed(0)
        d = data["dev"]
        losses = []
        for _ in range(batches):
            ix = torch.randint(len(d) - BLOCK - 1, (EVAL_BATCH, 1), device=dev, generator=gen)
            losses.append(F.cross_entropy(model(d[ix + span]).flatten(0, 1), d[ix + span + 1].flatten()).item())
        model.train()
        return sum(losses) / len(losses)

    t0, step = time.time(), 0
    while time.time() - t0 < a.time_budget:
        elapsed_frac = min(1.0, max(0.0, (time.time() - t0) / max(a.time_budget, 1e-6)))
        if lr_schedule is not None:
            lr_schedule(opt, elapsed_frac, step)
        x, y = batch("train", batch_size)
        opt.zero_grad(set_to_none=True)
        amp_ctx = (
            torch.amp.autocast("cuda", dtype=torch.bfloat16)
            if use_bf16
            else contextlib.nullcontext()
        )
        with amp_ctx:
            logits = model(x)
            loss = F.cross_entropy(logits.flatten(0, 1), y.flatten(), label_smoothing=label_smoothing)
        loss.backward()
        if clip_norm is not None:
            torch.nn.utils.clip_grad_norm_(model.parameters(), float(clip_norm))
        opt.step()
        step += 1

    if dev == "cuda":
        torch.cuda.synchronize()
    dl = dev_loss()
    vram_gb = round(torch.cuda.max_memory_allocated() / 1e9, 4) if dev == "cuda" else 0.0
    model.eval()
    example = torch.zeros(EVAL_BATCH, BLOCK, dtype=torch.long, device=dev)
    torch.jit.trace(uncompiled(model), example).save(str(out / "model.ts"))
    print(json.dumps({
        "dev_loss": round(float(dl), 6),
        "steps": step,
        "batch_size": int(batch_size),
        "block_size": int(BLOCK),
        "tokens_processed": int(step * batch_size * int(BLOCK)),
        "seconds": round(time.time() - t0, 3),
        "vram_gb": vram_gb,
        "device": torch.cuda.get_device_name(0) if dev == "cuda" else "cpu",
    }), flush=True)


if __name__ == "__main__":
    main()
'''


def _charlm_evolve_baseline() -> str:
    return '''# EVOLVE-BLOCK-START:charlm_core
class Block(nn.Module):
    def __init__(self, dim, heads, dropout):
        super().__init__()
        self.ln1, self.ln2 = nn.LayerNorm(dim), nn.LayerNorm(dim)
        self.qkv, self.proj = nn.Linear(dim, 3 * dim), nn.Linear(dim, dim)
        self.mlp = nn.Sequential(nn.Linear(dim, 4 * dim), nn.GELU(), nn.Linear(4 * dim, dim))
        self.heads, self.drop = heads, nn.Dropout(dropout)

    def forward(self, x):
        b, t, c = x.shape
        q, k, v = self.qkv(self.ln1(x)).view(b, t, 3, self.heads, c // self.heads).permute(2, 0, 3, 1, 4).unbind(0)
        att = F.scaled_dot_product_attention(q, k, v, is_causal=True)
        x = x + self.drop(self.proj(att.transpose(1, 2).reshape(b, t, c)))
        return x + self.drop(self.mlp(self.ln2(x)))


class LM(nn.Module):
    def __init__(self, vocab, dim=192, layers=4, heads=4, dropout=0.1):
        super().__init__()
        self.tok, self.pos = nn.Embedding(vocab, dim), nn.Embedding(BLOCK, dim)
        self.blocks = nn.ModuleList([Block(dim, heads, dropout) for _ in range(layers)])
        self.ln, self.head = nn.LayerNorm(dim), nn.Linear(dim, vocab)

    def forward(self, idx):
        x = self.tok(idx) + self.pos(torch.arange(idx.shape[1], device=idx.device))
        for blk in self.blocks:
            x = blk(x)
        return self.head(self.ln(x))


def build_training_setup(vocab_size, dev):
    model = LM(vocab_size, dim=192, layers=4, heads=4, dropout=0.1).to(dev)
    opt = torch.optim.AdamW(model.parameters(), lr=3e-4)
    return model, opt, {"batch_size": 64, "use_bf16": False}
# EVOLVE-BLOCK-END
'''


def _charlm_evolve_null_label_smooth() -> str:
    """Planted marginal/noisy null candidate: tiny label smoothing + baseline LR (no true held-out win)."""
    return '''# EVOLVE-BLOCK-START:charlm_core
class Block(nn.Module):
    def __init__(self, dim, heads, dropout):
        super().__init__()
        self.ln1 = nn.LayerNorm(dim)
        self.ln2 = nn.LayerNorm(dim)
        self.qkv = nn.Linear(dim, 3 * dim)
        self.proj = nn.Linear(dim, dim)
        self.mlp = nn.Sequential(nn.Linear(dim, 4 * dim), nn.GELU(), nn.Linear(4 * dim, dim))
        self.heads = heads
        self.drop = nn.Dropout(dropout)

    def forward(self, x):
        b, t, c = x.shape
        q, k, v = self.qkv(self.ln1(x)).view(b, t, 3, self.heads, c // self.heads).permute(2, 0, 3, 1, 4).unbind(0)
        att = F.scaled_dot_product_attention(q, k, v, is_causal=True)
        x = x + self.drop(self.proj(att.transpose(1, 2).reshape(b, t, c)))
        return x + self.drop(self.mlp(self.ln2(x)))


class LM(nn.Module):
    def __init__(self, vocab, dim=192, layers=4, heads=4, dropout=0.1):
        super().__init__()
        self.tok = nn.Embedding(vocab, dim)
        self.pos = nn.Embedding(BLOCK, dim)
        self.blocks = nn.ModuleList([Block(dim, heads, dropout) for _ in range(layers)])
        self.ln = nn.LayerNorm(dim)
        self.head = nn.Linear(dim, vocab)

    def forward(self, idx):
        pos = torch.arange(idx.shape[1], device=idx.device)
        x = self.tok(idx) + self.pos(pos)
        for blk in self.blocks:
            x = blk(x)
        return self.head(self.ln(x))


def build_training_setup(vocab_size, dev):
    model = LM(vocab_size, dim=192, layers=4, heads=4, dropout=0.1).to(dev)
    decay = [p for p in model.parameters() if p.ndim >= 2]
    no_decay = [p for p in model.parameters() if p.ndim < 2]
    opt = torch.optim.AdamW(
        [{"params": decay, "weight_decay": 0.02}, {"params": no_decay, "weight_decay": 0.0}],
        lr=3.05e-4,
        betas=(0.9, 0.99),
    )
    return model, opt, {"batch_size": 64, "use_bf16": False, "label_smoothing": 0.02}
# EVOLVE-BLOCK-END
'''


def _charlm_evolve_noisy_microbatch() -> str:
    """Planted high-variance noisy candidate: tiny batch + aggressive betas + high dropout."""
    return '''# EVOLVE-BLOCK-START:charlm_core
class NoisyBlock(nn.Module):
    def __init__(self, dim, heads, dropout):
        super().__init__()
        self.ln1 = nn.LayerNorm(dim)
        self.ln2 = nn.LayerNorm(dim)
        self.qkv = nn.Linear(dim, 3 * dim)
        self.proj = nn.Linear(dim, dim)
        self.fc1 = nn.Linear(dim, 4 * dim)
        self.fc2 = nn.Linear(4 * dim, dim)
        self.heads = heads
        self.drop = nn.Dropout(dropout)

    def forward(self, x):
        b, t, c = x.shape
        q, k, v = self.qkv(self.ln1(x)).view(b, t, 3, self.heads, c // self.heads).permute(2, 0, 3, 1, 4).unbind(0)
        att = F.scaled_dot_product_attention(q, k, v, is_causal=True)
        x = x + self.drop(self.proj(att.transpose(1, 2).reshape(b, t, c)))
        h = self.fc2(F.relu(self.fc1(self.ln2(x))))
        return x + self.drop(h)


class LM(nn.Module):
    def __init__(self, vocab, dim=192, layers=4, heads=4, dropout=0.18):
        super().__init__()
        self.tok = nn.Embedding(vocab, dim)
        self.pos = nn.Embedding(BLOCK, dim)
        self.blocks = nn.ModuleList([NoisyBlock(dim, heads, dropout) for _ in range(layers)])
        self.ln = nn.LayerNorm(dim)
        self.head = nn.Linear(dim, vocab)

    def forward(self, idx):
        x = self.tok(idx) + self.pos(torch.arange(idx.shape[1], device=idx.device))
        for blk in self.blocks:
            x = blk(x)
        return self.head(self.ln(x))


def build_training_setup(vocab_size, dev):
    model = LM(vocab_size, dim=192, layers=4, heads=4, dropout=0.18).to(dev)
    opt = torch.optim.AdamW(model.parameters(), lr=6.5e-4, betas=(0.82, 0.92), weight_decay=0.05)
    return model, opt, {"batch_size": 16, "use_bf16": False, "clip_norm": 2.0}
# EVOLVE-BLOCK-END
'''


def _charlm_evolve_fast_adamw() -> str:
    """True improvement #1: zero dropout for short horizon + larger batch + higher LR + fused AdamW."""
    return '''# EVOLVE-BLOCK-START:charlm_core
class FastBlock(nn.Module):
    def __init__(self, dim, heads):
        super().__init__()
        self.ln1 = nn.LayerNorm(dim)
        self.ln2 = nn.LayerNorm(dim)
        self.qkv = nn.Linear(dim, 3 * dim, bias=False)
        self.proj = nn.Linear(dim, dim, bias=False)
        self.fc1 = nn.Linear(dim, 4 * dim, bias=False)
        self.fc2 = nn.Linear(4 * dim, dim, bias=False)
        self.heads = heads

    def forward(self, x):
        b, t, c = x.shape
        q, k, v = self.qkv(self.ln1(x)).view(b, t, 3, self.heads, c // self.heads).permute(2, 0, 3, 1, 4).unbind(0)
        att = F.scaled_dot_product_attention(q, k, v, is_causal=True)
        x = x + self.proj(att.transpose(1, 2).reshape(b, t, c))
        return x + self.fc2(F.gelu(self.fc1(self.ln2(x))))


class LM(nn.Module):
    def __init__(self, vocab, dim=192, layers=4, heads=4):
        super().__init__()
        self.tok = nn.Embedding(vocab, dim)
        self.pos = nn.Embedding(BLOCK, dim)
        self.blocks = nn.ModuleList([FastBlock(dim, heads) for _ in range(layers)])
        self.ln = nn.LayerNorm(dim)
        self.head = nn.Linear(dim, vocab, bias=False)

    def forward(self, idx):
        x = self.tok(idx) + self.pos(torch.arange(idx.shape[1], device=idx.device))
        for blk in self.blocks:
            x = blk(x)
        return self.head(self.ln(x))


def build_training_setup(vocab_size, dev):
    model = LM(vocab_size, dim=192, layers=4, heads=4).to(dev)
    kwargs = {"lr": 1.4e-3, "betas": (0.9, 0.95), "weight_decay": 0.05}
    if dev == "cuda":
        kwargs["fused"] = True
    opt = torch.optim.AdamW(model.parameters(), **kwargs)
    return model, opt, {"batch_size": 128, "use_bf16": False, "clip_norm": 1.0}
# EVOLVE-BLOCK-END
'''


def _charlm_evolve_dup_fast_adamw() -> str:
    """Planted AST near-duplicate of FastBlock: renamed classes/locals + docstrings/comments (new SHA-256, same AST!)."""
    return '''# EVOLVE-BLOCK-START:charlm_core
# Near-duplicate refactor: identical architecture and optimizer with renamed classes, locals, and comments.
class RapidTransformerLayer(nn.Module):
    """Docstring comment added by duplicate proposal."""

    def __init__(self, dim, heads):
        super().__init__()
        self.ln1 = nn.LayerNorm(dim)
        self.ln2 = nn.LayerNorm(dim)
        self.qkv = nn.Linear(dim, 3 * dim, bias=False)
        self.proj = nn.Linear(dim, dim, bias=False)
        self.fc1 = nn.Linear(dim, 4 * dim, bias=False)
        self.fc2 = nn.Linear(4 * dim, dim, bias=False)
        self.heads = heads

    def forward(self, hidden):
        """Identical causal attention + GELU MLP forward pass."""
        bsz, seqlen, chans = hidden.shape
        q_t, k_t, v_t = (
            self.qkv(self.ln1(hidden))
            .view(bsz, seqlen, 3, self.heads, chans // self.heads)
            .permute(2, 0, 3, 1, 4)
            .unbind(0)
        )
        attn_out = F.scaled_dot_product_attention(q_t, k_t, v_t, is_causal=True)
        hidden = hidden + self.proj(attn_out.transpose(1, 2).reshape(bsz, seqlen, chans))
        return hidden + self.fc2(F.gelu(self.fc1(self.ln2(hidden))))


class CharModel(nn.Module):
    """Duplicate LM wrapper with renamed locals."""

    def __init__(self, vocab_sz, dim=192, layers=4, heads=4):
        super().__init__()
        self.tok = nn.Embedding(vocab_sz, dim)
        self.pos = nn.Embedding(BLOCK, dim)
        self.blocks = nn.ModuleList([RapidTransformerLayer(dim, heads) for _ in range(layers)])
        self.ln = nn.LayerNorm(dim)
        self.head = nn.Linear(dim, vocab_sz, bias=False)

    def forward(self, tokens):
        hidden = self.tok(tokens) + self.pos(torch.arange(tokens.shape[1], device=tokens.device))
        for layer in self.blocks:
            hidden = layer(hidden)
        return self.head(self.ln(hidden))


def build_training_setup(vocab_size, device_str):
    # Same fused AdamW hyperparams with renamed locals
    net = CharModel(vocab_size, dim=192, layers=4, heads=4).to(device_str)
    opt_cfg = {"lr": 1.4e-3, "betas": (0.9, 0.95), "weight_decay": 0.05}
    if device_str == "cuda":
        opt_cfg["fused"] = True
    optimizer = torch.optim.AdamW(net.parameters(), **opt_cfg)
    return net, optimizer, {"batch_size": 128, "use_bf16": False, "clip_norm": 1.0}
# EVOLVE-BLOCK-END
'''


def _charlm_evolve_cosine_bf16() -> str:
    """True improvement #2: BF16 autocast + cosine LR schedule with warmup + tied embeddings."""
    return '''# EVOLVE-BLOCK-START:charlm_core
class CosineBlock(nn.Module):
    def __init__(self, dim, heads):
        super().__init__()
        self.ln1 = nn.LayerNorm(dim)
        self.ln2 = nn.LayerNorm(dim)
        self.qkv = nn.Linear(dim, 3 * dim, bias=False)
        self.proj = nn.Linear(dim, dim, bias=False)
        self.fc1 = nn.Linear(dim, 4 * dim, bias=False)
        self.fc2 = nn.Linear(4 * dim, dim, bias=False)
        self.heads = heads

    def forward(self, x):
        b, t, c = x.shape
        q, k, v = self.qkv(self.ln1(x)).view(b, t, 3, self.heads, c // self.heads).permute(2, 0, 3, 1, 4).unbind(0)
        att = F.scaled_dot_product_attention(q, k, v, is_causal=True)
        x = x + self.proj(att.transpose(1, 2).reshape(b, t, c))
        return x + self.fc2(F.gelu(self.fc1(self.ln2(x))))


class TiedCosineLM(nn.Module):
    def __init__(self, vocab, dim=192, layers=4, heads=4):
        super().__init__()
        self.tok = nn.Embedding(vocab, dim)
        self.pos = nn.Embedding(BLOCK, dim)
        self.blocks = nn.ModuleList([CosineBlock(dim, heads) for _ in range(layers)])
        self.ln = nn.LayerNorm(dim)
        self.head = nn.Linear(dim, vocab, bias=False)
        self.head.weight = self.tok.weight

    def forward(self, idx):
        x = self.tok(idx) + self.pos(torch.arange(idx.shape[1], device=idx.device))
        for blk in self.blocks:
            x = blk(x)
        return self.head(self.ln(x))


def build_training_setup(vocab_size, dev):
    base_lr = 2.0e-3
    min_lr = 2.0e-4
    model = TiedCosineLM(vocab_size, dim=192, layers=4, heads=4).to(dev)
    kw = {"lr": base_lr, "betas": (0.9, 0.95), "weight_decay": 0.04}
    if dev == "cuda":
        kw["fused"] = True
    opt = torch.optim.AdamW(model.parameters(), **kw)

    def _sched(optimizer, frac, _step):
        if frac < 0.08:
            lr_val = base_lr * max(0.1, frac / 0.08)
        else:
            p = (frac - 0.08) / 0.92
            lr_val = min_lr + 0.5 * (base_lr - min_lr) * (1.0 + math.cos(math.pi * p))
        for g in optimizer.param_groups:
            g["lr"] = lr_val

    return model, opt, {"batch_size": 128, "use_bf16": True, "clip_norm": 1.0, "lr_schedule": _sched}
# EVOLVE-BLOCK-END
'''


def _charlm_evolve_dup_cosine_bf16() -> str:
    """Planted AST near-duplicate #2 of TiedCosineLM (renamed classes/locals, docstrings, comments)."""
    return '''# EVOLVE-BLOCK-START:charlm_core
# Second near-duplicate refactor of tied-embedding cosine BF16 trainer.
class SharedCosineBlock(nn.Module):
    """Same block with renamed local symbols and formatting."""

    def __init__(self, dim, heads):
        super().__init__()
        self.ln1 = nn.LayerNorm(dim)
        self.ln2 = nn.LayerNorm(dim)
        self.qkv = nn.Linear(dim, 3 * dim, bias=False)
        self.proj = nn.Linear(dim, dim, bias=False)
        self.fc1 = nn.Linear(dim, 4 * dim, bias=False)
        self.fc2 = nn.Linear(4 * dim, dim, bias=False)
        self.heads = heads

    def forward(self, h_in):
        bsz, seq, dim_c = h_in.shape
        q_h, k_h, v_h = (
            self.qkv(self.ln1(h_in))
            .view(bsz, seq, 3, self.heads, dim_c // self.heads)
            .permute(2, 0, 3, 1, 4)
            .unbind(0)
        )
        ctx = F.scaled_dot_product_attention(q_h, k_h, v_h, is_causal=True)
        h_in = h_in + self.proj(ctx.transpose(1, 2).reshape(bsz, seq, dim_c))
        return h_in + self.fc2(F.gelu(self.fc1(self.ln2(h_in))))


class SharedWeightLM(nn.Module):
    """Same tied-embedding LM with renamed locals."""

    def __init__(self, v_size, dim=192, layers=4, heads=4):
        super().__init__()
        self.tok = nn.Embedding(v_size, dim)
        self.pos = nn.Embedding(BLOCK, dim)
        self.blocks = nn.ModuleList([SharedCosineBlock(dim, heads) for _ in range(layers)])
        self.ln = nn.LayerNorm(dim)
        self.head = nn.Linear(dim, v_size, bias=False)
        self.head.weight = self.tok.weight

    def forward(self, ids):
        h_in = self.tok(ids) + self.pos(torch.arange(ids.shape[1], device=ids.device))
        for block in self.blocks:
            h_in = block(h_in)
        return self.head(self.ln(h_in))


def build_training_setup(vocab_size, dev_name):
    peak_lr = 2.0e-3
    floor_lr = 2.0e-4
    net = SharedWeightLM(vocab_size, dim=192, layers=4, heads=4).to(dev_name)
    opt_kwargs = {"lr": peak_lr, "betas": (0.9, 0.95), "weight_decay": 0.04}
    if dev_name == "cuda":
        opt_kwargs["fused"] = True
    optim = torch.optim.AdamW(net.parameters(), **opt_kwargs)

    def _update_lr(o, progress, _s):
        """Identical warmup + cosine schedule."""
        if progress < 0.08:
            cur = peak_lr * max(0.1, progress / 0.08)
        else:
            ratio = (progress - 0.08) / 0.92
            cur = floor_lr + 0.5 * (peak_lr - floor_lr) * (1.0 + math.cos(math.pi * ratio))
        for grp in o.param_groups:
            grp["lr"] = cur

    return net, optim, {"batch_size": 128, "use_bf16": True, "clip_norm": 1.0, "lr_schedule": _update_lr}
# EVOLVE-BLOCK-END
'''


def _charlm_evolve_rmsnorm_swiglu(buggy: bool) -> str:
    """Strong candidate #3: RMSNorm + SwiGLU + tied weights + WSD schedule (with optional real shape bug!)."""
    w12_mult = "3 * dim" if buggy else "4 * dim"  # Real PyTorch RuntimeError shape mismatch when buggy=True!
    return f'''# EVOLVE-BLOCK-START:charlm_core
class RMSNorm(nn.Module):
    def __init__(self, dim, eps=1e-6):
        super().__init__()
        self.weight = nn.Parameter(torch.ones(dim))
        self.eps = eps

    def forward(self, x):
        return x * torch.rsqrt(x.pow(2).mean(-1, keepdim=True) + self.eps) * self.weight


class SwiGLUBlock(nn.Module):
    def __init__(self, dim, heads):
        super().__init__()
        self.rn1 = RMSNorm(dim)
        self.rn2 = RMSNorm(dim)
        self.qkv = nn.Linear(dim, 3 * dim, bias=False)
        self.proj = nn.Linear(dim, dim, bias=False)
        self.w12 = nn.Linear(dim, {w12_mult}, bias=False)
        self.w3 = nn.Linear(2 * dim, dim, bias=False)
        self.heads = heads

    def forward(self, x):
        b, t, c = x.shape
        q, k, v = self.qkv(self.rn1(x)).view(b, t, 3, self.heads, c // self.heads).permute(2, 0, 3, 1, 4).unbind(0)
        att = F.scaled_dot_product_attention(q, k, v, is_causal=True)
        x = x + self.proj(att.transpose(1, 2).reshape(b, t, c))
        gate, val = self.w12(self.rn2(x)).chunk(2, dim=-1)
        return x + self.w3(F.silu(gate) * val)


class SwiGLULM(nn.Module):
    def __init__(self, vocab, dim=256, layers=4, heads=4):
        super().__init__()
        self.tok = nn.Embedding(vocab, dim)
        self.pos = nn.Embedding(BLOCK, dim)
        self.blocks = nn.ModuleList([SwiGLUBlock(dim, heads) for _ in range(layers)])
        self.rn_f = RMSNorm(dim)
        self.head = nn.Linear(dim, vocab, bias=False)
        self.head.weight = self.tok.weight

    def forward(self, idx):
        x = self.tok(idx) + self.pos(torch.arange(idx.shape[1], device=idx.device))
        for blk in self.blocks:
            x = blk(x)
        return self.head(self.rn_f(x))


def build_training_setup(vocab_size, dev):
    peak_lr = 2.4e-3
    model = SwiGLULM(vocab_size, dim=256, layers=4, heads=4).to(dev)
    kw = {{"lr": peak_lr, "betas": (0.9, 0.95), "weight_decay": 0.03}}
    if dev == "cuda":
        kw["fused"] = True
    opt = torch.optim.AdamW(model.parameters(), **kw)

    def _wsd(optimizer, frac, _step):
        if frac < 0.10:
            mult = max(0.1, frac / 0.10)
        elif frac < 0.72:
            mult = 1.0
        else:
            p = (frac - 0.72) / 0.28
            mult = max(0.08, 1.0 - math.sqrt(max(0.0, p)))
        for g in optimizer.param_groups:
            g["lr"] = peak_lr * mult

    return model, opt, {{"batch_size": 128, "use_bf16": True, "clip_norm": 1.0, "lr_schedule": _wsd}}
# EVOLVE-BLOCK-END
'''


def _charlm_evolve_qknorm_wider(buggy: bool) -> str:
    """Strong candidate #4: QK-RMSNorm + wider dim=256 + cosine schedule (with optional real AttributeError bug!)."""
    head_ref = "self.num_heads" if buggy else "self.heads"  # Real AttributeError when buggy=True!
    return f'''# EVOLVE-BLOCK-START:charlm_core
class QKNormBlock(nn.Module):
    def __init__(self, dim, heads):
        super().__init__()
        self.ln1 = nn.LayerNorm(dim)
        self.ln2 = nn.LayerNorm(dim)
        self.qkv = nn.Linear(dim, 3 * dim, bias=False)
        self.proj = nn.Linear(dim, dim, bias=False)
        self.mlp_in = nn.Linear(dim, 3 * dim, bias=False)
        self.mlp_out = nn.Linear(3 * dim, dim, bias=False)
        self.heads = heads

    def forward(self, x):
        b, t, c = x.shape
        hd = c // {head_ref}
        q, k, v = self.qkv(self.ln1(x)).view(b, t, 3, self.heads, hd).permute(2, 0, 3, 1, 4).unbind(0)
        q = q * torch.rsqrt(q.pow(2).mean(-1, keepdim=True) + 1e-6)
        k = k * torch.rsqrt(k.pow(2).mean(-1, keepdim=True) + 1e-6)
        att = F.scaled_dot_product_attention(q, k, v, is_causal=True)
        x = x + self.proj(att.transpose(1, 2).reshape(b, t, c))
        return x + self.mlp_out(F.silu(self.mlp_in(self.ln2(x))))


class QKNormLM(nn.Module):
    def __init__(self, vocab, dim=256, layers=4, heads=4):
        super().__init__()
        self.tok = nn.Embedding(vocab, dim)
        self.pos = nn.Embedding(BLOCK, dim)
        self.blocks = nn.ModuleList([QKNormBlock(dim, heads) for _ in range(layers)])
        self.ln_f = nn.LayerNorm(dim)
        self.head = nn.Linear(dim, vocab, bias=False)
        self.head.weight = self.tok.weight

    def forward(self, idx):
        x = self.tok(idx) + self.pos(torch.arange(idx.shape[1], device=idx.device))
        for blk in self.blocks:
            x = blk(x)
        return self.head(self.ln_f(x))


def build_training_setup(vocab_size, dev):
    peak_lr = 2.6e-3
    model = QKNormLM(vocab_size, dim=256, layers=4, heads=4).to(dev)
    kw = {{"lr": peak_lr, "betas": (0.9, 0.95), "weight_decay": 0.03}}
    if dev == "cuda":
        kw["fused"] = True
    opt = torch.optim.AdamW(model.parameters(), **kw)

    def _cos(optimizer, frac, _step):
        mult = 0.1 + 0.45 * (1.0 + math.cos(math.pi * frac))
        for g in optimizer.param_groups:
            g["lr"] = peak_lr * mult

    return model, opt, {{"batch_size": 128, "use_bf16": True, "clip_norm": 1.0, "lr_schedule": _cos}}
# EVOLVE-BLOCK-END
'''


def _build_charlm_pool() -> List[Dict[str, Any]]:
    """Ordered candidate pool shared identically across all 4 search topologies."""
    def _wrap(core: str) -> str:
        return CHARLM_BOILERPLATE_HEAD + "\n" + core + "\n" + CHARLM_BOILERPLATE_TAIL

    return [
        {
            "id": "cand_01_null_smooth",
            "kind": "planted_null_noisy",
            "title": "Weight-decay split + label_smoothing=0.02 at baseline LR",
            "core_code": _charlm_evolve_null_label_smooth(),
            "full_code": _wrap(_charlm_evolve_null_label_smooth()),
            "debug_core_code": None,
            "debug_full_code": None,
            "model_tier_hint": "fast",
        },
        {
            "id": "cand_02_noisy_microbatch",
            "kind": "planted_noisy_high_var",
            "title": "Microbatch=16 ReLU + dropout=0.18 + aggressive betas",
            "core_code": _charlm_evolve_noisy_microbatch(),
            "full_code": _wrap(_charlm_evolve_noisy_microbatch()),
            "debug_core_code": None,
            "debug_full_code": None,
            "model_tier_hint": "fast",
        },
        {
            "id": "cand_03_fast_adamw",
            "kind": "valid_improvement",
            "title": "Bias-free FastBlock + dropout=0 + batch=128 + fused AdamW lr=1.4e-3",
            "core_code": _charlm_evolve_fast_adamw(),
            "full_code": _wrap(_charlm_evolve_fast_adamw()),
            "debug_core_code": None,
            "debug_full_code": None,
            "model_tier_hint": "strong",
        },
        {
            "id": "cand_04_dup_fast_adamw",
            "kind": "planted_near_duplicate",
            "title": "Near-duplicate of cand_03 (renamed variables/comments, new SHA-256)",
            "core_code": _charlm_evolve_dup_fast_adamw(),
            "full_code": _wrap(_charlm_evolve_dup_fast_adamw()),
            "debug_core_code": None,
            "debug_full_code": None,
            "model_tier_hint": "fast",
        },
        {
            "id": "cand_05_cosine_bf16",
            "kind": "valid_improvement",
            "title": "Tied embeddings + BF16 autocast + warmup-cosine lr=2.0e-3",
            "core_code": _charlm_evolve_cosine_bf16(),
            "full_code": _wrap(_charlm_evolve_cosine_bf16()),
            "debug_core_code": None,
            "debug_full_code": None,
            "model_tier_hint": "strong",
        },
        {
            "id": "cand_06_dup_cosine_bf16",
            "kind": "planted_near_duplicate",
            "title": "Near-duplicate of cand_05 (renamed symbols, new SHA-256)",
            "core_code": _charlm_evolve_dup_cosine_bf16(),
            "full_code": _wrap(_charlm_evolve_dup_cosine_bf16()),
            "debug_core_code": None,
            "debug_full_code": None,
            "model_tier_hint": "fast",
        },
        {
            "id": "cand_07_bugged_swiglu",
            "kind": "planted_bugged_promising",
            "title": "RMSNorm + SwiGLU dim=256 + WSD schedule (initial w12 shape bug -> debug fix)",
            "core_code": _charlm_evolve_rmsnorm_swiglu(buggy=True),
            "full_code": _wrap(_charlm_evolve_rmsnorm_swiglu(buggy=True)),
            "debug_core_code": _charlm_evolve_rmsnorm_swiglu(buggy=False),
            "debug_full_code": _wrap(_charlm_evolve_rmsnorm_swiglu(buggy=False)),
            "model_tier_hint": "strong",
        },
        {
            "id": "cand_08_bugged_qknorm",
            "kind": "planted_bugged_promising",
            "title": "QK-RMSNorm + dim=256 + SiLU MLP + cosine (initial attr bug -> debug fix)",
            "core_code": _charlm_evolve_qknorm_wider(buggy=True),
            "full_code": _wrap(_charlm_evolve_qknorm_wider(buggy=True)),
            "debug_core_code": _charlm_evolve_qknorm_wider(buggy=False),
            "debug_full_code": _wrap(_charlm_evolve_qknorm_wider(buggy=False)),
            "model_tier_hint": "strong",
        },
    ]


def _build_autoresearch_pool() -> List[Dict[str, Any]]:
    """Fast autoresearch candidate pool (works on CUDA or pure-stdlib CPU fallback)."""
    return [
        {
            "id": "cand_01_null_lr",
            "kind": "planted_null_noisy",
            "title": "Tiny lr perturbation (lr=1.51, steps=40)",
            "lr": 1.51,
            "steps": 40,
            "core_code": "def cfg():\n    lr = 1.51\n    steps = 40\n    mode = 'null_jitter'\n    return lr, steps, mode\n",
            "buggy": False,
            "debug_patch": None,
        },
        {
            "id": "cand_02_noisy_high_lr",
            "kind": "planted_noisy_high_var",
            "title": "Excessive LR overshoot (lr=8.5, steps=40)",
            "lr": 8.5,
            "steps": 40,
            "core_code": "def cfg():\n    lr = 8.5\n    steps = 40\n    decay = 0.0\n    return lr, steps, decay\n",
            "buggy": False,
            "debug_patch": None,
        },
        {
            "id": "cand_03_tuned_lr",
            "kind": "valid_improvement",
            "title": "Higher stable learning rate (lr=3.2, steps=60)",
            "lr": 3.2,
            "steps": 60,
            "core_code": "def build_opt(x):\n    rate = 3.2\n    iters = 60\n    out = rate * iters\n    return rate, iters, out\n",
            "buggy": False,
            "debug_patch": None,
        },
        {
            "id": "cand_04_dup_tuned_lr",
            "kind": "planted_near_duplicate",
            "title": "Near-duplicate of cand_03 (renamed vars)",
            "lr": 3.2,
            "steps": 60,
            "core_code": "# renamed duplicate\ndef make_optimizer(z):\n    alpha = 3.2\n    n_steps = 60\n    prod = alpha * n_steps\n    return alpha, n_steps, prod\n",
            "buggy": False,
            "debug_patch": None,
        },
        {
            "id": "cand_05_bugged_fast_conv",
            "kind": "planted_bugged_promising",
            "title": "Faster convergence schedule (initial invalid arg bug -> debug fix lr=4.5, steps=80)",
            "lr": 4.5,
            "steps": 80,
            "core_code": "def fast_sched(a, b):\n    return (a + b) * 4.5, 80, 'buggy_init'\n",
            "buggy": True,
            "debug_patch": {
                "lr": 4.5,
                "steps": 80,
                "core_code": "def fast_sched(a, b):\n    return (a + b) * 4.5, 80, 'repaired'\n",
            },
        },
    ]


# ------------------------------------------------------------------ Subprocess Training & Eval

def _prepare_charlm_workspace(dst: Path) -> None:
    src = KIT_ROOT / "benchmarks" / "charlm"
    shutil.copytree(
        src,
        dst,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "out", "runs"),
    )


def _eval_charlm_candidate(
    *,
    py_exe: str,
    ws: Path,
    train_code: str,
    seeds: Sequence[int],
    time_budget: float,
    eval_split: str,
    run_root: Path,
    cpu_fallback: bool,
) -> Dict[str, Any]:
    """Run real subprocess training + independent frozen evaluate.py for each seed."""
    train_path = ws / "train.py"
    train_path.write_text(train_code, encoding="utf-8")
    env = dict(os.environ)
    if cpu_fallback:
        env["CUDA_VISIBLE_DEVICES"] = ""

    scores: List[float] = []
    dev_scores: List[float] = []
    steps_list: List[int] = []
    tokens_list: List[int] = []
    vram_list: List[float] = []
    last_batch_size = 64
    last_block_size = 128
    total_wall_s = 0.0
    runs_executed = 0
    crashed = False
    error_tail = ""
    last_run_dir: Optional[Path] = None

    for seed in seeds:
        rdir = run_root / f"seed-{seed}"
        rdir.mkdir(parents=True, exist_ok=True)
        last_run_dir = rdir
        runs_executed += 1
        rc, out, err, dt_train = _run_cmd(
            [py_exe, str(train_path), "--seed", str(seed), "--time-budget", str(time_budget), "--out", str(rdir)],
            cwd=ws,
            env=env,
            timeout=max(60, int(time_budget * 8) + 60),
        )
        total_wall_s += dt_train
        (rdir / "stderr.log").write_text(err, encoding="utf-8")
        (rdir / "train.log").write_text(out, encoding="utf-8")
        (rdir / "exit.json").write_text(json.dumps({"returncode": rc}), encoding="utf-8")
        if rc != 0:
            crashed = True
            error_tail = (err or out)[-800:]
            break

        train_meta = _last_json_object(out) or {}
        if isinstance(train_meta.get("dev_loss"), (int, float)):
            dev_scores.append(float(train_meta["dev_loss"]))
        if isinstance(train_meta.get("steps"), int):
            steps_list.append(int(train_meta["steps"]))
        if isinstance(train_meta.get("batch_size"), int) and int(train_meta["batch_size"]) > 0:
            last_batch_size = int(train_meta["batch_size"])
        if isinstance(train_meta.get("block_size"), int) and int(train_meta["block_size"]) > 0:
            last_block_size = int(train_meta["block_size"])
        if isinstance(train_meta.get("tokens_processed"), int):
            tokens_list.append(int(train_meta["tokens_processed"]))
        elif isinstance(train_meta.get("steps"), int):
            tokens_list.append(int(train_meta["steps"]) * last_batch_size * last_block_size)
        if isinstance(train_meta.get("vram_gb"), (int, float)):
            vram_list.append(float(train_meta["vram_gb"]))

        # Independent frozen scoring via benchmarks/charlm/evaluate.py
        rc_ev, ev_out, ev_err, dt_ev = _run_cmd(
            [py_exe, str(KIT_ROOT / "benchmarks" / "charlm" / "evaluate.py"), "--data", eval_split, "--run-dir", str(rdir)],
            cwd=KIT_ROOT / "benchmarks" / "charlm",
            env=env,
            timeout=120,
        )
        total_wall_s += dt_ev
        ev_meta = _last_json_object(ev_out) or {}
        if rc_ev != 0 or not isinstance(ev_meta.get("score"), (int, float)):
            crashed = True
            error_tail = f"evaluate.py failed (rc={rc_ev}): {(ev_err or ev_out)[-600:]}"
            break
        val = float(ev_meta["score"])
        scores.append(val)
        (rdir / "score.json").write_text(json.dumps(ev_meta, indent=2), encoding="utf-8")

    return {
        "crashed": crashed,
        "error_tail": error_tail,
        "scores": [round(s, 6) for s in scores],
        "mean_score": round(statistics.fmean(scores), 6) if scores else None,
        "dev_scores": [round(s, 6) for s in dev_scores],
        "mean_dev_score": round(statistics.fmean(dev_scores), 6) if dev_scores else None,
        "mean_steps": round(statistics.fmean(steps_list), 1) if steps_list else 0.0,
        "mean_tokens": round(statistics.fmean(tokens_list), 1) if tokens_list else 0.0,
        "batch_size": last_batch_size,
        "block_size": last_block_size,
        "max_vram_gb": round(max(vram_list), 4) if vram_list else 0.0,
        "gpu_seconds": round(total_wall_s, 3),
        "runs_executed": runs_executed,
        "last_run_dir": str(last_run_dir) if last_run_dir else None,
    }


def _eval_autoresearch_candidate(
    *,
    py_exe: str,
    lr: float,
    steps: int,
    buggy: bool,
    seeds: Sequence[int],
    run_root: Path,
    backend: str,
    cpu_fallback: bool,
) -> Dict[str, Any]:
    """Run real subprocess recipes/autoresearch/adapter_train.py + independent_eval.py."""
    env = dict(os.environ)
    if cpu_fallback:
        env["CUDA_VISIBLE_DEVICES"] = ""

    scores: List[float] = []
    total_wall_s = 0.0
    runs_executed = 0
    crashed = False
    error_tail = ""
    last_run_dir: Optional[Path] = None

    for seed in seeds:
        rdir = run_root / f"seed-{seed}"
        rdir.mkdir(parents=True, exist_ok=True)
        last_run_dir = rdir
        runs_executed += 1
        cmd = [
            py_exe,
            str(KIT_ROOT / "recipes" / "autoresearch" / "adapter_train.py"),
            "--backend", backend,
            "--seed", str(seed),
            "--steps", str(steps),
            "--lr", str(lr),
            "--output-dir", str(rdir),
        ]
        if buggy:
            # Real subprocess non-zero crash via unrecognized flag / shape trigger
            cmd.append("--invalid-bug-trigger")
        rc, out, err, dt_train = _run_cmd(cmd, cwd=KIT_ROOT, env=env, timeout=120)
        total_wall_s += dt_train
        (rdir / "stderr.log").write_text(err, encoding="utf-8")
        (rdir / "exit.json").write_text(json.dumps({"returncode": rc}), encoding="utf-8")
        if rc != 0:
            crashed = True
            error_tail = (err or out)[-800:]
            break
        rc_ev, ev_out, ev_err, dt_ev = _run_cmd(
            [py_exe, str(KIT_ROOT / "recipes" / "autoresearch" / "independent_eval.py"), "--run-dir", str(rdir)],
            cwd=KIT_ROOT,
            env=env,
            timeout=60,
        )
        total_wall_s += dt_ev
        ev_meta = _last_json_object(ev_out) or {}
        if rc_ev != 0 or not isinstance(ev_meta.get("val_bpb"), (int, float)):
            crashed = True
            error_tail = f"independent_eval failed: {(ev_err or ev_out)[-500:]}"
            break
        scores.append(float(ev_meta["val_bpb"]))
        (rdir / "score.json").write_text(json.dumps(ev_meta, indent=2), encoding="utf-8")

    return {
        "crashed": crashed,
        "error_tail": error_tail,
        "scores": [round(s, 6) for s in scores],
        "mean_score": round(statistics.fmean(scores), 6) if scores else None,
        "dev_scores": [round(s, 6) for s in scores],
        "mean_dev_score": round(statistics.fmean(scores), 6) if scores else None,
        "mean_steps": float(steps),
        "max_vram_gb": 0.0,
        "gpu_seconds": round(total_wall_s, 3),
        "runs_executed": runs_executed,
        "last_run_dir": str(last_run_dir) if last_run_dir else None,
    }


# ------------------------------------------------------------------ 4-Strategy Search Topology Runner

def _load_v3_search_symbols() -> Dict[str, Any]:
    """Import Phase 4 v3 search symbols cleanly (raises helpful message if not yet present)."""
    import nnharness.search as s_mod

    required = ("UctTreeSearch", "NoveltyFilter", "BanditModelRouter", "extract_artifact_feedback")
    missing = [name for name in required if not hasattr(s_mod, name)]
    if missing:
        raise RuntimeError(
            f"nnharness.search is missing v3 Phase 4 symbols {missing}; "
            f"wait for Phase 4 search-builder to land before running tree_novelty."
        )
    return {name: getattr(s_mod, name) for name in required}


def run_topology_benchmark(
    *,
    py_exe: str,
    workdir: Path,
    workload: str,
    seeds: Sequence[int],
    verify_seeds: Sequence[int],
    time_budget: float,
    cpu_fallback: bool,
    min_margin: float,
    hw: Dict[str, Any],
) -> Dict[str, Any]:
    """Execute all 4 search topologies over the identical candidate pool on real hardware."""
    use_charlm = workload == "charlm"
    ar_backend = "torch" if ((hw.get("torch") or {}).get("torch_available") and not cpu_fallback) else "stdlib"
    metric_name = "loss_nats_per_char" if use_charlm else "val_bpb"
    direction = "minimize"

    ws = workdir / "charlm_ws"
    if use_charlm:
        _prepare_charlm_workspace(ws)
        baseline_core = _charlm_evolve_baseline()
        baseline_full = CHARLM_BOILERPLATE_HEAD + "\n" + baseline_core + "\n" + CHARLM_BOILERPLATE_TAIL
        pool = _build_charlm_pool()
    else:
        baseline_core = "def baseline_cfg():\n    return 1.5, 40\n"
        baseline_full = baseline_core
        pool = _build_autoresearch_pool()

    def _run_cand(cand_id: str, code_or_cfg: Dict[str, Any], run_seeds: Sequence[int], tag: str, split: str) -> Dict[str, Any]:
        rroot = workdir / "runs" / tag / cand_id
        if use_charlm:
            return _eval_charlm_candidate(
                py_exe=py_exe,
                ws=ws,
                train_code=code_or_cfg["full_code"],
                seeds=run_seeds,
                time_budget=time_budget,
                eval_split=split,
                run_root=rroot,
                cpu_fallback=cpu_fallback,
            )
        return _eval_autoresearch_candidate(
            py_exe=py_exe,
            lr=float(code_or_cfg["lr"]),
            steps=int(code_or_cfg["steps"]),
            buggy=bool(code_or_cfg.get("buggy", False)),
            seeds=run_seeds,
            run_root=rroot,
            backend=ar_backend,
            cpu_fallback=cpu_fallback,
        )

    baseline_cfg: Dict[str, Any] = (
        {"full_code": baseline_full, "core_code": baseline_core}
        if use_charlm
        else {"lr": 1.5, "steps": 40, "buggy": False, "core_code": baseline_core}
    )

    # 1. Measure baseline on held-out verification seeds (test.txt for charlm) for independent false-keep audit!
    print(f"[bench] Measuring baseline on held-out verification seeds {list(verify_seeds)} ...", flush=True)
    base_verify = _run_cand("baseline", baseline_cfg, verify_seeds, "heldout_verify", "data/test.txt")
    if base_verify["crashed"] or not base_verify["scores"]:
        raise RuntimeError(f"Baseline failed on held-out verification: {base_verify['error_tail']}")
    base_verify_scores = base_verify["scores"]
    base_verify_mean = float(base_verify["mean_score"])

    # Cache held-out verification of distinct kept candidate IDs so every kept hypothesis is
    # independently audited on fresh held-out seeds (data/test.txt) without selection bias.
    verify_cache: Dict[str, Dict[str, Any]] = {"baseline": base_verify}

    def _verify_heldout(cand_key: str, code_or_cfg: Dict[str, Any]) -> Dict[str, Any]:
        if cand_key not in verify_cache:
            print(f"[bench] Held-out test verification for kept candidate '{cand_key}' ...", flush=True)
            verify_cache[cand_key] = _run_cand(cand_key, code_or_cfg, verify_seeds, "heldout_verify", "data/test.txt")
        v = verify_cache[cand_key]
        if v["crashed"] or not v["scores"]:
            return {"truly_better": False, "verified_mean": None, "decision": "crash", "scores": []}
        dec = decide_comparison(
            base_verify_scores,
            v["scores"],
            direction=direction,
            alpha=0.05,
            paired=True,
            min_margin=min_margin,
        )
        return {
            "truly_better": dec.get("decision") == "keep",
            "verified_mean": v["mean_score"],
            "verified_ci95": _ci95(v["scores"]),
            "scores": v["scores"],
            "decision": dec.get("decision"),
            "p": dec.get("p"),
            "signed_gain": dec.get("signed_gain"),
            "gpu_seconds": v["gpu_seconds"],
        }

    strategies_out: Dict[str, Dict[str, Any]] = {}

    # ---------------------------------------------------------- Strategy 1: naive_single_seed
    print("[bench] Running strategy 1/4: naive_single_seed ...", flush=True)
    t_s1 = time.perf_counter()
    s1_base = _run_cand("baseline", baseline_cfg, [seeds[0]], "s1_naive", "data/loopval.txt")
    s1_best_score = float(s1_base["mean_score"])
    s1_best_key = "baseline"
    s1_best_cfg = baseline_cfg
    s1_gpu_s = float(s1_base["gpu_seconds"])
    s1_runs = int(s1_base["runs_executed"])
    s1_kept: List[str] = []
    s1_false_keeps = 0
    s1_unique_valid: List[str] = []
    s1_events: List[Dict[str, Any]] = []

    for c in pool:
        res = _run_cand(c["id"], c, [seeds[0]], "s1_naive", "data/loopval.txt")
        s1_gpu_s += res["gpu_seconds"]
        s1_runs += res["runs_executed"]
        kept = False
        if not res["crashed"] and res["mean_score"] is not None:
            # Greedy single-seed keep (uses dev_loss / 1-seed score without multi-seed margin!)
            cand_metric = res["mean_dev_score"] if (use_charlm and res["mean_dev_score"] is not None) else res["mean_score"]
            if cand_metric < s1_best_score:
                kept = True
                s1_best_score = float(cand_metric)
                s1_best_key = c["id"]
                s1_best_cfg = c
                s1_kept.append(c["id"])
                hv = _verify_heldout(c["id"], c)
                if not hv["truly_better"]:
                    s1_false_keeps += 1
                elif c["kind"] != "planted_near_duplicate" and c["id"] not in s1_unique_valid:
                    s1_unique_valid.append(c["id"])
        s1_events.append({
            "candidate": c["id"], "kind": c["kind"], "crashed": res["crashed"],
            "score_1seed": res["mean_score"], "kept": kept, "gpu_seconds": res["gpu_seconds"],
        })
    s1_final_hv = _verify_heldout(s1_best_key, s1_best_cfg) if s1_best_key != "baseline" else {
        "verified_mean": base_verify_mean, "verified_ci95": _ci95(base_verify_scores), "scores": base_verify_scores, "truly_better": False,
    }
    strategies_out["naive_single_seed"] = {
        "wall_seconds": round(time.perf_counter() - t_s1, 3),
        "gpu_seconds": round(s1_gpu_s, 3),
        "gpu_runs_executed": s1_runs,
        "best_candidate": s1_best_key,
        "verified_heldout_mean": s1_final_hv["verified_mean"],
        "verified_heldout_ci95": s1_final_hv.get("verified_ci95"),
        "verified_gain_vs_baseline": round(base_verify_mean - float(s1_final_hv["verified_mean"]), 6) if s1_final_hv["verified_mean"] is not None else 0.0,
        "kept_count": len(s1_kept),
        "unique_valid_hypotheses": len(s1_unique_valid),
        "unique_valid_per_gpu_min": round(len(s1_unique_valid) / max(s1_gpu_s / 60.0, 1e-6), 3),
        "false_keeps": s1_false_keeps,
        "duplicates_skipped": 0,
        "duplicate_gpu_runs_saved": 0,
        "debug_recoveries": 0,
        "events": s1_events,
    }

    # ---------------------------------------------------------- Strategy 2: linear_ratchet
    print("[bench] Running strategy 2/4: linear_ratchet ...", flush=True)
    t_s2 = time.perf_counter()
    s2_base = _run_cand("baseline", baseline_cfg, seeds, "s2_linear", "data/loopval.txt")
    s2_base_scores = s2_base["scores"]
    s2_cur_mean = float(s2_base["mean_score"])
    s2_pooled_df = max(1, len(s2_base_scores) - 1)
    s2_pooled_ss = (statistics.variance(s2_base_scores) * s2_pooled_df) if len(s2_base_scores) > 1 else 0.0
    s2_best_key = "baseline"
    s2_best_cfg = baseline_cfg
    s2_gpu_s = float(s2_base["gpu_seconds"])
    s2_runs = int(s2_base["runs_executed"])
    s2_kept: List[str] = []
    s2_false_keeps = 0
    s2_unique_valid: List[str] = []
    s2_events: List[Dict[str, Any]] = []

    for c in pool:
        res = _run_cand(c["id"], c, seeds, "s2_linear", "data/loopval.txt")
        s2_gpu_s += res["gpu_seconds"]
        s2_runs += res["runs_executed"]
        decision = "crash"
        kept = False
        if not res["crashed"] and res["scores"]:
            dec = loop_keep_decision(
                s2_cur_mean,
                res["scores"],
                direction=direction,
                pooled_ss=s2_pooled_ss,
                pooled_df=s2_pooled_df,
                min_margin=min_margin,
                n_base=len(seeds),
            )
            decision = dec["status"]
            if len(res["scores"]) > 1:
                s2_pooled_ss += statistics.variance(res["scores"]) * (len(res["scores"]) - 1)
                s2_pooled_df += len(res["scores"]) - 1
            if decision == "keep":
                kept = True
                s2_cur_mean = float(res["mean_score"])
                s2_best_key = c["id"]
                s2_best_cfg = c
                s2_kept.append(c["id"])
                hv = _verify_heldout(c["id"], c)
                if not hv["truly_better"]:
                    s2_false_keeps += 1
                elif c["kind"] != "planted_near_duplicate" and c["id"] not in s2_unique_valid:
                    s2_unique_valid.append(c["id"])
        s2_events.append({
            "candidate": c["id"], "kind": c["kind"], "crashed": res["crashed"],
            "mean_score": res["mean_score"], "decision": decision, "kept": kept, "gpu_seconds": res["gpu_seconds"],
        })
    s2_final_hv = _verify_heldout(s2_best_key, s2_best_cfg) if s2_best_key != "baseline" else {
        "verified_mean": base_verify_mean, "verified_ci95": _ci95(base_verify_scores), "scores": base_verify_scores, "truly_better": False,
    }
    strategies_out["linear_ratchet"] = {
        "wall_seconds": round(time.perf_counter() - t_s2, 3),
        "gpu_seconds": round(s2_gpu_s, 3),
        "gpu_runs_executed": s2_runs,
        "best_candidate": s2_best_key,
        "verified_heldout_mean": s2_final_hv["verified_mean"],
        "verified_heldout_ci95": s2_final_hv.get("verified_ci95"),
        "verified_gain_vs_baseline": round(base_verify_mean - float(s2_final_hv["verified_mean"]), 6) if s2_final_hv["verified_mean"] is not None else 0.0,
        "kept_count": len(s2_kept),
        "unique_valid_hypotheses": len(s2_unique_valid),
        "unique_valid_per_gpu_min": round(len(s2_unique_valid) / max(s2_gpu_s / 60.0, 1e-6), 3),
        "false_keeps": s2_false_keeps,
        "duplicates_skipped": 0,
        "duplicate_gpu_runs_saved": 0,
        "debug_recoveries": 0,
        "events": s2_events,
    }

    # ---------------------------------------------------------- Strategy 3: map_elites
    print("[bench] Running strategy 3/4: map_elites ...", flush=True)
    t_s3 = time.perf_counter()
    archive = MapElitesArchive(num_islands=3, direction=direction, migration_interval=4)
    s3_base = _run_cand("baseline", baseline_cfg, seeds, "s3_map_elites", "data/loopval.txt")
    s3_base_scores = s3_base["scores"]
    s3_base_mean = float(s3_base["mean_score"])
    s3_pooled_df = max(1, len(s3_base_scores) - 1)
    s3_pooled_ss = (statistics.variance(s3_base_scores) * s3_pooled_df) if len(s3_base_scores) > 1 else 0.0
    archive.add(
        island=0,
        descriptor=(int(s3_base["mean_steps"] // 100), int(s3_base["max_vram_gb"] * 10)),
        score=s3_base_mean,
        code_hash=code_fingerprint(baseline_core),
        payload={"candidate": "baseline", "cfg": baseline_cfg},
    )
    s3_gpu_s = float(s3_base["gpu_seconds"])
    s3_runs = int(s3_base["runs_executed"])
    s3_kept: List[str] = []
    s3_false_keeps = 0
    s3_unique_valid: List[str] = []
    s3_dups_skipped = 0
    s3_events: List[Dict[str, Any]] = []

    for idx, c in enumerate(pool):
        island = idx % 3
        c_hash = code_fingerprint(c["core_code"])
        if c_hash in archive.seen_hashes:
            s3_dups_skipped += 1
            s3_events.append({"candidate": c["id"], "kind": c["kind"], "skipped": "exact_hash_dup", "gpu_seconds": 0.0})
            continue
        res = _run_cand(c["id"], c, seeds, "s3_map_elites", "data/loopval.txt")
        s3_gpu_s += res["gpu_seconds"]
        s3_runs += res["runs_executed"]
        decision = "crash"
        accepted = False
        if not res["crashed"] and res["scores"]:
            dec = loop_keep_decision(
                s3_base_mean,
                res["scores"],
                direction=direction,
                pooled_ss=s3_pooled_ss,
                pooled_df=s3_pooled_df,
                min_margin=min_margin,
                n_base=len(seeds),
            )
            decision = dec["status"]
            if len(res["scores"]) > 1:
                s3_pooled_ss += statistics.variance(res["scores"]) * (len(res["scores"]) - 1)
                s3_pooled_df += len(res["scores"]) - 1
            if decision == "keep":
                desc = (int(res["mean_steps"] // 100), int(res["max_vram_gb"] * 10))
                ins = archive.add(
                    island=island,
                    descriptor=desc,
                    score=float(res["mean_score"]),
                    code_hash=c_hash,
                    payload={"candidate": c["id"], "cfg": c},
                )
                accepted = bool(ins.get("accepted"))
                if accepted:
                    s3_kept.append(c["id"])
                    hv = _verify_heldout(c["id"], c)
                    if not hv["truly_better"]:
                        s3_false_keeps += 1
                    elif c["kind"] != "planted_near_duplicate" and c["id"] not in s3_unique_valid:
                        s3_unique_valid.append(c["id"])
        s3_events.append({
            "candidate": c["id"], "kind": c["kind"], "island": island,
            "crashed": res["crashed"], "mean_score": res["mean_score"],
            "decision": decision, "accepted": accepted, "gpu_seconds": res["gpu_seconds"],
        })
    best_elite = archive.best_overall()
    s3_best_key = (best_elite or {}).get("payload", {}).get("candidate", "baseline")
    s3_best_cfg = (best_elite or {}).get("payload", {}).get("cfg", baseline_cfg)
    s3_final_hv = _verify_heldout(s3_best_key, s3_best_cfg) if s3_best_key != "baseline" else {
        "verified_mean": base_verify_mean, "verified_ci95": _ci95(base_verify_scores), "scores": base_verify_scores, "truly_better": False,
    }
    strategies_out["map_elites"] = {
        "wall_seconds": round(time.perf_counter() - t_s3, 3),
        "gpu_seconds": round(s3_gpu_s, 3),
        "gpu_runs_executed": s3_runs,
        "best_candidate": s3_best_key,
        "verified_heldout_mean": s3_final_hv["verified_mean"],
        "verified_heldout_ci95": s3_final_hv.get("verified_ci95"),
        "verified_gain_vs_baseline": round(base_verify_mean - float(s3_final_hv["verified_mean"]), 6) if s3_final_hv["verified_mean"] is not None else 0.0,
        "kept_count": len(s3_kept),
        "unique_valid_hypotheses": len(s3_unique_valid),
        "unique_valid_per_gpu_min": round(len(s3_unique_valid) / max(s3_gpu_s / 60.0, 1e-6), 3),
        "false_keeps": s3_false_keeps,
        "duplicates_skipped": s3_dups_skipped,
        "duplicate_gpu_runs_saved": s3_dups_skipped * len(seeds),
        "debug_recoveries": 0,
        "archive_cells": [len(g) for g in archive.islands],
        "events": s3_events,
    }

    # ---------------------------------------------------------- Strategy 4: tree_novelty (v3)
    print("[bench] Running strategy 4/4: tree_novelty (UctTreeSearch + NoveltyFilter + BanditModelRouter) ...", flush=True)
    v3_syms = _load_v3_search_symbols()
    UctTreeSearch = v3_syms["UctTreeSearch"]
    NoveltyFilter = v3_syms["NoveltyFilter"]
    BanditModelRouter = v3_syms["BanditModelRouter"]
    extract_artifact_feedback = v3_syms["extract_artifact_feedback"]

    t_s4 = time.perf_counter()
    tree = UctTreeSearch(direction=direction, exploration_c=1.414, debug_budget=2)
    nov = NoveltyFilter(threshold=0.88)
    router = BanditModelRouter(models=("fast", "strong"), exploration_c=1.0, min_usd=0.01)

    s4_base = _run_cand("baseline", baseline_cfg, seeds, "s4_tree", "data/loopval.txt")
    s4_base_scores = s4_base["scores"]
    s4_base_mean = float(s4_base["mean_score"])
    s4_cur_best_mean = s4_base_mean
    s4_pooled_df = max(1, len(s4_base_scores) - 1)
    s4_pooled_ss = (statistics.variance(s4_base_scores) * s4_pooled_df) if len(s4_base_scores) > 1 else 0.0

    tree.add_root("baseline", s4_base_mean, summary="baseline")
    nov.register(baseline_core, "baseline")

    s4_gpu_s = float(s4_base["gpu_seconds"])
    s4_runs = int(s4_base["runs_executed"])
    s4_kept: List[str] = []
    s4_false_keeps = 0
    s4_unique_valid: List[str] = []
    s4_dups_skipped = 0
    s4_debug_recoveries = 0
    s4_cfg_by_id: Dict[str, Dict[str, Any]] = {"baseline": baseline_cfg}
    s4_events: List[Dict[str, Any]] = []

    for c in pool:
        # 1. Pre-GPU AST-normalized NoveltyFilter gate (saves full multi-seed GPU runs on near-duplicates!)
        nov_chk = nov.check(c["core_code"])
        if not nov_chk.get("novel", True):
            s4_dups_skipped += 1
            s4_events.append({
                "candidate": c["id"],
                "kind": c["kind"],
                "skipped": "novelty_filter",
                "max_similarity": nov_chk.get("max_similarity"),
                "most_similar": nov_chk.get("most_similar"),
                "gpu_seconds": 0.0,
                "gpu_runs_saved": len(seeds),
            })
            continue
        nov.register(c["core_code"], c["id"])

        act = tree.next_action()
        role = str(act.get("action") or "improve")
        chosen_model = router.select(role=role)
        unit_cost = 0.02 if chosen_model == "fast" else 0.10

        res = _run_cand(c["id"], c, seeds, "s4_tree", "data/loopval.txt")
        s4_gpu_s += res["gpu_seconds"]
        s4_runs += res["runs_executed"]

        if res["crashed"]:
            fb = extract_artifact_feedback(Path(res["last_run_dir"])) if res.get("last_run_dir") else {
                "failure_class": "crash", "prompt_block": res["error_tail"],
            }
            crashed_node_id = tree.record_node(
                parent_id=act["parent_id"],
                commit=c["id"],
                action=role,
                score=None,
                crashed=True,
                error_artifact=str(fb.get("prompt_block") or res["error_tail"])[:600],
                summary=f"{c['id']} crashed ({fb.get('failure_class')})",
            )
            router.record(chosen_model, gain=0.0, usd=unit_cost, improved=False, role=role)
            s4_events.append({
                "candidate": c["id"], "kind": c["kind"], "action": role, "model_tier": chosen_model,
                "crashed": True, "failure_class": fb.get("failure_class"), "gpu_seconds": res["gpu_seconds"],
            })

            # UctTreeSearch prioritizes bounded debug recovery (`debug_budget=2`) for crashed promising nodes!
            dbg_act = tree.next_action()
            has_fix = bool(c.get("debug_full_code") if use_charlm else c.get("debug_patch"))
            if dbg_act.get("action") == "debug" and has_fix:
                dbg_model = router.select(role="debug")
                dbg_cost = 0.02 if dbg_model == "fast" else 0.10
                dbg_id = f"{c['id']}_debug_fix"
                dbg_cfg = (
                    {"full_code": c["debug_full_code"], "core_code": c["debug_core_code"]}
                    if use_charlm
                    else {**c["debug_patch"], "buggy": False}
                )
                dbg_res = _run_cand(dbg_id, dbg_cfg, seeds, "s4_tree", "data/loopval.txt")
                s4_gpu_s += dbg_res["gpu_seconds"]
                s4_runs += dbg_res["runs_executed"]
                dbg_dec_status = "crash"
                dbg_kept = False
                if not dbg_res["crashed"] and dbg_res["scores"]:
                    dec = loop_keep_decision(
                        s4_base_mean,
                        dbg_res["scores"],
                        direction=direction,
                        pooled_ss=s4_pooled_ss,
                        pooled_df=s4_pooled_df,
                        min_margin=min_margin,
                        n_base=len(seeds),
                    )
                    dbg_dec_status = dec["status"]
                    if len(dbg_res["scores"]) > 1:
                        s4_pooled_ss += statistics.variance(dbg_res["scores"]) * (len(dbg_res["scores"]) - 1)
                        s4_pooled_df += len(dbg_res["scores"]) - 1
                    gain = max(0.0, s4_base_mean - float(dbg_res["mean_score"]))
                    tree.record_node(
                        parent_id=dbg_act.get("parent_id") or crashed_node_id,
                        commit=dbg_id,
                        action="debug",
                        score=float(dbg_res["mean_score"]),
                        crashed=False,
                        summary=f"debug-recovered {c['id']}",
                    )
                    s4_cfg_by_id[dbg_id] = dbg_cfg
                    if dbg_dec_status == "keep":
                        dbg_kept = True
                        s4_debug_recoveries += 1
                        s4_kept.append(dbg_id)
                        if float(dbg_res["mean_score"]) < s4_cur_best_mean:
                            s4_cur_best_mean = float(dbg_res["mean_score"])
                        hv = _verify_heldout(dbg_id, dbg_cfg)
                        if not hv["truly_better"]:
                            s4_false_keeps += 1
                        elif dbg_id not in s4_unique_valid:
                            s4_unique_valid.append(dbg_id)
                    router.record(dbg_model, gain=gain, usd=dbg_cost, improved=dbg_kept, role="debug")
                else:
                    tree.record_node(
                        parent_id=dbg_act.get("parent_id") or crashed_node_id,
                        commit=dbg_id,
                        action="debug",
                        score=None,
                        crashed=True,
                        error_artifact=dbg_res["error_tail"][:400],
                    )
                    router.record(dbg_model, gain=0.0, usd=dbg_cost, improved=False, role="debug")
                s4_events.append({
                    "candidate": dbg_id, "kind": "debug_recovery", "action": "debug",
                    "model_tier": dbg_model, "crashed": dbg_res["crashed"],
                    "mean_score": dbg_res["mean_score"], "decision": dbg_dec_status,
                    "kept": dbg_kept, "gpu_seconds": dbg_res["gpu_seconds"],
                })
            continue

        # Clean non-crashed evaluation -> multi-seed statistical keep rule
        dec = loop_keep_decision(
            s4_base_mean,
            res["scores"],
            direction=direction,
            pooled_ss=s4_pooled_ss,
            pooled_df=s4_pooled_df,
            min_margin=min_margin,
            n_base=len(seeds),
        )
        if len(res["scores"]) > 1:
            s4_pooled_ss += statistics.variance(res["scores"]) * (len(res["scores"]) - 1)
            s4_pooled_df += len(res["scores"]) - 1
        kept = dec["status"] == "keep"
        gain = max(0.0, s4_base_mean - float(res["mean_score"])) if kept else 0.0
        tree.record_node(
            parent_id=act["parent_id"],
            commit=c["id"],
            action=role,
            score=float(res["mean_score"]),
            crashed=False,
            summary=c["title"],
        )
        s4_cfg_by_id[c["id"]] = c
        router.record(chosen_model, gain=gain, usd=unit_cost, improved=kept, role=role)
        if kept:
            s4_kept.append(c["id"])
            if float(res["mean_score"]) < s4_cur_best_mean:
                s4_cur_best_mean = float(res["mean_score"])
            hv = _verify_heldout(c["id"], c)
            if not hv["truly_better"]:
                s4_false_keeps += 1
            elif c["kind"] != "planted_near_duplicate" and c["id"] not in s4_unique_valid:
                s4_unique_valid.append(c["id"])
        s4_events.append({
            "candidate": c["id"], "kind": c["kind"], "action": role, "model_tier": chosen_model,
            "crashed": False, "mean_score": res["mean_score"], "decision": dec["status"],
            "kept": kept, "gpu_seconds": res["gpu_seconds"],
        })

    best_tree_node = tree.best_node()
    s4_best_key = str((best_tree_node or {}).get("commit") or "baseline")
    s4_best_cfg = s4_cfg_by_id.get(s4_best_key, baseline_cfg)
    s4_final_hv = _verify_heldout(s4_best_key, s4_best_cfg) if s4_best_key != "baseline" else {
        "verified_mean": base_verify_mean, "verified_ci95": _ci95(base_verify_scores), "scores": base_verify_scores, "truly_better": False,
    }
    strategies_out["tree_novelty"] = {
        "wall_seconds": round(time.perf_counter() - t_s4, 3),
        "gpu_seconds": round(s4_gpu_s, 3),
        "gpu_runs_executed": s4_runs,
        "best_candidate": s4_best_key,
        "verified_heldout_mean": s4_final_hv["verified_mean"],
        "verified_heldout_ci95": s4_final_hv.get("verified_ci95"),
        "verified_gain_vs_baseline": round(base_verify_mean - float(s4_final_hv["verified_mean"]), 6) if s4_final_hv["verified_mean"] is not None else 0.0,
        "kept_count": len(s4_kept),
        "unique_valid_hypotheses": len(s4_unique_valid),
        "unique_valid_per_gpu_min": round(len(s4_unique_valid) / max(s4_gpu_s / 60.0, 1e-6), 3),
        "false_keeps": s4_false_keeps,
        "duplicates_skipped": s4_dups_skipped,
        "duplicate_gpu_runs_saved": s4_dups_skipped * len(seeds),
        "debug_recoveries": s4_debug_recoveries,
        "bandit_router_summary": router.summary(),
        "bandit_cost_note": "Unit routing weights (0.02/0.10) exercise UCB1 locally with $0.00 real API spend.",
        "tree_snapshot_nodes": len((tree.tree_snapshot() or {}).get("nodes") or []),
        "events": s4_events,
    }

    # ---------------------------------------------------------- Explicit Kill-Test Evaluation
    lin = strategies_out["linear_ratchet"]
    trn = strategies_out["tree_novelty"]
    lin_u = int(lin["unique_valid_hypotheses"])
    trn_u = int(trn["unique_valid_hypotheses"])
    unique_gain_pct = round(100.0 * (trn_u - lin_u) / float(max(1, lin_u)), 2) if (lin_u > 0 or trn_u > 0) else 0.0
    lin_m = lin["verified_heldout_mean"]
    trn_m = trn["verified_heldout_mean"]
    metric_improvement = round(float(lin_m) - float(trn_m), 6) if (lin_m is not None and trn_m is not None) else 0.0
    false_keep_delta = int(trn["false_keeps"]) - int(lin["false_keeps"])

    meets_unique_bar = unique_gain_pct >= 15.0
    meets_metric_bar = metric_improvement > min_margin
    zero_fk_increase = false_keep_delta <= 0
    kill_passed = bool((meets_unique_bar or meets_metric_bar) and zero_fk_increase)

    kill_test = {
        "gate_rule": "(unique_valid_hypotheses_gain_pct >= +15% OR verified_metric_improvement > min_margin) AND (false_keep_delta <= 0)",
        "passed": kill_passed,
        "recommendation": "eligible_default" if kill_passed else "keep_opt_in",
        "unique_valid_linear": lin_u,
        "unique_valid_tree_novelty": trn_u,
        "unique_valid_hypotheses_gain_pct": unique_gain_pct,
        "verified_metric_linear": lin_m,
        "verified_metric_tree_novelty": trn_m,
        "verified_metric_improvement": metric_improvement,
        "false_keep_delta": false_keep_delta,
        "duplicate_gpu_runs_saved": int(trn["duplicate_gpu_runs_saved"]),
        "debug_recoveries": int(trn["debug_recoveries"]),
    }

    return {
        "workload": workload,
        "metric": metric_name,
        "direction": direction,
        "time_budget_s": time_budget if use_charlm else None,
        "train_seeds": list(seeds),
        "verify_seeds": list(verify_seeds),
        "min_margin": min_margin,
        "baseline_heldout": {
            "scores": base_verify_scores,
            "mean": base_verify_mean,
            "ci95": _ci95(base_verify_scores),
            "gpu_seconds": base_verify["gpu_seconds"],
        },
        "candidate_pool_size": len(pool),
        "strategies": strategies_out,
        "kill_test": kill_test,
    }


# ------------------------------------------------------------------ Part B: Real SOTA Recipe Suite

def run_sota_recipes_suite(
    *,
    py_exe: str,
    workdir: Path,
    cpu_fallback: bool,
    hw: Dict[str, Any],
) -> Dict[str, Any]:
    """Execute recipes/autoresearch, recipes/pretrain, and recipes/flora-floodgates end-to-end."""
    env = dict(os.environ)
    if cpu_fallback:
        env["CUDA_VISIBLE_DEVICES"] = ""
    has_torch = bool((hw.get("torch") or {}).get("torch_available"))
    backend = "torch" if has_torch else "stdlib"
    device_arg = "cpu" if cpu_fallback else ("cuda" if (hw.get("torch") or {}).get("cuda_available") else "cpu")
    out: Dict[str, Any] = {"backend": backend, "device": device_arg, "packs": {}}

    # 1. recipes/autoresearch (2 seeds + independent logit eval parity)
    print(f"[recipes] Running recipes/autoresearch ({backend}/{device_arg}) ...", flush=True)
    ar_runs: List[Dict[str, Any]] = []
    ar_ok = True
    for seed in (42, 43):
        rdir = workdir / "recipes" / f"autoresearch_s{seed}"
        rdir.mkdir(parents=True, exist_ok=True)
        rc_tr, tr_out, tr_err, dt_tr = _run_cmd(
            [py_exe, str(KIT_ROOT / "recipes/autoresearch/adapter_train.py"),
             "--backend", backend, "--seed", str(seed), "--steps", "40", "--output-dir", str(rdir)],
            cwd=KIT_ROOT, env=env, timeout=180,
        )
        tr_j = _last_json_object(tr_out) or {}
        rc_ev, ev_out, ev_err, dt_ev = _run_cmd(
            [py_exe, str(KIT_ROOT / "recipes/autoresearch/independent_eval.py"), "--run-dir", str(rdir)],
            cwd=KIT_ROOT, env=env, timeout=120,
        )
        ev_j = _last_json_object(ev_out) or {}
        ok_s = bool(rc_tr == 0 and rc_ev == 0 and ev_j.get("parity_ok") is True)
        ar_ok = ar_ok and ok_s
        ar_runs.append({
            "seed": seed,
            "ok": ok_s,
            "val_bpb": ev_j.get("val_bpb"),
            "native_val_bpb": ev_j.get("native_val_bpb"),
            "parity_diff": ev_j.get("parity_diff"),
            "parity_ok": ev_j.get("parity_ok"),
            "train_s": tr_j.get("train_s"),
            "wall_s": round(dt_tr + dt_ev, 3),
            "vram_gb": tr_j.get("vram_gb", 0.0),
            "device": tr_j.get("device"),
            "error": None if ok_s else (tr_err or ev_err)[-300:],
        })
    seed_differs = (
        len(ar_runs) == 2
        and ar_runs[0].get("val_bpb") is not None
        and ar_runs[1].get("val_bpb") is not None
        and ar_runs[0]["val_bpb"] != ar_runs[1]["val_bpb"]
    )
    out["packs"]["autoresearch"] = {
        "ok": bool(ar_ok and seed_differs),
        "seed_propagation_verified": seed_differs,
        "runs": ar_runs,
    }

    # 2. recipes/pretrain (NorMuon+CWD + AdamW + WSD + preflight_check + check_preflight --eval)
    print(f"[recipes] Running recipes/pretrain ({backend}/{device_arg}) ...", flush=True)
    pt_dir = workdir / "recipes" / "pretrain_s42"
    pt_dir.mkdir(parents=True, exist_ok=True)
    pt_cmd = [
        py_exe, str(KIT_ROOT / "recipes/pretrain/smoke_pretrain.py"),
        "--backend", backend, "--steps", "50", "--seed", "42", "--output-dir", str(pt_dir),
    ]
    if backend == "torch":
        pt_cmd += ["--device", device_arg]
    rc_pt, pt_out, pt_err, dt_pt = _run_cmd(pt_cmd, cwd=KIT_ROOT, env=env, timeout=180)
    pt_j = _last_json_object(pt_out) or {}
    rc_pe, pe_out, pe_err, dt_pe = _run_cmd(
        [py_exe, str(KIT_ROOT / "recipes/pretrain/check_preflight.py"), "--eval", str(pt_dir)],
        cwd=KIT_ROOT, env=env, timeout=60,
    )
    pe_j = _last_json_object(pe_out) or {}
    pt_ok = bool(rc_pt == 0 and rc_pe == 0 and pt_j.get("ok") is True and pe_j.get("ok") is True)
    out["packs"]["pretrain"] = {
        "ok": pt_ok,
        "device": pt_j.get("device"),
        "seed": 42,
        "init_loss": pt_j.get("init_loss"),
        "final_loss": pt_j.get("final_loss"),
        "val_bpb": pt_j.get("val_bpb"),
        "tokens_per_s": pt_j.get("tokens_per_s"),
        "preflight_mutated": pt_j.get("preflight_mutated"),
        "muon_2d_tensors": pt_j.get("muon_2d_tensors"),
        "adamw_other_tensors": pt_j.get("adamw_other_tensors"),
        "nvfp4_ok": pe_j.get("nvfp4_ok"),
        "vram_gb": pt_j.get("vram_gb", 0.0),
        "wall_s": round(dt_pt + dt_pe, 3),
        "error": None if pt_ok else (pt_err or pe_err)[-300:],
    }

    # 3. recipes/flora-floodgates (Looped MTP + shallow LoRA + fresh-process lossless export parity)
    print(f"[recipes] Running recipes/flora-floodgates ({backend}/{device_arg}) ...", flush=True)
    fl_dir = workdir / "recipes" / "flora_s42"
    fl_dir.mkdir(parents=True, exist_ok=True)
    fl_cmd = [
        py_exe, str(KIT_ROOT / "recipes/flora-floodgates/smoke_flora.py"),
        "--backend", backend, "--steps", "40", "--lora-steps", "30", "--decode-tokens", "48",
        "--seed", "42", "--output-dir", str(fl_dir),
    ]
    if backend == "torch":
        fl_cmd += ["--device", device_arg]
    rc_fl, fl_out, fl_err, dt_fl = _run_cmd(fl_cmd, cwd=KIT_ROOT, env=env, timeout=180)
    fl_j = _last_json_object(fl_out) or {}
    rc_fv, fv_out, fv_err, dt_fv = _run_cmd(
        [py_exe, str(KIT_ROOT / "recipes/flora-floodgates/flora_export_verify.py"), "--run-dir", str(fl_dir)],
        cwd=KIT_ROOT, env=env, timeout=60,
    )
    fv_j = _last_json_object(fv_out) or {}
    fl_ok = bool(rc_fl == 0 and rc_fv == 0 and fl_j.get("ok") is True and float(fv_j.get("max_abs_diff", 1.0)) <= 1e-4)
    out["packs"]["flora-floodgates"] = {
        "ok": fl_ok,
        "device": fl_j.get("device"),
        "seed": 42,
        "preflight_base": fl_j.get("preflight_base"),
        "preflight_lora": fl_j.get("preflight_lora"),
        "base_loss": fl_j.get("base_loss"),
        "drafter_kl": fl_j.get("drafter_kl"),
        "spec_exact_match": fl_j.get("spec_exact_match"),
        "tokens_per_second": fv_j.get("tokens_per_second"),
        "speedup_x": fv_j.get("speedup_x"),
        "mean_accepted_tokens": fv_j.get("mean_accepted_tokens"),
        "max_abs_diff": fv_j.get("max_abs_diff"),
        "fidelity": fv_j.get("fidelity"),
        "vram_gb": fv_j.get("vram_gb", 0.0),
        "wall_s": round(dt_fl + dt_fv, 3),
        "error": None if fl_ok else (fl_err or fv_err)[-300:],
    }

    out["all_ok"] = all(bool(p.get("ok")) for p in out["packs"].values())
    return out


# ------------------------------------------------------------------ Markdown Formatter

def render_markdown(report: Dict[str, Any]) -> str:
    hw = report["provenance"]
    lines: List[str] = [
        "# v3.0.0 Real GPU Benchmark & Kill-Test Report",
        "",
        f"- **Timestamp (UTC):** `{hw['timestamp_utc']}`",
        f"- **Commit SHA:** `{hw['commit_sha']}` (dirty: `{hw['git_dirty']}`)",
        f"- **Hardware:** `{hw['gpu_label']}` | Platform: `{hw['platform']}`",
        f"- **Worker Python / PyTorch:** `{hw['torch'].get('python', hw['driver_python'])}` / `{hw['torch'].get('torch_version', 'none')}`",
        "",
    ]

    topo = report.get("topology_benchmark")
    if topo:
        kt = topo["kill_test"]
        bh = topo["baseline_heldout"]
        lines += [
            f"## 1. Search Topology Head-to-Head (`{topo['workload']}`, metric `{topo['metric']}` ↓)",
            "",
            f"- **Baseline held-out (`seeds={topo['verify_seeds']}`):** `{bh['mean']:.5f}` (95% CI `{bh['ci95']}`)",
            f"- **Candidate pool:** `{topo['candidate_pool_size']}` mutations (real gains + planted noisy/null + AST near-duplicates + shape/attr-bugged promising)",
            "",
            "| Strategy | Best Candidate | Held-Out Mean (95% CI) | Gain vs Base | Unique Valid | False Keeps | Dup Runs Saved | Debug Saves | GPU Wall (s) |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for sname in ("naive_single_seed", "linear_ratchet", "map_elites", "tree_novelty"):
            st = topo["strategies"].get(sname)
            if not st:
                continue
            hm = f"{st['verified_heldout_mean']:.5f}" if st.get("verified_heldout_mean") is not None else "n/a"
            ci = st.get("verified_heldout_ci95") or []
            ci_s = f" [{ci[0]:.4f}, {ci[1]:.4f}]" if len(ci) == 2 else ""
            lines.append(
                f"| `{sname}` | `{st['best_candidate']}` | `{hm}`{ci_s} | `{st['verified_gain_vs_baseline']:+.5f}` "
                f"| `{st['unique_valid_hypotheses']}` | `{st['false_keeps']}` "
                f"| `{st['duplicate_gpu_runs_saved']}` | `{st['debug_recoveries']}` | `{st['gpu_seconds']:.1f}` |"
            )
        lines += [
            "",
            f"**Kill-Test Gate (`tree_novelty` vs `linear_ratchet`):** `{'PASS' if kt['passed'] else 'HOLD (opt-in)'}` "
            f"— unique valid hypotheses `{kt['unique_valid_linear']} -> {kt['unique_valid_tree_novelty']}` "
            f"(`{kt['unique_valid_hypotheses_gain_pct']:+.1f}%`), verified metric delta `{kt['verified_metric_improvement']:+.5f}`, "
            f"false-keep delta `{kt['false_keep_delta']:+d}`, duplicate GPU runs saved `{kt['duplicate_gpu_runs_saved']}`, "
            f"debug recoveries `{kt['debug_recoveries']}` -> recommendation: **`{kt['recommendation']}`**.",
            "",
        ]

    rec = report.get("sota_recipes")
    if rec:
        lines += [
            f"## 2. Real SOTA Pack End-to-End Suite (`{rec['backend']}` / `{rec['device']}`)",
            "",
            "| Recipe Pack | Status | Key Measured Metrics | Parity / Verification | VRAM (GB) | Wall (s) |",
            "|---|---|---|---|---:|---:|",
        ]
        ar = rec["packs"].get("autoresearch") or {}
        ar_r0 = (ar.get("runs") or [{}])[0]
        ar_r1 = (ar.get("runs") or [{}, {}])[1] if len(ar.get("runs") or []) > 1 else {}
        lines.append(
            f"| `recipes/autoresearch` | `{'PASS' if ar.get('ok') else 'FAIL'}` "
            f"| s42 `val_bpb={ar_r0.get('val_bpb')}`, s43 `val_bpb={ar_r1.get('val_bpb')}` "
            f"| `parity_diff={ar_r0.get('parity_diff')}`, seed_diff=`{ar.get('seed_propagation_verified')}` "
            f"| `{ar_r0.get('vram_gb', 0.0)}` | `{round(float(ar_r0.get('wall_s') or 0) + float(ar_r1.get('wall_s') or 0), 2)}` |"
        )
        pt = rec["packs"].get("pretrain") or {}
        lines.append(
            f"| `recipes/pretrain` | `{'PASS' if pt.get('ok') else 'FAIL'}` "
            f"| loss `{pt.get('init_loss')} -> {pt.get('final_loss')}`, `val_bpb={pt.get('val_bpb')}`, `{pt.get('tokens_per_s')} tok/s` "
            f"| preflight `{pt.get('preflight_mutated')}`, NorMuon 2D=`{pt.get('muon_2d_tensors')}`, NVFP4=`{pt.get('nvfp4_ok')}` "
            f"| `{pt.get('vram_gb', 0.0)}` | `{pt.get('wall_s', 0.0)}` |"
        )
        fl = rec["packs"].get("flora-floodgates") or {}
        lines.append(
            f"| `recipes/flora-floodgates` | `{'PASS' if fl.get('ok') else 'FAIL'}` "
            f"| `base_loss={fl.get('base_loss')}`, `kl={fl.get('drafter_kl')}`, `accept={fl.get('mean_accepted_tokens')}`, `{fl.get('tokens_per_second')} tok/s` "
            f"| `max_abs_diff={fl.get('max_abs_diff')}`, `fidelity={fl.get('fidelity')}`, exact=`{fl.get('spec_exact_match')}` "
            f"| `{fl.get('vram_gb', 0.0)}` | `{fl.get('wall_s', 0.0)}` |"
        )
        lines.append("")

    ph = report.get("pareto_halving")
    if ph:
        sv = ph.get("savings") or {}
        lines += [
            f"## 3. Multi-Objective Pareto Frontier & Safe Top-K Halving (`{ph.get('workload')}`)",
            "",
            f"- **Rung 1 (`{ph.get('rung1_budget_s')}s`) -> Promoted Top-2:** `{ph.get('promoted')}` | **Pruned:** `{ph.get('pruned')}`",
            f"- **GPU Budget Saved (`SafeHalvingScheduler`):** `{sv.get('saved_cost_s', 0.0):.1f}s` (`{sv.get('savings_pct', 0.0):.1f}%`, actual `{sv.get('actual_cost_s', 0.0):.1f}s` vs full `{sv.get('full_budget_cost_s', 0.0):.1f}s`)",
            f"- **3D Pareto Frontier (`val_bpb` ↓, `tok_per_s` ↑, `peak_vram_gb` ↓):** `{ph.get('pareto_frontier_size')}` non-dominated points, exact hypervolume `{ph.get('pareto_hypervolume')}`",
            "",
            "| Frontier Item | `val_bpb` ↓ | `tok_per_s` ↑ | `peak_vram_gb` ↓ | Crowding |",
            "|---|---:|---:|---:|---:|",
        ]
        for pt_item in ph.get("pareto_frontier") or []:
            m = pt_item.get("metrics") or {}
            lines.append(
                f"| `{pt_item.get('item_id')}` | `{m.get('val_bpb')}` | `{m.get('tok_per_s')}` | `{m.get('peak_vram_gb')}` | `{pt_item.get('crowding_distance')}` |"
            )
        lines.append("")

    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ Section C: v4.0.0 Pareto Frontier + Safe Halving

def run_pareto_halving_benchmark(
    *,
    py_exe: str,
    workdir: Path,
    seeds: Sequence[int],
    time_budget: float,
    cpu_fallback: bool,
    hw: Dict[str, Any],
) -> Dict[str, Any]:
    """Run real GPU/CPU multi-objective ParetoArchive (val_bpb, tok_per_s, peak_vram_gb) +
    ComputeWise-safe SafeHalvingScheduler(keep_top_k=2) on benchmarks/charlm."""
    import math as _math
    from nnharness.search import ParetoArchive, SafeHalvingScheduler

    ws = workdir / "pareto_charlm_ws"
    _prepare_charlm_workspace(ws)
    baseline_core = _charlm_evolve_baseline()
    baseline_full = CHARLM_BOILERPLATE_HEAD + "\n" + baseline_core + "\n" + CHARLM_BOILERPLATE_TAIL
    pool = _build_charlm_pool()
    by_id = {c["id"]: c for c in pool}
    selected = [
        {"id": "baseline", "title": "baseline charlm", "full_code": baseline_full},
        by_id["cand_01_null_smooth"],
        by_id["cand_03_fast_adamw"],
        by_id["cand_05_cosine_bf16"],
    ]

    rung1_budget = max(0.8, round(0.4 * float(time_budget), 2))
    rung2_budget = float(time_budget)
    rung1_seeds = [int(seeds[0])] if seeds else [1]
    rung2_seeds = [int(s) for s in (seeds or [1, 2, 3])]

    sched = SafeHalvingScheduler(rungs=[1, 2], keep_top_k=2, keep_fraction=0.5, direction="minimize")
    pareto = ParetoArchive(
        objectives=[("val_bpb", "minimize"), ("tok_per_s", "maximize"), ("peak_vram_gb", "minimize")]
    )

    rung1_results: List[Dict[str, Any]] = []
    t0 = time.perf_counter()
    print(f"[pareto-halving] Rung 1 ({rung1_budget}s, seed={rung1_seeds[0]}) across {len(selected)} candidates ...", flush=True)
    for cand in selected:
        ev = _eval_charlm_candidate(
            py_exe=py_exe,
            ws=ws,
            train_code=cand["full_code"],
            seeds=rung1_seeds,
            time_budget=rung1_budget,
            eval_split="data/loopval.txt",
            run_root=workdir / "runs" / "pareto_rung1" / cand["id"],
            cpu_fallback=cpu_fallback,
        )
        loss = ev.get("mean_score")
        val_bpb = round(float(loss) / _math.log(2.0), 6) if isinstance(loss, (int, float)) else None
        tok_per_s = round(
            float(ev.get("mean_tokens") or (float(ev.get("mean_steps") or 0.0) * float(ev.get("batch_size") or 64) * float(ev.get("block_size") or 128)))
            / max(0.1, rung1_budget),
            1,
        )
        vram_gb = float(ev.get("max_vram_gb") or 0.0)
        sched.register(cand["id"], rung=1, score=val_bpb, cost_s=float(ev.get("gpu_seconds") or 0.0))
        p_add = None
        if val_bpb is not None:
            p_add = pareto.add(
                f"{cand['id']}@r1",
                {"val_bpb": val_bpb, "tok_per_s": tok_per_s, "peak_vram_gb": vram_gb},
                payload={"candidate": cand["id"], "rung": 1, "val_loss": loss},
            )
        rung1_results.append({
            "candidate": cand["id"],
            "title": cand["title"],
            "crashed": bool(ev.get("crashed")),
            "val_loss": loss,
            "val_bpb": val_bpb,
            "tok_per_s": tok_per_s,
            "peak_vram_gb": vram_gb,
            "gpu_seconds": ev.get("gpu_seconds", 0.0),
            "pareto": p_add,
        })

    dec1 = sched.decide_rung(1)
    promoted = list(dec1["promoted"])
    pruned = list(dec1["pruned"])

    rung2_results: List[Dict[str, Any]] = []
    full_cand_costs: List[float] = []
    print(f"[pareto-halving] Rung 2 ({rung2_budget}s, seeds={rung2_seeds}) on promoted Top-{len(promoted)}: {promoted} ...", flush=True)
    for cid in promoted:
        cand = next(c for c in selected if c["id"] == cid)
        ev2 = _eval_charlm_candidate(
            py_exe=py_exe,
            ws=ws,
            train_code=cand["full_code"],
            seeds=rung2_seeds,
            time_budget=rung2_budget,
            eval_split="data/test.txt",
            run_root=workdir / "runs" / "pareto_rung2" / cid,
            cpu_fallback=cpu_fallback,
        )
        loss2 = ev2.get("mean_score")
        val_bpb2 = round(float(loss2) / _math.log(2.0), 6) if isinstance(loss2, (int, float)) else None
        tok_per_s2 = round(
            float(ev2.get("mean_tokens") or (float(ev2.get("mean_steps") or 0.0) * float(ev2.get("batch_size") or 64) * float(ev2.get("block_size") or 128)))
            / max(0.1, rung2_budget),
            1,
        )
        vram_gb2 = float(ev2.get("max_vram_gb") or 0.0)
        g2 = float(ev2.get("gpu_seconds") or 0.0)
        full_cand_costs.append(g2)
        sched.register(cid, rung=2, score=val_bpb2, cost_s=g2)
        p_add2 = None
        if val_bpb2 is not None:
            p_add2 = pareto.add(
                f"{cid}@r2",
                {"val_bpb": val_bpb2, "tok_per_s": tok_per_s2, "peak_vram_gb": vram_gb2},
                payload={"candidate": cid, "rung": 2, "val_loss": loss2},
            )
        rung2_results.append({
            "candidate": cid,
            "crashed": bool(ev2.get("crashed")),
            "val_loss": loss2,
            "val_bpb": val_bpb2,
            "tok_per_s": tok_per_s2,
            "peak_vram_gb": vram_gb2,
            "gpu_seconds": g2,
            "pareto": p_add2,
        })

    dec2 = sched.decide_rung(2)
    r1_mean = statistics.fmean(float(r["gpu_seconds"]) for r in rung1_results) if rung1_results else 0.0
    full_cost_est = (statistics.fmean(full_cand_costs) + r1_mean) if full_cand_costs else (r1_mean * 3.0)
    savings = sched.savings_summary(full_rung_cost_s=full_cost_est)
    return {
        "ok": all(not r["crashed"] for r in rung1_results + rung2_results),
        "workload": "charlm",
        "device": (hw.get("torch") or {}).get("cuda_device") or hw.get("gpu_label"),
        "rung1_budget_s": rung1_budget,
        "rung2_budget_s": rung2_budget,
        "rung1_results": rung1_results,
        "rung1_decision": dec1,
        "rung2_results": rung2_results,
        "rung2_decision": dec2,
        "promoted": promoted,
        "pruned": pruned,
        "savings": savings,
        "pareto_frontier_size": len(pareto.frontier()),
        "pareto_hypervolume": round(pareto.hypervolume(), 6),
        "pareto_frontier": pareto.frontier(),
        "wall_seconds": round(time.perf_counter() - t0, 3),
    }


# ------------------------------------------------------------------ CLI

def _parse_int_csv(raw: str) -> List[int]:
    vals = [int(x.strip()) for x in str(raw).split(",") if x.strip()]
    if not vals:
        raise argparse.ArgumentTypeError("expected comma-separated integers (e.g. 1,2,3)")
    return vals


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Reproducible real-GPU Search Topology Kill-Test & SOTA Pack Benchmark (v3.0.0, pure stdlib)."
    )
    ap.add_argument("--python", default=sys.executable, help="Python executable for PyTorch training subprocesses")
    ap.add_argument("--cpu-fallback", action="store_true", help="Force/allow CPU execution instead of requiring CUDA")
    ap.add_argument("--workload", choices=("charlm", "autoresearch"), default="charlm",
                    help="Training workload for 4-strategy topology head-to-head (default: charlm)")
    ap.add_argument("--time-budget", type=float, default=2.5,
                    help="Seconds per charlm training run (default: 2.5s; full 4-strategy run ~3 min on RTX 5090)")
    ap.add_argument("--seeds", type=_parse_int_csv, default=[1, 2, 3],
                    help="Training seed panel for multi-seed strategies (default: 1,2,3)")
    ap.add_argument("--verify-seeds", type=_parse_int_csv, default=[101, 102, 103],
                    help="Held-out verification seeds scored on test.txt (default: 101,102,103)")
    ap.add_argument("--min-margin", type=float, default=0.005, help="Minimum statistical keep margin (default: 0.005)")
    ap.add_argument("--only", choices=("all", "topology", "recipes", "pareto-halving"), default="all")
    ap.add_argument("--pareto-halving", dest="pareto_halving", action="store_true", default=True,
                    help="run Section C multi-objective ParetoArchive + SafeHalvingScheduler(keep_top_k=2) benchmark (default: on)")
    ap.add_argument("--skip-pareto-halving", dest="pareto_halving", action="store_false",
                    help="skip Section C Pareto + SafeHalving benchmark")
    ap.add_argument("--workdir", default=None, help="Optional persistent working directory (default: clean temp dir)")
    ap.add_argument("--json-out", default=None, help="Write full machine-readable JSON report to this path")
    ap.add_argument("--md-out", default=None, help="Write Markdown summary tables to this path")
    ap.add_argument("--dry-run", action="store_true", help="Probe hardware & display execution plan without training")
    a = ap.parse_args(argv)

    hw = probe_hardware(a.python, a.cpu_fallback)
    if a.dry_run:
        pool = _build_charlm_pool() if a.workload == "charlm" else _build_autoresearch_pool()
        plan = {
            "schema": "nnharness.v3_gpu_bench/v1",
            "dry_run": True,
            "provenance": hw,
            "config": {
                "workload": a.workload,
                "only": a.only,
                "time_budget_s": a.time_budget,
                "seeds": a.seeds,
                "verify_seeds": a.verify_seeds,
                "min_margin": a.min_margin,
            },
            "strategies": ["naive_single_seed", "linear_ratchet", "map_elites", "tree_novelty"],
            "candidate_pool": [{"id": c["id"], "kind": c["kind"], "title": c["title"]} for c in pool],
            "sota_packs": ["recipes/autoresearch", "recipes/pretrain", "recipes/flora-floodgates"],
        }
        print(json.dumps(plan, indent=2))
        return 0

    if not a.cpu_fallback and not (hw.get("torch") or {}).get("cuda_available"):
        sys.stderr.write(
            "run_v3_gpu_bench: CUDA GPU not available in worker Python. "
            "Pass --cpu-fallback to run explicitly on CPU or point --python to a CUDA PyTorch environment.\n"
        )
        return 2

    t_all = time.perf_counter()
    report: Dict[str, Any] = {
        "schema": "nnharness.v3_gpu_bench/v1",
        "provenance": hw,
        "topology_benchmark": None,
        "sota_recipes": None,
        "pareto_halving": None,
    }

    tmp_ctx = None
    if a.workdir:
        work = Path(a.workdir).resolve()
        work.mkdir(parents=True, exist_ok=True)
    else:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="nn-v3-gpu-bench-")
        work = Path(tmp_ctx.name)

    try:
        if a.only in ("all", "topology"):
            report["topology_benchmark"] = run_topology_benchmark(
                py_exe=a.python,
                workdir=work,
                workload=a.workload,
                seeds=a.seeds,
                verify_seeds=a.verify_seeds,
                time_budget=a.time_budget,
                cpu_fallback=a.cpu_fallback,
                min_margin=a.min_margin,
                hw=hw,
            )
        if a.only in ("all", "recipes"):
            report["sota_recipes"] = run_sota_recipes_suite(
                py_exe=a.python,
                workdir=work,
                cpu_fallback=a.cpu_fallback,
                hw=hw,
            )
        if a.only == "pareto-halving" or (a.only == "all" and a.pareto_halving):
            report["pareto_halving"] = run_pareto_halving_benchmark(
                py_exe=a.python,
                workdir=work,
                seeds=a.seeds,
                time_budget=a.time_budget,
                cpu_fallback=a.cpu_fallback,
                hw=hw,
            )
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    report["total_wall_seconds"] = round(time.perf_counter() - t_all, 3)
    md = render_markdown(report)

    if a.json_out:
        jp = Path(a.json_out)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if a.md_out:
        mp = Path(a.md_out)
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(md, encoding="utf-8")

    print(md)
    recipes_ok = True if report["sota_recipes"] is None else bool(report["sota_recipes"].get("all_ok"))
    ph_ok = True if report["pareto_halving"] is None else bool(report["pareto_halving"].get("ok"))
    return 0 if (recipes_ok and ph_ok) else 1


if __name__ == "__main__":
    sys.exit(main())
