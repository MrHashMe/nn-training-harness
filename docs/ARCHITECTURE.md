# How the kit works (`v9.2.0` — "Vanguard")

For an AI or a person who will read, change, or extend `nn-training-harness`. It describes the live
`v9.2.0` architecture (`main`, December 2026). Where this page and the code disagree, the
code is right: correct the page in the same commit. Use `nn handbook` (`HARNESS_HANDBOOK.json`) for
an exact machine-generated behavior-to-code index.

To use the kit, read the [front page](../README.md) and the [guide](GUIDE.md). For threat-model
boundaries read [SECURITY.md](SECURITY.md), for measured evidence read [EVIDENCE.md](EVIDENCE.md),
for zero-edit wrappers and the 13 opt-in SOTA packs read [RECIPES.md](RECIPES.md), for prompt
engineering budgets read [PROMPT_PROOF_AUDIT.md](PROMPT_PROOF_AUDIT.md), and for maintainer gates
read [MAINTAINER_GUIDE.md](dev/MAINTAINER_GUIDE.md). Historical pre-v2 notes live under
`docs/upgrade/`.

## 1. What the kit is

**The integrity and verification layer for agent-run neural-network training** — usable beside any
training script or autonomous loop. It trains nothing itself. Installed into a user's repository, it
gives coding agents (Claude Code, Codex, Cursor, or Gemini):

- **Five Defense Layers (Four Non-Text)** surfaced as **Protection Levels 1–4**:
  1. **PreToolUse Guard** (`.claude/hooks/nn_guard.py`, `nn_readonly.py`): checks tool calls before
     execution, logging canonical `rule_ids` (`nnharness.guard_rules`) and `elapsed_ms`.
  2. **PostToolUse Tripwire & Hash-Chained Integrity Record** (`.claude/hooks/nn_posttool.py`,
     `nnharness.integrity`, `expctl freeze`, `expctl verify`): hashes tracked frozen evaluators, kit
     scripts, and hook settings after every tool call without parsing command text, locking
     `compare`, `final-eval`, and `nnloop` on covert drift via `.claude/state/tamper.json`.
  3. **Independent Frozen & Two-Process Split Scoring** (`expctl score RUN --isolate|--split-eval`,
     `nnharness.score`): scores saved checkpoints in a fresh isolated process with Harbor-style
     artifact handoff — or **two-process `--split-eval`** separating untrusted inference on `X_test`
     (Process A → fail-closed `predictions.jsonl`) from the trusted frozen scorer on sealed `y_test`
     (Process B with `PYTHONNOUSERSITE=1`, `PYTHONPATH=""`, closing `SEC-SIDECHANNEL-TEST-LEAK`) —
     with hard feasibility gates (`max_vram_gb`, `max_latency_ms`, `lossless_max_diff`,
     `min_fidelity`); `expctl compare` prefers independent `score.json` over trainer-written
     `result.json`.
  4. **OS / Container Sandbox** (`install.py --sandbox native|container|auto`, Linux `bwrap`):
     enforces OS-level `denyRead`/`denyWrite` or Docker/Podman isolation on child processes.
  5. **Out-of-Reach Verifier** (`.claude/sandbox/Dockerfile.verifier`): runs evaluation with
     `--network=none --read-only --cap-drop=ALL` while sealed test labels stay outside the workspace.
- **4-Stage SOTA Lifecycle (`Plan -> Train -> Eval -> Export`)** (`nnharness.lifecycle`, `nn` CLI):
  `nn plan` (MDE power analysis) -> `nn profile` + `runlog.preflight_check()` + `nn launch`/`nn wrap`
  -> `nn score --isolate` + `nn compare --claim` + `nn verify` -> `nn export-check` + `nn report`.
- **Unified Statistical Decision & Epistemic Defense Engine** (`nnharness.decide`, `expctl compare`,
  `nn decide`, `nn val-budget`, `nnloop`, `tools/sim_decide.py`): shared paired/Welch t-test, exact
  permutation test, MAD robust scale, anytime-valid normal-mixture `e_value_test()`, multiplicity-adjusted
  keep margins (`adjusted_keep_margin()`), cumulative adaptive validation query tracking
  (`val_budget_report()`), staged error spending, MDE, and quality-at-budget + time-to-quality objectives.
- **Unattended Research Loop (`nnloop`)**: code-governed campaign controller with default linear
  ratchet plus opt-in `--topology map-elites` (`MapElitesArchive`), `--topology tree`
  (`UctTreeSearch` Draft→Debug→Improve with `--tree-debug-budget`), `--topology pareto`
  (`ParetoArchive` exact 2D/3D hypervolume + crowding-distance parent selection), `--safe-halving`
  (`SafeHalvingScheduler` ComputeWise-safe Top-K >= 2 halving), `--evalue-gate` (anytime-valid e-value
  + `val_budget` margin scaling), AST/diff `NoveltyFilter` (`--novelty-threshold`), UCB1
  `BanditModelRouter` (`--model-pool`), `--async-plan` (`AsyncPlanPrefetcher`), `--branch-on-stall`
  (`PostStallBrancher`), per-worker isolated ephemeral `git worktree` `--gpus` (`GpuSlotPool`),
  human-only interactive steering (`pause.request`, `human_hints.jsonl`, `pinned_candidate.json`),
  constant-size 5K-char context + `DEAD_ENDS.md`, and cross-campaign `LessonStore`.
