# Dec-2026 SOTA Pretraining Recipe Pack (`recipes/pretrain`)

Opt-in isolated `uv` pack for frontier dense & MoE LLM pretraining under `nn-training-harness`:
- **Depth-Transfer & Spectral Optimizers:** Parameter-geometry split (`Dion3`, `MuonH`, `NorMuon + CWD`, or 8-step `Polar Express Muon` on hidden 2D matrices; `AdamW` on embeddings/norms/`lm_head`) with **CompleteP**, **Complete(d)P** (`0.5 <= alpha <= 1.0` + QK-Norm), and **Complete Scion** (`arXiv:2611.15291`) depth-transferable scaling checks + WSD schedule.
- **Low-Bit Precision (`TE 2.21.0`):** Blackwell OCP MXFP8 or 4-pillar NVFP4 with **Transformer Engine `2.21.0`** (`UE5M3` NVFP4 block scaling, SM120/SM121 16×16 RHT on Wgrad, `nvidia-cutlass-dsl >= 4.8.0`).
- **Pre-flight & Elastic Dataloader Gates:** Calls `runlog.preflight_check(...)` before launching multi-hour jobs and ships an opt-in **Zephon `0.2.1` (Trial)** elastic-determinism dataloader smoke check (`check_preflight.py --check-zephon`).
- **Throughput first:** Run `nn profile` and test `torch.compile(model, mode="max-autotune")` + fused QKV/MLP projections before architecture swaps.

## Executable Smoke Test (PyTorch CUDA / CPU + stdlib fallback)

```bash
# Live PyTorch (uses CUDA/RTX 5090 automatically if available; falls back to CPU/stdlib):
python recipes/pretrain/smoke_pretrain.py --backend auto --steps 50 --output-dir /tmp/pretrain-run
python recipes/pretrain/check_preflight.py --eval /tmp/pretrain-run

# Pure-stdlib offline contract checks (NVFP4, TE 2.21.0, CompleteP/Dion3/MuonH, Zephon 0.2.1 Trial):
python recipes/pretrain/check_preflight.py --check --check-te --check-scaling --check-zephon
python recipes/pretrain/smoke_pretrain.py --backend stdlib --steps 20
```
