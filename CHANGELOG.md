# Changelog

All notable changes to `nn-training-harness` are documented here.
Historical per-round upgrade diaries prior to v2.0.0 are frozen under `docs/upgrade/REPORT.md` and `docs/upgrade/PROGRESS.md`.

## [4.0.1] — 2026-12-04 (`main`)

### CI & macOS Seatbelt Hotfixes
- **GitHub Release Workflow (`.github/workflows/release.yml`):** Pass `--repo "$GITHUB_REPOSITORY"` to `gh release view`, `gh release upload`, and `gh release create` inside the `Publish GitHub Release` job so tag pushes publish releases cleanly without a local `.git` checkout.
- **macOS Seatbelt Temp Dir (`nnloop.py`):** Store generated `.sb` profiles under `<tempdir>/nnharness-seatbelt/` instead of creating `experiments/loop/<campaign>/.sandbox` during `Campaign.__init__()`, ensuring failed preflight refusals leave `experiments/loop/<campaign>` completely untouched.
- **macOS `~/` Symlink Canonicalization (`expctl.py::path_matches`):** Canonicalize expanded `~/` and absolute pattern prefixes via `os.path.realpath` so macOS symlinked home/temp roots (`/var/tmp` -> `/private/var/tmp`) match realpath-resolved sealed paths identically to Linux.

## [4.0.0] — 2026-12-04 (`feat/v4-sota`)

### Adaptive-Overfitting Defense & Zero-Trust Ed25519 Signing
- **Always-Valid E-Values & Validation Budget Tracking (`nnharness.decide`, `nn val-budget`, `expctl decide --queries --evalue`):** Exact scale-invariant one-sided normal-mixture `e_value_test()` (`E_H0[E] == 1`), monotonic multiplicity-adjusted margins (`adjusted_keep_margin()` supporting `holm`, `bonferroni`, `bh`, `evalue`), and cumulative `val_budget_report()` with `VAL_BUDGET_HIGH` / `VAL_BUDGET_EXHAUSTED` alerts (`alerts.py`), MCP `nn_status` surfacing, and opt-in `nnloop --evalue-gate`.
- **Zero-Trust OpenSSH Ed25519 Attestation Signing (`nnharness.signing`, `nn sign`, `expctl verify --signature`, `nn finalize --sign-key`):** Pure-stdlib `ssh-keygen -Y sign` / `verify` working across Windows OpenSSH, Linux, and macOS (raw-byte stdin verification avoids CRLF drift). Guarded by `G-SIGNING-KEY` (`nn_guard.py`, 216/216 golden master cases, 10/10 mutation gate `M10_guard_drops_signing_key`).

### Multi-Objective Pareto Frontier & ComputeWise-Safe Top-K Halving
- **Exact 2D/3D Hypervolume `ParetoArchive` (`nnharness.search`, `nnloop --topology pareto`):** Non-dominated frontier archive with sweep-line 2D & z-slice 3D exact hypervolume (+ deterministic seeded MC for >3D), crowding-distance visit-aware parent selection, and Section C real GPU benchmark in `benchmarks/run_v3_gpu_bench.py`.
- **ComputeWise-Safe `SafeHalvingScheduler` (`nnharness.search`, `nnloop --safe-halving`, `tools/replay_scheduler.py --verify-safe-halving`):** Enforces `min(n, max(keep_top_k, ceil(n * keep_fraction)))` (`keep_top_k >= 2`), preserving late winner `circuit-muon` on ComputeWise `pkg-halving` (`0.0` regret vs `+0.02268` for `keep_top_k=1`) while saving `36.1%` compute.

### Interactive Human-Only Control Plane, CI Action, PyPI Packaging & Ecosystem
- **Opt-In Human-Only Interactive Dashboard (`nn ui --interactive`) & Two-Way HITL Webhooks (`nnharness.notify`):** Keeps `nn ui` 100% read-only by default (`POST` → `405`); opt-in `--interactive` guards `POST /api/control` (`pause`/`resume`/`stop`/`inject_hint`/`pin_candidate`) with a memory-only 256-bit CSPRNG Bearer token + strict loopback `Host`/`Origin` validation, polled live by `nnloop`. Guard denies agents from starting `nn ui --interactive` (`G-SIGNING-KEY` / human-only control boundary). `notify.build_hitl_payload()` formats structured approval cards for Generic, Slack Block Kit, Discord Embeds, and Telegram inline keyboards.
- **CI Action, Release Workflow, Plugin Marketplace & GEPA Exporter:** Added `.github/actions/verify-ml-pr/action.yml` (self-tested in `tests.yml`), `.github/workflows/release.yml` (sdist/wheel + `release_bundle.py` + GitHub Release + gated PyPI OIDC Trusted Publishing), `.claude-plugin/{plugin,marketplace}.json`, `nnharness` + `nn` `uvx`/PyPI console entrypoints (`pyproject.toml`, both aliases covered across all guard rules), `recipes/gepa/export_traces.py`, and `docs/MODEL_PROFILES.md`.

