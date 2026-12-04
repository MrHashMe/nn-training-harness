# Changelog

All notable changes to `nn-training-harness` are documented here.
Historical per-round upgrade diaries prior to v2.0.0 are frozen under `docs/upgrade/REPORT.md` and `docs/upgrade/PROGRESS.md`.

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