- **Control Plane, Enterprise OSPO Firewall, Telemetry & Compliance (`v7.0.0`)**:
  `nn audit-stack` (`nnharness.audit_stack` offline CVE + 4-rule OSPO license firewall + SSRF URI gate +
  human-only Ed25519-signed expiring waivers), `nn audit-ckpt` / `nn gc-checkpoints` (`nnharness.ckpt_guard`
  pure-stdlib `pickletools` RCE scanner + safetensors header check + atomic SHA-256 GC), `nn mfu` /
  `nn rollback` (`nnharness.telemetry` dense-peak MFU/HFU, Goodput, bottleneck classifier, grad-norm spike
  K-step rollback + toxic-batch quarantine), `nn sync` (`nnharness.mirrors` WAL SQLite + crash-isolated
  Trackio/MLflow mirrors + `--audit-drift` split-brain reconciliation), `nn closure` / `nn determinism-check`
  (`nnharness.determinism`), `nn eval-import` / `nn rescore` (`nnharness.eval_bridge` Inspect AI / lm-eval /
  Giskard v3), `nn scaling` (`nnharness.scaling` CompleteP / Dion3 / MuonH validator), `nn data-manifest` /
  `nn capsule` (`nnharness.compliance` zero-PII salted Merkle manifests & signed ISO/IEC 42001 / OWASP AISVS /
  HarnessRisk / RH-Detect audit capsules), `nn sign` (`nnharness.signing`), `nn alerts` (incl. `GRAD_NORM_SPIKE`,
  `GOODPUT_COLLAPSE`, `GREY_FAILURE_HANG`, `SPLIT_BRAIN_DRIFT`), `nn finalize` (fail-closed on tamper,
  failed/dev-fast/expired-waiver `audit-stack.json`, or broken chains), strictly read-only **21-tool MCP**
  `nn mcp` (MCP `2026-07-28` + `--profile core` + loopback Streamable HTTP), zero-dep **9-tab** `nn ui`
  (`127.0.0.1` SSE + **Campaign Rounds** Timeline `/api/rounds` + multi-seed 95% CI bands + paired Eval
  Tables + `condPED-ANOVA` sweeps + GenAI waterfall + live System Metrics), nested MLflow campaign sync
  (`nn sync --mirror mlflow --include-campaigns`) + pure-stdlib TensorBoard `.tfevents` export
  (`nn sync --export-tensorboard`, `nnharness.tb_export`), CI-enforced 15-module + 3-hook TCB AST
  boundary (`nn tcb-audit`, `nnharness.tcb`), live crypto-shreddable GDPR Art. 17 off-chain vault
  (`nn gdpr`, `nnharness.gdpr_vault`, `G-GDPR-ERASE`), automated PyPI release preflight (`nn release-check`,
  `tools/pypi_preflight.py`), reusable GitHub Action `.github/actions/verify-ml-pr`, PyPI Trusted
  Publishing, and `.claude-plugin/` marketplace manifests.
- **Remote & HPC Execution (`nnremote`)**: SSH, Hugging Face Jobs, and no-daemon **Slurm** HPC
  (`sbatch`/`squeue`/`scancel`/`sacct` with `--dependency=afterany` segment chaining) under a shared
  cross-worktree spending cap (`<git-common-dir>/nn-training-remote-ledger.jsonl`), idempotent
  settlement, and `dry-run` pre-upload secret scanning.
- **Opt-In Isolated `uv` SOTA ML, Interop, Benchmarks & Cluster IaC Packs (`recipes/`)**: 13 framework-specific packs
  (incl. `harbor`, `cluster` + `torchft_bridge.py`, `cloud-drivers`, `mlx`, `posttrainbench` v1.2, and `mlebench`), keeping core 100% **Python 3.8+ standard library only**.

## 2. Repository Layout and an Installed Project

`install.py` copies the kit into a user's repository ("the target") and vendors `src/nnharness/` into
`.claude/nnharness/`. Alternatively, `pip install -e . --no-build-isolation` installs the zero-dep
`nnharness` package exposing the `nn`, `expctl`, `nnloop`, and `nnremote` CLI entrypoints.

| In this repository | In an installed target |
|---|---|
| `src/nnharness/` (70 pure-stdlib modules + `data/` advisory DB + `static/` UI assets + `_kit_data/` wheel mirror) | `.claude/nnharness/` (vendored modules + `data/` + `static/` with `owned=True` in manifest; skipped under `install.py --mode thin`) |
| `.claude/hooks/` (5 files, incl. `nn_posttool.py`) | same paths, registered in agent hook settings (`.claude/`, `.codex/`, `.cursor/`, `.gemini/settings.json`, `.agents/hooks.json`) |
| `.claude/agents/` (2 read-only subagents) | same paths, ported to Codex/Cursor/Gemini/Antigravity formats as selected |
| `.claude/skills/nn-training/` (`SKILL.md`, 15 references, 4 scripts, journal template) | same paths; `.md` files receive configured Python command; `.agents/skills/nn-training/` for Codex/Gemini/Antigravity (`--agents agy` also writes `.agents/rules/nn-training.md`) |
| `.claude/nn-training.json` | merged: missing keys added, user values preserved, new `harness_paths` appended |
| `settings.fragment.json` | merged into `.claude/settings.json` (`PreToolUse`, `PostToolUse`, `SessionStart`, `statusLine`, permissions, optional `sandbox`) |
| `instructions-block.md` | marked block in `CLAUDE.md`, `AGENTS.md`, and/or `GEMINI.md` |
| `.claude/skills/nn-training/templates/JOURNAL.md` | `experiments/JOURNAL.md` (if absent) |
| `--mcp` local stdio entry (`nn-training`) | registered into `.mcp.json`, `.cursor/mcp.json`, `.codex/config.toml`, `.gemini/settings.json`, and `.agents/mcp_config.json` (`--agents agy`) with `--mcp` only; symmetrically removed by `--uninstall` |
| `tools/`, `recipes/`, `benchmarks/`, `tests/` | repository-only verification tools, opt-in packs, benchmarks, and test suites |

The installer records hashes of every owned file in `.claude/nn-training.manifest.json`, backs up
prior files before atomic replacement, and cleanly removes only unchanged owned files on `--uninstall`.

## 3. Module Map

### 3.1 Core Stdlib Package (`src/nnharness/` — 70 pure-stdlib modules + `data/` + `static/` + `_kit_data/`)

