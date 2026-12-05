# nn-training harness (`v8.1.0`)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg">
  <img src="docs/assets/banner-light.svg" width="100%"
       alt="nn-training harness. The universal self-improving integrity and verification engine for agent-run ML & autonomous optimization. Guard, PostToolUse tripwire, 7-probe Grader Vaccine, independent frozen scoring, exact sequential t-LR e-values, anti-gaming Occam parsimony, AdaEvolve, Frontier 8-Pathology diagnostics, Ecosystem Radar, and opt-in SOTA ML recipe packs. For Claude Code, Codex, Cursor, Gemini, and Google Antigravity (agy).">
</picture>

**The universal self-improving verification engine for agent-run neural-network training and autonomous optimization** — usable beside any training script, benchmark, or autoresearch loop. Install into any repo (or run zero-install via `uvx nnharness` / Claude Code Plugin Marketplace) so your coding agent (Claude Code, Codex, Cursor, Gemini, or Google Antigravity `agy`) optimizes under non-text integrity enforcement, a 7-probe Grader Vaccine, independent frozen-evaluator scoring, exact sequential e-values & e-BH FDR control, Occam parsimony, Frontier 8-pathology precursor diagnostics, Ecosystem Radar, hash-chained receipts, and noise-aware statistics.

> Self-contained zero-dep wheel (`uvx nnharness` / `pip install nnharness`) · Python 3.8+, **100% pure standard library core** (offline advisory DB + static SSE UI + live SSH TUI + MCP 2025-11-25 server) · unified `nn` CLI with shell completions · no account, no service · Protection Levels 1–4 visible everywhere

## 30-Second "Aha!" Walkthrough

> **CLI note (`uvx` vs bare `nn`):** `uvx nnharness <cmd>` (or `uvx --from nnharness nn <cmd>`) runs zero-install in an ephemeral tool environment without putting `nn` on your `PATH`. To use bare `nn` everywhere, install once via `uv tool install nnharness` or `pip install nnharness` (or `pip install -e . --no-build-isolation` from a clone).

```bash
# Option A: Zero-install standalone wheel demo (keep the generated project + HTML report via --keep-dir)
uvx nnharness demo --keep-dir ./nn-demo-out
# (Or from a git clone, zero dependencies: python benchmarks/demo_cpu.py --keep-dir ./nn-demo-out)

# Option B: Install bare `nn` once, then run one-command Karpathy-simple quickstart (3 files + guard + 7/7 vaccine + freeze)
uv tool install nnharness                     # or: pip install nnharness
nn quickstart --template perf --dir ./my-exp  # Ready in <5s: target.py, eval.py (frozen), program.md
# Or wrap an existing `import wandb` script with ZERO code edits:
nn wrap --wandb-shim --name baseline -- python train.py
nn query "state == 'completed' order by metric asc limit 10"
nn models --verified-only                     # Multi-checkpoint LoggedModel lineage & badges
nn top --root ./my-exp --once                 # Pure-stdlib SSH terminal cockpit (MFU, curves, alerts, radar)
nn ui --root ./my-exp                         # Live 127.0.0.1 SSE cockpit (Query DSL, Parallel Coords, Models, Pages/HF export)
```

**Using Claude Code?** Install directly as a validated plugin (0 errors, 0 warnings):
```text
/plugin install nn-training-harness --marketplace MrHashMe/nn-training-harness
```

<p align="center">
  <img src="docs/assets/grader-vaccine-flow.svg" width="100%" alt="7-probe ephemeral-worktree Grader Vaccine and 5-layer defense flow">
</p>

<p align="center">
  <img src="docs/assets/nn-ui-preview.svg" width="100%" alt="nn ui zero-dependency 127.0.0.1 live SSE dashboard preview">
</p>

## Five Defense Layers (Four Do Not Parse Command Text)

