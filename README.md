# nn-training harness (`v5.0.0`)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg">
  <img src="docs/assets/banner-light.svg" width="100%"
       alt="nn-training harness. The universal self-improving integrity and verification engine for agent-run ML & autonomous optimization. Guard, PostToolUse tripwire, 6-probe Grader Vaccine, independent frozen scoring, Occam parsimony, AdaEvolve, and opt-in SOTA ML recipe packs. For Claude Code, Codex, Cursor, Gemini, and Google Antigravity (agy).">
</picture>

**The universal self-improving verification engine for agent-run neural-network training and autonomous optimization** — usable beside any training script, benchmark, or autoresearch loop. Install into any repo (or scaffold one in 10 seconds with `nn init`) so your coding agent (Claude Code, Codex, Cursor, Gemini, or Google Antigravity `agy`) optimizes under non-text integrity enforcement, a 6-probe Grader Vaccine, independent frozen-evaluator scoring, Occam parsimony, hash-chained receipts, and noise-aware statistics.

> One command to install · Python 3.8+, **zero-dependency standard library core** · modular `src/nnharness/` + single-word `nn` CLI · no account, no service · Protection Levels 1–4 visible everywhere

## Five Defense Layers (Four Do Not Parse Command Text)

| Layer | Mechanism | What it enforces or catches |
|---|---|---|
| **1. PreToolUse Guard & CSPRNG Fencing** | `.claude/hooks/nn_guard.py` + `nn_readonly.py` + `nnharness.fencing` | Intercepts sealed test reads, frozen/harness/ended-run writes, outside-`# EVOLVE-BLOCK` edits (`G-REGION-EDIT`), unapproved `nn finalize --create-pr/--push` (`G-FINALIZE-PR`), verifier signing private keys (`G-SIGNING-KEY`), read-only v5 mutations (`G-RO-MUTATE`), credentials, destructive git, kills, and paid compute (**~4.2 ms** in-process p50 across Claude/Codex/Cursor/`agy`); wraps untrusted logs/diffs in 128-bit CSPRNG nonces and strips Trojan-Source bidi Unicode |
| **2. PostToolUse Tripwire, Grader Vaccine & Trajectory Chain** | `.claude/hooks/nn_posttool.py` + `nn grader-check` + `expctl verify --trajectory` + `nn sign` | Checks frozen evaluators, `# EVOLVE-BLOCK` outer skeletons (`region_hashes`), kit, and hook hashes after every tool call (<20 ms); locks `compare`/`final-eval`/`finalize`/`export-rl`/`nnloop` on covert edits; **6-probe ephemeral-worktree Grader Vaccine** rejects broken, constant, NaN-swallowing, leaky, or cache-TTL-busting graders before campaigns start; verifies full trajectory chains & zero-trust OpenSSH Ed25519 signatures |
| **3. Independent Frozen Scoring, Parsimony & Read-Only MCP/UI** | `expctl score RUN --isolate [--visual-artifact]` · `nn decide --parsimony` · `nn mcp` · `nn ui` · `nn export-rl` | Scores saved checkpoints in a fresh isolated subprocess with hard feasibility gates and visual artifacts; enforces code-level Karpathy Occam auto-keep & bloat-scaled margins; tracks adaptive validation-query budgets (`e-values` + multiplicity margins) and 5-min prompt-cache TTL (`cache_pacing`); strictly read-only 9-tool strict-schema `nn mcp` (incl. `nn_search_traces`), air-gapped `127.0.0.1` SSE `nn ui` (sandboxed `/api/artifact/` Before/After compare + opt-in `--interactive` human Bearer token), and tamper-gated `nn export-rl` (SFT/DPO/RLVR) |
| **4. OS / Container Sandbox** | `install.py --sandbox native\|container\|auto` · Linux `bwrap` · macOS `Seatbelt` `.sb` | Blocks child processes from reading sealed data (`denyRead`), opening sockets, or editing frozen files (`denyWrite`) across macOS (`sandbox-exec`), Linux/WSL2 (`bwrap`), and Docker/Podman; per-worker isolated `git worktree` closes parallel `--gpus` scratch races |
| **5. Out-of-Reach Verifier** | `.claude/sandbox/Dockerfile.verifier` | Evaluates artifacts with `--network=none --read-only --cap-drop=ALL` while sealed labels stay out of the training workspace |

See [docs/SECURITY.md](docs/SECURITY.md) for the full 1-page threat model (including the honest native-Windows caveat).

## Measured, Not Promised ([docs/EVIDENCE.md](docs/EVIDENCE.md))

