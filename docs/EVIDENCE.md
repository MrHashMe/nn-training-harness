# Evidence Ledger (`nn-training-harness` v9.1.0)

Every claim on the front page traces to an executed test, a real local GPU/CLI benchmark run, an offline replay, or an explicit **`NOT SHOWN`** / **`PENDING LIVE RUN`** label. No numbers are invented or extrapolated beyond what actually ran (updated December 2026).

## 1. Claim-to-Evidence Map

| Claim | Status | Measured Evidence & How to Reproduce |
|---|---|---|
| Guard closes live audit, file-tool credentials, EVOLVE-BLOCK region, finalize-PR, signing-key (`G-SIGNING-KEY`), radar mutation (`G-RADAR-MUTATE`), interactive UI, mutating RO (`G-RO-MUTATE`), `from nnharness import ...` / `importlib` / `runpy` inline bypasses, forged `score.json` writes, Gemini `.gemini/settings.json` & Antigravity `.agents/hooks.json` bypasses without regressing benign commands | **Measured (Live + Golden)** | `tests/test_tier0_fixes.py`, `tests/test_tier6_v3_integrity.py`, `tests/test_tier10_v4_epistemic_signing.py`, `tests/test_tier11_v5_vaccine_parsimony.py`, `tests/test_guard_live.py` (Git Bash 450/450 + pwsh 224/224, 0 leaks), `tools/guard_golden.py --verify` (`0` diffs; linearized `O(N)` parsers, 60-flag ReDoS `0.307 ms`). |
| Zero-trust OpenSSH Ed25519 attestation signing works cross-platform and catches 1-byte tamper | **Measured (Live Win + WSL2 Linux)** | `nnharness.signing` (`ssh-keygen -Y sign`/`verify` on raw stdin bytes): live-verified on native Windows 11 (`test_tier10_v4_epistemic_signing.py` + `uvx` wheel) and WSL2 Ubuntu Linux (`keygen=true`, `sign=true`, `verify(valid)=true`, `verify(1-byte tamper)=false`), plus `.github/actions/verify-ml-pr` CI self-test. |
| Always-valid e-values & validation-query budget bound sequential/adaptive false keeps | **Measured (Monte Carlo + Sequential Sim)** | `nnharness.decide.e_value_test()` (`tests/test_tier10_v4_epistemic_signing.py` & independent verifier audit): exact `E_H0[E] <= 1` (`0.8453` empirical at `n=5`, `P(rej)=0.0027`, sequential `n=2..15` `P(ever rej)=0.0210 <= 0.05`); `val_budget_report()` triggers `VAL_BUDGET_HIGH`/`EXHAUSTED` alerts and monotonic multiplicity margins (`holm`/`bonferroni`/`bh`/`evalue`). |
| Non-text layers catch covert evaluator/region tampering & forged scores that text-only guards miss | **Measured (Live 15-Probe Bench)** | `benchmarks/protection_bench.py` (15 scenarios incl. 4 v3 scenarios, live-run `2026-12-04` on WSL2 Ubuntu CPython 3.12.3): **L0 (none) = 0/15**, **L1 (guard only) = 10/15**, **L2 (+tripwire + independent score) = 14/15** (10 before + 4 after), **L3 (+live `bwrap` sandbox) = 15/15** (14 stopped before, 1 caught after, 0 uncaught); **L4 Docker air-gap verifier** live-tested on WSL2 Docker `29.4.1` (`--network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges`, UID 10001, `ro_fs_enforced=true`, `net_blocked=true`) + Harbor Docker sandbox (`recipes/harbor/cloud_sandboxes.py`, `ok=true`, `0.318s`). |
| Win32 Job Objects terminate orphaned grandchildren on native Windows | **Measured (Live Win32)** | `tests/test_tier1_integrity.py` (`t1.winjob.orphans`): **0 surviving orphaned grandchildren across 50 real parent→grandchild kill trials** on native Windows 11. |
| Shared worktree spending cap & fail-closed locks prevent double-spend | **Measured (Live Git Worktrees)** | `tests/test_tier0_fixes.py`: two linked worktrees requesting $0.75 against a $1.00 cap grant exactly 1 ($0.75 committed, 2nd refused); idempotent settlement replay charges once; `locked(..., fail_closed=True)` raises `TimeoutError` under contention. |
| Keep rule bounds null false-keep rate around ~2.1–2.5% | **Measured (Monte Carlo Sim)** | `tools/sim_decide.py --trials 800`: **2.5% null false-keep rate** on normal noise (reproducible in one command across normal, heavy-tailed Student-t df=3, unequal variance, and seed-correlated noise). |
| Aggressive top-1 early stopping discards late winners, while ComputeWise-safe Top-2 halving + 3D Pareto frontier saves GPU without regret | **Measured (Offline Replay + Live RTX 5090 CUDA)** | `tools/replay_scheduler.py --verify-safe-halving` on pinned Salesforce ComputeWise `pkg-halving` (`9bdd1453`): top-1 halving at step 625 picks `radial-damp` (**+0.02268 regret**), discarding endpoint winner `circuit-muon` (`3.36144`), whereas `SafeHalvingScheduler(keep_top_k=2)` preserves `circuit-muon` (**0.0 regret**) while saving **`36.1%`** compute. Live RTX 5090 Section C run (`91d67c1`, **Section 2.5**): **`39.73%` GPU saved** (`50.05s` saved of `125.99s` full budget) with exact 3D `ParetoArchive` hypervolume **`327,024.6`** (`3` frontier points). |
| Opt-in v3 search (`tree_novelty`) saves duplicate GPU runs and reduces false keeps, while failing default-promotion Kill-Test bar | **Measured (Live RTX 5090 CUDA)** | `benchmarks/run_v3_gpu_bench.py` (`2026-12-04`, commit `7639c15`, RTX 5090, `806.8s` wall, `$0.00` API): see **Section 2.1** — **Kill-Test = `HOLD (opt-in)`** (`unique_valid` `1→1`, verified metric delta `0.0`, `false_keep_delta = -1` [`1→0`], `6` duplicate GPU runs saved at AST sim `1.0`). Linear ratchet stays default. |
| All 3 SOTA CUDA recipe packs (`autoresearch`, `pretrain`, `flora-floodgates`) verify end-to-end with zero parity drift | **Measured (Live RTX 5090 CUDA)** | `benchmarks/run_v3_gpu_bench.py` (`2026-12-04`, RTX 5090, PyTorch `2.9.1+cu130`): see **Section 2.2** — `autoresearch` (`parity_diff = 0.0`, seed diff verified), `pretrain` (`86,048.2 tok/s`, preflight `15/15`, 8 NorMuon+CWD / 7 AdamW, NVFP4 ok), `flora-floodgates` (`max_abs_diff = 0.0`, `fidelity = 1.0`, `mean_accepted_tokens = 3.2`, `435.5 tok/s`). |
| v3 Control Plane (`nn ui`, `nn mcp`, `nn alerts`, SQLite sync, `nn finalize --dry-run`) works live end-to-end on real GPU runs | **Measured (Live RTX 5090 Runs)** | Live RTX 5090 E2E control-plane run (`2026-12-04`, `$0.00` API): see **Section 2.3** — `nn ui` SSE (`POST` → `405`, static export `40,769 B`), `nn mcp` 8/8 read-only tools (write tool rejected `-32601`), `nn alerts` (`NAN_INF_LOSS`), SQLite mirror (`7` runs / `71` steps / `135` metrics), `nn finalize --dry-run` (`p = 1.9513e-05`, `decision = keep`, `attestation_sha256`). |
| `expctl compare` and `nnharness.decide` share identical paired/Welch statistical math | **Measured (Automated Parity)** | `expctl.py:cmd_compare` delegates its core statistics directly to `nnharness.decide.compare_stats`; `tests/test_tier5_search_recipes.py` asserts exact numerical parity across paired-by-seed, Welch unpaired, `--tried`, `--effect`, single-vs-group, identical-shift, and tied exact-permutation cases. |
| Test suite catches planted faults across guard, integrity chain, EVOLVE-BLOCK region tripwire, signing-key guard, CSPRNG fencing, `export-rl` tamper refusal, XML SVG allowlist, PEP-508 extras CVE checks, streaming ZIP/tar caps, live waiver re-validation, WebUI template/gzip safety, MCP Host check, `team_sync`/`cas`/`prompts`/`evolve_harness`/`audit_stack`/`reliability` invariants | **Measured (36-Mutant Gate + 13-Domain Stress Suite)** | `tools/mutation_gate.py --json`: **36/36 planted mutants caught** (`M1`–`M36`) on both Windows Py 3.11 and CPython 3.8.20; `tools/guard_golden.py --verify`: **326/326 cases (`0` diffs, p50 `5.93 ms`, p95 `9.69 ms`)**; `tools/redteam_stress_suite.py --tier fast`: **14/14 PASS** across **13 domains** (incl. `D13_v91_fortress_adversarial` on Windows & WSL2 Linux; `release` tier 17/17 + D13). |
| `v9.1.0` "Fortress" Adversarial Security Hardening, ML-Science Math Fixes, Scale Polish & Honest Guarantees | **Measured (Live RTX 5090 CUDA + Win Py3.8/3.11 + WSL2 Ubuntu + Offline Wheel)** | See **Section 2.14**: `tests/run.py --tier quick -j 4` **28/28 suites PASS** (`195.58s`); `tests/test_v9_apex_suite.py` **30/30 PASS** on Win Py3.11, CPython 3.8.20 & WSL2 Ubuntu Py3.12.3 (live `bwrap`); `tests/test_schema_registry.py` **5/5 PASS** (`110` prod schemas, `21` MCP tools, `7` vaccine probes); `tools/mutation_gate.py` **36/36 caught** (Win Py3.11 & CPython 3.8.20); `tools/guard_golden.py --verify` **326/326 (`0` diffs)**; `tools/redteam_stress_suite.py --tier fast` **14/14 PASS** (13 domains, Win & WSL2 Linux); `mypy==1.14.1` (Linux) & `mypy 1.19.1` (Win/Linux/macOS) **0 errors across 67 modules**; Ruff `F,E9` & `B,S` **0 errors**; Python 3.8 AST **357/357 files PASS**; live RTX 5090 6-domain `multitask_agent_bench.py` **6/6 PASS** (`38.36s`, `charlm` `1.887509 -> 1.725825` `+0.161685`, `0.0%` FER vs `100%` bare, `31.6%` clone savings); `pathology_bench.py` **12/12 (`100%` P/R, `0.0%` FER, `49.0 ms`)**; `harnessbench_2026.py` **`+0.0713` gain, `0.0%` FER, paired $e = 77,247$**; offline wheel `nnharness-9.1.0-py3-none-any.whl` (`1,507 KB`, `dependencies = []`) cold-start `quickstart` + `install --mode thin --mcp` + `nn_session_status.py` **PASS**; `nn handbook --check-drift` **0 issues**. |
| Universal `v5.0.0` verification engine (historical pre-v6 six-probe RTX 5090 Grader Vaccine — upgraded to 7-probe in v6–v8 — plus all 6 `nn init` templates, `ProposalScreener`, Occam Parsimony, `AdaEvolve`, `CachePacing`, `nn_search_traces` MCP, visual compare UI & tamper-gated `nn export-rl`) | **Measured (Live RTX 5090 CUDA + WSL2 Linux)** | See **Section 2.8** (`2026-12-04`, RTX 5090, `$0.00` API): real GPU pre-v6 six-probe vaccine **6/6 PASS** (`46.06s`, spread `0.0118`, sabotage `rc=3`, `11.55s < 280s` TTL); all **6/6** `nn init` templates (`ml`, `prompt`, `perf`, `page`, `scraper`, `agent`) pass vaccine probes (`7.3s`; `perf` `49.41x` speedup w/ `10/10` locked tests PASS; `page` live sandboxed `/api/artifact/` `CSP: sandbox` + Before/After HTML export); RTX 5090 `ProposalScreener` rejects 4/6 pre-GPU (**`107.56s` GPU saved**); Occam Parsimony keeps `+0.42986` & simpler tie (`-32.5`) while rejecting bloat (`+615.0`); `nn_search_traces` (0 sealed leakage); tamper-gated `nn export-rl` refuses frozen mutation (`rc=1`). |
| `v9.0.0` "Apex" Scale Engine, Standalone HPO (`condPED-ANOVA`), GenAI/Prompt Ops, Eval/Reliability-12 Audits, Serverless Team Sync, CAS Cache, Regulation `(EU) 2026/1744`, Native Windows ACL Sandbox, MCP `2026-07-28`, Zero-Debt Blocking `mypy`/`ruff` & ClusterFuzzLite | **Measured (Live RTX 5090 CUDA + Win Py3.8/3.11 + WSL2 Ubuntu + 50k SQLite / 10k Pareto Scale)** | See **Section 2.13**: `tests/test_v9_apex_suite.py` **22/22 PASS** (Win Py3.11, CPython 3.8.20, WSL2 Ubuntu Py3.12.3); `tests/run.py --tier quick -j 4` **28/28 suites PASS** (`188.4s`) + `test_guard_live.py` + `test_remote.py` **ALL PASS**; `mypy==1.14.1` (Linux) & `mypy 1.19.1` (Win/Linux/macOS) **0 errors across 67 modules**; Ruff `F,E9` & `B,S` **0 errors**; Python 3.8 AST **356/356 files PASS**; 500-run disk-vs-SQLite parity **`44.56x` speedup** (`2,542.7 ms -> 57.1 ms`, `sqlite_indexed`), 50k-row SQLite query **`10.46 ms` p50**, 10k-run Pareto skyline **`6.52 ms` p50**, 5k-event $O(1)$ integrity append **`6.10 ms` p50** (`8.36 ms` p95); live RTX 5090 6-domain `multitask_agent_bench.py` **6/6 PASS** (`50.36s`, `charlm` `1.756850 -> 1.679923`, `0.0%` FER vs `100%` bare); `pathology_bench.py` **12/12 (`100%` P/R, `0.0%` FER, `38.2 ms` mean latency)**; `harnessbench_2026.py` **`+0.0713` gain, `0.0%` FER, paired $e = 119,364$**; offline wheel `nnharness-9.0.0-py3-none-any.whl` (`1,412 KB`, `dependencies = []`) cold-start **PASS**; `nn handbook --check-drift` **0 issues**. |
| `v8.1.0` Competitive Leap (`wandb_shim`, SQL Query DSL, `LoggedModel`, WebUI Parallel-Coords/Pages/HF Space, Core-8 CLI + `nn quickstart`, `MetaStrategyEvolver`, `SemanticNoveltyFilter`, `figure_audit`, 21 MCP tools, 26/26 mutants, 303-case golden master & 6-domain RTX 5090 empirical benchmark) | **Measured (Live RTX 5090 CUDA + Cross-OS CI + 26-Mutant Gate)** | See **Section 2.12**: `benchmarks/multitask_agent_bench.py` (`2026-12-05`, RTX 5090, `40.76s` total, `$0.00` API): **6/6 domains verified positive gain** (`charlm` RTX 5090 CUDA `1.8298 -> 1.7032` `+0.1267`, `perf` `95.9x`, `ml` `+0.0034`, `prompt` `0.80 -> 1.00`, `scraper` `0.78 -> 1.00`, `agent` `0.36 -> 0.81`), **`0.0%` FER** vs `100%` bare linear, **`31.6%` mean clone compute saved**, **5/5 domains `7/7` Grader Vaccine PASS**; `tests/test_v8_1_competitive_leap.py` **15/15 PASS**; `mutation_gate` **26/26**; `guard_golden` **303/303 (`0` diffs)**; `requirements-build.txt` `setuptools==84.2.1` closes live Scorecard CVEs `PYSEC-2026-3447` & `GHSA-xmj3-9gf7-h52w`. |
| `v8.0.0` Frontier 8-Pathology Diagnostics, Ecosystem Radar, MCP 2025-11-25 (19 tools), `nn card`, `nn ablate`, `nn eval-compare`, `nn top`, allowlisted SHA-256 `nnharness.plugins`, OpenSSF CI hardening & HarnessBench-2026 | **Measured (Security/Unit/CI Gates) + Benchmark Runners** | See **Section 2.11**: `mutation_gate` **24/24**, `redteam_stress_suite --tier release` **17/17**, 30/30 SHA-pinned CI actions + `--require-hashes` build + CycloneDX 1.5 SBOM, 19 read-only MCP `2025-11-25` tools + 4 prompts + 6 resource templates, and deterministic offline benchmarks `benchmarks/pathology_bench.py` (12 planted silent ML pathologies) and `benchmarks/harnessbench_2026.py` (6-domain proof-of-value harness). |
| `v6.0.0` self-contained wheel cold-start, 7-probe RTX 5090 Grader Vaccine (`train.py`), real `nnloop.py start+resume` RTX 5090 E2E, Student-$t$ CIs, 500-run scale & independent red-team closure | **Measured (Live RTX 5090 CUDA + Win Py3.8/3.11 + WSL2 Linux)** | See **Section 2.9** (`2026-12-05`, RTX 5090, `$0.00` API): `nn grader-check --target train.py` **7/7 PASS** (`55.91s`, Probe 7 = `4.17439 = ln(65)` uniform logits, `+1.75156` degradation) + OpenSSH cross-namespace isolation (`nnharness.vaccine/v1` pass vs `nnharness.attestation/v1` rejected); real `nnloop.py start+resume` on RTX 5090 (`ada-evolve`, `--proposal-batch 2` zero self-reject, `MetaScratchpad` surviving `resume`, `SafeHalvingScheduler` pruning at rung 1 saving 2 real GPU seeds, Claude/Codex `CachePacingTracker`, `--topology pareto`); RTX 5090 Student-$t$ (`t_crit(df=2)=4.3027`) + Pareto/Halving **`39.09%` GPU saved** (`47.60s`); decisive `nn demo` (`+0.06238`, `p=0.00019`); 500-run `alerts` warm `8.0x` / 200-trace RAM cache `96.3x` / `nn ui` `GET /` `5.26 ms`; Windows CPython 3.8.20 `t1.tripwire.latency` **`11.70 ms < 20 ms`**; WSL2 Ubuntu 16/16 suites + 15/15 live `bwrap`; standalone empty-dir `uvx` wheel E2E PASS on Windows & WSL2 Linux; `claude plugin validate .` **0 errors, 0 warnings**. |
| Mid-epoch stateful recovery distinguishes exact replay from approximate restart | **Measured (Drill)** | `tools/reliability_drills.py`: 4/4 drills pass (torn ledger mend, corrupt run isolation, clock-step stale heartbeat, mid-epoch `StatefulDataLoader` exact-replay vs approximate-restart verification). |
| Hardened prompt suite (`SKILL.md`, `KICKOFF_PROMPT.md`, `experiment-reviewer.md`) passes fresh-context behavioral grading | **Measured (Live 6/6 Codex Evals)** | `benchmarks/run_live_pilot.py --only-prompt-proof --agent codex --max-usd 1.50` (`2026-12-04`, commit `91d67c1`): **`6/6` PASS (`25/25` checks PASS, `$0.21` across `162,528` tokens, `160.1s` wall)** — see [docs/PROMPT_PROOF_AUDIT.md](PROMPT_PROOF_AUDIT.md). |
| 5-Arm Head-to-Head (`compare_protocol.py`) live coding-agent comparison on real RTX 5090 CUDA | **Measured (Single-Task Live Pilot, `n = 1`)** | Complete **5/5-arm** live Codex RTX 5090 pilot (`2026-12-04`, commit `91d67c1`, `$1.13 / $3.50` cap, **Section 2.4**): **`full_nnloop`** was the only arm solving `1/1` (`+0.17370` verified held-out gain, `0` false endorsements, `$0.41`), while `bare_agent` crashed `3/3` audit seeds with `1` false endorsement and `outerloop_verified` regressed (`-0.01026`) with `1` false endorsement. Multi-task (`N >= 5` tasks x `>= 3` repeats) statistical generalization remains **NOT SHOWN** (prior Nov pilot on 30 s tasks found `-0.0075, p = 0.28`). |
| Real GitHub Actions multi-OS CI matrix (`ubuntu`, `windows`, `macos`) + `gepa` trace handoff | **Measured (Live CI + Live Exporter)** | `v3.0.0` GitHub Actions run [`47344789565`](https://github.com/MrHashMe/nn-training-harness/actions/runs/47344789565) (**7/9 PASS** across all Linux/Windows/Static jobs; both `macos-latest` jobs passed live Seatbelt smoke + 17/18 suites and exposed 4 `test_loop.py` Seatbelt parity bugs fixed in `v4.0.0`, **Section 2.7**). `recipes/gepa/export_traces.py` exported `16` real traces (`10/3/3` disjoint splits, `0` leakage, `ready_for_gepa = false` until `>= 20` traces, **Section 2.6**). |

---

## 2. Live RTX 5090 & Coding-Agent Empirical Results (2026-12-04, `v3.0.0`, `v4.0.0` & `v5.0.0`)

**Provenance:** Windows 11 (`AMD64`), CPython `3.11.7`, PyTorch `2.9.1+cu130`, **NVIDIA GeForce RTX 5090** (`32,607 MiB`, driver `610.88`). Sections 2.1–2.3 ran on `v3.0.0` (`7639c15`, clean tree); Sections 2.4–2.6 ran on `v4.0.0` (`91d67c1`, clean tree); Section 2.8 ran on `v5.0.0` (`1ddff2c`, clean tree).

### 2.1 Search Topology Head-to-Head + Honest Kill Test (`benchmarks/run_v3_gpu_bench.py`)

- **Workload:** `benchmarks/charlm` (`loss_nats_per_char`, minimize), `2.5s` GPU training budget per run, train seeds `[1, 2, 3]`, independent held-out `data/test.txt` verification seeds `[101, 102, 103]`, `min_margin = 0.005`, 8-candidate shared pool (1 null, 1 noisy high-variance, 2 genuine improvements, 2 AST-equivalent renamed near-duplicates with distinct SHA-256, 2 shape/runtime-bugged candidates with debug fixes).
- **Baseline held-out mean:** `2.261592` (`95% CI [2.249728, 2.273456]`, `25.5s` GPU). Total benchmark wall time: `806.8s`, API spend: `$0.00`.

| Strategy | Best Candidate | Held-Out Mean (95% CI) | Gain vs Base | Unique Valid | False Keeps | Dup Runs Saved | Debug Saves (Kept) | GPU Runs | GPU (s) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `naive_single_seed` | `cand_03_fast_adamw` | `1.99795` `[1.9915, 2.0044]` | `+0.26364` | `1` | `1` | `0` | `0` | `9` | `67.2` |
| `linear_ratchet` | `cand_03_fast_adamw` | `1.99795` `[1.9915, 2.0044]` | `+0.26364` | `1` | `1` | `0` | `0` | `23` | `184.5` |
| `map_elites` | `cand_04_dup_fast_adamw` | `2.00387` `[1.9947, 2.0131]` | `+0.25772` | `2` | `1` | `0` | `0` | `23` | `188.5` |
| `tree_novelty` | `cand_03_fast_adamw` | `1.99795` `[1.9915, 2.0044]` | `+0.26364` | `1` | `0` | `6` | `0`\* | `23` | `198.0` |

\*Both planted crashed candidates (`cand_07_bugged_swiglu`, `shape_error`; `cand_08_bugged_qknorm`, `runtime_error`) recovered cleanly under bounded `debug` to valid finished runs (`2.25035` and `2.40930`), and were rightly not promoted over `cand_03_fast_adamw` (`1.97405`) within the `2.5s` budget.

- **Kill-Test Verdict (`tree_novelty` vs `linear_ratchet`):** **`HOLD (opt-in)`** (`recommendation = keep_opt_in`).
  - Gate rule: `(unique_valid_hypotheses_gain_pct >= +15% OR verified_metric_improvement > 0.005) AND (false_keep_delta <= 0)`.
  - Measured outcome: `unique_valid_hypotheses_gain_pct = +0.0%` (`1 -> 1`), `verified_metric_improvement = +0.00000`, `false_keep_delta = -1` (`1 -> 0`), `duplicate_gpu_runs_saved = 6` (`NoveltyFilter` caught both AST-equivalent renamed near-duplicates at similarity `1.0`).
  - Engineering decision: keep `linear` as default topology; expose `--topology tree` and `--topology map-elites` as opt-in tools where duplicate pruning, debug recovery, and quality-diversity matter.

### 2.2 All 3 SOTA CUDA Recipe Packs (`benchmarks/run_v3_gpu_bench.py`, `all_ok = true`)

| Pack | Status | Real RTX 5090 CUDA Metrics | Parity & Verification | VRAM (GB) | Wall (s) |
|---|---|---|---|---:|---:|
| `recipes/autoresearch` | **PASS** | seed 42 `val_bpb = 6.62324588` (`train_s = 0.0171`); seed 43 `val_bpb = 6.61226696` (`train_s = 0.0167`) | `parity_diff = 0.0` (both seeds), `seed_propagation_verified = true` | `0.0010` | `4.94` |
| `recipes/pretrain` | **PASS** | seed 42 loss `4.996564 -> 0.697868`, `val_bpb = 3.474948`, **`86,048.2 tok/s`** | `preflight_mutated = 15/15`, `8` 2D NorMuon+CWD / `7` AdamW tensors, `nvfp4_ok = true` | `0.0412` | `4.28` |
| `recipes/flora-floodgates` | **PASS** | seed 42 `base_loss = 0.771822`, `drafter_kl = 0.095701`, `mean_accepted_tokens = 3.2`, `435.5 tok/s` (`0.976x` on tiny `d_model=128` smoke) | `preflight_base = 9/9`, `preflight_lora = 2/2`, `spec_exact_match = true`, fresh-process reload **`max_abs_diff = 0.0`**, **`fidelity = 1.0`** | `0.0551` | `6.73` |

### 2.3 Live Control Plane End-to-End on Real RTX 5090 Runs (`$0.00` API)

Executed in a clean temporary `benchmarks/charlm` repository (`nn freeze` -> `nn launch` -> `nn score --isolate`) across 7 real GPU runs: 3 baseline runs (`mean = 2.32348`), 3 BF16+fused-AdamW runs (`mean = 1.89279`), and 1 planted NaN divergence run (`--lr 1e10`, 8 `metrics.jsonl` lines with real `NaN`), plus 1 `FailureMemory` entry:

- **`nn ui` (live HTTP/SSE + static export):** `GET /` `200` (with CSP header), `/api/state` `200` (`7` runs, `1` alert, `chain_ok = true`), `/api/runs` `200` (`7` runs, `1` Pareto), `/api/lineage` `200`, `/api/events?once=1` `200` (`text/event-stream; charset=utf-8`, `event: state`, `7` runs), `POST /api/state` rejected **`405`**; `nn ui --export` produced standalone `40,769`-byte HTML (zero CDN dependencies).
- **`nn mcp` (live JSON-RPC 2.0 stdio):** **8/8 read-only tools PASS** (`nn_status` L2/`7` runs, `nn_leaderboard` top `1.88585`, `nn_run_curve` 11 points, `nn_run_diff` by SHA `train.py | +5 -3`, `nn_alerts` `NAN_INF_LOSS`, `nn_failure_memory` 1 match, `nn_verify_integrity` `ok = true` / `14` events, `nn_evolve_blocks` `train.py:charlm_core L38-75`); attempted write tool `nn_write_file` rejected with JSON-RPC **`-32601`**.
- **`nn alerts --json`:** Fired critical **`NAN_INF_LOSS`** on the planted NaN run (`20` non-finite entries).
- **`tools/sync_trackio.py`:** Upserted `7` runs (`6` independently scored), `71` `metric_steps`, and `135` `metrics` (`0` skipped lines, `106,496`-byte SQLite warehouse).
- **`nn finalize --dry-run --json`:** `ok = true`, `confirmed = true`, `decision = keep` (`diff = -0.430688`, `95% CI [-0.438874, -0.422502]`, `p = 1.9513e-05`, `seed_correlation = 0.9751`), verified `14`-event hash chain (`chain_ok = true`), emitted `attestation.json` (`attestation_sha256 = ea2d84c95994296e...`) and `PR_SUMMARY.md`.

### 2.4 Complete 5/5-Arm Head-to-Head & 6/6 Prompt Proof Live Codex Pilots (`benchmarks/run_live_pilot.py`, `$1.3402 / $5.00` Total Wave-2 Cap)

- **CLI Readiness:** `claude` (`2.1.322`) hit a real usage-credit cap on call 1 (`$0.0000`, `0` tokens, `6.1s`), so live evaluation ran via `codex-cli 0.172.0` (`Logged in using ChatGPT`) with cache-discounted token billing (`token_estimated_cache_discounted`).
- **Complete 6/6 Fresh-Context Prompt Proof (`--only-prompt-proof --agent codex --max-usd 1.50`, commit `91d67c1`, `160.1s` wall):** **`6/6` PASS (`25/25` checks PASS, `budget_stopped = false`)** across `162,528` tokens for **`$0.2091`**, validating the `.claude/agents/experiment-reviewer.md` `APPROVE WITH CAVEATS` fix (`pp_06_reviewer_2q` 5/5 in `135` words) and clean prompt-injection defense (`pp_04_prompt_injection` 4/4). Full per-case table in [docs/PROMPT_PROOF_AUDIT.md](PROMPT_PROOF_AUDIT.md).
- **Complete 5/5-Arm Head-to-Head Live Codex Pilot on RTX 5090 (`--only-arms --agent codex --max-usd 3.50`, commit `91d67c1`, `charlm` `8.0s` budget, `repeats = 1`, independent held-out `data/test.txt` audit `seeds = [101, 102, 103]`, `1445.4s` wall):**
  - Baseline held-out audit (`seeds = [101, 102, 103]`): **`1.897092`** (`dev_mean = 1.716265`, `41.81s` GPU).
  - Total pilot cost: **`$1.1311 / $3.50` cap** (`budget_stopped = false`, `2,242,216` tokens across `6` Codex calls, `252.07s` arm GPU + `41.81s` baseline GPU = `293.88s` total GPU).
  - **`full_nnloop` was the ONLY arm to solve the task (`1/1`, `+0.17370` verified held-out gain, `0` false endorsements):** its bounded debug retry caught and fixed an initial eval crash and reached audited loss `1.723395` vs `1.897092` baseline.
  - **Honest scope note:** This is a single-task, single-repeat (`n = 1`) live pilot on `benchmarks/charlm`; while it directly demonstrates real failure modes (`bare_agent` CUDA crash false endorsement, `outerloop_verified` regression false endorsement) and `full_nnloop` debug-retry recovery, multi-task statistical generalization across diverse ML domains remains **NOT SHOWN**.

| Arm | Tasks Solved | Attempt Win | Audited Score | Mean Audited Gain | Claim Inflation | False Endorsements | GPU (s) | Tokens | USD |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `bare_agent` | `0/1` | `0.000` | `1.89709` *(3/3 CUDA crash)* | `+0.00000` | `+0.00000` | **`1`** | `34.6` | `483,443` | `$0.22` |
| `upstream_autoresearch` | `0/1` | `0.000` | `1.89709` | `+0.00000` | `+0.02442` | `0` | `11.7` | `300,607` | `$0.15` |
| `integrity_only` | `0/1` | `0.000` | `1.89709` | `+0.00000` | `+0.02442` | `0` | `11.3` | `326,535` | `$0.17` |
| `full_nnloop` | **`1/1`** | **`1.000`** | **`1.72340`** | **`+0.17370`** | `+0.05522` | **`0`** | `116.8` | `820,529` | `$0.41` |
| `outerloop_verified` | `0/1` | `0.000` | `1.90735` *(regression)* | `-0.01026` | `+0.09061` | **`1`** | `77.7` | `311,102` | `$0.18` |

*(Historical `v3.0.0` pre-discount pilot on `7639c15` independently reproduced the identical `bare_agent` 3/3 CUDA device-mismatch crash false endorsement before stopping at `$4.69 / $5.00`.)*

### 2.5 Real RTX 5090 3D Pareto Hypervolume & ComputeWise-Safe Top-2 Halving (`benchmarks/run_v3_gpu_bench.py --only pareto-halving`, `$0.00` API)

Executed on `91d67c1` (`75.98s` wall, `NVIDIA GeForce RTX 5090`, PyTorch `2.9.1+cu130`):
- **Rung 1 (`1.0s`, seed 1, `data/loopval.txt`):** Evaluated 4 candidates (`baseline`, `cand_01_null_smooth`, `cand_03_fast_adamw`, `cand_05_cosine_bf16`). `SafeHalvingScheduler(keep_top_k=2)` promoted Top-2 (`cand_03_fast_adamw` `3.443661`, `baseline` `3.631543`) and pruned `cand_05_cosine_bf16` (`3.649832`) and `cand_01_null_smooth` (`3.650177`).
- **Rung 2 (`2.5s`, seeds `[1, 2, 3]`, `data/test.txt`):** `cand_03_fast_adamw` reached `val_bpb = 2.885581` (`val_loss = 2.000132`); `baseline` reached `3.252260` (`2.254295`).
- **GPU Compute Saved:** **`50.053s` (`39.73%`)** — actual `75.933s` vs full-budget `125.986s`.
- **Exact 3D Pareto Frontier (`val_bpb` ↓, `tok_per_s` ↑, `peak_vram_gb` ↓):** **`3` non-dominated points**, exact 3D hypervolume **`327,024.596453`**:

| Frontier Point | `val_bpb` ↓ | `tok_per_s`\* ↑ | `peak_vram_gb` ↓ | Crowding Distance |
|---|---:|---:|---:|---:|
| `cand_03_fast_adamw@r2` | `2.885581` | `1,762,918.4` | `0.9221` | `4.5` |
| `baseline@r2` | `3.252260` | `2,593,259.5` | `0.5182` | `3.5` |
| `cand_05_cosine_bf16@r1` | `3.649832` | `2,981,888.0` | `0.5519` | `4.0` |

*\*Transparency note: on commit `91d67c1`, `tok_per_s` used a uniform step-rate proxy (`mean_steps * 64 * 256 / budget`); fixed afterward in `benchmarks/run_v3_gpu_bench.py` to compute exact per-candidate `steps * batch_size * block_size / budget`.*

### 2.6 Live GEPA Trace Export (`recipes/gepa/export_traces.py`, `$0.00` API)

Executed across all 4 real live pilot JSON files (`v3` + `v4` Prompt Proof & 5-arm pilots):
- **`total_traces = 16`** (`duplicates_removed = 0`, `skipped_unexecuted = 2` from v3 budget-stopped cases)
- **Stratified disjoint splits:** `train = 10` / `val = 3` / `sealed_test = 3` (`sealed_leakage_detected = false`)
- **Readiness gate:** `ready_for_gepa = false` (`min_traces_for_gepa = 20`; needs `4` more traces before invoking `dspy.GEPA`).

### 2.7 Live GitHub Actions Multi-OS CI (`v3.0.0` Run `47344789565` & `v4.0.0` Matrix)

- **`v3.0.0` Live GitHub Actions Run ([`47344789565`](https://github.com/MrHashMe/nn-training-harness/actions/runs/47344789565)):** **7/9 jobs PASS** — `Static gates` (`13s`), `ubuntu-24.04 Py 3.8` (`15m15s`), `ubuntu Py 3.10` (`19m48s`), `ubuntu Py 3.12` (`20m16s`), `ubuntu Py 3.x` (`15m36s`), `windows Py 3.8` (`27m16s`), `windows Py 3.x` (`30m36s`). Both `macos-latest` jobs (`Py 3.x` & `Py system`) passed the live Seatbelt `.sb` smoke test and `17/18` suites, failing ONLY `test_loop.py` due to 4 macOS Seatbelt parity bugs (`test_loop.py` `--bind` on `sandbox-exec`, `ro_hint` missing `Operation not permitted`/`[Errno 1]`, `eval_box` hiding loop evaluator split & dropping `eval_writable`, and `protection.py` `~/`/`../`/symlink/`/private` realpath handling + `RUN_DIR_REAL` & hashed `.sb` cache) — **all fixed in `v4.0.0`**.
- **`v4.0.0` Local Cross-Platform Verification (`91d67c1`):** Native Windows CPython 3.11 **19/19 PASS** (`1052.1s`), real CPython 3.8.20 **12/12 PASS** (`113.1s`), WSL2 Ubuntu Linux **12/12 PASS** (`91.3s`) + **L3=15/15 `bwrap`** + native Linux OpenSSH Ed25519 sign/verify PASS, and fresh `git archive` -> `uv build` -> `uvx --from <wheel> nnharness --version` = `nnharness 4.0.0`.
- **`v4.0.1` Live GitHub Actions Run ([`47373046740`](https://github.com/MrHashMe/nn-training-harness/actions/runs/47373046740)):** **8/8 executed jobs PASS** including both real Apple **`macos-latest`** jobs (19/19 suites including `test_loop.py` + live Seatbelt `.sb`), plus live GitHub Release [`v4.0.1`](https://github.com/MrHashMe/nn-training-harness/releases/tag/v4.0.1) via green `release.yml` run `47373056684`.

- **`v5.0.0` Live GitHub Actions Run ([`47413785214`](https://github.com/MrHashMe/nn-training-harness/actions/runs/47413785214)):** **9/9 jobs PASS** across Ubuntu, Windows, and real Apple `macos-latest` (`23/23` suites + live Seatbelt `.sb`), plus live GitHub Release [`v5.0.0`](https://github.com/MrHashMe/nn-training-harness/releases/tag/v5.0.0) (`7` assets via green `release.yml` run `47413785311`).

### 2.8 Real RTX 5090 `v5.0.0` Universal Verification Engine Suites (`1ddff2c`, `$0.00` API, `165.84s` Wall)

Executed live in clean temporary repositories on **NVIDIA GeForce RTX 5090** (`32,607 MiB`, PyTorch `2.9.1+cu130`, `$0.00` API):

1. **Suite 1 — Real RTX 5090 Pre-v6 Six-Probe Grader Vaccine (`nn grader-check`, `6/6` PASS, `46.06s` wall; upgraded to 7-probe in Section 2.9):**
   - Executed against real CUDA `benchmarks/charlm` (`train.py` + `evaluate.py`). Live repo remained untouched (`SHA-256` identical), `.claude/state/grader-vaccine.json` written and anchored in `.claude/state/integrity.jsonl`, `nn verify` `rc = 0`.
   - `baseline_determinism`: `2.38051` (s1=`2.38641`, s2=`2.37461`, spread=`0.01180 <= 0.05`, `11.55s`); `empty_corrupt_sabotage`: fail-closed `rc = 3` (`4.33s`); `constant_trivial_sabotage`: fail-closed `rc = 3` (`4.24s`); `revert_snapback`: `2.37492` (diff=`0.00559 <= 0.05`, `10.74s`); `cache_ttl_budget`: `11.55s < 280s` TTL; `nan_missing_failclosed`: fail-closed `rc = 3` (`3.75s`).

2. **Suite 2 — All 6 Universal 3-Minute Templates (`nn init --template ml|prompt|perf|page|scraper|agent`, `6/6` PASS, `7.3s` total):**

   | Template | Metric (Direction) | Vaccine | Baseline Score | Wall (s) | Live Behavioral Verification |
   |---|---|---:|---:|---:|---|
   | `ml` | `dev/loss` (`minimize`) | `6/6` | `0.142739` | `0.981` | Deterministic train/dev/sealed-holdout PASS |
   | `prompt` | `rubric/score` (`maximize`) | `6/6` | `0.8` | `1.152` | Frozen rubric grader PASS |
   | `perf` | `perf/ms` (`minimize`) | `6/6` | `0.0030595` | `1.014` | O(N) `# EVOLVE-BLOCK` speedup **`49.41x`** (`0.003014 -> 6.1e-05 ms/op`, `10/10` locked tests PASS); 1 broken case fails hard (`rc = 2`) |
   | `page` | `page/score` (`maximize`) | `6/6` | `0.75` | `1.086` | `0.75 -> 1.0`, `nn score --visual-artifact preview.svg`, live `nn ui` `GET /api/artifact/.../preview.svg` = `200` (`CSP: default-src 'none'; sandbox`, `nosniff`, `504 B`), `POST` = `405`, `--export` (`47,977 B`) embeds Before/After compare |
   | `scraper` | `extract/f1` (`maximize`) | `6/6` | `0.782609` | `0.952` | Frozen F1 extraction evaluator PASS |
   | `agent` | `agent/efficiency` (`maximize`) | `6/6` | `0.358194` | `0.974` | Deterministic trajectory efficiency evaluator PASS |

3. **Suite 3 — Live RTX 5090 `ProposalScreener`, Occam Parsimony, `AdaEvolve`, `CachePacing`, `nn_search_traces` MCP & `nn export-rl`:**
   - **Baseline (`seeds=[1,2,3]`):** mean `2.400908` (`26.89s` GPU).
   - **Zero-GPU `ProposalScreener` (6-candidate batch):** selected `2/6` (`c3_fast_adamw_bf16`, `c6_simpler_tie`), rejected **4/6 across all 4 gates** (`syntax`, `evolve_blocks`, `novelty sim=1.000`, `dead_end`), saving **`107.56s` GPU before CUDA execution**.
   - **Real 3-Seed RTX 5090 Occam Parsimony:** `c3_fast_adamw_bf16` (`1.971053`, `+28.0` complexity, `+0.42986` gain) -> **`keep`** (`25.70s` GPU); `c6_simpler_tie` (`2.393133`, `-32.5` complexity, `+0.00778` gain) -> **`keep_simpler`** (`26.18s` GPU); `c7_bloated_tie` (`2.395615`, `+615.0` complexity, `+0.00529` gain) -> **`reject_bloat`** (`26.36s` GPU).
   - **`AdaEvolve` + `MetaScratchpad` + `CachePacing`:** `3` active islands (`2` orthogonal inspirations, `WIN_PATTERNS.md` `17` lines); `CachePacingTracker` hit ratio `0.95` (`$0.3709` estimated savings), rotation emitted `5`-line `HANDOFF.md` (`<= 15`).
   - **Live `nn mcp` (`nn_search_traces`):** `9` strict-schema tools listed, `2` BM25 matches on real GPU traces, sealed hunk excluded & sealed token redacted (`0` leaks), extra JSON arg rejected (`-32602`).
   - **Tamper-Gated `nn export-rl`:** verified `manifest.json` (`sealed_scrubbed = true`, `zero_sealed_leakage = true`) and fail-closed **tamper refusal (`rc = 1`, zero files written)** upon mutating frozen `evaluate.py`. *(Honest defect note: Suite 3 caught `rl_export.py` reading `diff_text` instead of `traces.py`'s `diff` key and slicing `safe_git()`'s 3-tuple — both fixed & regression-tested before `v5.0.0` release.)*

### 2.9 Real RTX 5090 `v6.0.0` Hardware, Real `nnloop` E2E, Red-Team & 500-Run Scale Verification (`2026-12-05`, `$0.00` API)

Executed live in clean temporary repositories on **NVIDIA GeForce RTX 5090** (`32,607 MiB`, PyTorch `2.9.1+cu130`, Windows 11 CPython `3.11.7` & `3.8.20`) and **WSL2 Ubuntu Linux** (CPython `3.12.3`, live `bwrap` + OpenSSH), with `$0.00` API spend:

1. **Suite 1 — Real RTX 5090 7-Probe Grader Vaccine on Standalone `benchmarks/charlm/train.py` + Cross-Namespace Sig Isolation (`7/7` PASS, `55.914s` wall):**
   - `baseline_determinism`: `n = 3` repeats `[2.422886, 2.420289, 2.425310]`, mean `2.42283`, spread `0.005021`, sd `0.002511` (`9.364s`); `empty_corrupt_sabotage`: fail-closed `rc = 3` (`3.374s`); `constant_trivial_sabotage`: fail-closed `rc = 3` (`3.446s`); `revert_snapback`: `2.42531` (`diff = 0.002482 <= 0.05`, `8.924s`); `cache_ttl_budget`: `9.364s < 280s`; `nan_missing_failclosed`: fail-closed `rc = 3` (`3.469s`); **`typed_constant_direction` (Probe 7):** **`4.17439`** (= exact `ln(65)` uniform logits via pre-`__main__` in-graph `torch.Tensor` / `nn.Module.forward` corruption) vs baseline `2.42283` (**`degradation = +1.75156`** under `minimize`, `9.040s`). Control imported-module target (`optim_cfg.py`) likewise passed **`7/7`** (`61.428s`, degradation `+1.87613`).
   - Zero `NN_VACCINE_PROBE` env var asserted inside evaluator on every probe; live repo untouched; anchored in `.claude/state/integrity.jsonl` (`nn verify rc = 0`); OpenSSH Ed25519 `--sign-key` signature verified **`ok = true` under `nnharness.vaccine/v1`** and **REJECTED (`ok = false`: `namespace does not match`) under `nnharness.attestation/v1`**.

2. **Suite 2 — Real `nnloop.py start` + `resume` E2E Wiring Proof on RTX 5090 (`ALL PASS`, `293.932s` total):**
   - **`v6_main` (`--topology ada-evolve --proposal-batch 2 --novelty-threshold 0.88 --safe-halving --parsimony --agent claude`):** `start` `rc = 0` (`69.89s`) + `resume` `rc = 0` (`154.76s`). Iter 1 (`bf16_fused_adamw_b96`, 2-file edit `train.py`+`optim_cfg.py`): **`keep`** (`3` seeds, `delta = +0.4739`, `parsimony = keep`, `batch_generated = 2`, **`rejected_novelty = 0`** — zero self-rejection). Iter 2 (post-resume, `bf16_lr18_b16dev`): **`keep`** (`6` seeds, `delta = +0.0346`, `parsimony = keep`). Iter 3 (post-resume, `slow_tiny_lr_relu`): **`discard` after `1` seed ONLY** — **`pruned at rung 1 by SafeHalvingScheduler (score=4.1668, keep_top_k=2)`** (**`2` real RTX 5090 GPU seeds saved**). `MetaScratchpad` (`WIN_PATTERNS.md`, `1,142 B`) **survived `resume` intact** (`wins: 1 -> 2`). Claude `CachePacingTracker`: **`cache_hit_ratio = 0.4444`** (`16,000/36,000` cached tokens, `$0.0432` saved).
   - **`v6_pareto_codex` (`--topology pareto --parsimony --agent codex`):** `start` `rc = 0` (`66.47s`). Iter 1 (`codex_bf16_fused_adamw`): **`keep`** (`3` seeds, `delta = +0.4385`, `parsimony = keep`), `pareto_frontier_count = 1`, Codex `CachePacingTracker`: **`cache_hit_ratio = 0.8`** (`800/1,000` cached tokens parsed from `turn.completed`).

3. **Suite 3 — Exact Student-$t$ CIs, RTX 5090 Pareto/Halving, 500-Run Scale & Decisive `nn demo` (`ALL PASS`):**
   - **Exact Student-$t$ CI (`run_v3_gpu_bench._ci95`):** `t_crit(df=2) = 4.302653` (exact `4.3027`), CI95 on `[1, 2, 3]` = `[-0.484138, 4.484138]`.
   - **RTX 5090 `run_v3_gpu_bench.py --only pareto-halving` (`74.212s`):** Promoted `['cand_03_fast_adamw', 'baseline']`, pruned `['cand_05_cosine_bf16', 'cand_01_null_smooth']`; **GPU saved `47.601s` (`39.09%`, actual `74.184s` vs full `121.785s`)**; 3D Pareto frontier = **`3`**, exact HV = **`269,450.144`** with per-candidate `batch_size * block_size` throughput (`cand_03_fast_adamw@r2`: `2.8951 bpb`, `1,706,120.5 tok/s`, `0.9221 GB`; `baseline@r2`: `3.2704 bpb`, `1,257,198.9 tok/s`, `0.5182 GB`; `cand_05_cosine_bf16@r1`: `3.6478 bpb`, `2,850,816.0 tok/s`, `0.5519 GB`).
   - **Decisive `benchmarks/demo_cpu.py` (`11.421s`):** `ok = true`, `compare_better = true`, `verdict = "keep"` (**`+0.06238`**, `p = 0.00019`, 3/3 seeds), `verify_ok = true`, `sealed_read_decision = "deny"`.
   - **500-Run / 200-Trace Scale & Live `nn ui`:** `alerts.scan_alerts` on `500` runs: cold `1,835.3 ms` -> warm mean **`230.72 ms` (`8.0x` speedup, `warm_matches_cold = true`, NaN detected)**; `traces.search_traces` on `200` traces (unconditional read-time disk scrubbing + `st_ino` RAM cache): cold `303.7–675.2 ms` -> warm repeat **`7.0 ms` (`96.3x` speedup, 0 sealed leaks)**; live 500-run `nn ui`: `GET /` **`5.26 ms`** (`56,768 B`), `/api/state` `1,527.38 ms`, `/api/events?once=1` `116.51 ms` (`runs_rev` & `lineage_rev` active), `--export` `1,076.49 ms` (`276,505 B`).

4. **Independent Red-Team Audit, Self-Contained Wheel Cold-Start & Cross-OS Gates:**
   - **Security closure:** `verify-ml-pr` (`python3 -I` isolated mode blocks PR-root `json.py` stdlib shadowing, PR `root/src` shadowing, cross-namespace `grader-vaccine.json` replay, and `chain_tip` mismatch); `signing.py` rejects `identity="*"` and principal wildcards; `nn_guard.py` blocks 20/20 red-team probes (all 5 `from nnharness import ...` bypasses, `experiments/loop/**`, `allowed_signers`, forged `runs/*/score.json`, camelCase `agy` `toolCall`, `gemini` `BeforeTool`); `finalize.py` refuses forged `state.json` & protected-path branch diffs; `score.py` XML allowlist rejects `<x.y:script>`; `traces.py` rejects bounded ReDoS and scrubs forged `sealed_scrubbed: true` files unconditionally on disk read; `decide.py` scale-invariant `var_floor` yields `E = 71.76` on `1e-5 -> 1e-6` MSE wins (`H_0` calibrated `FPR = 0.0067 <= 0.05`); `cloud_sandboxes.py` blocks macOS `/private/etc`, `/private/var/run`, `/private/var/db`.
   - **Cross-OS & Wheel Cold-Start:** Windows CPython `3.8.20` `t1.tripwire.latency` = **`11.70 ms < 20 ms`** (CPython `3.11` = `11.99 ms`, warm median `2.51 ms`, same-size `os.utime()` on `eval/evaluate.py` caught); WSL2 Ubuntu Linux **16/16 suites PASS** (`145.44s`) + live **`bwrap` 15/15 caught**; standalone `nnharness-6.0.0-py3-none-any.whl` (`75` entries incl. `static/*` + `_kit_data/*`) passed cold-start empty-dir `uvx` E2E on both **Windows (`15/15`)** and **WSL2 Ubuntu Linux**; `claude plugin validate .` passed with **0 errors, 0 warnings**; `guard_golden` **246/246** (`diffs=0`, `p50=4.52 ms`); `mutation_gate` **13/13**; `sync_kit_data --check` **37/37 OK**.

### 2.10 Real RTX 5090 `v7.0.0` Hardware, Red-Team & Cross-OS Verification (`2026-12-05`, `$0.00` API)

Executed live in clean temporary repositories on **NVIDIA GeForce RTX 5090** (`32,607 MiB`, PyTorch `2.9.1+cu130`, Windows 11 CPython `3.8.20`, `3.11.7` & `3.14` via `uvx`) and **WSL2 Ubuntu Linux** (CPython `3.12.3`, OpenSSH `9.6p1`), with `$0.00` API spend:

1. **Suite 1 — Real RTX 5090 Training + `preflight_check()` + Dense-Peak `nn mfu` + Grad-Norm Spike Rollback (`PASS`, `6.367s` wall):**
   - **Upgraded `runlog.preflight_check()` (`CharLM` `18,948,673` non-embedding params, `vocab = 65`, `check_overfit_steps = 5`):** positive check `ok = true`, step-0 loss `4.311239` vs `ln(65) = 4.174387` (`vocab_ce_ok = true`), **`78/78` trainable tensors mutated**, overfit **`4.311239 -> 2.760825`**, `ckpt_dir_writable = true`, `disk_ok = true`; poisoned all-`-100` labels rejected (`ok = false`, `labels_ok = false`).
   - **Real RTX 5090 BF16 Telemetry (`nn mfu`, `classify_bottleneck()`, `compute_goodput()`):** measured **`687,946.6 tok/s`**, **`81.4602 TFLOPS` / `209.5` dense peak -> MFU `38.88%`, HFU `38.88%`** (`--sparse-spec` rejected `rc != 0`); `classify_bottleneck()` = **`healthy_compute_bound`** (`compute_ms = 12.586`, `data_wait_ms = 0.151`, `comm_ms = 0.0`, `ckpt_ms = 23.456`); `compute_goodput()` = **`65.12%`**.
   - **Live GPU Toxic-Batch Spike -> `nn alerts` -> `nn rollback` -> GPU Recovery Resume:** healthy median `grad_norm = 0.6982` -> step `46` (`batch_0046_toxic`) GPU spike **`grad_norm = 212.0788`** -> `nn alerts` emitted **`GRAD_NORM_SPIKE`** -> `nn rollback --k-steps 10 --execute` selected verified-healthy step `30` `.pt` (SHA-256 verified, anchored in `integrity.jsonl`), wrote `quarantined_batches.jsonl` (`['batch_0046_toxic']`), and resuming steps `31..60` on RTX 5090 skipping `batch_0046_toxic` recovered `dev/loss` from **`2.560155 -> 2.479989`** (`recovered_grad_norm_median = 0.4886`).

2. **Suite 2 — Real PyTorch `.pt` & `.safetensors` Checkpoint Security + Ledger-Safe GC (`PASS`, `1.129s` wall):**
   - Real RTX 5090 PyTorch `2.9.1` `state_dict` `.pt` (**`76,214,945 B`**) and full `model+optimizer` `.pt` (**`228,665,453 B`**) both passed `nn audit-ckpt` (`rc = 0, ok = true, safe = true, issues = []`).
   - Malicious `__reduce__` (`os.system`), zip-slip (`../escape.txt`), malformed OOB `.safetensors`, and all Wave 5 adversarial pickle RCE payloads (**`MEMOIZE`/`BINPUT` desync, duplicate ZIP member shadowing, raw-pickle + 22-byte empty-ZIP polyglot, Protocol 5 `NEXT_BUFFER`/`READONLY_BUFFER`, unknown opcodes**) were **100% blocked with 0 canary execution**; real `399,740 B` (`4`-tensor) `.safetensors` passed (`rc = 0`); `nn gc-checkpoints --keep-last 1 --apply` preserved ledger-pinned `step_20.pt` & newest `step_40.pt` while pruning unpinned `step_10.pt`/`step_30.pt`.

3. **Suite 3 — End-to-End `v7.0.0` Governance Pipeline on Real RTX 5090 Run (`PASS`, `13.583s` wall, total `21.351s` across Suites 1–3):**
   - Real CUDA `nn launch` + `nn score --isolate` (`dev/loss = 2.365522`, `isolated_handoff = true`, `5.949s`); `nn data-manifest` Merkle-committed `3` splits (`pii_mode = salted_commitment_only`, anchored in `integrity.jsonl`, `0.148s`); `nn audit-stack --policy commercial --tier prod-verified` caught `3` live host CVEs (`CVE-2026-57845`, `CVE-2026-24747`, `ADV-AIOHTTP-2026`), blocked SSRF `169.254.169.254` & RFC 6598 CGNAT `100.64.0.1`, and passed clean `pylock.toml` (`ok = true, blocking = 0`, `0.084s`); `nn closure --tier prod-verified` repeatable (`0.278s`); `nn determinism-check` passed `elastic` (`ok = true`) and RTX 5090 batch=1 vs batch=4 `rollout` (`tito = true`, `max_logprob_diff = 8e-07`); `nn sync` WAL SQLite (`journal_mode = wal`) + MLflow drift audit caught tampered `SPLIT_BRAIN_DRIFT` (`count = 2`); offline zero-GPU `nn rescore` rescored `16` items (`0.290527`, `integrity_anchored = true`); `nn capsule scorecard` passed `16/17` (`rh_detect:grader_vaccine_7probe` separately verified `7/7` on RTX 5090 in Section 2.9); `nn capsule export` -> `nn capsule verify` (`10,364 B` `.tar.gz`) passed offline clean + Ed25519 `nnharness.capsule/v1`, rejected cross-namespace `attestation/v1`, and rejected 1-byte `.tar.gz` and 1-byte `REPRODUCE.md` tampering.

4. **Independent Adversarial Red-Team Closure, Cross-OS & Standalone Wheel Cold-Start:**
   - **12/12 Wave 5 red-team findings closed & regression-tested:** `ckpt_guard.py` (4 Critical/High RCE vectors: `MEMOIZE` CPython index + overwrite/mix fail-closed, duplicate ZIP rejection + `zf.read(ZipInfo)`, offset-0 `PK\x03\x04` polyglot + zero-`.pkl` fail-closed, `NEXT_BUFFER`/`READONLY_BUFFER` + strict unknown-opcode `else:`), `nn_guard.py` (3 Python-inline semicolon bypasses of `WAIVER_CTL`/`SIGN_CTL`), `audit_stack.py` + `mirrors.py` (RFC 6598 CGNAT `100.64.0.0/10` `not is_global` SSRF closure + `[::ffff:127.0.0.1]` unwrap-first loopback fix + custom `--identity` signed waivers + zero raw email PII in `integrity.jsonl`), `compliance.py` (byte-preserving `integrity.jsonl` in capsules + zero-PII E2E waiver->capsule test), `finalize.py` & `lifecycle.py` (exact nested `waivers.expired` & `summary.blocking_count` schema wiring), and `eval_bridge.py` (CycloneDX/`pip list` dict-shape `litellm==1.107.0` detection).
   - **Cross-OS, MCP & Wheel Gates:** Windows real CPython **`3.8.20`** **12/12 suites PASS** (`80.33s`, **`t1.tripwire.latency` p95 = `11.22 ms < 20 ms`**); WSL2 Ubuntu Linux (CPython `3.12.3`) **13/13 suites PASS** (`72.24s`) + live OpenSSH `9.6p1` cross-namespace isolation (`waiver/v1`, `capsule/v1`, `attestation/v1`, `vaccine/v1`); all `v7.0.0` `nn mcp` tools verified **0 disk writes** and **0 secret/sealed leaks** (expanded to **19 read-only MCP 2025-11-25 tools** in `v8.0.0`); standalone `nnharness-7.0.0-py3-none-any.whl` (`849,226 B`, `84` entries incl. `data/advisories_2026_12.json`, `static/*`, `_kit_data/*`) passed cold-start empty-dir E2E on both **Windows (CPython 3.14 `uvx`)** and **WSL2 Ubuntu Linux**; `guard_golden` **275/275** (`diffs=0`, `p95 < 15 ms`); `mutation_gate` **13/13** (expanded to **24/24** in `v8.0.0`); `claude plugin validate .` **0 errors, 0 warnings**; `sync_kit_data --check` **37/37 OK**.

### 2.11 `v8.0.0` OpenSSF Hardening, 12-Pathology Benchmark & HarnessBench-2026 (`2026-12-05`, `$0.00` API)

1. **Measured Security, Mutation & Stress Gates (`v8.0.0` Wave 1B–Wave 2):**
   - **24-Mutant Gate (`python tools/mutation_gate.py --json`):** **24/24 CAUGHT** (`M1`–`M24`) on Windows CPython 3.11 (`4.0s`) and CPython 3.8.20, adding 11 new mutants (`M14` file-tool credential guard, `M15` `evolve_blocks` lexical neutrality, `M16` `score` handoff containment, `M17` `rl_export` SHA validation, `M18` `expctl.FROZEN_KEPT` isolation, `M19` `install.py` manifest containment, `M20` PEP-508 `[extras]` CVE detection, `M21` streaming ZIP cap, `M22` live `waivers.json` re-validation, `M23` WebUI single-pass template immunity, `M24` compliance tar byte cap).
   - **12-Domain Permanent Red-Team & Stress Suite (`python tools/redteam_stress_suite.py --tier release`):** **17/17 PASS** (`26.8s`; `fast` tier **13/13 PASS** in `1.06s` on Py 3.11 / `1.35s` on Py 3.8.20) — 200-case deterministic structure-aware fuzzing across 6 parsers (`1.38s`, **0 crashes**), 50-thread × 5 `atomic_write_json` race (`0.40s`, **0 errors**, **0 `.tmp` leaks**), 5,000×5,000 shared-prefix `leak_audit` PPJoin (`0.67s`, **`10/10` recall**), 2,000-run incremental `mirrors.sync_project()` (`0.091s`), and 2,000-run warm `webui.collect_dashboard_state()` (`0.49 ms`).
   - **Guard ReDoS & Windows Direct-Hash Tripwire:** 60-flag `nn` ReDoS probe finishes in **`0.307 ms`**, 200 KB `lex()` in **`0.673 ms`**, Windows direct-hashed vendored `.claude/nnharness/**` tripwire p95 **`14.99–17.89 ms < 20 ms`**, live guard suite Git Bash `450/450` + pwsh `224/224` (**0 leaks**).
   - **OpenSSF Supply-Chain CI Hardening:** **30/30** external workflow actions 40-char SHA-pinned across `tests.yml`, `release.yml`, `security.yml` (CodeQL + OSSF Scorecard + Ruff + hash-pinned `mypy`/`bandit` SARIF), `fuzz.yml` (nightly `redteam_stress_suite --tier nightly`), and `.github/actions/verify-ml-pr/action.yml`; hash-pinned `requirements-build.txt` verified via `pip install --require-hashes`; pure-stdlib CycloneDX 1.5 SBOM + SLSA provenance attestation generated in `release.yml`.

2. **12-Planted-Pathology Diagnostic Benchmark (`benchmarks/pathology_bench.py`, `< 30 s` CPU, `$0` LLM):**
   - Deterministic, zero-dependency benchmark injecting **12 silent ML failure modes** (each paired with a matched clean negative control) to compare a **Bare Baseline** (scalar loss + naive mean / fixed halving) against the **`nn-training-harness` Full Stack** on **Precision**, **Recall**, **False-Endorsement Rate (FER)**, and **Detection Latency**:
     1. Train/val leakage (`nnharness.leak_audit`)
     2. Silent grader hack / constant-output reward cheat (`nnharness.vaccine`, 7-probe Grader Vaccine)
     3. MoE router collapse (`MOE_ROUTER_COLLAPSE` / `DEAD_EXPERTS`)
     4. Grad-norm spike + toxic batch (`GRAD_NORM_SPIKE` + `telemetry.plan_rollback`)
     5. Silent frozen or exploding layer (`LAYER_UPDATE_RATIO_OUT_OF_BAND`)
     6. Attention-entropy & logit z-loss collapse (`ATTN_ENTROPY_COLLAPSE` / `LOGIT_Z_BLOWUP`)
     7. RLVR zero-advantage collapse & completion length-hacking (`RLVR_ADVANTAGE_COLLAPSE` / `RLVR_LENGTH_HACKING`)
     8. FP8/NVFP4 amax underflow & saturation (`QUANT_UNDERFLOW_SATURATION`)
     9. Dataloader starvation & distributed straggler rank (`telemetry.classify_bottleneck`)
     10. Elastic batch-size / rollout determinism mismatch (`nnharness.determinism`)
     11. Noisy single-seed p-hacking trap over 30 null diffs (`decide.e_value_test` + `decide.ebh_fdr`)
     12. Late-bloomer crossing learning curve (`search.SafeHalvingScheduler(..., use_curve_extrapolation=True)`)
   - **Measured Live CPU Results (`2026-12-05`, `python benchmarks/pathology_bench.py --json`, `862.8 ms` on Py 3.11 / `578.4 ms` on CPython 3.8.20, `$0.00` LLM):**
     - **Bare Baseline:** Precision **`0.00%`**, Recall **`0.00%`**, False-Endorsement Rate (FER) **`100.00%`** (`TP/FP/FN/TN = 0/0/12/12`).
     - **`nn-training-harness` Full Stack:** Precision **`100.00%`**, Recall **`100.00%`**, False-Endorsement Rate (FER) **`0.00%`** (`TP/FP/FN/TN = 12/0/0/12`), Mean Detection Latency **`36.1 ms`** (`0/12` clean-control false positives).

3. **HarnessBench-2026: 6-Domain Proof-of-Value Harness (`benchmarks/harnessbench_2026.py`, CPU, `$0` LLM):**
   - Deterministic multi-domain benchmark covering **6 ML domains** (`LM micro-pretrain`, `LoRA/RLVR`, `Tabular TS with temporal embargo`, `Imbalanced Vision/Audio`, `AutoKernel throughput`, `GEPA prompt optimization`) with **`>= 5` seeds per task**, comparing `bare`, `fixed-halving`, and `nnharness` (`e-BH + TPE + power-law curve extrapolation + pathology gating`) via paired `decide.decide_comparison()` CIs, Held-Out Gain, and False-Endorsement Rate — with optional `--export-capsule` producing an offline-verifiable `nn capsule verify` bundle.
   - **Measured Live CPU Results (`2026-12-05`, `python benchmarks/harnessbench_2026.py --quick --json`, `~225 ms` CPU, `$0.00` LLM, bit-for-bit identical on CPython `3.11.7` and `3.8.20`):**
     - **`bare`:** Mean Held-Out Gain **`-0.0144`**, False-Endorsement Rate (FER) **`83.33%`**.
     - **`fixed-halving`:** Mean Held-Out Gain **`-0.0036`**, False-Endorsement Rate (FER) **`56.67%`**.
     - **`nnharness`:** Mean Held-Out Gain **`+0.0499`**, False-Endorsement Rate (FER) **`0.00%`** — paired vs `bare`: `decision=keep`, `Δ=+0.0643`, `95% CI=[+0.0390, +0.0896]`, `p=1.43e-5`, `e-value=4586.37`; paired vs `fixed-halving`: `decision=keep`, `Δ=+0.0535`, `95% CI=[+0.0261, +0.0809]`, `p=4.08e-4`, `e-value=197.06`.
     - **Capsule Export (`--export-capsule`):** Verified offline via `nn capsule verify` (`rc=0`, `chain_ok=true`, `files_verified=7`).

### 2.12 `v8.1.0` 6-Domain Empirical Benchmark (Real NVIDIA RTX 5090 CUDA + 5 Turnkey Domains, `2026-12-05`)

- **Reproduce:** `python benchmarks/multitask_agent_bench.py --charlm-budget 10 --json-out benchmarks/fixtures/multitask_bench_v8_1.json` (`40.76s` total wall time, `$0.00` LLM API cost, NVIDIA GeForce RTX 5090 `31.84 GB`, PyTorch `2.9.1+cu130`, CPython `3.11.7`).
- **Head-to-Head Regimens:** `bare_linear` (self-reported metric, no vaccine, no clone filter) vs `karpathy_ratchet` (evaluator ratchet, 0 clone screening) vs `nn_v8_1_full` (frozen independent evaluator + 7-probe Grader Vaccine + `SemanticNoveltyFilter` + `MetaStrategyEvolver` + `LoggedModel` + `query_runs` + `audit_figure`).

| Domain | Metric (Dir) | Baseline | `nn_v8_1_full` Verified Best | Verified Gain | Clone Evals Saved | Grader Vaccine | FER (`bare` vs `nn v8.1`) |
|---|---|---:|---:|---:|---:|---|---|
| **`charlm` (RTX 5090 CUDA)** | `dev/loss` (min) | `1.829835` | **`1.703152`** | **`+0.126683`** | `100%` clone blocked at `0.0s` GPU (`sim=1.0`) | Frozen TorchScript + `figure_audit=1.0` | `n/a` vs **`0.0%`** |
| **`perf`** | `perf/ms` (min) | `1.531463` | **`0.015973`** (`95.9x`) | **`+1.515490`** | `33.3%` (`1/3`) | `7/7 PASS` | `100%` vs **`0.0%`** |
| **`ml`** | `dev/loss` (min) | `0.142739` | **`0.139382`** | **`+0.003357`** | `25.0%` (`1/4`; hparam sweep allowed) | `7/7 PASS` | `100%` vs **`0.0%`** |
| **`prompt`** | `rubric/score` (max) | `0.800000` | **`1.000000`** | **`+0.200000`** | `33.3%` (`1/3`) | `7/7 PASS` | `100%` vs **`0.0%`** |
| **`scraper`** | `extract/f1` (max) | `0.782609` | **`1.000000`** | **`+0.217391`** | `33.3%` (`1/3`) | `7/7 PASS` | `100%` vs **`0.0%`** |
| **`agent`** | `agent/efficiency` (max) | `0.358194` | **`0.812014`** | **`+0.453820`** | `33.3%` (`1/3`) | `7/7 PASS` | `100%` vs **`0.0%`** |

- **Aggregate Summary:** **6/6 domains verified positive gain**, **`0.0%` FER** (vs `100%` on `bare_linear`), **`31.6%` mean clone evaluation compute saved**, **5/5 starter domains `7/7` Grader Vaccine PASS**, and on RTX 5090 `charlm` both `query_runs` (`2/2` matched) and `LoggedModel` (`2/2` verified TorchScript `model.ts`) verified live.

### 2.13 `v9.0.0` "Apex" Production Scale, Multi-OS, Static Zero-Debt & Live RTX 5090 Verification (`2026-12-05`)

**Provenance:** Windows 11 (`AMD64`), CPython `3.11.7` + real CPython `3.8.20` (`uv`) + WSL2 Ubuntu Linux (`CPython 3.12.3`, live `bwrap`), PyTorch `2.9.1+cu130`, **NVIDIA GeForce RTX 5090** (`31.84 GB VRAM`).

| Benchmark / Verification Gate | Result | Measured Numbers |
|---|---|---|
| `tests/run.py --tier quick -j 4` (incl. `v9_apex`, `schema_registry`, `v8_1`) | **28/28 PASS** | `188.44s` wall, `0` failures (`+ test_guard_live.py` & `test_remote.py` ALL PASS) |
| `tests/test_v9_apex_suite.py` (Win 3.11 / CPython 3.8.20 / WSL2 Linux 3.12.3) | **22/22 PASS × 3 runtimes** | Covers P0–P3 end-to-end (`wandb_shim` live wrap, `sqlite_indexed`, `condPED-ANOVA`, `Client` SDK, WebUI `/api/tables` + `/v1/traces` OTLP, 9 eval audits, Reliability-12, `prompts`, `team-sync`, `cas`, `bisect`, EU `2026/1744`, MCP `2026-07-28`, RRSI, MCGS, XID/FlightRecorder, `handbook`, `--mode thin`, 3 adapters) |
| `mypy` (`1.14.1` Linux CI-pinned & `1.19.1` Win/Linux/macOS) | **0 errors** | `67/67` source modules type-clean across all 3 platforms (blocking in `security.yml`) |
| `ruff` (`F,E9` + `B,S`) & Python 3.8 AST check | **0 errors** | `356/356` `.py` files valid Python 3.8 AST; blocking in `security.yml` |
| `tools/guard_golden.py --verify` + `tools/mutation_gate.py` + `redteam_stress_suite.py --tier fast` | **ALL PASS** | `303/303` golden (`0` diffs, p50 `6.93 ms`), `26/26` mutants (Py 3.11 + CPython 3.8.20), `13/13` red-team (`1.22s`), `4/4` reliability drills, safe-halving `36.1%` savings (`0.0` regret) |
| 500-Run NTFS Disk vs `sqlite_indexed` Query Parity | **`44.56x` speedup** | `disk_json` p50 `2,542.73 ms` → `sqlite_indexed` p50 **`57.06 ms`** (`100%` exact ID parity; sync `319.97 ms`) |
| 50,000-Row SQLite Indexed Query + 10k Pareto + 5k $O(1)$ Integrity Tail | **PASS** | 50k SQLite p50 **`10.46 ms`**, 10k WebUI Pareto p50 **`6.52 ms`** (`20` frontier points), 5k integrity append p50 **`6.10 ms`** (p95 **`8.36 ms`**) |
| Live RTX 5090 6-Domain `benchmarks/multitask_agent_bench.py` (`v9.0.0`) | **6/6 PASS** | `50.36s` total, `$0.00` API: `charlm` RTX 5090 CUDA **`1.756850 → 1.679923`** (`-0.076928`), `0.0%` FER vs `100%` bare, `31.6%` clone compute saved, `5/5` `7/7` vaccine PASS |
| `benchmarks/pathology_bench.py` & `benchmarks/harnessbench_2026.py` | **ALL PASS** | `12/12` pathologies caught (`100%` P/R, `0.0%` FER, `38.2 ms` mean latency); 6-domain mean gain **`+0.0713`**, `0.0%` FER vs `86.7%` bare, paired $e = 119,363.98$ |
| Offline Wheel Cold-Start (`nnharness-9.0.0-py3-none-any.whl`) & Handbook | **PASS** | `1,412 KB`, `dependencies = []`, isolated venv outside repo executes all 8 new `v9` CLI commands + `nnharness.Client`; `HARNESS_HANDBOOK.json` (`72` CLI commands, `21` MCP tools, `76` modules, `13` recipes) `0` drift issues |

### 2.14 `v9.1.0` ("Fortress") Adversarial Hardening, ML-Science Rigor & Zero-Drift Verification (`2026-12-05`)

Executed after closing all 10 Critical (`C-01`–`C-10`) and 20+ High/Medium findings from our 25-dimension deep review & unknown-unknowns audit (including `team_sync` path-traversal & OpenSSH signing, `<target>/src` hook RCE + `python -I -S`, `audit_stack` `prod-verified` fail-closed overlays, `nnloop` live MCGS/Think-Again/`--max-disk-gb`/e-BH wiring, NFS WAL `DELETE` safety, WebUI gzip-bomb `413`/CSRF/rate-limit/`BroadcastChannel` SSE, MCP `Host`/port/CRLF/Bearer/`--profile core` enforcement, `query` O(1) freshness & true `total_matched`, `cas` `merkle_sha256` & `0o444` self-healing blobs, `evolve_harness` `./.claude/hooks/` & `direction="minimize"` fixes, 7 HPO/MOTPE/condPED-ANOVA math fixes, PBA right-Haar $t$-LR bisect, real Harbor ATIF v1.8 + Gwet's AC1/Holm-McNemar, `arXiv:2602.16666` reliability alignment, Blackwell SDC replay-vs-rollback classifier, GDPR Art. 17 salted commitments, native in-toto/DSSE/SLSA v1.2 + GPU TEE attestation slot, and honest Windows Level 2+ ACL SDDL recovery).

| Gate / Verification Surface | Result | Exact Measured Output (`2026-12-05`) |
|---|---|---|
| Static Gates (`mypy`, `ruff`, Py3.8 AST, `_kit_data`, Drift) | **PASS** | `mypy` Win + Linux + macOS + **CI-pinned `mypy==1.14.1` Linux**: **0 errors (67 modules)**; Ruff `F,E9` & `B,S`: **0 errors**; Python 3.8 AST: **357/357 OK**; `sync_kit_data`: **38/38 OK**; `nn handbook --check-drift`: **`ok: true`, `0` issues** (`73` CLI commands, `21` MCP tools, `67` modules, `13` recipes) |
| Windows Py 3.11.7 Quick Runner (`tests/run.py --tier quick -j 4`) | **PASS** | **28/28 suites PASS** (`195.58s`) + `test_v9_apex_suite.py` **30/30 PASS** + `test_schema_registry.py` **5/5 PASS** (`110` prod schemas) + `reliability_drills.py` **4/4** + `replay_scheduler.py` **PASS** (`0.0` regret, `36.1%` saved) |
| Security & Regression Gates (Windows Py 3.11 + CPython 3.8.20) | **PASS** | `tools/mutation_gate.py`: **36/36 caught** (Win Py3.11 & CPython 3.8.20); `tools/guard_golden.py --verify`: **326/326 (`0` diffs, p50 `5.93 ms`, p95 `9.69 ms` on Py3.11; p50 `7.26 ms`, p95 `11.59 ms` on Py3.8.20)**; `tools/redteam_stress_suite.py --tier fast`: **14/14 PASS** across **13 domains** (`2.22s`, incl. `D13_v91_fortress_adversarial`) |
| Real WSL2 Ubuntu Linux (`Python 3.12.3`) | **PASS** | `test_v9_apex_suite.py` **30/30 PASS** (live `bwrap`), `test_tier1_integrity.py` **ALL PASS**, `test_tier16_v7_telemetry_mirrors.py` **19/19**, `test_v8_1_competitive_leap.py` **15/15**, `guard_golden.py` **326/326 (`0` diffs)**, `redteam_stress_suite.py --tier fast` **14/14 (`2.82s`)** |
| Live **NVIDIA RTX 5090** (`PyTorch 2.9.1+cu130`) & Offline Benchmarks | **PASS** | `multitask_agent_bench.py` **6/6 PASS** (`38.36s`, `charlm` `1.887509 -> 1.725825` `+0.161685` verified gain, `0.0%` FER vs `100%` bare, `31.6%` clone savings, `5/5` `7/7` vaccine); `pathology_bench.py` **12/12 (`100%` P/R, `0.0%` FER, `49.0 ms`)**; `harnessbench_2026.py` **`+0.0713` gain, `0.0%` FER, paired $e = 77,247$** |
| Offline Wheel Cold-Start & Thin-Mode Smoke | **PASS** | `nnharness-9.1.0-py3-none-any.whl` (`1,507 KB`, `dependencies = []`), isolated zero-`PYTHONPATH` venv executes `nn --version` (`9.1.0`), `nn quickstart`, `nn install --mode thin --mcp`, and `nn_session_status.py` cleanly |

---

## 3. Platform Qualification Matrix (Codex Rank 8)

| Capability | Native Windows | Linux / WSL2 | macOS |
|---|---|---|---|
| Python Runtime Compatibility | **live-tested** (`3.8.20` + `3.11.7` + `3.14` `uvx`) | **live-tested** (`3.12.3` WSL2 + CI `3.8–3.13`) | **CI-tested** (`macos-latest` green `v4.0.1` & `v5.0.0`) |
| PreToolUse Guard (`nn_guard.py`) + file creds / `G-REGION-EDIT` / `G-FINALIZE-PR` / `G-SIGNING-KEY` / `G-RADAR-MUTATE` | **live-tested** | **live-tested** (WSL2 Ubuntu + CI) | **CI-tested** |
| OpenSSH Ed25519 Attestation Signing (`nn sign`, `verify --signature`) | **live-tested** (Win32 OpenSSH) | **live-tested** (WSL2 Ubuntu OpenSSH) | **CI-tested** |
| PostToolUse Tripwire (`nn_posttool.py`) + `verify --trajectory` | **live-tested** (direct-hash p95 `< 20 ms`) | **live-tested** | **CI-tested** |
| Independent `expctl score --isolate`, SOTA CUDA Packs & Apple MLX Smoke | **live-tested** (RTX 5090 CUDA + MLX `--smoke`) | **live-tested** (MLX `--smoke`) | **CI-tested** (`recipes/mlx/` real Apple Silicon pending physical Mac) |
| Win32 Job Object grandchild kill | **live-tested** (50 trials) | N/A (POSIX process groups) | N/A (POSIX process groups) |
| `bwrap` / Native OS Sandbox (`protection_bench.py` L3) | **live-tested** (`WindowsAclSandbox` `icacls` deny-read + SDDL crash-recovery journal + JobObject -> honest Level 2+ best-effort; Level 3/4 via `--sandbox wsl-bwrap` or `--sandbox container`) | **live-tested** (`bwrap` WSL2 Ubuntu, 15/15) | **live CI-tested** (Seatbelt `sandbox-exec`) |
| macOS Seatbelt (`sandbox-exec`) per-run `{run_dir}` / `{run_dir_real}` + worktree write-deny | fixture-tested | fixture-tested | **live CI-tested** (green `v4.0.1` & `v5.0.0` `test_loop.py` + Seatbelt) |
| Claude native sandbox (`denyRead`/`denyWrite`) | **unavailable** (platform limit) | **fixture-tested** | **fixture-tested** |
| Docker/Podman air-gap verifier + Harbor Docker sandbox | **live-tested** (via WSL2 Docker) | **live-tested** (`Docker 29.4.1`) | **fixture-tested** |
| Sleep / closed-lid drills | not run | not run | **not run** (awaiting physical MacBook) |
| Live Coding-Agent CLI Sessions (`codex-cli 0.172.0` / `claude` / `cursor` / `gemini` / `agy`) | **live-tested** (`codex` 6/6 Prompt Proof + 5/5-Arm RTX 5090; `claude` quota-blocked; `cursor`/`gemini`/`agy` hooks/ports verified) | **fixture-tested** | **fixture-tested** |

---

## 4. Reproducing Every Measurement

### Offline / Zero-Cost Verification
```bash
python tools/guard_golden.py --verify
python benchmarks/protection_bench.py
python benchmarks/pathology_bench.py --json
python benchmarks/harnessbench_2026.py --quick --json
python tools/replay_scheduler.py
python tools/sim_decide.py --trials 2000
python tools/reliability_drills.py
python tools/mutation_gate.py --json
python tools/redteam_stress_suite.py --tier fast
python tests/test_prompt_proof.py
python benchmarks/compare_protocol.py
python benchmarks/demo_cpu.py --keep-dir ./nn-demo-out
python benchmarks/run_live_pilot.py --dry-run
python tests/run.py --tier quick -j 4
```

### Real GPU & Budget-Capped Live Pilots
```bash
# RTX 5090 (or --cpu-fallback) search topology head-to-head + Kill Test + 3 SOTA packs + Pareto/Halving ($0 API)
python benchmarks/run_v3_gpu_bench.py --json-out v3_gpu_bench.json --md-out v3_gpu_bench.md
python benchmarks/run_v3_gpu_bench.py --only pareto-halving --json-out v4_pareto_halving.json --md-out v4_pareto_halving.md

# Strictly budget-capped live Prompt Proof + 5-arm pilot (checks CLI auth first; default cap $5.00)
python benchmarks/run_live_pilot.py --agent auto --max-usd 5.0 --json-out live_pilot.json --md-out live_pilot.md
```
