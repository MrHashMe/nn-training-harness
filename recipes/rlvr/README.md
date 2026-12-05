# RLVR & Post-Training Guard Pack (`recipes/rlvr`)

> **Pack Tier — Lightweight Verifier Checker / Guard Stub:** Ships `check_tito_parity.py` (a pure-stdlib TITO token-ID/logprob parity, RL-audit `arXiv:2610.28027`, Detent/FlashInfer batch-invariance Trial check, and MAD confidence validator) plus `nn-training.task.json` and `pyproject.toml`. **No Unsloth, TRL, or veRL GRPO/DAPO training scripts are bundled here**—bring your own post-training loop and validate its rollouts/exports with `check_tito_parity.py`.

Intended governance contract for external TRL (`>= 1.18.1`) / veRL (`>= 0.9.1`) / Unsloth post-training runs under `nn-training-harness`:
- **Post-GRPO objectives (external trainer):** GSPO (`importance_sampling_level="sequence"`), DAPO (`Clip-Higher` 0.2/0.28 + dynamic sampling), CISPO, Dr.GRPO, and On-Policy Self-Distillation (OPSD).
- **RL-audit checks (`arXiv:2610.28027`) in `check_tito_parity.py`:** Validates loss-normalization denominator consistency, Schulman `k3` KL estimator sign/non-negativity, and response-only sequence masking (catching prompt-token gradient leakage).
- **Detent / FlashInfer Batch-Invariance (Trial):** Verifies `bs=1` vs `bs=N` zero-drift logprob parity (`check_batch_invariance`) alongside Token-In-Token-Out (TITO) ID identity and MAD confidence (`>= 2.0x`).
- **OSPO Licensing Note:** `unsloth` carries a **Dual Apache-2.0 / AGPL-3.0** boundary; commercial deployments should verify compliance (e.g., via `nn audit-stack --policy commercial`) or use Apache-2.0 `trl>=1.18.1` / `verl>=0.9.1`.
- **Local telemetry:** Optional external `trackio[mcp]` server (`GRADIO_MCP_SERVER=True trackio show`).