| Module | Responsibility | Key symbols |
|---|---|---|
| `__init__.py` | Package facade and version exports | `VERSION`, `SCHEMA_VERSION`, `check_schema` |
| `_common.py` | Shared pure-stdlib primitives (git, JSON, SHA-256, config, sealed matching) | `safe_git`, `read_json`, `sha256_file`, `load_config`, `match_sealed` |
| `_scrub.py` | Canonical recursive secret & sealed-path scrubber for traces, diffs & MCP | `redact_text`, `scrub_diff_text`, `scrub_value` |
| `version.py` | Versioning, schema checks, kit & `_kit_data` wheel discovery | `VERSION`, `kit_commit`, `find_kit_root`, `ensure_scripts_on_path` |
| `cli.py` | Single-word `nn` CLI router (global `--root` before/after subcommand) | `main` (`nn <cmd>`, `nn init`, `nn grader-check`, `nn export-rl`, `nn sync`, `nn loop`, `nn remote`, `nn install`, `nn demo`) |
| `_entrypoints.py` | Console-script entrypoints (`pyproject.toml`) | `expctl_main`, `nnloop_main`, `nnremote_main`, `init_main`, `grader_check_main`, `export_rl_main` |
| `guard_rules.py` | Canonical guard rule ID classification | `classify_reason`, `classify_reasons`, `RULE_CATALOG`, `ROUTINE_RULE_IDS` |
| `integrity.py` | Non-text tripwire, tamper lock, hash chain & claims | `freeze_state`, `tripwire_check`, `read_tamper`, `write_claim`, `verify_integrity` |
| `score.py` | Independent frozen evaluator, two-process `--split-eval`, visual artifacts & Harbor handoff | `score_run`, `score_run_split`, `validate_predictions_jsonl`, `check_constraints`, `resolve_visual_artifacts` |
| `protection.py` | Protection Levels 1–4 detection & sandbox templates (`bwrap`/Seatbelt) | `detect_protection_level`, `protection_banner`, `claude_sandbox_settings`, `generate_seatbelt_profile` |
| `winjob.py` | Native Windows Job Objects (orphan grandchild kill) | `JobObject` (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) |
| `decide.py` | Unified statistical decision, e-values & Occam parsimony engine | `compare_stats`, `decide_comparison`, `e_value_test`, `adjusted_keep_margin`, `val_budget_report` |
| `lifecycle.py` | 4-stage `Plan -> Train -> Eval -> Export` & ergonomics | `create_plan`, `run_profile`, `export_check`, `wrap_run`, `list_runs_filtered`, `generate_report`, `run_doctor` |
| `leak_audit.py` | Data leakage & split integrity detectors | `near_duplicate_audit`, `single_column_leak_audit`, `temporal_split_audit`, `heldout_label_perturbation_test` |
| `notify.py` | Opt-in notifications & two-way HITL approval payloads | `send_notification`, `build_hitl_payload` |
| `search.py` | Opt-in search topologies, AdaEvolve, Pareto, SafeHalving & RPM screener | `MapElitesArchive`, `UctTreeSearch`, `ParetoArchive`, `SafeHalvingScheduler`, `NoveltyFilter`, `BanditModelRouter`, `LessonStore`, `AsyncPlanPrefetcher`, `MetaScratchpad`, `AdaEvolveController`, `ProposalScreener` |
| `evolve_blocks.py` | Sub-file `# EVOLVE-BLOCK` region locking & skeleton SHA-256 | `parse_evolve_blocks`, `outer_skeleton_sha256`, `check_proposed_content`, `diff_touches_outside_blocks` |
| `alerts.py` | Structured health, val-budget, cache-TTL & tamper alert scanner | `scan_alerts`, `main` (`nn alerts`) |
| `finalize.py` | Verified clean branch, attestation & draft PR builder | `finalize_campaign`, `main` (`nn finalize`) |
| `mcp_server.py` | Strictly read-only strict-schema JSON-RPC 2.0 MCP `2026-07-28` / `2025-11-25` server (21 tools + `--profile core` + loopback `--http` Bearer/Host/Origin/CRLF guards) | `TOOLS` (21 read-only tools), `handle_request`, `serve_stdio`, `serve_http`, `main` (`nn mcp`) |
| `webui.py` + `static/` | Zero-dep 9-tab `127.0.0.1` SSE UI (`static/{index.html,app.css,app.js}`), Campaign Rounds `/api/rounds`, telemetry/OSPO/drift cards, cache gauges, visual compare, search/Log-Y/Pareto & HITL controls | `collect_dashboard_state`, `collect_campaign_rounds`, `export_static_html`, `create_server`, `main` (`nn ui`) |
| `signing.py` | Zero-dep OpenSSH Ed25519 attestation & vaccine signing/verification | `generate_keypair`, `sign_file`, `verify_signature`, `VACCINE_NAMESPACE`, `main` (`nn sign`) |
| `vaccine.py` | 7-probe ephemeral-worktree Grader Vaccine (`nn grader-check`) | `run_grader_vaccine`, `check_vaccine_gate`, `main` |
| `parsimony.py` | Language-aware AST/LOC complexity & Karpathy Occam ratchet | `measure_complexity`, `compare_complexity`, `parsimony_decision` |
| `fencing.py` | 128-bit CSPRNG nonce prompt fencing & Trojan-Source bidi stripping | `new_fence_nonce`, `strip_dangerous_unicode`, `wrap_untrusted`, `fence_prompt_section` |
| `cache_pacing.py` | 5-min prompt-cache TTL pacing & context-rot rotation monitor | `CachePacingTracker`, `load_pacing_state`, `save_pacing_state` |
| `traces.py` | Zero-leakage redacted/scrubbed iteration trace store & search | `record_iteration_trace`, `search_traces`, `redact_text` |
| `templates.py` | 6 turnkey autoresearch domain templates (`nn init`) | `TEMPLATES` (`ml`, `prompt`, `perf`, `page`, `scraper`, `agent`), `init_project`, `main` |
| `rl_export.py` | Tamper-gated attested SFT/DPO/RLVR JSONL trace exporter (`nn export-rl`) | `export_rl_dataset`, `main` |
| `audit_stack.py` + `data/` | Offline ML stack CVE auditor, 4-rule OSPO license firewall, SSRF URI guard & Ed25519 signed waivers (`advisories_2026_12.json`) | `load_advisory_db`, `validate_remote_uri_ssrf`, `audit_mlflow_target`, `audit_stack`, `add_waiver`, `main` (`nn audit-stack`) |
| `ckpt_guard.py` | Pure-stdlib `pickletools` RCE scanner, safetensors header verifier, atomic SHA-256 checkpoints & GC | `scan_checkpoint`, `verify_safetensors_header`, `atomic_write_checkpoint`, `verify_checkpoint_integrity`, `gc_checkpoints`, `main` (`nn audit-ckpt`, `nn gc-checkpoints`) |
| `telemetry.py` | Dense-peak MFU/HFU, Goodput, 4-class bottleneck taxonomy, grad-norm spike detection & K-step rollback + batch quarantine | `compute_mfu_hfu`, `compute_goodput`, `classify_bottleneck`, `detect_grad_norm_spike`, `plan_rollback`, `summarize_project_telemetry`, `main` (`nn mfu`), `rollback_main` (`nn rollback`) |
| `mirrors.py` | WAL SQLite warehouse + crash-isolated bounded Trackio/nested-MLflow (`--include-campaigns`)/OTLP mirrors, campaign rounds JSONL & TensorBoard dispatch + drift reconciliation | `BoundedMirrorQueue`, `push_to_trackio`, `push_to_mlflow`, `export_campaign_rounds_jsonl`, `audit_mirror_drift`, `main` (`nn sync`) |
| `determinism.py` | Canonical SHA-256 reproducibility closure + elastic world-size & RLVR rollout invariance verifier | `canonical_json_bytes`, `compute_closure`, `check_elastic_determinism`, `check_rollout_invariance`, `main_closure` (`nn closure`), `main_determinism` (`nn determinism-check`) |
| `eval_bridge.py` | External eval importer (Inspect AI, lm-eval, Giskard v3), prompt-hash pinning, 8-class failure taxonomy & offline rescoring | `ERROR_TAXONOMY`, `hash_eval_prompt`, `import_inspect_ai`, `import_lm_eval`, `import_giskard_v3`, `rescore_run`, `main_import` (`nn eval-import`), `main_rescore` (`nn rescore`) |
| `scaling.py` | CompleteP / Complete Scion width-depth transfer & Dion3 / MuonH parameter-geometry optimizer validator | `validate_complete_scaling`, `partition_params_by_geometry`, `validate_dion_muon_config`, `main` (`nn scaling`) |
| `compliance.py` | GDPR Art. 17 salted Merkle data manifest, native in-toto v1 / DSSE / SLSA v1.2 + GPU TEE slot, Regulation `(EU) 2026/1744` (`actor_role`), ISO/IEC 42001 (`partial_technical_controls_only`) / OWASP AISVS scorecard & signed audit capsules | `build_data_manifest`, `evaluate_compliance_scorecard`, `export_capsule`, `verify_capsule`, `main_data_manifest` (`nn data-manifest`), `main_capsule` (`nn capsule`) |

