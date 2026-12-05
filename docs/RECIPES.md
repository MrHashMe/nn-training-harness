# Recipes & Zero-Edit Integration Guide (`nn-training-harness` v9.2.0 — "Vanguard")

Start in 60 seconds without modifying your training code, wire one-line lazy-imported framework callbacks (`nnharness.callbacks`), or adopt one of the **13 isolated opt-in SOTA ML, Apple Silicon MLX, interop, benchmark verification, cluster IaC & cloud-driver recipe packs** (keeping the harness core 100% Python 3.8+ standard library with zero runtime dependencies; checked December 2026).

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

## 2. One-Line Lazy-Imported Framework Callbacks & `TorchPathologyProbe` (`nnharness.callbacks`)

`nnharness.callbacks` imports **zero** third-party libraries at module import time—optional frameworks (`torch`, `transformers`, `trl`, `lightning`, `jax`, `mlx`) are imported lazily only inside the adapter you call:

| Adapter / Probe | Target Framework | What It Logs Automatically |
|---|---|---|
| `hf_callback(rl)` | HuggingFace `transformers.Trainer` | `grad_norm`, `lr`, `tokens_per_sec`, `timing_split`, healthy checkpoint SHA-256 registration, `rl.should_stop()` |
| `trl_callback(rl)` | HuggingFace TRL (`GRPOTrainer`, `DPOTrainer`, `SFTTrainer`) | Reward mean/std, `zero_adv_group_frac`, KL divergence, completion length, `clip_frac`, healthy checkpoint SHAs (feeds `RLVR_ADVANTAGE_COLLAPSE` & `RLVR_LENGTH_HACKING` alerts) |
| `lightning_callback(rl)` | PyTorch Lightning | `grad_norm`, `lr`, `tokens_per_sec`, `timing_split`, healthy checkpoint SHA-256 registration |
| `torchtitan_metrics_hook(rl)` | PyTorch TorchTitan (FSDP2/TP/PP) | Distributed straggler telemetry (`per_rank_step_ms`) + healthy checkpoint SHA registration |
| `jax_host_callback(rl)` | JAX / Flax / MaxText (`jax.debug.callback`) | Non-blocking async host-thread metric logging without stalling XLA device pipelines |
| `mlx_callback(rl)` | Apple Silicon Metal / MLX (`mlx.core`, `mlx-lm`) | Metal unified active/peak memory (`metal_active_gb`, `metal_peak_gb`) + `tokens_per_sec` |
| `TorchPathologyProbe` | Any PyTorch `nn.Module` loop | Every-`N`-steps layerwise `||dW||/||W||`, activation RMS, MoE router load histograms, and FP8/NVFP4 amax underflow/saturation fractions (<0.5% overhead; powers all 8 frontier pathology detectors) |

## 3. Plain PyTorch + `runlog.py` + `rl.phase()` + `preflight_check()` (20 Lines)

Vendor `.claude/skills/nn-training/scripts/runlog.py` into `tools/runlog.py`:
```python
from tools.runlog import RunLog, preflight_check
from nnharness.callbacks import TorchPathologyProbe

# Stage 2 preflight: verify finite step + 100% requires_grad weight mutation after 1 step
preflight_check(model, optimizer, loss_fn, sample_batch, unigram_floor=7.66)
probe = TorchPathologyProbe(model, every_n_steps=50)

with RunLog(config=cfg, seed=cfg["seed"], total_steps=steps, metric="val/loss", direction="minimize") as rl:
    for step in range(steps):
        with rl.phase("data"):
            batch = next_batch()
        with rl.phase("compute"):
            loss = train_step(batch)
        if step % 50 == 0:
            rl.log(step, **{"train/loss": loss, **probe.maybe_collect(step)})
        if rl.should_stop():
            save_ckpt(rl.path("ckpt", "last.pt")); rl.checkpoint(rl.path("ckpt", "last.pt"), step=step)
            break
    rl.record_constraints(vram_gb=peak_vram_gb, latency_ms=eval_ms)
```

