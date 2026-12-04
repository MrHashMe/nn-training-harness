# DSPy v3.5.0 GEPA + RLM Compiler Pack (`recipes/gepa`)

Isolated `uv` pack bridging `prompt-proof` handoffs (`docs/PROMPT_PROOF_AUDIT.md`) to **DSPy v3.5.0** `dspy.GEPA` Pareto reflective system/prompt evolution and `dspy.RLM`:
- Pair a capable reflection LM with `reflective_metric()` returning `(score, written_failure_diagnosis)`.
- Select exclusively on `data/val.jsonl`; seal `data/test.jsonl` under `nn-training-harness` and evaluate once with `nn final-eval`.