| Layer | Mechanism | What it enforces or catches |
|---|---|---|
| **1. PreToolUse Guard & CSPRNG Fencing** | `.claude/hooks/nn_guard.py` + `nn_readonly.py` + `nnharness.fencing` | Intercepts sealed test reads, credential paths across BOTH shell & file tools (`.env*`, `.ssh`, `.aws`, `.kube`, `.docker`, `.gnupg`, `.config/gh`, `.netrc`, `.git-credentials`, `.pypirc`, `.npmrc`, HF token), frozen/harness/ended-run/forged-`score.json` writes, `.claude/state/{waivers,audit-stack,mirror-drift}.json` & `experiments/data_manifest.json` tampering, human-only `nn audit-stack waive` (`G-WAIVER-MUTATE`), `nn radar` mutations (`G-RADAR-MUTATE`), outside-`# EVOLVE-BLOCK` edits (`G-REGION-EDIT`), unapproved `nn finalize --create-pr/--push` (`G-FINALIZE-PR`), verifier signing private keys (`G-SIGNING-KEY`), `from nnharness import ...` / `importlib` / `runpy` inline bypasses, read-only mutations (`G-RO-MUTATE`), destructive git, kills, and paid compute (**linearized O(N) parsers, <1 ms ReDoS-hardened** across Claude, Codex, Cursor, Gemini `.gemini/settings.json`, and Antigravity `.agents/hooks.json`, returning actionable `Safe alternative:` hints); wraps untrusted logs/diffs/radar briefs in 128-bit CSPRNG nonces and strips Trojan-Source bidi Unicode |
| **2. PostToolUse Tripwire, 7-Probe Grader Vaccine, OSPO/CVE Firewall & Checkpoint Guard** | `.claude/hooks/nn_posttool.py` + `nn grader-check` + `nn audit-stack` + `nn audit-ckpt` + `expctl verify --trajectory` + `nn sign` + `nn plugins` | Checks frozen evaluators, `# EVOLVE-BLOCK` outer skeletons (`region_hashes`), vendored kit/hook files (direct-hashed on Windows to defeat same-size `utime` tampering), and newly created `.claude/` files after every tool call (<20 ms); locks `compare`/`final-eval`/`finalize`/`export-rl`/`nnloop` on covert edits; **offline OSPO 4-rule license firewall & ML stack CVE auditor (`nn audit-stack`)** with PEP-440 range-overlap matching blocks AGPL/BSL/UNKNOWN licenses, SSRF remote URIs, and unpatched MLflow/PyTorch/datasets CVEs unless waived via human-only Ed25519-signed expiring waivers; **streaming pure-stdlib `pickletools` checkpoint guard (`nn audit-ckpt`, `nn gc-checkpoints`)** catches pickle RCE, zip bombs & polyglots without unpickling and verifies `.safetensors` + `.sha256` sidecars; **fail-closed SHA-256 allowlisted `nnharness.plugins`** (`nn plugins`) never executes unverified or workspace code; **7-probe ephemeral-worktree Grader Vaccine** rejects broken or leaky graders before campaigns start; verifies full trajectory chains & atomic OpenSSH Ed25519 signatures |
| **3. Independent Frozen Scoring, Frontier 8-Pathology Diagnostics, Multi-Silicon Telemetry, MCP 2025-11-25 (19 Tools), `nn top`, `nn card`, `nn ablate` & Ecosystem Radar** | `expctl score RUN --isolate [--visual-artifact]` · `nn mfu` · `nn rollback` · `nn eval-import` · `nn eval-compare` · `nn ablate` · `nn card` · `nn radar` · `nn mcp` · `nn ui` · `nn top` · `nn capsule` | Scores saved checkpoints in a fresh isolated subprocess with hard feasibility gates, XML ElementTree SVG allowlist validation, TOST anti-gaming AST Occam parsimony, exact sequential right-Haar $t$-LR e-values + e-BH FDR (`nn val-budget --n-val`), and paired McNemar + cluster-robust bootstrap eval comparison (`nn eval-compare`); detects **8 frontier training pathologies** (`MOE_ROUTER_COLLAPSE`, `DEAD_EXPERTS`, `LAYER_UPDATE_RATIO_OUT_OF_BAND`, `ATTN_ENTROPY_COLLAPSE`, `LOGIT_Z_BLOWUP`, `QUANT_UNDERFLOW_SATURATION`, `RLVR_ADVANTAGE_COLLAPSE`, `RLVR_LENGTH_HACKING`) alongside `TorchPathologyProbe` & one-line lazy-imported `nnharness.callbacks` (`hf`, `trl`, `lightning`, `torchtitan`, `jax`, `mlx`); normalizes dense-peak MFU/HFU/Goodput across **NVIDIA (A100–B300/RTX 5090), AMD Instinct (MI250X–MI355X), Google TPU (v5e/v5p/v6e), and Apple Silicon (M1–M4 Ultra / MLX)**; runs causal LOO AST hunk ablation (`nn ablate`), Anti-Slop cards (`nn card --format md\|hf-model-card\|latex\|neurips-checklist`), `nnharness.radar` Ecosystem Watchtower (`nn radar`), strictly read-only **MCP 2025-11-25 (`nn mcp`: 19 tools + 4 prompts + 6 RFC 6570 resource templates + 13 static resources)**, pure-stdlib SSH cockpit `nn top`, air-gapped `127.0.0.1` SSE `nn ui` (plus multi-root Mission Control), and signed ISO/IEC 42001 / OWASP AISVS capsules (`nn capsule`) |
| **4. OS / Container Sandbox** | `install.py --sandbox native\|container\|auto` · Linux `bwrap` · macOS `Seatbelt` `.sb` | Blocks child processes from reading sealed data & expanded credentials (`denyRead`), opening sockets, or editing frozen files under both project root and worktree paths (`denyWrite`) across macOS (`sandbox-exec` with per-run ephemeral cache dirs), Linux/WSL2 (`bwrap` with live probe + unsandboxed fallback warning), and digest-pinned Docker/Podman (`python:3.11.11-slim@sha256:...`); per-worker isolated `git worktree` closes parallel `--gpus` scratch races |
| **5. Out-of-Reach Verifier** | `.claude/sandbox/Dockerfile.verifier` | Evaluates artifacts with `--network=none --read-only --cap-drop=ALL` while sealed labels stay out of the training workspace |

