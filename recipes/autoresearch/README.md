# Karpathy `autoresearch` Compatibility Recipe (Pinned Rev `228791fb`)

Opt-in interoperability adapter wrapping Karpathy's single-file fixed-time `val_bpb` workload (`karpathy/autoresearch`, MIT, pinned commit `228791fb499afffb54b46200aca536f79142f117`) with `nn-training-harness` independent verification.

## What this adapter solves
1. **Explicit seed propagation:** Reproduces the default `seed=42` baseline, then propagates `--seed` / `$EXP_SEED` into both model initialization and mini-batch order.
2. **Dual clocks:** Records both `train_s` (upstream clock advancing only for `step > 10`) and `wall_s` (total launch-to-exit wall-clock including warmup, compile, export, and scoring).
3. **Artifact export + trusted model factory:** Exports schema-validated weights (`artifact.json`) rather than relying on an in-memory trainer evaluation. Arbitrary executable code in checkpoints is rejected; architecture changes require a qualified isolated worker.
4. **Independent logit-based `val_bpb` scoring:** `independent_eval.py` loads the weights into the frozen `BigramLM` factory, computes raw logits, and computes exact UTF-8 byte cross-entropy (`val_bpb`) independently — verifying numerical parity (`<= 1e-5`) and rejecting missing/forged exports.

## Quick start
```bash
# Pure-stdlib CPU baseline (zero external deps):
python .claude/skills/nn-training/scripts/expctl.py launch --name ar-base --seed 42 -- python recipes/autoresearch/adapter_train.py --seed 42 --steps 40
python .claude/skills/nn-training/scripts/expctl.py score latest --isolate --eval-cmd "python recipes/autoresearch/independent_eval.py --run-dir {run_dir}"

# PyTorch GPU (e.g. RTX 5090 / H100) via isolated uv env:
uv run --project recipes/autoresearch python recipes/autoresearch/adapter_train.py --backend torch --seed 42 --steps 200
```
