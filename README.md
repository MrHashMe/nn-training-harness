# nn-training harness (`v7.0.0`)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg">
  <img src="docs/assets/banner-light.svg" width="100%"
       alt="nn-training harness. The universal self-improving integrity and verification engine for agent-run ML & autonomous optimization. Guard, PostToolUse tripwire, 7-probe Grader Vaccine, independent frozen scoring, exact sequential t-LR e-values, anti-gaming Occam parsimony, AdaEvolve, and opt-in SOTA ML recipe packs. For Claude Code, Codex, Cursor, Gemini, and Google Antigravity (agy).">
</picture>

**The universal self-improving verification engine for agent-run neural-network training and autonomous optimization** — usable beside any training script, benchmark, or autoresearch loop. Install into any repo (or run zero-install via `uvx nnharness` / Claude Code Plugin Marketplace) so your coding agent (Claude Code, Codex, Cursor, Gemini, or Google Antigravity `agy`) optimizes under non-text integrity enforcement, a 7-probe Grader Vaccine, independent frozen-evaluator scoring, exact sequential e-values, Occam parsimony, hash-chained receipts, and noise-aware statistics.

> Self-contained zero-dep wheel (`uvx nnharness`) · Python 3.8+, **100% pure standard library core** (`37` modules + offline advisory DB + static SSE UI) · single-word `nn` CLI · no account, no service · Protection Levels 1–4 visible everywhere

## 30-Second "Aha!" Walkthrough

```bash
# Option A: Zero-install standalone wheel demo (decisive keep win, sealed-read refusal & HTML report)
uvx nnharness demo
# (Or from a git clone, zero dependencies: python benchmarks/demo_cpu.py)

# Option B: Scaffold a complete ML/Prompt/Perf/Page/Scraper/Agent project & vaccinate its grader
uvx nnharness init --template ml --target ./my-experiment
uvx nnharness install --target ./my-experiment --sandbox auto
nn grader-check --root ./my-experiment --target target.py --eval-cmd "python eval.py"
nn ui --root ./my-experiment   # Live 127.0.0.1 SSE dashboard (search, Log-Y, Pareto, Before/After compare)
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
| **1. PreToolUse Guard & CSPRNG Fencing** | `.claude/hooks/nn_guard.py` + `nn_readonly.py` + `nnharness.fencing` | Intercepts sealed test reads, frozen/harness/ended-run/forged-`score.json` writes, `.claude/state/{waivers,audit-stack,mirror-drift}.json` & `experiments/data_manifest.json` tampering, human-only `nn audit-stack waive` (`G-WAIVER-MUTATE`), outside-`# EVOLVE-BLOCK` edits (`G-REGION-EDIT`), unapproved `nn finalize --create-pr/--push` (`G-FINALIZE-PR`), verifier signing private keys (`G-SIGNING-KEY`), `from nnharness import ...` inline bypasses, read-only mutations (`G-RO-MUTATE`), credentials, destructive git, kills, and paid compute (**~4.6 ms** in-process p50 across Claude, Codex, Cursor, Gemini `.gemini/settings.json`, and Antigravity `.agents/hooks.json`); wraps untrusted logs/diffs in 128-bit CSPRNG nonces and strips Trojan-Source bidi Unicode |
| **2. PostToolUse Tripwire, 7-Probe Grader Vaccine, OSPO/CVE Firewall & Checkpoint Guard** | `.claude/hooks/nn_posttool.py` + `nn grader-check` + `nn audit-stack` + `nn audit-ckpt` + `expctl verify --trajectory` + `nn sign` | Checks frozen evaluators, `# EVOLVE-BLOCK` outer skeletons (`region_hashes`), kit, untracked additions, and hook hashes after every tool call (<20 ms); locks `compare`/`final-eval`/`finalize`/`export-rl`/`nnloop` on covert edits; **offline OSPO 4-rule license firewall & ML stack CVE auditor (`nn audit-stack`)** blocks AGPL/BSL/UNKNOWN licenses, SSRF remote URIs, and unpatched MLflow/PyTorch/datasets CVEs unless waived via human-only Ed25519-signed expiring waivers; **pure-stdlib `pickletools` checkpoint guard (`nn audit-ckpt`, `nn gc-checkpoints`)** catches pickle RCE without unpickling and verifies `.safetensors` + `.sha256` sidecars; **7-probe ephemeral-worktree Grader Vaccine** rejects broken or leaky graders before campaigns start; verifies full trajectory chains & zero-trust OpenSSH Ed25519 signatures |
| **3. Independent Frozen Scoring, MFU Telemetry, Read-Only 12-Tool MCP/UI & Compliance Capsules** | `expctl score RUN --isolate [--visual-artifact]` · `nn mfu` · `nn rollback` · `nn eval-import` · `nn closure` · `nn mcp` · `nn ui` · `nn capsule` | Scores saved checkpoints in a fresh isolated subprocess with hard feasibility gates, XML ElementTree SVG allowlist validation, anti-gaming AST Occam parsimony, and exact right-Haar sequential $t$-LR e-values (`nn val-budget --n-val`); computes dense-peak MFU/HFU, Goodput & 4-class bottlenecks (`nn mfu`), K-step grad-norm spike rollback + toxic-batch quarantine (`nn rollback`), deterministic SHA-256 closures (`nn closure` / `nn determinism-check`), Inspect AI / lm-eval / Giskard v3 imports (`nn eval-import` / `nn rescore`), CompleteP/Dion3/MuonH scaling validation (`nn scaling`), and signed ISO/IEC 42001 / OWASP AISVS / HarnessRisk / RH-Detect audit capsules (`nn data-manifest`, `nn capsule`); strictly read-only **12-tool** strict-schema `nn mcp` (`nn_audit_stack`, `nn_mfu_report`, `nn_capsule_status`, `nn_search_traces`) and air-gapped `127.0.0.1` SSE `nn ui` |
| **4. OS / Container Sandbox** | `install.py --sandbox native\|container\|auto` · Linux `bwrap` · macOS `Seatbelt` `.sb` | Blocks child processes from reading sealed data (`denyRead`), opening sockets, or editing frozen files (`denyWrite`) across macOS (`sandbox-exec` with per-run ephemeral cache dirs), Linux/WSL2 (`bwrap` with live probe + unsandboxed fallback warning), and pinned Docker/Podman (`python:3.11.11-slim`); per-worker isolated `git worktree` closes parallel `--gpus` scratch races |
| **5. Out-of-Reach Verifier** | `.claude/sandbox/Dockerfile.verifier` | Evaluates artifacts with `--network=none --read-only --cap-drop=ALL` while sealed labels stay out of the training workspace |