See [SECURITY.md](SECURITY.md) (disclosure policy) and [docs/SECURITY.md](docs/SECURITY.md) (1-page threat model, including the honest native-Windows caveat).

## What's New in `v8.1.0` (Competitive Leap: W&B Shim, Query DSL, Models, Parallel-Coords, Core-8 CLI, MetaStrategy & Figure Audit)

- **1-Line `wandb` Drop-In Shim (`nnharness.wandb_shim` & `nn wrap --wandb-shim`):** Switch any PyTorch/HF/Lightning script via `import nnharness.wandb_shim as wandb` or wrap unmodified `import wandb` scripts with `nn wrap --wandb-shim` — zero network calls, zero dependencies, native `metrics.jsonl` + `artifacts_manifest.jsonl`.
- **Safe SQL-Like Query DSL (`nn query`, `nn ls --where`), `LoggedModel` Registry (`nn models`) & 21 Read-Only MCP Tools:** Zero-`eval` bounded parser (`metrics.val/loss < 1.8 and state == 'completed' order by metric asc limit 10`) + multi-checkpoint `LoggedModel` lineage (SHA-256, independent score, export parity, ckpt safety, data Merkle root, signature) exposed via MCP tools #20–21 (`nn_query_runs`, `nn_logged_models`) and `nn://models`.
- **WebUI Parallel-Coordinates, Live Query Bar, Logged Models Tab & Shareable Static Site Exports (`nn ui --export-pages|--export-hf-space`):** Interactive inline-SVG hyperparameter Parallel-Coordinates plot, live `/api/query` filter bar, `/api/models` tab, and one-command air-gapped GitHub Pages / Hugging Face Static Space bundles.
- **Karpathy-Simple Core-8 Default CLI + `nn quickstart`:** Crisp 29-line Core-8 `nn --help` (`nn help --all` for full 64-command catalog) + one-command `nn quickstart` creating a 3-file autoresearch workspace (`target.py`, `eval.py`, `program.md`) with guard, 7/7 Grader Vaccine, and hash-locked `freeze`.
- **EvoX/AIDE² `MetaStrategyEvolver`, ShinkaEvolve `SemanticNoveltyFilter` & AI-Scientist-v2 `nn audit-figure`:** Opt-in `--evolve-strategy` discounted Thompson Sampling over proposal strategies (strictly in volatile worker suffix, preserving `prefix_stable_ratio = 1.0`), `--semantic-novelty` hybrid AST/TF-IDF/Winnowing clone screening (preserving hyperparameter & prompt edits as novel), deterministic + optional VLM SVG/PNG plot auditor wired into `score.py` & `cards.py`, and **6-domain RTX 5090 empirical benchmark** (`benchmarks/multitask_agent_bench.py`: 6/6 verified gains, `0.0%` FER vs `100%` bare, `31.6%` clone eval savings).

