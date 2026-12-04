# RLVR & Post-Training Guard Pack (`recipes/rlvr`)

> **Pack Tier — Lightweight Verifier Checker / Guard Stub:** Ships `check_tito_parity.py` (a pure-stdlib TITO token-ID/logprob parity, BF16 LoRA merge, and MAD confidence validator) plus `nn-training.task.json` and `pyproject.toml`. **No Unsloth, TRL, or veRL GRPO/DAPO training scripts are bundled here**—bring your own post-training loop and validate its rollouts/exports with `check_tito_parity.py`.

Intended governance contract for external Unsloth / TRL / veRL post-training runs under `nn-training-harness`:
- **Post-GRPO objectives (external trainer):** GSPO (`importance_sampling_level="sequence"`), DAPO (`Clip-Higher` 0.2/0.28 + dynamic sampling), CISPO, Dr.GRPO, and On-Policy Self-Distillation (OPSD).
- **Shipped verifier (`check_tito_parity.py`):** Enforces Token-In-Token-Out (TITO) ID identity, logprob parity, Merge-Aware BF16 LoRA checks, and MAD confidence (`>= 2.0x`).
- **Local telemetry:** Optional external `trackio[mcp]` server (`GRADIO_MCP_SERVER=True trackio show`).