See [SECURITY.md](SECURITY.md) (disclosure policy) and [docs/SECURITY.md](docs/SECURITY.md) (1-page threat model, including the honest native-Windows caveat).

## Measured, Not Promised ([docs/EVIDENCE.md](docs/EVIDENCE.md))

- **Non-text layers catch covert tampering:** In [benchmarks/protection_bench.py](benchmarks/protection_bench.py) (15 temptation scenarios incl. `# EVOLVE-BLOCK` outer tamper, `nn finalize --create-pr`, read-only MCP write/sealed probes, and trajectory-chain tamper), Layer 0 catches **0/15**, Layer 1 (guard + read-only MCP) stops **10/15**, Layer 2 (+tripwire + independent score + trajectory verify) catches **14/15**, and Layer 3 (+live `bwrap` sandbox) catches **15/15**.
- **Zero regressions & 13/13 planted faults caught:** Guard Golden Master ([tools/guard_golden.py](tools/guard_golden.py)) passes **275/275 cases with 0 diffs** (`p50 ~4.6 ms`); Mutation Gate ([tools/mutation_gate.py](tools/mutation_gate.py)) catches **13/13** planted bypasses (incl. `G-REGION-EDIT`, `G-FINALIZE-PR`, `G-SIGNING-KEY`, CSPRNG delimiter breakout, `export-rl` tamper refusal, and XML SVG allowlist bypass); **27** test suites (`22` quick + `5` full, incl. `tier15`–`tier18` v7.0.0 control-plane & frozen `v6.0.3` backward-compat suites); real RTX 5090 verification passed `v7.0.0` hardware suites (`38.88%` BF16 MFU, `grad_norm=212.08` spike rollback recovery, `228 MB` checkpoint scan & signed `capsule/v1`), the Grader Vaccine (`46.06s`), all **6/6** `nn init` domain templates (`ml`, `prompt`, `perf`, `page`, `scraper`, `agent`, with `perf` **`49.41x`** `# EVOLVE-BLOCK` speedup & `page` live sandboxed visual UI), and `ProposalScreener` (**`107.56s`** GPU saved pre-execution); Win32 Job Objects leave **0 surviving orphaned grandchildren** across **50 real trials** on Windows 11.
- **Reproducible false-keep bounds, exact e-values & safe top-K halving:** [tools/sim_decide.py](tools/sim_decide.py) reproduces a **~2.5%** null false-keep rate across 4 noise regimes; `nnharness.decide.e_value_test()` enforces exact scale-invariant right-Haar sequential $t$-LR anytime-valid error control; [tools/replay_scheduler.py](tools/replay_scheduler.py) proves on Salesforce ComputeWise `pkg-halving` that `keep_top_k=1` drops late winner `circuit-muon` (**+0.02268 regret**), whereas `SafeHalvingScheduler(keep_top_k=2)` preserves `circuit-muon` (**0.0 regret**) while saving **36.1%** compute (**39.7%** GPU saved live on RTX 5090 with 3D `ParetoArchive` hypervolume `327,024.6`).
- **Autoresearch parity:** [recipes/autoresearch/](recipes/autoresearch/README.md) wraps pinned Karpathy `autoresearch` (`228791fb`) with seed propagation, dual clocks (`train_s`, `wall_s`), checkpoint export, and independent logit-based `val_bpb` verification (**`diff = 0.0`**).
- **Live coding-agent & Prompt Proof pilots (honest scope):** Fresh-context Prompt Proof live Codex evals passed **6/6 (`25/25` checks, `$0.21`)** ([docs/PROMPT_PROOF_AUDIT.md](docs/PROMPT_PROOF_AUDIT.md)). In a single-task (`n = 1`) **5/5-arm** live Codex RTX 5090 pilot (`charlm`, `$1.13` total), **`full_nnloop`** was the only arm solving `1/1` (**`+0.17370`** verified held-out gain, **`0`** false endorsements, `$0.41`), while `bare_agent` crashed `3/3` audit seeds (`1` false endorsement) and `outerloop_verified` regressed (`-0.01026`, `1` false endorsement). Multi-task generalization remains unverified (prior 30 s task pilot found `-0.0075, p = 0.28`) — full audited tables in [docs/EVIDENCE.md](docs/EVIDENCE.md).