#### v8.0–v9.2 Additional Pure-Stdlib Modules (33 modules, bringing `src/nnharness/` to 70 pure-stdlib modules)

| Module | Responsibility | Key symbols |
|---|---|---|
| `_deps.py` | Canonical PEP-508 & lockfile/`pyproject.toml`/`requirements.txt` parser | `normalize_pkg_name`, `parse_pep508_spec`, `parse_pyproject_file`, `parse_uv_lock_packages` |
| `_net.py` | IP-pinned SSRF-hardened stdlib HTTP(S) transport & DTD-safe XML parser | `validate_remote_uri_ssrf`, `resolve_and_check_host`, `safe_http_fetch`, `safe_parse_xml` |
| `ablate.py` | Causal Leave-One-Out AST hunk ablation & TOST attribution (`nn ablate`) | `parse_diff_hunks`, `plan_loo_ablations`, `evaluate_ablation_results`, `main` |
| `bisect_eval.py` | Flaky eval-item quarantine & Probabilistic Bisection (PBA) with right-Haar $t$-LR (`nn bisect`) | `analyze_item_flakiness`, `apply_quarantine_gate`, `statistical_bisect`, `main` |
| `callbacks.py` | Lazy-imported framework callbacks (`hf`, `trl`, `lightning`, `torchtitan`, `jax`, `mlx`) & pathology probe | `hf_callback`, `trl_callback`, `lightning_callback`, `torchtitan_metrics_hook`, `jax_host_callback`, `mlx_callback`, `TorchPathologyProbe` |
| `cards.py` | Anti-Slop 3-Axis Assurance reproducibility/HF/LaTeX/NeurIPS cards (`nn card`) | `collect_card_evidence`, `generate_card`, `main` |
| `cas.py` | Content-addressed eval/stage cache, `0o444` self-healing blobs, ref-counted GC & Merkle manifest diffs (`nn cache`) | `cas_put_file`, `cas_get_file`, `cas_gc`, `compute_action_key`, `run_cached_action`, `diff_data_manifests` |
| `client.py` | Programmatic pure-stdlib Python SDK, `HTMLParser` SVG sanitizer & Jupyter `_repr_html_()` | `Client`, `RunCollection`, `ModelCollection`, `RunHandle`, `SweepHandle`, `PromptHandle`, `TraceHandle` |
| `eval_audits.py` | Eval integrity audits: denominator, date-bias, quant-drift, Gwet's AC1/Wilson CI, Holm-Bonferroni McNemar, Harbor ATIF v1.7/v1.8 (`nn eval-audit`) | `audit_assigned_denominator`, `audit_rendered_date_bias`, `audit_quantization_slice_drift`, `calibrate_llm_judge`, `validate_harbor_atif_v18` |
| `evolve_harness.py` | Opt-in RRSI / AutoSaddler trace-driven charter optimization with explicit allowlist & hard-locked guard exclusion (`nn evolve-harness`) | `is_allowed_evolution_target`, `cluster_failure_traces`, `rrsi_leakage_critic`, `rrsi_evaluate_patch`, `main` |
| `figure_audit.py` | Deterministic + optional VLM SVG/PNG plot quality & XSS/DTD auditor (`nn audit-figure`) | `audit_figure`, `main` |
| `gdpr_vault.py` | Live crypto-shreddable off-chain GDPR Art. 17 PII payload vault (`.claude/state/pii_vault/`) & zero-PII ledger audit (`nn gdpr`) | `hash_subject_id`, `store_subject_payload`, `verify_subject_record`, `erase_subject`, `audit_vault`, `main` |
| `genai_traces.py` | CNCF OTel GenAI `v0.1.0` span logger, OTLP JSON ingestor, cost estimator & SVG waterfall | `GenAiTracer`, `record_span`, `ingest_otlp_traces_json`, `load_trace`, `purge_expired_traces` |
| `handbook.py` | Machine-readable `HARNESS_HANDBOOK.json` generator & CI doc-drift gate (`nn handbook`) | `generate_handbook`, `check_doc_drift`, `main` |
| `mcgs.py` | Opt-in Progressive Monte Carlo Graph Search (MCGS) two-parent crossover & Think-Again self-challenge | `McgsGraphSearch`, `ThinkAgainChallenger` |
| `models.py` | Model-centric `LoggedModel` multi-checkpoint lineage ontology (`nn models`) | `collect_logged_models`, `main` |
| `plugins.py` | Fail-closed SHA-256 allowlisted extension registry across 7 `nnharness.*` groups (`nn plugins`) | `PluginSecurityError`, `load_plugin`, `audit_plugins`, `plugin_closure_manifest` |
| `prompt_eval.py` | Closed-loop prompt budget/neutrality auditor & anonymized GEPA trace harvester (`nn prompt-eval`) | `audit_prompts`, `harvest_traces`, `report_prompt_eval`, `main` |
| `prompts.py` | Immutable SHA-256 prompt registry, `@champion` aliases, trace-to-dataset promotion & eval matrix (`nn prompts`) | `commit_prompt`, `tag_prompt_alias`, `resolve_prompt`, `promote_trace_to_dataset`, `run_eval_matrix` |
| `query.py` | Safe zero-`eval` SQL-like query DSL, O(1) SQLite index freshness, `config_json` projection & `GROUP BY` export (`nn query`) | `tokenize_query`, `parse_query`, `query_runs`, `aggregate_runs`, `flatten_run_record` |
| `reliability.py` | Princeton `arXiv:2602.16666` 4-dimension / 12-metric Agent Reliability Profile & study budget (`nn reliability`) | `compute_reliability_profile`, `compute_study_budget`, `main` |
| `sweep.py` | Standalone WAL-SQLite HPO engine with constrained MOTPE & Optuna v5 `condPED-ANOVA` importance (`nn sweep`) | `create_sweep`, `ask_trial`, `renew_lease`, `tell_trial`, `compute_param_importance`, `render_importance_svg` |
| `sysmetrics.py` | Zero-code background GPU/CPU/VRAM/energy hardware metrics daemon | `sample_system_snapshot`, `SystemMetricsCollector`, `load_system_metrics` |
| `tb_export.py` | Pure-stdlib TFRecord + Protobuf TensorBoard `.tfevents` (`brain.Event:2`, Castagnoli CRC32C) writer & round-trip verifier (`nn sync --export-tensorboard`) | `crc32c`, `masked_crc32c`, `pack_tfrecord`, `export_tensorboard_logdir`, `verify_tfevents_file`, `main` |
| `tcb.py` | CI-enforced 15-module + 3-hook Trusted Computing Base (TCB) AST import boundary & LOC budget auditor (`nn tcb-audit`) | `TCB_MODULES`, `TCB_HOOK_FILES`, `audit_tcb_boundary`, `main` |
| `team_sync.py` | Serverless Git-ref Team Run Packs with Ed25519 signing, CRDT merge, path-traversal guard & secret redaction (`nn team-sync`) | `build_run_pack`, `merge_run_pack`, `push_to_git_ref`, `pull_from_git_ref`, `scan_pack_for_secrets` |
| `tui.py` | Pure-stdlib 80-col/alt-screen SSH terminal cockpit (`nn top`) | `collect_tui_snapshot`, `render_frame`, `main` |
| `wandb_shim.py` | Zero-dep 1-line `wandb` drop-in shim (`nn wrap --wandb-shim`) backed by `RunLog` | `WandbRun`, `Settings`, `Table`, `Histogram`, `Image`, `Html`, `Artifact` |
| `radar/` (5 modules) | Dual-lane Ecosystem & Research Watchtower (`__init__`, `engine`, `introspect`, `sources`, `triage`) (`nn radar`) | `run_radar_check`, `build_capabilities_manifest`, `fetch_osv_batch`, `score_stage1_deterministic`, `stage_advisory_overlay` |

