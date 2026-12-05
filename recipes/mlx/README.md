# Apple Silicon MLX LoRA & GRPO Reference Recipe (`recipes/mlx`)

Reference Apple Silicon (`M1` – `M4 Ultra`, unified memory 16 GB – 512 GB) training harness integrating `RunLog`, phase timing (`rl.phase("data"|"compute"|"eval")`), and `nnharness.callbacks.mlx_callback(rl)` with zero required third-party dependencies at import time.

## Setup (Apple Silicon M1–M4 Ultra)

On macOS `arm64` (Apple Silicon):

```bash
uv venv --python 3.11
source .venv/bin/activate
uv pip install mlx mlx-lm
```

On Windows or Linux CI (no Apple Silicon GPU required), `--smoke` automatically runs the deterministic pure-Python CPU/mock engine through the exact same `RunLog` + `rl.phase()` + `mlx_callback(rl)` contract.

## LoRA & GRPO Usage

```bash
# LoRA supervised adapter fine-tuning on Apple Silicon Metal GPU:
python recipes/mlx/mlx_train.py \
  --mode lora \
  --model mlx-community/Qwen2.5-0.5B-Instruct-4bit \
  --lora-rank 16 \
  --lora-alpha 32 \
  --steps 200 \
  --memory-limit-gb 24 \
  --out-dir runs/mlx-qwen-lora

# GRPO group-relative RLVR fine-tuning on Apple Silicon:
python recipes/mlx/mlx_train.py \
  --mode grpo \
  --group-size 8 \
  --kl-coef 0.04 \
  --steps 200 \
  --memory-limit-gb 48 \
  --out-dir runs/mlx-qwen-grpo
```

## Unified Memory & Telemetry Monitoring

Every run emits harness-native artifacts under `--out-dir`:
- `metrics.jsonl`: per-step `train/loss`, `lr`, `grad_norm`, `tokens_per_sec`, `metal_active_gb`, `metal_peak_gb`, `metal_cache_gb`, `timing_split` (`step_ms` on train steps; `data` / `compute` / `eval` phase breakdown on eval steps), `val_loss`, plus GRPO signals (`reward_mean`, `reward_std`, `kl`, `zero_adv_group_frac`, `clip_frac`) in `--mode grpo`.
- `result.json`: terminal run state (`completed`) & best `val_loss` checkpoint reference.
- `checkpoints/`: saved LoRA adapter weights (`best_adapter.safetensors` on real MLX or `best_adapter.json` in CPU smoke mode) + `adapter_config.json`, SHA-256 recorded in `healthy_checkpoints.jsonl`.

Use `--memory-limit-gb` on 16–36 GB MacBooks (M1/M2/M3/M4 Pro) or 64–512 GB Studios (Max/Ultra) to call `mx.set_memory_limit()` and prevent macOS unified-memory swap thrashing.

## Offline `--smoke` Verification

```bash
# LoRA smoke test:
python recipes/mlx/mlx_train.py --smoke --mode lora --steps 8 --seed 42 --out-dir /tmp/mlx-smoke-lora

# GRPO smoke test:
python recipes/mlx/mlx_train.py --smoke --mode grpo --steps 8 --seed 42 --out-dir /tmp/mlx-smoke-grpo
```