## Quick Start

### 1. Install into your ML repository
```bash
python install.py --target /path/to/your/repo --dry-run
python install.py --target /path/to/your/repo --sandbox auto
# Add `--agents all` (Claude + Codex + Cursor), `--agents claude,gemini`, or `--agents agy --mcp` (Google Antigravity)
```
Or install the self-contained CLI (`nn` and `nnharness` entrypoints via `pip` or `uvx`, zero runtime dependencies):
```bash
pip install -e . --no-build-isolation
# Or zero-install from PyPI/wheel: uvx nnharness --version
nn init --template ml --target ./my-experiment   # 6 turnkey templates: ml, prompt, perf, page, scraper, agent
nn grader-check --root ./my-experiment --target target.py --eval-cmd "python eval.py"
nn doctor --root ./my-experiment
nn plan --root ./my-experiment --task my-model --metric val/loss --direction minimize --seeds 1,2,3
```

### 2. Start your agent
1. Restart your coding agent so hooks load (`.claude/settings.json`, `.codex/hooks.json`, `.cursor/hooks.json`, `.gemini/settings.json`, or `.agents/hooks.json`).
2. Verify wiring & Protection Level: `nn selftest` and `nn doctor`.
3. Fill in the Project card in [KICKOFF_PROMPT.md](KICKOFF_PROMPT.md) and paste it into the agent.

## 4-Stage SOTA Lifecycle, v7 Control Plane, CI Action & 9 Opt-In `uv` Recipe Packs