### 3.2 Hooks, Scripts & Installer (`.claude/` and `install.py`)

| File | Role | Where to start reading |
|---|---|---|
| `.claude/hooks/nn_guard.py` | Layer 1 `PreToolUse` guard (Claude/Codex/Cursor) | `run`, `main`, `calls_from`, `Ctx`, `check_bash`, `check_path_tool`, `check_readonly`, `respond` |
| `.claude/hooks/nn_posttool.py` | Layer 2 `PostToolUse` non-text integrity tripwire | `main`, delegates to `nnharness.integrity.tripwire_check` |
| `.claude/hooks/nn_readonly.py` | Read-only subagent hook | invokes `nn_guard.run(argv + ["--readonly"])` |
| `.claude/hooks/nn_session_status.py` | `SessionStart` briefing + Protection Level banner | `expctl.build_status`, `protection_banner` |
| `.claude/hooks/nn_statusline.py` | Claude Code live status line | active run metric, progress, stall alerts, protection level |
| `.claude/skills/nn-training/scripts/expctl.py` | Experiment controller & supervisor | `cmd_*`, `launch_run`, `cmd_supervise`, `load_run`, `locked`, `chained` |
| `.claude/skills/nn-training/scripts/runlog.py` | Standalone zero-import training script logger | `RunLog`, `hf_callback`, `lightning_callback`, `preflight_check`, `stateful_resume_check` |
| `.claude/skills/nn-training/scripts/nnloop.py` | Unattended campaign loop (`linear` / `map-elites` / branching / multi-GPU) | `Campaign.run`, `iteration`, `train`, `_train_seeds_parallel`, `margin`, `confirm` |
| `.claude/skills/nn-training/scripts/nnremote.py` | Remote SSH & HF Jobs controller + spending cap | `cmd_launch`, `cmd_dry_run`, `reserve`, `settle_run`, `op_control` |
| `install.py` | Installer, upgrader, sandbox setup & uninstaller | `install`, `uninstall`, `Plan`, `merge_settings`, `port_agents` |

