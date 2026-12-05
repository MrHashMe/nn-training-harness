# Recipes & Zero-Edit Integration Guide (`nn-training-harness` v7.0.0)

Start in 60 seconds without modifying your training code, or adopt one of the 9 isolated opt-in `uv` SOTA ML, interop & cluster IaC recipe packs (keeping the harness core 100% Python 3.8+ standard library with zero dependencies).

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

## 4. Nine Opt-In Isolated `uv` SOTA, Interop & Cluster IaC Recipe Packs (`recipes/`)

Each pack carries its own isolated `pyproject.toml`, `nn-training.task.json`, runnable script(s), and `README.md`—core harness installs pull **zero** third-party packages. To set accurate expectations, every pack is explicitly classified by what is actually shipped in this repository:

- **Live CUDA Smoke Trainers** (`autoresearch`, `pretrain`, `flora-floodgates`): Ship runnable PyTorch CUDA/CPU smoke training scripts on compact synthetic corpora paired with independent frozen verifiers (`independent_eval.py`, `check_preflight.py`, `flora_export_verify.py`). They verify end-to-end harness mechanics on real PyTorch runs; they are **not** full-scale distributed trainers.
- **Interop, Trace & Cluster IaC Blueprints** (`harbor`, `gepa`, `cluster`): Ship complete pure-stdlib interop, trace-export, and portable cluster IaC utilities (`harbor_adapter.py` pinned to OpenEnv 0.13.0 / Harbor 0.26.0, `cloud_sandboxes.py`, `export_traces.py`, `gepa_handoff.py`, `cluster_blueprints.py` generating Kueue 0.21.0 / OpenTofu 1.13.5 / Apptainer 1.6.0 manifests). Note that `gepa_handoff.py` is a metric-contract validator—no `dspy.GEPA` optimization driver is bundled.
- **Lightweight Verifier Checkers / Guard Stubs** (`autokernel`, `rlvr`, `tabular-ts`): Ship pure-stdlib verification/guard scripts (`bench_5stage.py`, `check_tito_parity.py` with TRL 1.18.1 / RL-audit / Detent parity checks, `license_guard.py`) and harness task configs only—**zero** bundled Triton/CUDA/GRPO/GBDT training scripts. Plug your own training code into these guards.

| Pack | Path | Tier / Maturity | What Actually Ships Here (vs. External Stack) |
|---|---|---|---|
| **1. Pretraining** | `recipes/pretrain/` | **Live CUDA Smoke Trainer** | `smoke_pretrain.py` + `check_preflight.py` (real PyTorch CUDA/CPU smoke trainer & Stage-2 preflight validator; Dec-2026 pins for TE 2.21.0, CompleteP/Dion3/MuonH, Zephon 0.2.1) |
| **2. FLoRa Floodgates** | `recipes/flora-floodgates/` | **Live CUDA Smoke Trainer** | `smoke_flora.py` + `flora_export_verify.py` (real PyTorch CUDA/CPU looped multi-token smoke trainer + lossless parity verifier) |
| **3. Autoresearch Compat** | `recipes/autoresearch/` | **Live CUDA Smoke Trainer** | `adapter_train.py` + `model_factory.py` + `independent_eval.py` (real PyTorch CUDA/CPU BigramLM trainer + trusted-factory logit `val_bpb` verifier) |
| **4. Harbor & Cloud Sandboxes** | `recipes/harbor/` | **Interop & Trace Tooling** | `harbor_adapter.py` (OpenEnv 0.13.0 / Harbor 0.26.0) + `cloud_sandboxes.py` (full stdlib bidirectional converter, air-gapped Docker runner & Modal/Daytona specs) |
| **5. GEPA Prompt Compiler** | `recipes/gepa/` | **Interop & Trace Tooling** | `export_traces.py` (full stdlib stratified trace exporter) + `gepa_handoff.py` (reflective metric contract validator; bring your own `dspy.GEPA` optimizer) |
| **6. Cluster IaC Blueprints** | `recipes/cluster/` | **Cluster IaC Blueprints** | `cluster_blueprints.py` (pure-stdlib deterministic generator & validator for Kueue 0.21.0 gang-scheduled workloads, OpenTofu 1.13.5 GPU pools & Apptainer 1.6.0 rootless HPC containers) |
| **7. AutoKernel & MAP-Elites** | `recipes/autokernel/` | **Lightweight Verifier Checker / Guard Stub** | `bench_5stage.py` (pure-stdlib 5-stage correctness/latency checker stub + MAP-Elites task config; zero bundled Triton/CUDA/TileLang training code) |
| **8. RLVR & Post-Training** | `recipes/rlvr/` | **Lightweight Verifier Checker / Guard Stub** | `check_tito_parity.py` (pure-stdlib TRL 1.18.1 / RL-audit / Detent TITO ID/logprob parity, BF16 LoRA merge & MAD confidence checker; zero bundled Unsloth/TRL/veRL training code) |
| **9. Tabular & Time-Series** | `recipes/tabular-ts/` | **Lightweight Verifier Checker / Guard Stub** | `license_guard.py` (pure-stdlib OSPO TabPFN non-commercial checkpoint guard + `nn audit-splits` task config; zero bundled AutoGluon/Chronos-2/GBDT training code) |

## 5. Crash-Isolated Mirrors (`nn sync`), OSPO Firewall & Sub-File `# EVOLVE-BLOCK`

- **WAL SQLite & Crash-Isolated Mirrors (`nn sync` / `tools/sync_trackio.py`):** Ingests `runs/*/manifest.json`, `metrics.jsonl`, `score.json`, and `result.json` idempotently into a pure-stdlib WAL-mode `runs/metrics.sqlite` warehouse, mirrors optionally via bounded crash-isolated queues (`--mirror trackio` for Trackio 0.46.0 or `--mirror mlflow` for SSRF/CVE-gated MLflow 3.18.0+), and reconciles remote drift via `--audit-drift`.
- **Offline OSPO / CVE Firewall & Compliance Capsules (`nn audit-stack`, `nn capsule`):** Scans lockfiles (`uv.lock`, `pylock.toml`, `pixi.lock`, `pyproject.toml`, `requirements*.txt`) and `experiments/data_manifest.json` offline against `advisories_2026_12.json`, blocks AGPL/BSL/UNKNOWN licenses and MLflow/PyTorch/datasets CVEs, and bundles signed ISO/IEC 42001 / OWASP AISVS / HarnessRisk / RH-Detect audit capsules.
- **Sub-File `# EVOLVE-BLOCK` Monorepo Support:** Add `# EVOLVE-BLOCK-START[:name]` / `# EVOLVE-BLOCK-END` (or `//` in CUDA/C++) inside files listed under `region_locked_paths` so agents evolve only approved regions while outer scaffolding stays cryptographically frozen.
- **Reusable GitHub Verification Action (`.github/actions/verify-ml-pr`):** Drop into any ML repo workflow to verify trajectory hash chains, tamper state, and optional OpenSSH Ed25519 attestation signatures on every PR.
- **Cross-Model Calibration (`docs/MODEL_PROFILES.md`):** Practical `--model-pool` pairings and caching/reasoning guidance for Claude, Codex, and Gemini.