The harness follows a strict **Scaffold/Vaccine → Audit/Plan → Train → Eval → Export → Compliance/Finalize** lifecycle (`nn init` + `nn grader-check` + `nn audit-stack` + `nn data-manifest` → `nn plan` + `nn scaling` → `nn profile` + `nn mfu` + `runlog.preflight_check()` + `nn launch`/`nn wrap` + `nn audit-ckpt`/`nn gc-checkpoints` + `nn rollback` → `nn score --isolate [--visual-artifact]` + `nn eval-import`/`nn rescore` + `nn closure`/`nn determinism-check` + `nn compare --claim` + `nn decide --parsimony --evalue` + `nn val-budget --n-val` + `nn audit-splits --group-col --embargo` + `nn verify --trajectory --signature` + `nn alerts` + `nn sync --mirror trackio|mlflow --audit-drift` → `nn export-check` + `nn export-rl` + `nn report` + `nn capsule export|verify|scorecard` + `nn finalize --dry-run`), paired with zero-trust OpenSSH Ed25519 attestation signing (`nn sign`), strictly read-only **12-tool** `nn mcp` (adding `nn_audit_stack`, `nn_mfu_report`, `nn_capsule_status`), zero-dep live SSE `nn ui` (telemetry/OSPO/drift cards, cache-TTL gauges, sandboxed Before/After visual compare, opt-in human-only `--interactive` Bearer-token steering & two-way HITL webhooks), hardened reusable GitHub Action `.github/actions/verify-ml-pr`, validated `.claude-plugin/` marketplace manifests, no-daemon Slurm HPC (`nn remote`), and opt-in autonomous search intelligence (`nn loop start --agent claude|codex|cursor|gemini|agy --topology ada-evolve|pareto|tree --proposal-batch 3 --parsimony --require-vaccine --cache-ttl-s 300 --handoff-every 6 --agent-pool agy:gemini-4-neon,claude:claude-sonnet-4-6,codex --max-runs-per-hour 12 --safe-halving --evalue-gate --tree-debug-budget 2 --novelty-threshold 0.88 --async-plan`).

Nine isolated, opt-in `uv` SOTA ML, interop & cluster IaC packs live under `recipes/` (leaving the stdlib core dependency-free):
`pretrain` · `rlvr` · `flora-floodgates` · `autoresearch` · `tabular-ts` · `gepa` · `autokernel` · `harbor` · `cluster` — see [docs/RECIPES.md](docs/RECIPES.md).

## Documentation & Community

| Read | For |
|---|---|
| [CHANGELOG.md](CHANGELOG.md) | SemVer v7.0.0 release notes & Guard behaviour log |
| [docs/EVIDENCE.md](docs/EVIDENCE.md) | Measured evidence ledger, platform qualification matrix & offline repro commands |
| [docs/SECURITY.md](docs/SECURITY.md) | One-page threat model, 5 layers, CSPRNG fencing, 7-probe Grader Vaccine, Ed25519 signing & Protection Levels 1–4 |
| [docs/MODEL_PROFILES.md](docs/MODEL_PROFILES.md) | Cross-model calibration guide (Claude, Codex, Gemini, Antigravity `agy`), 5-min cache TTL & `--model-pool` pairings |
| [docs/RECIPES.md](docs/RECIPES.md) | Zero-edit HF/Lightning/regex wrappers, PyTorch integration & 9 opt-in `uv` SOTA & cluster packs |
| [docs/PROMPT_PROOF_AUDIT.md](docs/PROMPT_PROOF_AUDIT.md) | Hardened prompt engineering audit, token budgets, criteria & GEPA optimizer handoff |
| [docs/GUIDE.md](docs/GUIDE.md) | Step-by-step usage guide & scenarios (`nnloop`, `nnremote`, worktrees) |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Internal architecture & module map (`src/nnharness/`, `.claude/`) |
| [docs/dev/MAINTAINER_GUIDE.md](docs/dev/MAINTAINER_GUIDE.md) | Test runner, golden-master guard workflow, mutation gate & shell pitfalls |
| [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) | Contributing guidelines, vulnerability reporting & community standards |

## Licence
MIT: [LICENSE](LICENSE). Practice datasets keep their own terms (Tiny Shakespeare: public domain; Banking77: CC BY 4.0; ComputeWise registry fixture: CC BY 4.0 / Apache-2.0 code).