## 4. Minimal 20-Line Frozen Evaluator (for `expctl score RUN --isolate`)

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
Then run `nn freeze` and `nn score <run> --isolate`. For maximum side-channel separation (`SEC-SIDECHANNEL-TEST-LEAK`), configure `evaluator.mode = "split"` with separate `infer_command` (Process A on unsealed `X_test` -> `predictions.jsonl`) and `score_command` (Process B on sealed `y_test` with `PYTHONNOUSERSITE=1`, `PYTHONPATH=""`), and run `nn score <run> --split-eval`.

## 5. Thirteen Opt-In Isolated SOTA, Interop, Benchmark, Apple Silicon MLX & Cloud-Driver Recipe Packs (`recipes/`)

Each pack carries its own isolated docs/configs and runnable scripts—core harness installs pull **zero** third-party packages. To set accurate expectations, every pack is explicitly classified by what is actually shipped in this repository:

- **Live Smoke Trainers** (`autoresearch`, `pretrain`, `flora-floodgates`, `mlx`): Ship runnable training scripts on compact synthetic corpora paired with independent frozen verifiers or `RunLog` + `callbacks` telemetry (`independent_eval.py`, `check_preflight.py`, `flora_export_verify.py`, `mlx_train.py --smoke`). They verify end-to-end harness mechanics on real PyTorch CUDA/CPU or Apple Silicon MLX/smoke runs; they are **not** full-scale distributed trainers.
- **Interop, Trace, Cloud Drivers, Benchmark Adapters & Cluster IaC Blueprints** (`harbor`, `gepa`, `cluster`, `cloud-drivers`, `posttrainbench`, `mlebench`): Ship complete pure-stdlib interop, trace-export, allowlisted cloud driver plugins (`SkyPilotDriver`, `ModalDriver`, `RunPodDriver`, `PrimeIntellectDriver`, `LambdaDriver`, `KueueDriver`), benchmark verification adapters (`posttrainbench/adapter.py` v1.2, `mlebench/adapter.py`), and portable cluster IaC utilities (`harbor_adapter.py` pinned to OpenEnv 0.13.0 / Harbor 0.26.0, `cloud_sandboxes.py`, `export_traces.py`, `gepa_handoff.py`, `cluster_blueprints.py` generating Kueue 0.21.0 / OpenTofu 1.13.5 / Apptainer 1.6.0 manifests, plus `torchft_bridge.py` elastic quorum & peer-recovery event bridge ingested live by `telemetry.py`). Note that `gepa_handoff.py` is a metric-contract validator—no `dspy.GEPA` optimization driver is bundled.
- **Lightweight Verifier Checkers / Guard Stubs** (`autokernel`, `rlvr`, `tabular-ts`): Ship pure-stdlib verification/guard scripts (`bench_5stage.py`, `check_tito_parity.py` with TRL 1.18.1 / RL-audit / Detent parity checks, `license_guard.py`) and harness task configs only—**zero** bundled Triton/CUDA/GRPO/GBDT training scripts. Plug your own training code into these guards.

