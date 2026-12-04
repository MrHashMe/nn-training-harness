# Recipes & Zero-Edit Integration Guide (`nn-training-harness` v4.0.0)

Start in 60 seconds without modifying your training code, or adopt one of the 8 isolated opt-in `uv` SOTA ML & interop recipe packs (keeping the harness core 100% Python 3.8+ standard library with zero dependencies).

## 1. Zero-Edit Wrappers (`expctl wrap`)

### Hugging Face `transformers.Trainer` (no code changes)
```bash
nn wrap --name hf-sft --format hf --log-path out/trainer_state.json \
  --metric eval_accuracy --direction maximize -- \
  python train_hf.py --output_dir out
```

### PyTorch Lightning (`CSVLogger`, no code changes)
```bash
nn wrap --name pl-run --format lightning --log-path lightning_logs/version_0/metrics.csv \
  --metric val_acc --direction maximize -- \
  python train_pl.py
```

### Any Custom Script (stdout regex, no code changes)
```bash
nn wrap --name custom --format regex \
  --pattern "step=(?P<step>\d+).*val_loss=(?P<val_loss>[0-9.]+)" \
  --metric val_loss --direction minimize -- \
  python train.py
```

## 2. Plain PyTorch + `runlog.py` + `preflight_check()` (15 Lines)

Vendor `.claude/skills/nn-training/scripts/runlog.py` into `tools/runlog.py`:
```python
from tools.runlog import RunLog, preflight_check

# Stage 2 preflight: verify finite step + 100% requires_grad weight mutation after 1 step
preflight_check(model, optimizer, loss_fn, sample_batch, unigram_floor=7.66)

with RunLog(config=cfg, seed=cfg["seed"], total_steps=steps, metric="val/loss", direction="minimize") as rl:
    for step in range(steps):
        loss = train_step()
        if step % 50 == 0:
            rl.log(step, **{"train/loss": loss})
        if rl.should_stop():
            save_ckpt(rl.path("ckpt", "last.pt")); rl.checkpoint(rl.path("ckpt", "last.pt"), step=step)
            break
    rl.record_constraints(vram_gb=peak_vram_gb, latency_ms=eval_ms)
```

## 3. Minimal 20-Line Frozen Evaluator (for `expctl score RUN --isolate`)

```python
#!/usr/bin/env python3
import json, pathlib, sys
import torch

run_dir = pathlib.Path(sys.argv[1])
model = torch.jit.load(run_dir / "model.ts", map_location="cpu").eval()
# Load sealed/frozen validation tensor from fixed path outside candidate control
x, y = torch.load("data/val.pt")
with torch.no_grad():
    logits = model(x)
    loss = torch.nn.functional.cross_entropy(logits, y).item()
print(json.dumps({"val/loss": round(loss, 6)}))
```
Configure in `.claude/nn-training.json`:
```json
"evaluator": {"command": ["{python}", "evaluate.py", "{run_dir}"], "require_checkpoint": true},
"frozen_paths": ["evaluate.py", "data/val.pt"]
```
Then run `nn freeze` and `nn score <run> --isolate`.

## 4. Eight Opt-In Isolated `uv` SOTA & Interop Recipe Packs (`recipes/`)

Each pack carries its own isolated `pyproject.toml`, `nn-training.task.json`, runnable starter/check script, and `README.md`—core harness installs pull **zero** third-party packages.

| Pack | Path | 2026 SOTA Stack & Governance |
|---|---|---|
| **1. Pretraining** | `recipes/pretrain/` | TorchTitan v0.4 / Modded-NanoGPT · NorMuon + Polar Express + CWD + WSD · MXFP8 / 4-pillar NVFP4 · `preflight_check` |
| **2. RLVR & Post-Training** | `recipes/rlvr/` | Unsloth / TRL v1.0 / veRL · Dr.GRPO, DAPO, CISPO, GSPO, OPSD · Merge-Aware BF16 LoRA · TITO & Trackio MCP |
| **3. FLoRa Floodgates** | `recipes/flora-floodgates/` | FLoRa (`arXiv:2611.33896`) Looped Multi-Token Predictor · 4-Stage Plan→Train→Eval→Export + lossless parity gate |
| **4. Autoresearch Compat** | `recipes/autoresearch/` | Pinned `karpathy/autoresearch` (`228791fb`) · seed propagation, dual clocks, trusted factory + logit `val_bpb` verifier |
| **5. Tabular & Time-Series** | `recipes/tabular-ts/` | AutoGluon v1.6 `extreme` / Chronos-2 / GBDT Triad / AIDE ML · GroupKFold `<0.90` AUC & label-perturbation leak audit · TabPFN-3.5 NC-weight license guard |
| **6. GEPA Prompt Compiler** | `recipes/gepa/` | DSPy v3.5.0 GEPA Pareto reflective evolution + RLM + pure-stdlib `export_traces.py` stratified trace exporter + `prompt-proof` optimizer handoff |
| **7. AutoKernel & MAP-Elites** | `recipes/autokernel/` | RightNow AutoKernel / Triton v3.9 / TileLang v0.1.15 / OpenEvolve v0.4.1 / ShinkaEvolve multi-island MAP-Elites + 5-stage correctness bench |
| **8. Harbor & Cloud Sandboxes** | `recipes/harbor/` | Bidirectional Harbor / Terminal-Bench (`task.toml` / `task.yaml`) ↔ `nn-training.task.json` converter + air-gapped Docker runner & Modal/Daytona blueprints |

## 5. Local SQLite / Trackio Mirror & Sub-File `# EVOLVE-BLOCK`

- **SQLite / Trackio Bridge (`tools/sync_trackio.py`):** Ingests `runs/*/manifest.json`, `metrics.jsonl`, `score.json`, and `result.json` idempotently into a pure-stdlib `runs/metrics.sqlite` warehouse (`--push-trackio` lazy-imports `trackio` only on demand).
- **Sub-File `# EVOLVE-BLOCK` Monorepo Support:** Add `# EVOLVE-BLOCK-START[:name]` / `# EVOLVE-BLOCK-END` (or `//` in CUDA/C++) inside files listed under `region_locked_paths` so agents evolve only approved regions while outer scaffolding stays cryptographically frozen.
- **Reusable GitHub Verification Action (`.github/actions/verify-ml-pr`):** Drop into any ML repo workflow to verify trajectory hash chains, tamper state, and optional OpenSSH Ed25519 attestation signatures on every PR.
- **Cross-Model Calibration (`docs/MODEL_PROFILES.md`):** Practical `--model-pool` pairings and caching/reasoning guidance for Claude, Codex, and Gemini.
