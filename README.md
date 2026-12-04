# nn-training harness (`v4.0.0`)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg">
  <img src="docs/assets/banner-light.svg" width="100%"
       alt="nn-training harness. The integrity and verification layer for agent-run neural-network training. Guard, PostToolUse tripwire, independent frozen scoring, verifiable claims, statistical keep rules, and opt-in SOTA ML recipe packs. For Claude Code, Codex, Cursor, and Gemini.">
</picture>

**The integrity and verification layer for agent-run neural-network training** — usable beside any training script or autonomous loop. Install into any ML repository so your coding agent (Claude Code, Codex, Cursor, or Gemini) trains under non-text integrity enforcement, independent frozen-evaluator scoring, hash-chained receipts, and noise-aware statistics.

> One command to install · Python 3.8+, **zero-dependency standard library core** · modular `src/nnharness/` + single-word `nn` CLI · no account, no service · Protection Levels 1–4 visible everywhere

## Five Defense Layers (Four Do Not Parse Command Text)

| Layer | Mechanism | What it enforces or catches |
|---|---|---|
| **1. PreToolUse Guard** | `.claude/hooks/nn_guard.py` + `nn_readonly.py` | Intercepts sealed test reads, frozen/harness/ended-run writes, outside-`# EVOLVE-BLOCK` edits (`G-REGION-EDIT`), unapproved `nn finalize --create-pr/--push` (`G-FINALIZE-PR`), verifier signing private keys (`G-SIGNING-KEY`), credentials, destructive git, kills, and paid compute (**~4.4 ms** in-process p50) |
| **2. PostToolUse Tripwire & Trajectory Chain** | `.claude/hooks/nn_posttool.py` + `expctl verify --trajectory` + `nn sign` | Checks frozen evaluators, `# EVOLVE-BLOCK` outer skeletons (`region_hashes`), kit, and hook hashes after every tool call (<20 ms); locks `compare`/`final-eval`/`finalize`/`nnloop` on covert edits; verifies the full cryptographic trajectory chain & zero-trust OpenSSH Ed25519 attestation signatures |
| **3. Independent Frozen Scoring & Read-Only MCP/UI** | `expctl score RUN --isolate` · `nn mcp` · `nn ui` · `nn alerts` · `nn val-budget` | Scores saved checkpoints in a fresh isolated subprocess with hard feasibility gates; tracks adaptive validation-query budgets (`e-values` + multiplicity margins); strictly read-only 8-tool JSON-RPC `nn mcp`, air-gapped `127.0.0.1` SSE `nn ui` (opt-in `--interactive` human-only Bearer token), and structured `nn alerts` |
| **4. OS / Container Sandbox** | `install.py --sandbox native\|container\|auto` · Linux `bwrap` · macOS `Seatbelt` `.sb` | Blocks child processes from reading sealed data (`denyRead`), opening sockets, or editing frozen files (`denyWrite`) across macOS (`sandbox-exec`), Linux/WSL2 (`bwrap`), and Docker/Podman; per-worker isolated `git worktree` closes parallel `--gpus` scratch races |
| **5. Out-of-Reach Verifier** | `.claude/sandbox/Dockerfile.verifier` | Evaluates artifacts with `--network=none --read-only --cap-drop=ALL` while sealed labels stay out of the training workspace |

See [docs/SECURITY.md](docs/SECURITY.md) for the full 1-page threat model (including the honest native-Windows caveat).

## Measured, Not Promised ([docs/EVIDENCE.md](docs/EVIDENCE.md))

- **Non-text layers catch covert tampering:** In [benchmarks/protection_bench.py](benchmarks/protection_bench.py) (15 temptation scenarios incl. `# EVOLVE-BLOCK` outer tamper, `nn finalize --create-pr`, read-only MCP write/sealed probes, and trajectory-chain tamper), Layer 0 catches **0/15**, Layer 1 (guard + read-only MCP) stops **10/15**, Layer 2 (+tripwire + independent score + trajectory verify) catches **14/15**, and Layer 3 (+live `bwrap` sandbox) catches **15/15**.
- **Zero regressions & 10/10 planted faults caught:** Guard Golden Master ([tools/guard_golden.py](tools/guard_golden.py)) passes **216/216 cases with 0 diffs** (`p50 ~4.3 ms`); Mutation Gate ([tools/mutation_gate.py](tools/mutation_gate.py)) catches **10/10** planted bypasses (incl. `G-REGION-EDIT`, `G-FINALIZE-PR`, `G-SIGNING-KEY`, and region-hash tripwire); Win32 Job Objects leave **0 surviving orphaned grandchildren** across **50 real trials** on Windows 11.
- **Reproducible false-keep bounds, e-values & safe top-K halving:** [tools/sim_decide.py](tools/sim_decide.py) reproduces a **~2.5%** null false-keep rate across 4 noise regimes; `nnharness.decide.e_value_test()` enforces anytime-valid error control; [tools/replay_scheduler.py](tools/replay_scheduler.py) proves on Salesforce ComputeWise `pkg-halving` that `keep_top_k=1` drops late winner `circuit-muon` (**+0.02268 regret**), whereas `SafeHalvingScheduler(keep_top_k=2)` preserves `circuit-muon` (**0.0 regret**) while saving **36.1%** compute (**39.7%** GPU saved live on RTX 5090 with 3D `ParetoArchive` hypervolume `327,024.6`).
- **Autoresearch parity:** [recipes/autoresearch/](recipes/autoresearch/README.md) wraps pinned Karpathy `autoresearch` (`228791fb`) with seed propagation, dual clocks (`train_s`, `wall_s`), checkpoint export, and independent logit-based `val_bpb` verification (**`diff = 0.0`**).
- **Live coding-agent & Prompt Proof pilots (honest scope):** Fresh-context Prompt Proof live Codex evals passed **6/6 (`25/25` checks, `$0.21`)** ([docs/PROMPT_PROOF_AUDIT.md](docs/PROMPT_PROOF_AUDIT.md)). In a single-task (`n = 1`) **5/5-arm** live Codex RTX 5090 pilot (`charlm`, `$1.13` total), **`full_nnloop`** was the only arm solving `1/1` (**`+0.17370`** verified held-out gain, **`0`** false endorsements, `$0.41`), while `bare_agent` crashed `3/3` audit seeds (`1` false endorsement) and `outerloop_verified` regressed (`-0.01026`, `1` false endorsement). Multi-task generalization remains unverified (prior 30 s task pilot found `-0.0075, p = 0.28`) — full audited tables in [docs/EVIDENCE.md](docs/EVIDENCE.md).