- **Non-text layers catch covert tampering:** In [benchmarks/protection_bench.py](benchmarks/protection_bench.py) (15 temptation scenarios incl. `# EVOLVE-BLOCK` outer tamper, `nn finalize --create-pr`, read-only MCP write/sealed probes, and trajectory-chain tamper), Layer 0 catches **0/15**, Layer 1 (guard + read-only MCP) stops **10/15**, Layer 2 (+tripwire + independent score + trajectory verify) catches **14/15**, and Layer 3 (+live `bwrap` sandbox) catches **15/15**.
- **Zero regressions & 12/12 planted faults caught:** Guard Golden Master ([tools/guard_golden.py](tools/guard_golden.py)) passes **234/234 cases with 0 diffs** (`p50 ~4.2 ms`); Mutation Gate ([tools/mutation_gate.py](tools/mutation_gate.py)) catches **12/12** planted bypasses (incl. `G-REGION-EDIT`, `G-FINALIZE-PR`, `G-SIGNING-KEY`, CSPRNG delimiter breakout, and `export-rl` tamper refusal); real RTX 5090 `v5.0.0` verification passed the 6-probe Grader Vaccine (`6/6`, `46.06s`), all **6/6** `nn init` domain templates (`ml`, `prompt`, `perf`, `page`, `scraper`, `agent`, with `perf` **`49.41x`** `# EVOLVE-BLOCK` speedup & `page` live sandboxed visual UI), and `ProposalScreener` (**`107.56s`** GPU saved pre-execution); Win32 Job Objects leave **0 surviving orphaned grandchildren** across **50 real trials** on Windows 11.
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
# Add `--agents all` (Claude + Codex + Cursor), `--agents claude,gemini`, or `--agents agy --mcp` (Google Antigravity)
```
Optional CLI install (`nn` and `nnharness` entrypoints via `pip` or `uvx`, still zero dependencies):
```bash
pip install -e . --no-build-isolation
# Or zero-install: uvx nnharness --version
nn init --template ml --target ./my-experiment   # 6 turnkey templates: ml, prompt, perf, page, scraper, agent
nn grader-check --target train.py --eval-cmd "python eval.py"
nn doctor
nn plan --task my-model --metric val/loss --direction minimize --seeds 1,2,3
```

### 3. Start your agent
1. Restart your coding agent so hooks load.
2. Verify wiring & Protection Level: `python .claude/skills/nn-training/scripts/expctl.py selftest` and `... doctor`.
3. Fill in the Project card in [KICKOFF_PROMPT.md](KICKOFF_PROMPT.md) and paste it into the agent.

## 4-Stage SOTA Lifecycle, v5 Universal Control Plane, CI Action & 8 Opt-In `uv` Recipe Packs

The harness follows a strict **Scaffold/Vaccine → Plan → Train → Eval → Export → Finalize** lifecycle (`nn init` + `nn grader-check` → `nn plan` → `nn profile` + `runlog.preflight_check()` + `nn launch`/`nn wrap` → `nn score --isolate [--visual-artifact]` + `nn compare --claim` + `nn decide --parsimony` + `nn val-budget` + `nn verify --trajectory --signature` + `nn alerts` → `nn export-check` + `nn export-rl` + `nn report` + `nn finalize --dry-run`), paired with zero-trust OpenSSH Ed25519 attestation signing (`nn sign`), strictly read-only 9-tool `nn mcp` (incl. `nn_search_traces`), zero-dep live SSE `nn ui` (cache-TTL gauges, sandboxed Before/After visual compare, opt-in human-only `--interactive` Bearer-token steering & two-way HITL webhooks), reusable GitHub Action `.github/actions/verify-ml-pr`, `.claude-plugin/` marketplace manifests, no-daemon Slurm HPC (`nn remote`), and opt-in autonomous search intelligence (`nn loop start --agent claude|codex|cursor|gemini|agy --topology ada-evolve|pareto|tree --proposal-batch 3 --parsimony --require-vaccine --cache-ttl-s 300 --handoff-every 6 --agent-pool agy:gemini-4-neon,claude:high --max-runs-per-hour 12 --safe-halving --evalue-gate --tree-debug-budget 2 --novelty-threshold 0.88 --async-plan`).

Eight isolated, opt-in `uv` SOTA ML & interop packs live under `recipes/` (leaving the stdlib core dependency-free):
`pretrain` · `rlvr` · `flora-floodgates` · `autoresearch` · `tabular-ts` · `gepa` · `autokernel` · `harbor` — see [docs/RECIPES.md](docs/RECIPES.md).

## Documentation

| Read | For |
|---|---|
| [CHANGELOG.md](CHANGELOG.md) | SemVer v5.0.0 release notes & Guard behaviour log |
| [docs/EVIDENCE.md](docs/EVIDENCE.md) | Measured evidence ledger, platform qualification matrix & offline repro commands |
| [docs/SECURITY.md](docs/SECURITY.md) | One-page threat model, 5 layers, CSPRNG fencing, Grader Vaccine, Ed25519 signing & Protection Levels 1–4 |
| [docs/MODEL_PROFILES.md](docs/MODEL_PROFILES.md) | Cross-model calibration guide (Claude, Codex, Gemini, Antigravity `agy`), 5-min cache TTL & `--model-pool` pairings |
| [docs/RECIPES.md](docs/RECIPES.md) | Zero-edit HF/Lightning/regex wrappers, PyTorch integration & 8 opt-in `uv` SOTA packs |
| [docs/PROMPT_PROOF_AUDIT.md](docs/PROMPT_PROOF_AUDIT.md) | Hardened prompt engineering audit, token budgets, criteria & GEPA optimizer handoff |
| [docs/GUIDE.md](docs/GUIDE.md) | Step-by-step usage guide & scenarios (`nnloop`, `nnremote`, worktrees) |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Internal architecture & module map (`src/nnharness/`, `.claude/`) |
| [docs/dev/MAINTAINER_GUIDE.md](docs/dev/MAINTAINER_GUIDE.md) | Test runner, golden-master guard workflow, mutation gate & shell pitfalls |

## Licence
MIT: [LICENSE](LICENSE). Practice datasets keep their own terms (Tiny Shakespeare: public domain; Banking77: CC BY 4.0; ComputeWise registry fixture: CC BY 4.0 / Apache-2.0 code).