Note: `runlog.py` intentionally imports **nothing** from `nnharness` so users can copy it as a
single standalone file into any ML repo.

## 4. Defense Layers & Protection Levels

| Level | Active layers | How it is reached |
|---|---|---|
| **Level 1** | PreToolUse guard only (`nn_guard.py`) | Default install without `freeze` or sandbox |
| **Level 2 / 2+** | Level 1 + `PostToolUse` tripwire (`nn_posttool.py`) + `expctl freeze` + `expctl score` + `expctl verify` (plus `WindowsAclSandbox` on native Windows: **Level 2+** same-SID best-effort `icacls` deny-read + SDDL crash-recovery journal + `nn doctor --fix-acls` + Win32 JobObject) | Run `expctl freeze` after configuring `frozen_paths` & `evaluator` (highest non-WSL/non-container level on native Windows) |
| **Level 3** | Level 2 + kernel/OS sandbox (`sandbox.enabled` / `bwrap` / `--sandbox wsl-bwrap` / Seatbelt) or Docker/Podman container confinement | `install.py --sandbox native` (macOS/Linux/WSL2), `--sandbox wsl-bwrap` (Windows via WSL2), or `--sandbox container` |
| **Level 4** | Level 3 + external/out-of-reach verifier & sealed labels (`verifier.mode: "container" \| "remote"`) | Containerized or external verifier holding sealed test labels outside workspace |

### Guard & Tripwire Flow

1. **Before execution (`nn_guard.py`):** Starts a 12 s fail-closed timer (`ask` on timeout), normalizes
   Claude Code / Codex / Cursor payloads into canonical tool calls (`Bash`, `Read`, `Edit`, `Write`,
   `Grep`, `Glob`, `Other`), resolves symlinks and linked git worktrees, enforces `ALWAYS_HARNESS`
   (protecting `guard.log`, `integrity.jsonl`, `tamper.json`, `manifest.json`, `split-audits.jsonl`,
   `.claude/nnharness/**`, and `<git-common-dir>/nn-training-remote-ledger.jsonl`), completed-run
   artifact writes, credentials (`.env`, `~/.ssh`, `~/.aws`, `~/.netrc`, HF token), opaque git
   mutations, read-only write/HTTP bypasses, and `expctl` / `nn` CLI aliases. Logs every decision
   with canonical `rule_ids` and `elapsed_ms` to `.claude/state/guard.log` (and `NN_GUARD_BEACON`).
2. **After execution (`nn_posttool.py`):** Runs on `PostToolUse` in <20 ms without inspecting tool
   text. Compares live SHA-256 digests of tracked `frozen_paths`, kit scripts, and hook configs
   against `.claude/state/frozen-hashes.json`. On any unauthorized change, writes
   `.claude/state/tamper.json` and appends a hash-chained `tamper` event to
   `.claude/state/integrity.jsonl`. Until reviewed and re-frozen via `expctl freeze`, `compare`,
   `final-eval`, and `nnloop` refuse to proceed.

## 5. Run Lifecycle & 4-Stage SOTA Workflow

### 4-Stage Workflow (`Plan -> Train -> Eval -> Export`)

1. **Plan (`nn plan` / `expctl plan`):** Emits `experiments/PLAN.json` and `experiments/PLAN.md`
   with objective mode (`quality_at_budget` or `time_to_quality`), seed panel, hard constraints, and
   80%-power MDE calculation (`nnharness.decide.mde_power`).
2. **Train (`nn profile`, `runlog.preflight_check()`, `nn launch` / `nn wrap`):**
   - `expctl profile` measures steps/s throughput before tuning architecture.
   - `runlog.preflight_check()` asserts finite step-0 loss, optional `unigram_floor`, and 100%
     weight mutation across `requires_grad` tensors after step 1.
   - `expctl launch` snapshots source (re-hashing copied `src/` after copy, or honoring `--source-dir`
     for worktrees), runs detached under `_supervise` (inside a Win32 `JobObject` on Windows or its
     own session on POSIX), and records `manifest.json`, `pid.json`, `stdout.log`, `metrics.jsonl`,
     `heartbeat.json`, `result.json`, and `exit.json`.
   - `expctl wrap` adapts Hugging Face `trainer_state.json`, PyTorch Lightning `metrics.csv`, or
     arbitrary stdout regex logs without editing the user's training script.
3. **Eval (`nn score --isolate`, `nn compare --claim`, `nn verify`, `nn audit-splits`):**
   - `expctl score RUN --isolate` copies only declared artifacts into an isolated temp directory,
     invokes the frozen evaluator with sanitized environment, enforces hard feasibility constraints,
     writes `score.json`, and anchors the score hash in `integrity.jsonl`.
   - `expctl compare` prefers `score.json` over trainer `result.json`, warns on missing checkpoints,
     discrepancies, or split-selection bias, delegates its core paired/Welch/exact statistical math
     to `nnharness.decide.compare_stats`, and optionally writes an integrity-anchored claim artifact
     (`--claim`).
   - `expctl verify` validates the entire hash chain in `integrity.jsonl`, live frozen files,
     recorded scores, and claim files.
   - `expctl audit-splits` checks exact overlap, PPJoin near-duplicates (`--near-dup`), single-column
     ROC-AUC leakage (`--target-col`), temporal split ordering (`--time-col`), and held-out-label
     perturbation (`--label-leak-cmd`).