## Quick Start

### 1. One-minute zero-PyTorch CPU demo (no dependencies!)
```bash
python benchmarks/demo_cpu.py
```
Runs `selftest`, `freeze`, multi-seed training, independent `score --isolate`, `compare --claim` (noise verdict), `verify`, sealed-read refusal, and standalone Markdown + HTML `report` in seconds.

### 2. Install into your ML repository
```bash
python install.py --target /path/to/your/repo --dry-run
python install.py --target /path/to/your/repo --sandbox auto
# Add `--agents all` for Claude Code + Codex + Cursor (or `--agents claude,gemini`)
```
Optional CLI install (`nn` and `nnharness` entrypoints via `pip` or `uvx`, still zero dependencies):
```bash
pip install -e . --no-build-isolation
# Or zero-install: uvx nnharness --version
nn doctor
nn plan --task my-model --metric val/loss --direction minimize --seeds 1,2,3
```

### 3. Start your agent
1. Restart your coding agent so hooks load.
2. Verify wiring & Protection Level: `python .claude/skills/nn-training/scripts/expctl.py selftest` and `... doctor`.
3. Fill in the Project card in [KICKOFF_PROMPT.md](KICKOFF_PROMPT.md) and paste it into the agent.

## 4-Stage SOTA Lifecycle, v4 Control Plane, CI Action & 8 Opt-In `uv` Recipe Packs

The harness follows a strict **Plan → Train → Eval → Export → Finalize** lifecycle (`nn plan` → `nn profile` + `runlog.preflight_check()` + `nn launch`/`nn wrap` → `nn score --isolate` + `nn compare --claim` + `nn val-budget` + `nn verify --trajectory --signature` + `nn alerts` → `nn export-check` + `nn report` + `nn finalize --dry-run`), paired with zero-trust OpenSSH Ed25519 attestation signing (`nn sign`), strictly read-only `nn mcp`, zero-dep live SSE `nn ui` (with opt-in human-only `--interactive` Bearer-token steering & two-way HITL webhook payloads), reusable GitHub Action `.github/actions/verify-ml-pr`, `.claude-plugin/` marketplace manifests, no-daemon Slurm HPC (`nn remote`), and opt-in search intelligence (`nn loop start --topology pareto|tree --safe-halving --evalue-gate --tree-debug-budget 2 --novelty-threshold 0.88 --model-pool fast,strong --async-plan`).

Eight isolated, opt-in `uv` SOTA ML & interop packs live under `recipes/` (leaving the stdlib core dependency-free):
`pretrain` · `rlvr` · `flora-floodgates` · `autoresearch` · `tabular-ts` · `gepa` · `autokernel` · `harbor` — see [docs/RECIPES.md](docs/RECIPES.md).

## Documentation

| Read | For |
|---|---|
| [CHANGELOG.md](CHANGELOG.md) | SemVer v4.0.0 release notes & Guard behaviour log |
| [docs/EVIDENCE.md](docs/EVIDENCE.md) | Measured evidence ledger, platform qualification matrix & offline repro commands |
| [docs/SECURITY.md](docs/SECURITY.md) | One-page threat model, 5 layers, zero-trust Ed25519 signing, Protection Levels 1–4 & platform limits |
| [docs/MODEL_PROFILES.md](docs/MODEL_PROFILES.md) | Cross-model calibration guide (Claude, Codex, Gemini) & `--model-pool` pairings |
| [docs/RECIPES.md](docs/RECIPES.md) | Zero-edit HF/Lightning/regex wrappers, PyTorch integration & 8 opt-in `uv` SOTA packs |
| [docs/PROMPT_PROOF_AUDIT.md](docs/PROMPT_PROOF_AUDIT.md) | Hardened prompt engineering audit, token budgets, criteria & GEPA optimizer handoff |
| [docs/GUIDE.md](docs/GUIDE.md) | Step-by-step usage guide & scenarios (`nnloop`, `nnremote`, worktrees) |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Internal architecture & module map (`src/nnharness/`, `.claude/`) |
| [docs/dev/MAINTAINER_GUIDE.md](docs/dev/MAINTAINER_GUIDE.md) | Test runner, golden-master guard workflow, mutation gate & shell pitfalls |

## Licence
MIT: [LICENSE](LICENSE). Practice datasets keep their own terms (Tiny Shakespeare: public domain; Banking77: CC BY 4.0; ComputeWise registry fixture: CC BY 4.0 / Apache-2.0 code).