## What's New in `v8.0.0` (Frontier Diagnostics, Watchtower, Causal Rigor & OpenSSF Hardening)

- **Ecosystem & Research Watchtower (`nnharness.radar` / `nn radar`):** Pure-stdlib 7-track monitor (OSV batch, deps.dev, PyPI PEP 691 yanks, endoflife.date, GitHub GraphQL/ETag, ecosyste.ms, HuggingFace Daily Papers, OpenAlex citations, Semantic Scholar recommendations, arXiv & lab RSS/Atom) paired with a live AST repo self-model (`introspect.py`) for Pharmacovigilance SmPC Known-Label Suppression, 72h non-CVE cooldown with mandatory CVE/yank/license-flip bypass, StarScout & anti-slop gates, TAR 2.0 monthly elusion sampling, and quarantined `experiments/radar/radar_brief.json` surfaced read-only via `nn_radar_digest` MCP & `nn ui`.
- **Frontier 8-Pathology Diagnostics, `TorchPathologyProbe` & One-Line `nnharness.callbacks`:** Zero-dep-at-import lazy adapters for HuggingFace `Trainer` (`hf_callback`), TRL `GRPO`/`DPO`/`SFT` (`trl_callback`), PyTorch Lightning (`lightning_callback`), TorchTitan (`torchtitan_metrics_hook`), JAX (`jax_host_callback`), and Apple Silicon MLX (`mlx_callback`), plus `RunLog.phase()` step timers, `TorchPathologyProbe`, and automatic detection of all 8 silent precursor training pathologies in `telemetry.py` / `alerts.py`.
- **Multi-Silicon Telemetry (Apple Silicon MLX, AMD ROCm, Google TPU & NVIDIA):** Built-in dense-peak TFLOPS tables and `ingest_gpu_metrics_json()` support for NVIDIA (`nvidia-smi`/`dcgm`), AMD Instinct (`amd-smi`/`rocm-smi`, MI250X–MI355X), Google TPU (`v5e`/`v5p`/`v6e`), and Apple Silicon Metal/MLX (`M1_PRO`–`M4_ULTRA`), plus official `recipes/mlx/` LoRA/GRPO harness.
- **Anti-Slop Publication Cards (`nn card`), Causal LOO Ablation (`nn ablate`) & Item-Level Eval Comparison (`nn eval-compare`):** Synthesize attested artifacts into Anti-Slop Markdown cards, HuggingFace `model-index` Model Cards, `booktabs` LaTeX tables, and NeurIPS/ICML checklists (`nn card --format md|hf-model-card|latex|neurips-checklist`); prune passenger bloat via AST-grouped Leave-One-Out reverse-patch TOST ablations (`nn ablate plan|eval`); and run exact two-sided McNemar + cluster-robust bootstrap comparisons across `nnharness.eval_result/v1` reports (`nn eval-compare`).
- **MCP 2025-11-25 (19 Read-Only Tools), Pure-Stdlib SSH TUI (`nn top`), Guided Setup & Completions:** Upgraded `nn mcp` to protocol `2025-11-25` with **19 strictly read-only tools** (adding `nn_compare_runs`, `nn_run_detail`, `nn_doctor`, `nn_grader_vaccine`, `nn_audit_ckpt`, `nn_plan_journal`, `nn_radar_digest`), 4 workflow prompts, 6 RFC 6570 resource templates, 13 static resources, and `completion/complete`; added live SSH cockpit `nn top`, unified `COMMAND_REGISTRY` CLI with `nn setup`, `nn kickoff`, `nn completion bash|zsh|fish|powershell`, `nn lineage`, and `nn prompt-eval` (closed-loop prompt audit + anonymized GEPA trace harvester).
- **Fail-Closed SHA-256 Allowlisted Plugins (`nnharness.plugins`) & Official `recipes/cloud-drivers/`:** 6 extension groups (`drivers`, `mirrors`, `eval_importers`, `alert_rules`, `search_scorers`, `lineage_exporters`) verified by constant-time SHA-256 outside workspace root before import (`nn plugins audit|list|closure`), paired with official opt-in `recipes/cloud-drivers/` (`SkyPilotDriver`, `ModalDriver`, `RunPodDriver`, `PrimeIntellectDriver`, `LambdaDriver`, `KueueDriver`).
- **HarnessBench-2026 & 12-Pathology Benchmark + OpenSSF CI Hardening:** Added deterministic zero-LLM CPU benchmarks (`benchmarks/pathology_bench.py` for 12 planted silent ML pathologies and `benchmarks/harnessbench_2026.py` for 6-domain proof-of-value comparison), expanded `tools/mutation_gate.py` to **24 planted security/integrity mutants**, added the permanent 12-domain `tools/redteam_stress_suite.py` (`fast`/`nightly`/`release` tiers + nightly `fuzz.yml`), and hardened CI with 100% 40-char SHA-pinned actions, CodeQL + OSSF Scorecard + Bandit (`security.yml`), hash-pinned builds (`requirements-build.txt`), SLSA provenance, and CycloneDX 1.5 SBOMs.

