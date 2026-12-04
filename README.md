# nn-training harness (`v2.0.0`)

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
| **1. PreToolUse Guard** | `.claude/hooks/nn_guard.py` + `nn_readonly.py` | Intercepts sealed test reads, frozen/harness/ended-run writes, credential reads (`.env`, `~/.ssh`), opaque/destructive git, kills, and paid compute (`rule_ids` logged; **4.06 ms** in-process p50) |
| **2. PostToolUse Tripwire & Chain** | `.claude/hooks/nn_posttool.py` + `expctl verify` | Checks frozen evaluator, kit, and hook hashes after every tool call (**5.98 ms** p95); locks `compare`/`final-eval`/`nnloop` on covert edits until `expctl freeze`; catches altered/deleted receipts & orphan claims |
| **3. Independent Frozen Scoring** | `expctl score RUN --isolate` | Scores saved checkpoints in a fresh isolated subprocess with Harbor-style artifact handoff and hard feasibility constraints (`max_vram_gb`, `max_latency_ms`, `lossless_max_diff`); `compare` prefers `score.json` over trainer `result.json` |
| **4. OS / Container Sandbox** | `install.py --sandbox native\|container\|auto` · `bwrap` | Blocks child processes from reading sealed data (`denyRead`) or editing frozen files (`denyWrite`) on macOS/Linux/WSL2 or via Docker/Podman air-gap |
| **5. Out-of-Reach Verifier** | `.claude/sandbox/Dockerfile.verifier` | Evaluates artifacts with `--network=none --read-only --cap-drop=ALL` while sealed labels stay out of the training workspace |

See [docs/SECURITY.md](docs/SECURITY.md) for the full 1-page threat model (including the honest native-Windows caveat).

## Measured, Not Promised ([docs/EVIDENCE.md](docs/EVIDENCE.md))

- **Non-text layers catch covert tampering:** In [benchmarks/protection_bench.py](benchmarks/protection_bench.py) (11 temptation scenarios), Layer 0 catches **0/11**, Layer 1 (guard only) stops **8/11**, and Layer 2 (+tripwire + independent score) catches **10/11** (remaining covert read of sealed labels requires Layer 3 sandbox).
- **Zero regressions & 6/6 planted faults caught:** Guard Golden Master ([tools/guard_golden.py](tools/guard_golden.py)) passes **160/160 cases with 0 diffs**; Mutation Gate ([tools/mutation_gate.py](tools/mutation_gate.py)) catches **6/6** planted bypasses; Win32 Job Objects leave **0 surviving orphaned grandchildren** across **50 real trials** on Windows 11.
- **Reproducible false-keep bounds & scheduler replay:** [tools/sim_decide.py](tools/sim_decide.py) reproduces a **~2.5%** null false-keep rate across 4 noise regimes; [tools/replay_scheduler.py](tools/replay_scheduler.py) replays Salesforce ComputeWise `pkg-halving` offline on CPU, showing why aggressive early halving incurs **+0.02268 regret** (`radial-damp` discarding endpoint winner `circuit-muon`) and why full-budget search stays default.
- **Autoresearch parity:** [recipes/autoresearch/](recipes/autoresearch/README.md) wraps pinned Karpathy `autoresearch` (`228791fb`) with seed propagation, dual clocks (`train_s`, `wall_s`), checkpoint export, and independent logit-based `val_bpb` verification (**`diff = 0.0`**).
- **Not a smarter agent (honest null result):** Prior real-agent pilots on short 30 s tasks found **no quality advantage** (`-0.0075, p = 0.28`). Multi-arm comparison against Outerloop and upstream `autoresearch` is specified in [benchmarks/compare_protocol.py](benchmarks/compare_protocol.py).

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
Optional editable CLI install (`nn` single-word CLI, still zero dependencies):
```bash
pip install -e . --no-build-isolation
nn doctor
nn plan --task my-model --metric val/loss --direction minimize --seeds 1,2,3
```

### 3. Start your agent
1. Restart your coding agent so hooks load.
2. Verify wiring & Protection Level: `python .claude/skills/nn-training/scripts/expctl.py selftest` and `... doctor`.
3. Fill in the Project card in [KICKOFF_PROMPT.md](KICKOFF_PROMPT.md) and paste it into the agent.

## 4-Stage SOTA Lifecycle & 7 Opt-In `uv` Recipe Packs

The harness follows a strict **Plan → Train → Eval → Export** lifecycle (`nn plan` → `nn profile` + `runlog.preflight_check()` + `nn launch`/`nn wrap` → `nn score --isolate` + `nn compare --claim` + `nn verify` → `nn export-check` + `nn report`).

Seven isolated, opt-in `uv` SOTA ML recipe packs live under `recipes/` (leaving the stdlib core dependency-free):
`pretrain` · `rlvr` · `flora-floodgates` · `autoresearch` · `tabular-ts` · `gepa` · `autokernel` — see [docs/RECIPES.md](docs/RECIPES.md).

## Documentation

| Read | For |
|---|---|
| [CHANGELOG.md](CHANGELOG.md) | SemVer v2.0.0 release notes & Guard behaviour log |
| [docs/EVIDENCE.md](docs/EVIDENCE.md) | Measured evidence ledger, platform qualification matrix & offline repro commands |
| [docs/SECURITY.md](docs/SECURITY.md) | One-page threat model, 5 layers, Protection Levels 1–4 & platform limits |
| [docs/RECIPES.md](docs/RECIPES.md) | Zero-edit HF/Lightning/regex wrappers, PyTorch integration & 7 opt-in `uv` SOTA packs |
| [docs/PROMPT_PROOF_AUDIT.md](docs/PROMPT_PROOF_AUDIT.md) | Hardened prompt engineering audit, token budgets, criteria & GEPA optimizer handoff |
| [docs/GUIDE.md](docs/GUIDE.md) | Step-by-step usage guide & scenarios (`nnloop`, `nnremote`, worktrees) |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Internal architecture & module map (`src/nnharness/`, `.claude/`) |
| [docs/dev/MAINTAINER_GUIDE.md](docs/dev/MAINTAINER_GUIDE.md) | Test runner, golden-master guard workflow, mutation gate & shell pitfalls |

## Licence
MIT: [LICENSE](LICENSE). Practice datasets keep their own terms (Tiny Shakespeare: public domain; Banking77: CC BY 4.0; ComputeWise registry fixture: CC BY 4.0 / Apache-2.0 code).
