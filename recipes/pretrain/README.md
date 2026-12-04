# 2026 SOTA Pretraining Recipe Pack (`recipes/pretrain`)

Opt-in isolated `uv` pack for frontier dense & MoE LLM pretraining under `nn-training-harness`:
- **Optimizers:** Parameter-geometry split (`NorMuon + CWD` or 8-step `Polar Express Muon` on 2D hidden weights; `AdamW` on embeddings/norms/`lm_head`; `MuonClip` for 100B–1T+ MoE; `KL-SOAP` for 100M-token batches / DiLoCo) + WSD schedule.
- **Low-bit:** Blackwell OCP MXFP8 or 4-pillar NVFP4 (`check_preflight.py` validates all 4 required pillars).
- **Pre-flight gate:** Calls `runlog.preflight_check(model, opt, loss_fn, batch, unigram_floor=7.66)` before launching multi-hour jobs.
- **Throughput first:** Run `nn profile` and test `torch.compile(model, mode="max-autotune")` + fused QKV/MLP projections before architecture swaps.

## Executable Smoke Test (PyTorch CUDA / CPU + stdlib fallback)

```bash
# Live PyTorch (uses CUDA/RTX 5090 automatically if available; falls back to CPU/stdlib):
python recipes/pretrain/smoke_pretrain.py --backend auto --steps 50 --output-dir /tmp/pretrain-run
python recipes/pretrain/check_preflight.py --eval /tmp/pretrain-run

# Pure-stdlib offline contract check (no PyTorch required):
python recipes/pretrain/smoke_pretrain.py --backend stdlib --steps 20
```