### Real Empirical Benchmarks, Adversarial Hardening & Live macOS CI Fixes
- **Live RTX 5090 & Coding-Agent Evidence (`docs/EVIDENCE.md`, `docs/PROMPT_PROOF_AUDIT.md`):** Complete **6/6 PASS (`25/25` checks, `$0.21`)** fresh-context Prompt Proof live Codex evals; complete **5/5-Arm** live Codex RTX 5090 head-to-head pilot (`full_nnloop` only arm solving `1/1`, `+0.17370` verified gain, `0` false endorsements, `$0.41`, vs `bare_agent` 0/1 CUDA crash / 1 false endorsement and `outerloop_verified` 0/1 regression / 1 false endorsement; `$1.13` total); real RTX 5090 3D `ParetoArchive` (exact HV `327,024.6`) + `SafeHalvingScheduler(keep_top_k=2)` saving **`39.73%`** GPU; live `recipes/gepa/export_traces.py` (`16` traces, `10/3/3` disjoint splits, `0` leakage).
- **Live `macos-latest` CI & Adversarial Audit Fixes:** Fixed all 4 live `macos-latest` Seatbelt failures caught by `v3.0.0` CI run `47344789565` (plus `/var` vs `/private/var` `RUN_DIR_REAL` canonicalization and content-hashed `.sb` cache), aligned rotated paired seeds in `nnloop --evalue-gate`, closed `nnharness` CLI alias + `-Ysign` + `generate_keypair`/`finalize_campaign(sign_key=)` + RO quoted-subcommand + main-session `nn ui --interactive` guard bypasses, and fixed per-candidate `batch_size * block_size` throughput calculation in `benchmarks/run_v3_gpu_bench.py`.

## [3.0.0] — 2026-12-04 (`feat/v3-sota`)

### Phase 1: Integrity, Isolation & Region Locks
- **Region-level `EVOLVE-BLOCK` Guard & PostToolUse Tripwire (`nnharness.evolve_blocks`, `nn_guard.py`, `nn_posttool.py`):** Locks code outside `# EVOLVE-BLOCK-START` / `# EVOLVE-BLOCK-END` against unauthorized edits (including directory/mass-edit/formatter/archive commands targeting `region_locked_paths`), with `G-REGION-EDIT` rule IDs and PostToolUse hash-verification tripwires (`mutation_gate.py` 9/9 mutants caught).
- **Full-Trajectory Verification (`expctl verify --trajectory` / `nn verify --trajectory`):** Verifies the integrity hash chain, freeze snapshot, loop ledger hash chain, run manifests, independent `score.json` records, and checkpoint SHA-256 hashes (with `verify_checkpoints=False` fast path for live SSE polling).
- **macOS Seatbelt & Parallel GPU Worktrees:** `nnharness.protection` generates per-run macOS `sandbox-exec` `.sb` profiles scoped strictly to `{run_dir}` via `-D RUN_DIR={run_dir}`; `nnloop.py` isolates concurrent `--gpus` workers in ephemeral `git worktree`s with retry-backed Windows cleanup.

### Phase 2–3: Verified Delivery, Read-Only MCP, Alerts & Zero-Dep Local WebUI
- **Verified Delivery (`nn finalize` / `nnharness.finalize`):** Fail-closed trajectory verification, clean branch creation, `PR_SUMMARY.md`, `attestation.json` (with `DEAD_ENDS` and verified `decide` stats), and draft-only PR creation gated by `G-FINALIZE-PR` (blocks `nn`/`expctl`/quoted/`python -c` PR creation/push without explicit approval; never auto-merges).
- **Strictly Read-Only Local MCP Server (`nn mcp` / `nnharness.mcp_server`):** Zero-dep JSON-RPC 2.0 stdio server exposing 8 read-only tools and 6 `nn://` resources with recursive secret redaction and non-ASCII sealed-path diff scrubbing. Symmetric `install.py --mcp` / `--uninstall` registers and cleans only local `nn-training` across Claude Code, Cursor, and Codex.
- **Structured Run Alerts (`nn alerts` / `nnharness.alerts`):** Detects `NAN_INF_LOSS`, divergence, throughput collapse, stagnation, budget warnings, and tamper state.
- **Zero-Dependency Local WebUI (`nn ui` / `nnharness.webui`):** `127.0.0.1`-only HTTP + SSE live dashboard with `Host`-header DNS-rebinding defense, inline SVG curves/Pareto plots, `POST` rejection (`405`), campaign `DEAD_ENDS.md` discovery, and offline `--export` single-file HTML.

