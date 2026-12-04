# 2026 SOTA RLVR & Post-Training Pack (`recipes/rlvr`)

Isolated `uv` pack covering Unsloth + TRL v1.0 / veRL post-training under `nn-training-harness`:
- **Post-GRPO objectives:** GSPO (`importance_sampling_level="sequence"`), DAPO (`Clip-Higher` 0.2/0.28 + dynamic sampling), CISPO, Dr.GRPO, and On-Policy Self-Distillation (OPSD, 4–8× token efficiency).
- **Parity contract:** `check_tito_parity.py` enforces Token-In-Token-Out (TITO) ID identity, logprob parity, Merge-Aware BF16 LoRA checks, and MAD confidence (`>= 2.0×`).
- **Local telemetry:** Optional `trackio[mcp]` streamable-HTTP server (`GRADIO_MCP_SERVER=True trackio show`).