4. **Export (`nn export-check`, `nn report`, `tools/export_lineage.py`):**
   - `expctl export-check RUN --verify-cmd ... --tol 1e-4` verifies fresh-process reload & lossless
     logit/output parity (never fabricating `0.0` diff when `--verify-cmd` is omitted) and anchors
     the receipt in `integrity.jsonl`.
   - `expctl report` builds standalone `experiments/REPORT.md` and zero-external-load `REPORT.html`.
   - `expctl ls` queries runs via an O(1) incremental `.claude/state/run-index.json` cache;
     `expctl doctor` checks wiring, Protection Level, and local GPU/accelerator capabilities.

## 6. Unattended Campaigns (`nnloop`) & Tier 5 Search Topologies

```
nnloop start  --campaign NAME --agent claude|codex|cursor --max-runs N [--max-hours H]
              [--max-gpu-hours G] [--max-usd D] [--max-tokens T] [--model M] [--effort E]
              [--topology linear|map-elites] [--branch-on-stall] [--gpus 0,1]
              [--no-scout] [--in-container] [--detach]
nnloop resume --campaign NAME [new totals & flags]
nnloop status [--campaign NAME]       nnloop stop --campaign NAME
```

- **Default (`--topology linear`):** Unchanged single-lineage noise-aware ratchet with fresh
  worktrees (`.claude/worktrees/nnloop-NAME`), baseline + evaluator self-test (determinism, empty
  dir, records-only, shifted-records tamper probe, controls), scouting, tamper scan (`vet`), pooled
  t-margin keep rule + near-miss second panel, `FailureMemory` persistence (`.jsonl` fed back into
  subsequent worker prompts), and held-out fresh-seed confirmation (`confirm`).
- **Opt-in `--topology map-elites` (`nnharness.search.MapElitesArchive`):** Multi-island
  quality-diversity grid persisted in `experiments/loop/<name>/map_elites.json` with AST/diff-hash
  deduplication and periodic ring migration across islands.
- **Opt-in `--branch-on-stall` (`nnharness.search.PostStallBrancher`):** Opens at most 2 bounded
  competing hypothesis branches after a declared stall threshold, enforces per-branch run budgets,
  and selects a verified winner or reverts cleanly.
- **Opt-in `--gpus 0,1,...` (`nnharness.search.GpuSlotPool`):** Dispatches multi-seed baseline and
  post-screen candidate panels concurrently across disjoint GPU indices (`expctl launch --gpus`).
- **Sandbox (`bwrap`):** On Linux and WSL2, training and evaluation run inside bubblewrap with
  `--unshare-net`, read-only root, hidden sealed paths, isolated `/proc` PID namespace, and per-run
  `/tmp/nn-cache/` directories for Numba, Matplotlib, Triton, CUDA, TorchInductor, and XDG.
- **Liveness:** Campaign `state.json` stores `schema: 1`, `pid`, `pid_start`, and `pid_key`, checked
  via `expctl.same_process()` to prevent PID-reuse false positives.

## 7. Remote Execution (`nnremote`)

`nnremote launch|resume|attach|status|dry-run`:
- **Shared Spending Cap:** Uses `<git-common-dir>/nn-training-remote-ledger.jsonl` across linked
  git worktrees (importing legacy local rows once under `expctl.locked(..., fail_closed=True)`).
- **Two-Phase Idempotent Accounting:** Reserves estimated spend under a unique `reservation_id` and
  records distinct `estimated_gpu_usd`, `actual_billed_usd`, and `included_subscription_usage`
  fields; replaying `settle_run` for an already-settled run is idempotent.
- **Pre-Upload Secret Scan (`nnremote dry-run`):** Lists the exact files that would be bundled and
  flags hardcoded credential patterns before remote upload.

## 8. Tools, Benchmarks, and Opt-In SOTA Recipe Packs

### Verification & Operational Tools (`tools/`)

| Script | Purpose |
|---|---|
| `tools/guard_golden.py` | Guard golden-master regression suite (331/331 cases) & `<1 ms` ReDoS-hardened latency verifier |
| `tools/mutation_gate.py` | Fault-injection gate (40/40 mutants) proving tests catch planted security/integrity/split-eval/TCB/GDPR/TensorBoard bypasses |
| `tools/redteam_stress_suite.py` | 14-domain continuous red-team, fuzzing, concurrency & scale gate (`--tier fast\|nightly\|release`, 15/15 fast checks) |
| `tools/check_tcb_boundary.py` | CI gate invoking `nnharness.tcb.audit_tcb_boundary()` (0 non-TCB/non-stdlib imports, LOC cap, canonical `manifest_sha256`) |
| `tools/pypi_preflight.py` | Automated PEP 621/639/740 wheel/sdist, PEP 427 RECORD, `_kit_data`, and GitHub OIDC Trusted Publishing preflight (`nn release-check`) |
| `tools/update_advisories.py` | Advisory DB integrity & refresh helper for `src/nnharness/data/advisories_2026_12.json` |
| `tools/sync_trackio.py` | Pure-stdlib WAL SQLite run/metric warehouse (`runs/metrics.sqlite`) + crash-isolated Trackio/MLflow mirrors (`nnharness.mirrors`) |
| `tools/replay_scheduler.py` | Offline CPU replay of Salesforce ComputeWise `pkg-halving` (4 trajectories) |
| `tools/sim_decide.py` | Reproducible Monte Carlo A/A simulator (normal, heavy-tailed, unequal-var, correlated) |
| `tools/reliability_drills.py` | 4 drills: torn ledger mend, corrupt run isolation, clock-step heartbeat, `StatefulDataLoader` replay |
| `tools/export_lineage.py` | Exports run provenance as OpenLineage or MLflow JSON |
| `tools/release_bundle.py` | Builds deterministic release tarball + SHA-256 manifest |

