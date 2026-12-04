# GEPA Trace Export & Handoff Pack (`recipes/gepa`)

> **Pack Tier — Interop & Trace Tooling:** Ships `export_traces.py` (a complete pure-stdlib stratified trace exporter) and `gepa_handoff.py` (a reflective metric contract validator), plus `nn-training.task.json` and `pyproject.toml`. **No `dspy.GEPA` optimization driver is bundled here**—install DSPy separately and connect your optimizer to these trace/contract utilities.

Bridges `prompt-proof` handoffs (`docs/PROMPT_PROOF_AUDIT.md`) to external DSPy `dspy.GEPA` / `dspy.RLM` workflows:
- Export stratified run/campaign traces with `export_traces.py` and validate `(score, written_failure_diagnosis)` metric outputs with `gepa_handoff.py`.
- Select exclusively on `data/val.jsonl`; seal `data/test.jsonl` under `nn-training-harness` and evaluate once with `nn final-eval`.