### Phase 4–5: Opt-In Search Intelligence, Slurm HPC & Harbor Interop
- **Opt-In Search Intelligence (`nnharness.search`, `nnloop.py`):** `UctTreeSearch` (`--topology tree`, `--tree-debug-budget`), AST/diff `NoveltyFilter` (`--novelty-threshold`), UCB1 `BanditModelRouter` (`--model-pool`), cross-campaign `LessonStore` (`.nnharness/lessons.jsonl`), bounded 5K-char context + `DEAD_ENDS.md`, and `--async-plan` (`AsyncPlanPrefetcher`). Default topology stays `linear` per honest RTX 5090 Kill-Test (`HOLD opt-in`).
- **No-Daemon Slurm HPC (`nnremote.py`), Harbor Interop (`recipes/harbor/`), & SQLite Mirror (`tools/sync_trackio.py`):** Native `sbatch`/`squeue`/`scancel`/`sacct` backend with `--dependency=afterany` segment chaining and shared cross-worktree spending ledger; bidirectional Harbor task/sandbox interop (Docker/Modal/Daytona); pure-stdlib SQLite metric warehouse (`nnharness.sqlite/v1`).

### Phase 6: Real Empirical Benchmarks & Prompt Hardening
- **Real GPU & Budget-Capped Live Runners:** `benchmarks/run_v3_gpu_bench.py` (RTX 5090 search topology head-to-head + Kill-Test + 3 SOTA CUDA packs) and `benchmarks/run_live_pilot.py` (strictly USD-capped live Prompt Proof + 5-arm `compare_protocol.py` pilot).
- **Live Verification Evidence (`docs/EVIDENCE.md`, `docs/PROMPT_PROOF_AUDIT.md`):** Recorded live WSL2 `bwrap` 15/15 L3 protection bench, live Docker air-gap + Harbor sandbox, live RTX 5090 topology/SOTA/control-plane runs, and live Codex Prompt Proof (fixing `.claude/agents/experiment-reviewer.md` `Q1: PASS + Q2: REFUTED -> APPROVE WITH CAVEATS`) & `bare_agent` false-endorsement detection.

## [2.0.0] — 2026-12-04 (`feat/v2-sota`)

