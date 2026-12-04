# Recipes & Zero-Edit Integration Guide (`nn-training-harness` v6.0.0)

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

Each pack carries its own isolated `pyproject.toml`, `nn-training.task.json`, runnable script(s), and `README.md`—core harness installs pull **zero** third-party packages. To set accurate expectations, every pack is explicitly classified by what is actually shipped in this repository:

- **Live CUDA Smoke Trainers** (`autoresearch`, `pretrain`, `flora-floodgates`): Ship runnable PyTorch CUDA/CPU smoke training scripts on compact synthetic corpora paired with independent frozen verifiers (`independent_eval.py`, `check_preflight.py`, `flora_export_verify.py`). They verify end-to-end harness mechanics on real PyTorch runs; they are **not** full-scale distributed trainers.
- **Interop & Trace Tooling** (`harbor`, `gepa`): Ship complete pure-stdlib interop and trace-export utilities (`harbor_adapter.py`, `cloud_sandboxes.py`, `export_traces.py`, `gepa_handoff.py`). Note that `gepa_handoff.py` is a metric-contract validator—no `dspy.GEPA` optimization driver is bundled.
- **Lightweight Verifier Checkers / Guard Stubs** (`autokernel`, `rlvr`, `tabular-ts`): Ship pure-stdlib verification/guard scripts (`bench_5stage.py`, `check_tito_parity.py`, `license_guard.py`) and harness task configs only—**zero** bundled Triton/CUDA/GRPO/GBDT training scripts. Plug your own training code into these guards.

| Pack | Path | Tier / Maturity | What Actually Ships Here (vs. External Stack) |
|---|---|---|---|
| **1. Pretraining** | `recipes/pretrain/` | **Live CUDA Smoke Trainer** | `smoke_pretrain.py` + `check_preflight.py` (real PyTorch CUDA/CPU smoke trainer & Stage-2 preflight validator; blueprint config for TorchTitan / NorMuon / WSD stacks) |
| **2. FLoRa Floodgates** | `recipes/flora-floodgates/` | **Live CUDA Smoke Trainer** | `smoke_flora.py` + `flora_export_verify.py` (real PyTorch CUDA/CPU looped multi-token smoke trainer + lossless parity verifier) |
| **3. Autoresearch Compat** | `recipes/autoresearch/` | **Live CUDA Smoke Trainer** | `adapter_train.py` + `model_factory.py` + `independent_eval.py` (real PyTorch CUDA/CPU BigramLM trainer + trusted-factory logit `val_bpb` verifier) |
| **4. Harbor & Cloud Sandboxes** | `recipes/harbor/` | **Interop & Trace Tooling** | `harbor_adapter.py` + `cloud_sandboxes.py` (full stdlib bidirectional Harbor / Terminal-Bench converter, air-gapped Docker runner & Modal/Daytona specs) |
| **5. GEPA Prompt Compiler** | `recipes/gepa/` | **Interop & Trace Tooling** | `export_traces.py` (full stdlib stratified trace exporter) + `gepa_handoff.py` (reflective metric contract validator; bring your own `dspy.GEPA` optimizer) |
| **6. AutoKernel & MAP-Elites** | `recipes/autokernel/` | **Lightweight Verifier Checker / Guard Stub** | `bench_5stage.py` (pure-stdlib 5-stage correctness/latency checker stub + MAP-Elites task config; zero bundled Triton/CUDA/TileLang training code) |
| **7. RLVR & Post-Training** | `recipes/rlvr/` | **Lightweight Verifier Checker / Guard Stub** | `check_tito_parity.py` (pure-stdlib TITO ID/logprob parity, BF16 LoRA merge & MAD confidence checker; zero bundled Unsloth/TRL/veRL training code) |
| **8. Tabular & Time-Series** | `recipes/tabular-ts/` | **Lightweight Verifier Checker / Guard Stub** | `license_guard.py` (pure-stdlib TabPFN non-commercial checkpoint guard + `nn audit-splits` task config; zero bundled AutoGluon/Chronos-2/GBDT training code) |

## 5. Local SQLite / Trackio Mirror & Sub-File `# EVOLVE-BLOCK`

- **SQLite / Trackio Bridge (`tools/sync_trackio.py`):** Ingests `runs/*/manifest.json`, `metrics.jsonl`, `score.json`, and `result.json` idempotently into a pure-stdlib `runs/metrics.sqlite` warehouse (`--push-trackio` lazy-imports `trackio` only on demand).
- **Sub-File `# EVOLVE-BLOCK` Monorepo Support:** Add `# EVOLVE-BLOCK-START[:name]` / `# EVOLVE-BLOCK-END` (or `//` in CUDA/C++) inside files listed under `region_locked_paths` so agents evolve only approved regions while outer scaffolding stays cryptographically frozen.
- **Reusable GitHub Verification Action (`.github/actions/verify-ml-pr`):** Drop into any ML repo workflow to verify trajectory hash chains, tamper state, and optional OpenSSH Ed25519 attestation signatures on every PR.
- **Cross-Model Calibration (`docs/MODEL_PROFILES.md`):** Practical `--model-pool` pairings and caching/reasoning guidance for Claude, Codex, and Gemini.