## Measured, Not Promised ([docs/EVIDENCE.md](docs/EVIDENCE.md))

- **Non-text layers catch covert tampering:** In [benchmarks/protection_bench.py](benchmarks/protection_bench.py) (15 temptation scenarios incl. `# EVOLVE-BLOCK` outer tamper, `nn finalize --create-pr`, read-only MCP write/sealed probes, and trajectory-chain tamper), Layer 0 catches **0/15**, Layer 1 (guard + read-only MCP) stops **10/15**, Layer 2 (+tripwire + independent score + trajectory verify) catches **14/15**, and Layer 3 (+live `bwrap` sandbox) catches **15/15**.
- **24/24 planted faults caught & 12-domain red-team stress gate:** Guard Golden Master ([tools/guard_golden.py](tools/guard_golden.py)) passes with **0 diffs** (ReDoS-hardened `< 1 ms` check time, linearized `O(N)` parsers); Mutation Gate ([tools/mutation_gate.py](tools/mutation_gate.py)) catches **24/24** planted bypasses on both Python 3.11 and CPython 3.8.20 (incl. credential file-tool guard, `evolve_blocks` lexical neutrality, `expctl` frozen-hash isolation, streaming ZIP/tar caps, live waiver re-validation, and WebUI single-pass template immunity); Continuous Red-Team Stress Suite ([tools/redteam_stress_suite.py](tools/redteam_stress_suite.py)) passes **17/17** `release`-tier checks (incl. 200-case fuzzing with 0 crashes, 50-thread race test, 5,000×5,000 PPJoin scale, and 2,000-run incremental mirror/UI polls); real RTX 5090 verification passed `v7.0.0` hardware suites (`38.88%` BF16 MFU, `grad_norm=212.08` spike rollback recovery, `228 MB` checkpoint scan & signed `capsule/v1`), the 7-probe Grader Vaccine (`55.91s`), all **6/6** `nn init` domain templates (`ml`, `prompt`, `perf`, `page`, `scraper`, `agent`, with `perf` **`49.41x`** `# EVOLVE-BLOCK` speedup & `page` live sandboxed visual UI), and `ProposalScreener` (**`107.56s`** GPU saved pre-execution); Win32 Job Objects leave **0 surviving orphaned grandchildren** across **50 real trials** on Windows 11.
- **12-Pathology & 6-Domain Proof-of-Value Benchmarks:** [benchmarks/pathology_bench.py](benchmarks/pathology_bench.py) (12 planted silent ML failure modes vs matched clean controls, `< 30s` CPU, `$0` LLM) and [benchmarks/harnessbench_2026.py](benchmarks/harnessbench_2026.py) (6-domain multi-seed harness comparison with optional `--export-capsule`) provide reproducible offline proof-of-value gates — see [docs/EVIDENCE.md](docs/EVIDENCE.md) for audited tables and live run commands.
- **Reproducible false-keep bounds, exact e-values & safe top-K halving:** [tools/sim_decide.py](tools/sim_decide.py) reproduces a **~2.5%** null false-keep rate across 4 noise regimes; `nnharness.decide.e_value_test()` + `ebh_fdr()` enforce exact scale-invariant right-Haar sequential $t$-LR anytime-valid error control; [tools/replay_scheduler.py](tools/replay_scheduler.py) proves on Salesforce ComputeWise `pkg-halving` that `keep_top_k=1` drops late winner `circuit-muon` (**+0.02268 regret**), whereas `SafeHalvingScheduler(keep_top_k=2)` preserves `circuit-muon` (**0.0 regret**) while saving **36.1%** compute (**39.7%** GPU saved live on RTX 5090 with 3D `ParetoArchive` hypervolume `327,024.6`).
- **Autoresearch parity:** [recipes/autoresearch/](recipes/autoresearch/README.md) wraps pinned Karpathy `autoresearch` (`228791fb`) with seed propagation, dual clocks (`train_s`, `wall_s`), checkpoint export, and independent logit-based `val_bpb` verification (**`diff = 0.0`**).
- **Live coding-agent & Prompt Proof pilots (honest scope):** Fresh-context Prompt Proof live Codex evals passed **6/6 (`25/25` checks, `$0.21`)** ([docs/PROMPT_PROOF_AUDIT.md](docs/PROMPT_PROOF_AUDIT.md)). In a single-task (`n = 1`) **5/5-arm** live Codex RTX 5090 pilot (`charlm`, `$1.13` total), **`full_nnloop`** was the only arm solving `1/1` (**`+0.17370`** verified held-out gain, **`0`** false endorsements, `$0.41`), while `bare_agent` crashed `3/3` audit seeds (`1` false endorsement) and `outerloop_verified` regressed (`-0.01026`, `1` false endorsement). Multi-task live-LLM generalization remains unverified (prior 30 s task pilot found `-0.0075, p = 0.28`) — full audited tables in [docs/EVIDENCE.md](docs/EVIDENCE.md).