| Pack | Path | Tier / Maturity | What Actually Ships Here (vs. External Stack) |
|---|---|---|---|
| **1. Pretraining** | `recipes/pretrain/` | **Live CUDA Smoke Trainer** | `smoke_pretrain.py` + `check_preflight.py` (real PyTorch CUDA/CPU smoke trainer & Stage-2 preflight validator; Dec-2026 pins for TE 2.21.0, CompleteP/Dion3/MuonH, Zephon 0.2.1) |
| **2. FLoRa Floodgates** | `recipes/flora-floodgates/` | **Live CUDA Smoke Trainer** | `smoke_flora.py` + `flora_export_verify.py` (real PyTorch CUDA/CPU looped multi-token smoke trainer + lossless parity verifier) |
| **3. Autoresearch Compat** | `recipes/autoresearch/` | **Live CUDA Smoke Trainer** | `adapter_train.py` + `model_factory.py` + `independent_eval.py` (real PyTorch CUDA/CPU BigramLM trainer + trusted-factory logit `val_bpb` verifier) |
| **4. Apple Silicon MLX** | `recipes/mlx/` | **Live Apple MLX / CPU Smoke Trainer** | `mlx_train.py` + `README.md` (Apple Silicon M1–M4 Ultra `mlx-lm` LoRA & GRPO harness using `RunLog` + `rl.phase()` + `callbacks.mlx_callback(rl)`, with pure-Python `--smoke` fallback for CI on Linux/Windows) |
| **5. Official Cloud Drivers** | `recipes/cloud-drivers/` | **Official Allowlisted `nnharness.drivers` Plugins** | `skypilot_driver.py` (`SkyPilotDriver`), `modal_driver.py` (`ModalDriver`), `runpod_driver.py` (`RunPodDriver`, `PrimeIntellectDriver`, `LambdaDriver` via SSRF-checked `safe_http_fetch`), `kueue_driver.py` (`KueueDriver`), and `plugin_allowlist_snippet()` for `.claude/nn-training.json["allowed_plugins"]` SHA-256 registration |
| **6. Harbor & Cloud Sandboxes** | `recipes/harbor/` | **Interop & Trace Tooling** | `harbor_adapter.py` (OpenEnv 0.13.0 / Harbor 0.26.0) + `cloud_sandboxes.py` (full stdlib bidirectional converter, air-gapped Docker runner & Modal/Daytona specs) |
| **7. GEPA Prompt Compiler** | `recipes/gepa/` | **Interop & Trace Tooling** | `export_traces.py` (full stdlib stratified trace exporter, complemented by `nn prompt-eval harvest`) + `gepa_handoff.py` (reflective metric contract validator; bring your own `dspy.GEPA` optimizer) |
| **8. Cluster IaC Blueprints & TorchFT** | `recipes/cluster/` | **Cluster IaC & Elastic Bridge** | `cluster_blueprints.py` (pure-stdlib deterministic generator & validator for Kueue 0.21.0 gang-scheduled workloads, OpenTofu 1.13.5 GPU pools & Apptainer 1.6.0 rootless HPC containers) + `torchft_bridge.py` (elastic quorum & peer-recovery event bridge wired into `telemetry.py` Flight Recorder / XID diagnosis) |
| **9. AutoKernel & MAP-Elites** | `recipes/autokernel/` | **Lightweight Verifier Checker / Guard Stub** | `bench_5stage.py` (pure-stdlib 5-stage correctness/latency checker stub + MAP-Elites task config; zero bundled Triton/CUDA/TileLang training code) |
| **10. RLVR & Post-Training** | `recipes/rlvr/` | **Lightweight Verifier Checker / Guard Stub** | `check_tito_parity.py` (pure-stdlib TRL 1.18.1 / RL-audit / Detent TITO ID/logprob parity, BF16 LoRA merge & MAD confidence checker; zero bundled Unsloth/TRL/veRL training code) |
| **11. Tabular & Time-Series** | `recipes/tabular-ts/` | **Lightweight Verifier Checker / Guard Stub** | `license_guard.py` (pure-stdlib OSPO TabPFN non-commercial checkpoint guard + `nn audit-splits` task config; zero bundled AutoGluon/Chronos-2/GBDT training code) |
| **12. PostTrainBench v1.2** | `recipes/posttrainbench/` | **Benchmark Verification Adapter** | `adapter.py` (pure-stdlib PostTrainBench v1.2 protocol pinning, base-model ancestry & zero teacher/contamination eligibility checks, fail-closed `NaN`/`Inf` rejection, deprecated BFCL exclusion) |
| **13. MLE-bench** | `recipes/mlebench/` | **Benchmark Verification Adapter** | `adapter.py` (pure-stdlib competition CSV schema/finiteness validator & multi-seed `bronze`/`silver`/`gold` medal grader requiring valid submissions across all assigned seeds) |

## 6. Control Plane Integrations: Plugins, Mirrors, OSPO, Watchtower, Cards & Ablation