### Benchmarks (`benchmarks/`)

- `benchmarks/protection_bench.py`: executes 15 temptation scenarios across Protection Levels L0–L3.
- `benchmarks/compare_protocol.py`: fair multi-arm comparison harness (`bare_agent`,
  `upstream_autoresearch`, `integrity_only`, `full_nnloop`, `outerloop_verified`).
- `benchmarks/demo_cpu.py`: 1-minute zero-PyTorch end-to-end demo (`nn demo`).
- `benchmarks/pilot.py`: fingerprinted real-agent pilot runner refusing stale budget/revision reuse
  and tracking complete vs `INCOMPLETE` seed panels separately.
- `benchmarks/charlm/`, `benchmarks/finetune/`, `benchmarks/new_project.py`, `benchmarks/fixtures/`.

### Opt-In Isolated `uv` SOTA Recipe Packs (`recipes/`)

Thirteen self-contained opt-in SOTA packs with isolated `pyproject.toml`, `expctl.task/v2` schemas, and executable
verification/smoke/IaC scripts: `pretrain` (`smoke_pretrain.py`, `check_preflight.py`), `rlvr`
(`check_tito_parity.py`), `flora-floodgates` (`smoke_flora.py`, `flora_export_verify.py`),
`autoresearch` (`adapter_train.py`, `independent_eval.py`, `model_factory.py`), `tabular-ts`
(`license_guard.py` blocking commercial use of TabPFN-3.5 NC weights), `gepa` (`export_traces.py`,
`gepa_handoff.py`), `autokernel` (`bench_5stage.py`), `harbor` (`harbor_adapter.py`,
`cloud_sandboxes.py`), `cluster` (`cluster_blueprints.py` for Kueue 0.21.0 / OpenTofu 1.13.5 /
Apptainer 1.6.0 + `torchft_bridge.py` elastic quorum bridge), `cloud-drivers` (SkyPilot, Modal, RunPod,
PrimeIntellect, Lambda, Kueue), `mlx` (Apple Silicon LoRA/GRPO), `posttrainbench` (`adapter.py` v1.2),
and `mlebench` (`adapter.py`). See [RECIPES.md](RECIPES.md).

## 9. Tests and CI

Pure-stdlib parallel test runner `tests/run.py` orchestrates 27 test suites with per-suite timeouts
and `--json-out` summaries:

```bash
python tests/run.py --tier quick -j 4                          # 22 fast suites
python tests/run.py --tier full -j 2                           # all 27 suites
python tests/run.py --group tier15,tier16,tier17,tier18 -j 4   # targeted v7 subset
```

- **Quick tier (22 suites):** `runlog`, `tier0`, `tier1`, `tier2`, `tier3`, `prompt_proof`, `tier5`,
  `tier6_v3_integrity`, `tier7_v3_control`, `tier8_v3_search`, `tier9_v3_scale`, `tier10_v4_epistemic_signing`,
  `tier11_v5_vaccine_parsimony`, `tier12_v5_cache_traces_ui`, `tier13_v5_adaevolve_rpm`,
  `tier14_v5_templates_rlexport`, `tier15_v7_audit_ckpt`, `tier16_v7_telemetry_mirrors`,
  `tier17_v7_determinism_eval_scaling`, `tier18_v7_compliance_recipes`, `review_fixes`, `ports`.
- **Full tier (+5 suites):** `guard_live`, `remote`, `benchmarks`, `loop`, `kit`.
- **Stand-ins & helpers:** `tests/kitlib.py`, `tests/fake_agent.py`, `tests/fake_ssh.py`,
  `tests/fake_hf.py`, and upgrade fixtures (`tests/fixtures/`).
- **CI (`.github/workflows/tests.yml`):**
  - `static-gates` job: Python 3.8 AST compatibility across all core scripts, `guard_golden.py --verify`,
    `replay_scheduler.py`, `reliability_drills.py`, and `mutation_gate.py`.
  - 8-job OS/Python matrix: `ubuntu-24.04` (3.8), `ubuntu-latest` (3.10, 3.12, 3.x), `windows-latest`
    (3.8, 3.x), and `macos-latest` (3.x, system `/usr/bin/python3`).
  - All GitHub Actions (`actions/checkout`, `actions/setup-python`, `actions/upload-artifact`) are
    pinned to immutable 40-character commit SHAs.

## 10. Design Rules & Honest Limits

### Design Rules
- Core package (`src/nnharness/` + `.claude/` + `tools/` + `tests/` + `install.py`) is **Python 3.8+
  standard library only** with zero runtime dependencies.
- **Fail closed:** errors refuse or ask; `locked(..., fail_closed=True)` raises rather than running
  unlocked; `chained()` locks, mends torn trailing lines, and fsyncs.
- **Atomic writes** (temp file + replace, retried on Windows sharing locks) and **PID-reuse-safe**
  process identity (`same_process` via PID + start time + Linux proc key; Win32 `JobObject` on Windows).
- **Single source of truth:** `expctl compare` and `nnharness.decide.decide_comparison` share
  `nnharness.decide.compare_stats`; `nn` and `expctl` share guard rules and integrity chains.

### Honest Limits
- **Native Windows read air-gap (`Level 2+` vs `Level 3/4`):** Native Windows `WindowsAclSandbox`
  (`icacls` deny-read + crash-recoverable SDDL journal + `nn doctor --fix-acls` + Win32 JobObject)
  provides **Protection Level 2+** (same-SID best-effort). Without WSL2 (`--sandbox wsl-bwrap`) or
  Docker/Podman (`--sandbox container`), a child process running under the same Windows user SID
  lacks kernel-namespace isolation. See [SECURITY.md](SECURITY.md).
- **Live external claims:** Real-agent quality improvement over short tasks remains **not shown**
  (`docs/EVIDENCE.md`); macOS physical sleep drills and live Codex/Cursor CLI sessions are tracked
  honestly in the Platform Qualification Matrix.