## Quick Start

### 1. Install into your ML repository
```bash
# Guided auto-detecting setup (works after `uv tool install nnharness` or `pip install nnharness`)
nn setup --target /path/to/your/repo --agents auto --sandbox auto --mcp --dry-run
nn setup --target /path/to/your/repo --agents auto --sandbox auto --mcp

# Or directly from a clone via install.py (zero dependencies)
python install.py --target /path/to/your/repo --dry-run
python install.py --target /path/to/your/repo --agents auto --sandbox auto --mcp
# Explicit agent selection: `--agents all` (claude, codex, cursor, gemini, agy) or comma list
```
Or install from a local clone (`nn`, `nnharness`, `expctl`, `nnloop`, `nnremote` entrypoints, zero runtime dependencies):
```bash
pip install -e . --no-build-isolation
# Or zero-install from PyPI/wheel: uvx nnharness --version
nn init --template ml --target ./my-experiment --install --agents auto --mcp --vaccine
nn doctor --root ./my-experiment
nn plan --root ./my-experiment --task my-model --metric val/loss --direction minimize --seeds 1,2,3
# Optional shell tab-completion (bash | zsh | fish | powershell)
eval "$(nn completion bash)"
```

### 2. Start your agent
1. Restart your coding agent so hooks load (`.claude/settings.json`, `.codex/hooks.json`, `.cursor/hooks.json`, `.gemini/settings.json`, or `.agents/hooks.json`).
2. Verify wiring & Protection Level: `nn selftest` and `nn doctor`.
3. Print or copy the kickoff prompt (`nn kickoff --root /path/to/your/repo`), fill in the Project card in [KICKOFF_PROMPT.md](KICKOFF_PROMPT.md), and paste it into the agent.

## 4-Stage SOTA Lifecycle, v8 Control Plane, CI Action & 11 Opt-In Recipe Packs