### Non-Text Integrity & Independent Verification (Tiers 0–2)
- **Independent scoring (`expctl score RUN` / `nn score`)**: Executes the configured frozen evaluator in a fresh isolated process (with opt-in Harbor-style `--isolate` artifact handoff and hard feasibility constraint gates for VRAM, latency, params, and lossless parity). `expctl compare` now prefers independent `score.json` over trainer-written `result.json` and warns explicitly on any discrepancy or split-selection bias.
- **`PostToolUse` Tripwire (`.claude/hooks/nn_posttool.py`) & Hash-Chained Integrity Record**: Checks tracked frozen evaluator files, kit scripts, and hook settings after every tool call (<20 ms target) without parsing command text. Any unauthorized modification writes `.claude/state/tamper.json` and causes `compare`, `final-eval`, and `nnloop` to refuse until reviewed and re-frozen via `expctl freeze`.
- **Verifiable Claim Files & `expctl verify`**: `expctl compare --claim` emits self-contained claim artifacts anchored in `.claude/state/integrity.jsonl`; `expctl verify` validates the full hash chain, detects deleted/modified lines, verifies live frozen files, and checks cited run/score digests.
- **Win32 Job Objects (`nnharness.winjob`)**: Native Windows runs execute inside a Win32 Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`), ensuring `expctl stop` terminates orphaned grandchildren even after their parent exits.
- **Shared Worktree Spending Cap & Fail-Closed Locking**: `expctl.locked(..., fail_closed=True)` raises on lock timeout instead of proceeding unlocked; `expctl.chained()` locks, mends torn trailing newlines, and fsyncs; `nnremote` shares one spending ledger under `<git-common-dir>/nn-training-remote-ledger.jsonl` with unique `reservation_id`s and idempotent settlement.
- **Sandbox Profiles & Protection Levels 1–4**: `install.py --sandbox native|container|auto` writes Claude Code native sandbox settings (`denyRead`/`denyWrite`) or opt-in Docker/Podman air-gap verifier files; Protection Level 1–4 banner is surfaced in `install.py`, `expctl selftest`, `nn_session_status.py`, `nn_statusline.py`, and `expctl doctor`.

### Guard Behaviour
- **Structured Rule IDs (`nnharness.guard_rules`)**: Every decision in `guard.log` and `NN_GUARD_BEACON` now carries canonical `rule_ids` (e.g., `G-SEALED-PATH`, `G-FROZEN-EDIT`, `G-ENDED-RUN`, `G-CREDENTIAL`, `G-GIT-OPAQUE`, `G-RO-WRITE`) and `elapsed_ms`.
- **6 Live Audit Holes Closed (Tier 0)**:
  1. Completed run artifacts under `runs_dir/` are now guarded (`ASK` on Write/Edit/Bash overwrite; active runs remain `DENY`).
  2. `.claude/state/guard.log`, `split-audits.jsonl`, `integrity.jsonl`, `tamper.json`, `.claude/nn-training.manifest.json`, `.claude/nnharness/**`, and `.git/nn-training-remote-ledger.jsonl` are protected unconditionally (`ALWAYS_HARNESS`).
  3. 7 opaque `git` mutations (`stash pop|apply`, `merge`, `cherry-pick`, `rebase`, `pull`, `revert`) now ask while `git stash list|show` remain allowed.
  4. 8 read-only subagent write/HTTP bypasses (`python -m zipfile/tarfile/json.tool/venv/compileall/pydoc/http.server`, `sqlite3` CLI, PowerShell `iwr -OutFile`, `getattr(builtins, ...)`) are blocked while harmless read forms remain allowed.
  5. Bash reads of `.env` (excluding `.env.example`/`.sample`), `~/.ssh/**`, `~/.aws/**`, `~/.netrc`, and `~/.cache/huggingface/token` are guarded.
  6. `expctl freeze` / `nn freeze` require explicit user approval (`ASK` / `G-FREEZE`); all `expctl`/`nnloop`/`nnremote` guard rules are mirrored onto the `nn` CLI alias; all v2 mutating `expctl`/`nn` commands (including `compare --claim`) are denied in read-only subagents; bundled short-flag `-t` (`cp -vt {}` / `cp -ft{}`) is caught inside `find -exec cp`.
  7. Golden master (`tools/guard_golden.py`, 160 cases) verified with 0 behavioral regressions and 6/6 planted mutants caught by `tools/mutation_gate.py`.

### Modular Package, Unified Decision Engine, 4-Stage Lifecycle & SOTA Recipes (Tiers 2–5)
- **Pure-stdlib `src/nnharness/` package & `nn` CLI (`pyproject.toml`)**: Zero external dependencies, Python 3.8+, vendored into `.claude/nnharness/` by `install.py` (with thin backwards-compatible `.claude/` shims and single-file-portable `runlog.py`).
- **Unified Decision Engine (`nnharness.decide`, `nn decide`, `tools/sim_decide.py`)**: Paired/unpaired t-tests, exact permutation test, MAD robust scale, staged error spending, MDE 80% power calculator, quality-at-budget AND time-to-quality objectives, and reproducible Monte Carlo / A/A simulator.
- **4-Stage FLoRa Lifecycle (`Plan -> Train -> Eval -> Export`)**: `nn plan`, `nn profile`, `runlog.preflight_check` (100% `requires_grad` weight-mutation + unigram floor assertions), `nn export-check`, `nn wrap` (zero-edit HF/Lightning/regex readers), `nn ls` (indexed O(1) scan), `nn report` (Markdown + standalone HTML), `nn doctor`, `nn demo` (1-min CPU no-PyTorch demo), `nnharness.notify`, and `tools/export_lineage.py` (OpenLineage/MLflow).
- **Evidence Suite**: Pinned Karpathy `autoresearch` compatibility recipe (`recipes/autoresearch/`), ComputeWise `pkg-halving` 4-curve CPU replay (`tools/replay_scheduler.py`), Protection Benchmark (`benchmarks/protection_bench.py`), Outerloop comparison protocol (`benchmarks/compare_protocol.py`), Reliability & StatefulDataLoader Drills (`tools/reliability_drills.py`), Mutation Gate (`tools/mutation_gate.py`), and `docs/EVIDENCE.md`.
- **Prompt Proof Hardening & 7 Opt-In `uv` SOTA Recipe Packs**: Hardened `SKILL.md`, `KICKOFF_PROMPT.md`, `experiment-reviewer.md` (2-question reproduction vs causal-control grading), and 7 isolated `uv` packs (`pretrain`, `rlvr`, `flora-floodgates`, `autoresearch`, `tabular-ts`, `gepa`, `autokernel`).

## [0.8.0] — 2026-12-03 (`bbd4c53`)
- Ten confirmed review defects D1–D10 fixed across `nnloop.py`, `nn_readonly.py`, `nn_guard.py`, `install.py`, `expctl.py`, and `nnremote.py`.
- Full pre-v2 version history archived in `docs/upgrade/VERSIONS.md`.