- **Fail-Closed SHA-256 Plugin Registry (`nnharness.plugins` / `nn plugins`):** Register external `entry_points` across 7 groups (`nnharness.drivers`, `nnharness.mirrors`, `nnharness.eval_importers`, `nnharness.alert_rules`, `nnharness.search_scorers`, `nnharness.lineage_exporters`, `nnharness.sandbox_providers`) in `.claude/nn-training.json["allowed_plugins"]` with pinned 64-hex SHA-256 hashes; verified strictly outside workspace `root` via `PathFinder` before any code is imported (`nn plugins audit|list|closure`).
- **WAL SQLite, Nested MLflow Campaigns, Pure-Stdlib TensorBoard `.tfevents`, Crash-Isolated Mirrors & Lineage (`nn sync`, `nn lineage`):** Ingests `runs/*/manifest.json`, `metrics.jsonl`, `score.json`, and `result.json` idempotently into a pure-stdlib WAL-mode `runs/metrics.sqlite` warehouse (preserving `DELETE` journal mode automatically on NFS/Lustre/SMB/GPFS network filesystems), mirrors via bounded crash-isolated queues (`--mirror trackio`, `--mirror otlp`, or SSRF/CVE-gated `--mirror mlflow --include-campaigns [--upload-artifacts]`), exports pure-stdlib Castagnoli-CRC32C TensorBoard `.tfevents` (`--export-tensorboard <logdir>`) and scrubbed campaign rounds JSONL (`--export-rounds-jsonl <path>`), reconciles remote drift via `--audit-drift`, and exports OpenLineage v2 / MLflow / Croissant metadata (`nn lineage`).
- **Offline OSPO / CVE Firewall, TCB Audit, Live GDPR Art. 17 Vault, Ecosystem Radar & Compliance Capsules (`nn audit-stack`, `nn tcb-audit`, `nn gdpr`, `nn radar`, `nn capsule`):** Scans lockfiles (`uv.lock`, `pylock.toml`, `pixi.lock`, `pyproject.toml`, `requirements*.txt`) and `experiments/data_manifest.json` offline against canonical `advisories.json` (`advisories_2026_12.json`) with `prod-verified` fail-closed unsigned-overlay & anti-rollback checks, verifies the 15-module + 3-hook TCB AST import boundary (`nn tcb-audit`), manages crypto-shreddable off-chain subject records (`nn gdpr store|verify|erase|audit`, erasure gated by `G-GDPR-ERASE`) with zero PII in `integrity.jsonl`, checks 7 ecosystem/security tracks with live AST known-label suppression (`nn radar`), validates PyPI wheel/sdist & OIDC readiness (`nn release-check`), and bundles GDPR Art. 17 salted-commitment, native in-toto v1 / DSSE / SLSA v1.2 + GPU TEE slot, Regulation `(EU) 2026/1744` (`actor_role`: `provider` vs `deployer`), ISO/IEC 42001 (`partial_technical_controls_only`), and OWASP AISVS audit capsules (`nn capsule`).
- **Anti-Slop Cards, Causal LOO Ablation & Item-Level Eval Comparison (`nn card`, `nn ablate`, `nn eval-compare`):** Render verified Markdown / HuggingFace `model-index` / `booktabs` LaTeX / NeurIPS checklist cards (`nn card --format md|hf-model-card|latex|neurips-checklist`), prune passenger diff bloat via AST-grouped Leave-One-Out TOST ablations (`nn ablate plan|eval`), and run exact two-sided McNemar + cluster-robust bootstrap eval comparisons (`nn eval-compare`).
- **Sub-File `# EVOLVE-BLOCK` Monorepo Support:** Add `# EVOLVE-BLOCK-START[:name]` / `# EVOLVE-BLOCK-END` (or `//` in CUDA/C++) inside files listed under `region_locked_paths` so agents evolve only approved regions while outer scaffolding stays cryptographically frozen.
- **Reusable GitHub Verification Action (`.github/actions/verify-ml-pr`):** Drop into any ML repo workflow to verify trajectory hash chains, `freeze_hash` binding, tamper state, and OpenSSH Ed25519 attestation signatures on every PR.
- **Cross-Model Calibration (`docs/MODEL_PROFILES.md`):** Practical `--model-pool` / `--agent-pool` pairings, KV-cache prefix layout, and `nn prompt-eval` guidance for Claude, Codex, Cursor, Gemini, and Google Antigravity (`agy`).