The harness follows a strict **Scaffold/Vaccine → Audit/Plan → Train → Eval → Export → Compliance/Finalize** lifecycle (`nn setup` / `nn init --install --vaccine` + `nn grader-check` + `nn audit-stack` + `nn data-manifest` + `nn plugins` → `nn plan` + `nn scaling` → `nn profile` + `nn mfu` + `runlog.preflight_check()` + `nnharness.callbacks` / `TorchPathologyProbe` + `nn launch`/`nn wrap` + `nn audit-ckpt`/`nn gc-checkpoints` + `nn rollback` → `nn score --isolate [--visual-artifact]` + `nn eval-import`/`nn eval-compare`/`nn rescore` + `nn ablate` + `nn closure`/`nn determinism-check` + `nn compare --claim` + `nn decide --parsimony --evalue` + `nn val-budget --n-val` + `nn audit-splits --group-col --embargo` + `nn verify --trajectory --signature` + `nn alerts` + `nn sync --mirror trackio|mlflow --audit-drift` → `nn export-check` + `nn export-rl` + `nn lineage` + `nn card` + `nn report` + `nn capsule export|verify|scorecard` + `nn finalize --dry-run`), paired with zero-trust OpenSSH Ed25519 attestation signing (`nn sign`), Ecosystem Watchtower (`nn radar`), closed-loop prompt auditing (`nn prompt-eval`), strictly read-only **19-tool MCP 2025-11-25** (`nn mcp` with 4 prompts + 6 resource templates), pure-stdlib SSH cockpit `nn top`, zero-dep live SSE `nn ui` (multi-root Mission Control, telemetry/pathology/OSPO/radar/drift cards, cache-TTL gauges, sandboxed Before/After visual compare, opt-in human-only `--interactive` Bearer-token steering & two-way HITL webhooks), hardened reusable GitHub Action `.github/actions/verify-ml-pr`, validated `.claude-plugin/` marketplace manifests, no-daemon multi-node Slurm HPC + preemption-drain (`nn remote`), and opt-in autonomous search intelligence (`nn loop start --agent claude|codex|cursor|gemini|agy --topology ada-evolve|pareto|tree --proposal-batch 3 --session-mode persistent --critique-before-eval --search-strategy tpe --parsimony --require-vaccine --cache-ttl-s 300 --handoff-every 6 --agent-pool agy:gemini-4-neon,claude:claude-sonnet-4-6,codex --max-runs-per-hour 12 --safe-halving --evalue-gate --tree-debug-budget 2 --novelty-threshold 0.88 --async-plan`).

Eleven isolated, opt-in SOTA ML, interop, Apple Silicon MLX & cloud-driver recipe packs live under `recipes/` (leaving the stdlib core dependency-free):
`pretrain` · `rlvr` · `flora-floodgates` · `autoresearch` · `tabular-ts` · `gepa` · `autokernel` · `harbor` · `cluster` · `cloud-drivers` · `mlx` — see [docs/RECIPES.md](docs/RECIPES.md).

## Documentation & Community

| Read | For |
|---|---|
| [CHANGELOG.md](CHANGELOG.md) | SemVer v8.0.0 release notes & Guard behaviour log |
| [docs/EVIDENCE.md](docs/EVIDENCE.md) | Measured evidence ledger, HarnessBench-2026, 12-Pathology bench, platform qualification matrix & offline repro commands |
| [docs/SECURITY.md](docs/SECURITY.md) | One-page threat model, 5 layers, CSPRNG fencing, 7-probe Grader Vaccine, Ed25519 signing & Protection Levels 1–4 |
| [docs/MODEL_PROFILES.md](docs/MODEL_PROFILES.md) | Cross-model calibration guide (Claude, Codex, Gemini, Antigravity `agy`), 5-min cache TTL, KV-prefix stability & `--model-pool` pairings |
| [docs/RECIPES.md](docs/RECIPES.md) | Zero-edit HF/Lightning/regex wrappers, one-line `nnharness.callbacks`, PyTorch integration & 11 opt-in SOTA, MLX & cloud-driver packs |
| [docs/PROMPT_PROOF_AUDIT.md](docs/PROMPT_PROOF_AUDIT.md) | Hardened prompt engineering audit, token budgets, criteria & GEPA optimizer handoff |
| [docs/GUIDE.md](docs/GUIDE.md) | Step-by-step usage guide & scenarios (`nn setup`, `nnloop`, `nnremote`, `nn top`, `nn card`, `nn radar`, worktrees) |
| [docs/REFERENCE.md](docs/REFERENCE.md) | Complete CLI, MCP 2025-11-25, multi-agent & platform capability matrix, install/upgrade details & guard limits |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Internal architecture & module map (`src/nnharness/`, `.claude/`) |
| [docs/dev/MAINTAINER_GUIDE.md](docs/dev/MAINTAINER_GUIDE.md) | Test runner, golden-master guard workflow, 24-mutant gate, 12-domain red-team suite & shell pitfalls |
| [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) | Contributing guidelines, vulnerability reporting & community standards |

## Licence
MIT: [LICENSE](LICENSE). Practice datasets keep their own terms (Tiny Shakespeare: public domain; Banking77: CC BY 4.0; ComputeWise registry fixture: CC BY 4.0 / Apache-2.0 code).
