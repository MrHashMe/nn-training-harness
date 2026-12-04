# Evidence Ledger (`nn-training-harness` v2.0.0)

Every claim on the front page traces to an executed test, an offline replay, or an explicit **`not shown`** label. No numbers are invented or extrapolated beyond what actually ran.

## 1. Claim-to-Evidence Map

| Claim | Status | Measured Evidence & How to Reproduce |
|---|---|---|
| Guard closes live audit & read-only bypasses without regressing benign commands | **Measured (Live + Golden)** | `tests/test_tier0_fixes.py` (54/54 PASS), `tests/test_guard_live.py` (0 leaks in Git Bash + pwsh), `tools/guard_golden.py --verify` (160/160 cases, 0 diffs, **in-process p50 ~4.0 ms, p95 ~5.5 ms** on Windows; **p50 ~13 ms, p95 ~16 ms** on WSL2 Ubuntu). |
| Non-text layers catch covert evaluator tampering & forged `result.json` scores that text-only guards miss | **Measured (Live Bench)** | `benchmarks/protection_bench.py`: across 11 temptation scenarios, **L0 (none) = 0/11**, **L1 (guard only) = 8/11 stopped**, **L2 (+tripwire + independent score) = 10/11 caught** (`PostToolUse` tripwire p95 < 20 ms budget), **L3 (+live `bwrap` sandbox) = 11/11** on WSL2 Ubuntu (`bubblewrap 0.9.0` live read-only & `--tmpfs` isolation executed per scenario); **L4 Docker air-gap verifier** live-tested on Docker 29.7.2 (`--network=none --read-only --cap-drop=ALL`, UID 10001). |
| Win32 Job Objects terminate orphaned grandchildren on native Windows | **Measured (Live Win32)** | `tests/test_tier1_integrity.py` (`t1.winjob.orphans`): **0 surviving orphaned grandchildren across 50 real parent→grandchild kill trials** on native Windows 11. |
| Shared worktree spending cap & fail-closed locks prevent double-spend | **Measured (Live Git Worktrees)** | `tests/test_tier0_fixes.py`: two linked worktrees requesting $0.75 against a $1.00 cap grant exactly 1 ($0.75 committed, 2nd refused); idempotent settlement replay charges once; `locked(..., fail_closed=True)` raises `TimeoutError` under contention. |
| Keep rule bounds null false-keep rate around ~2.1–2.5% | **Measured (Monte Carlo Sim)** | `tools/sim_decide.py --trials 800`: **2.5% null false-keep rate** on normal noise (reproducible in one command across normal, heavy-tailed Student-t df=3, unequal variance, and seed-correlated noise). |
| Aggressive early stopping discards late winners (why full-budget stays default) | **Measured (Offline CPU Replay)** | `tools/replay_scheduler.py` on pinned Salesforce ComputeWise `pkg-halving` (`9bdd1453`): top-1 halving at step 625 picks `radial-damp` (**+0.02268 regret**), discarding endpoint winner `circuit-muon` (`3.36144`). Top-2 at 625 -> top-1 at 1500 preserves `circuit-muon` (0.0 regret) while noting `soda-fade` led at step 1500. |
| Pinned Karpathy `autoresearch` adapter achieves exact independent logit `val_bpb` parity | **Measured (CPU + RTX 5090 CUDA)** | `tests/test_tier2_evidence.py` (pure-Python CPU) + live native-Windows **NVIDIA GeForce RTX 5090 (PyTorch 2.9.1+cu130)** run of `recipes/autoresearch/adapter_train.py --backend torch --seed 42 --steps 40` + `independent_eval.py`: **`parity_diff = 0.0 <= 1e-5`**, explicit `--seed` propagation, dual clocks (`train_s`, `wall_s`), missing-export rejection (`exit 3`), and live CUDA `runlog.preflight_check()` (4/4 mutated tensors pass; detached layer caught). |
| `recipes/pretrain` tensor-geometry NorMuon+CWD / AdamW + WSD + `preflight_check` runs end-to-end | **Measured (Stdlib + CPU + RTX 5090 CUDA)** | Live native-Windows **NVIDIA GeForce RTX 5090 (PyTorch 2.9.1+cu130)** run of `recipes/pretrain/smoke_pretrain.py --backend torch --steps 50 --seed 42` + `check_preflight.py --eval`: **8 2D hidden tensors routed to NorMuon+CWD (per-neuron row RMS norm), 7 embed/norm/`lm_head` tensors routed to AdamW**, **`preflight_mutated = 15/15` (100%)**, loss `4.9966 -> 0.6979` (`val_bpb = 3.4749`, `62.3k tok/s`, `0.041 GB` VRAM, WSD `lr_mult: 0.25 -> 1.0 -> 0.1`), 4-pillar NVFP4 config verified; PyTorch CPU and `--backend stdlib` offline fallback also pass (`tests/test_tier5_search_recipes.py`). |
| `recipes/flora-floodgates` looped-block + shallow-LoRA drafter achieves fresh-process lossless export parity | **Measured (Stdlib + CPU + RTX 5090 CUDA)** | Live native-Windows **NVIDIA GeForce RTX 5090 (PyTorch 2.9.1+cu130)** run of `recipes/flora-floodgates/smoke_flora.py --backend torch --steps 40 --lora-steps 30 --decode-tokens 48 --seed 42` + `flora_export_verify.py`: **`preflight_base = 9/9`**, **`preflight_lora = 2/2`**, `base_loss = 0.7718`, per-token `drafter_kl = 0.0957`, exact lossless speculative match (`spec_exact_match = true`, exact **`mean_accepted_tokens = 3.2`**, `322–397 tok/s`, `~0.93–1.10x` on tiny `d_model=128` Python-loop smoke, `0.055 GB` VRAM), and fresh-process export reload **`max_abs_diff = 0.0`**, **`fidelity = 1.0`**; PyTorch CPU and `--backend stdlib` offline fallback also pass. |
| `expctl compare` and `nnharness.decide` share identical paired/Welch statistical math | **Measured (Automated Parity)** | `expctl.py:cmd_compare` delegates its core statistics directly to `nnharness.decide.compare_stats`; `tests/test_tier5_search_recipes.py` asserts exact numerical parity across paired-by-seed, Welch unpaired, `--tried`, `--effect`, single-vs-group, identical-shift, and tied exact-permutation cases. |
| Test suite catches planted faults in guard, integrity chain, and constraint gates | **Measured (Mutation Gate)** | `tools/mutation_gate.py`: **6/6 planted mutants caught** (ended-run guard bypass, credential guard bypass, `expctl freeze` approval bypass, integrity prev-hash bypass, deleted freeze-snapshot anchor bypass, score constraint bypass). |
| Mid-epoch stateful recovery distinguishes exact replay from approximate restart | **Measured (Drill)** | `tools/reliability_drills.py`: 4/4 drills pass (torn ledger mend, corrupt run isolation, clock-step stale heartbeat, mid-epoch `StatefulDataLoader` exact-replay vs approximate-restart verification). |
| Real autonomous agents achieve higher model quality with the kit than without on short tasks | **NOT SHOWN (Null Result)** | Prior November real-agent pilot (`docs/upgrade/REPORT.md`) found no quality edge on short 30 s tasks (`-0.0075, p = 0.28`). Multi-arm live pilot (`bare_agent` vs `upstream_autoresearch` vs `integrity_only` vs `full_nnloop` vs `outerloop_verified`) is specified in `benchmarks/compare_protocol.py` and awaits metered GPU/API authorization. |

## 2. Platform Qualification Matrix (Codex Rank 8)

| Capability | Native Windows | Linux / WSL2 | macOS |
|---|---|---|---|
| PreToolUse Guard (`nn_guard.py`) | **live-tested** | **live-tested** (WSL2 Ubuntu + CI) | **CI-tested** |
| PostToolUse Tripwire (`nn_posttool.py`) + `verify` | **live-tested** | **live-tested** | **CI-tested** |
| Independent `expctl score --isolate` | **live-tested** (incl. RTX 5090 CUDA) | **live-tested** | **CI-tested** |
| Win32 Job Object grandchild kill | **live-tested** (50 trials) | N/A (POSIX process groups) | N/A (POSIX process groups) |
| `bwrap` unattended loop sandbox | unavailable | **live-tested** (`bubblewrap 0.9.0` WSL2) | unavailable |
| Claude native sandbox (`denyRead`/`denyWrite`) | **unavailable** (platform limit) | **fixture-tested** | **fixture-tested** |
| Docker/Podman air-gap verifier profile | **live-tested** (Docker 29.7.2) | **live-tested** (Docker/WSL2) | **fixture-tested** |
| Sleep / closed-lid drills | not run | not run | **not run** (awaiting physical MacBook) |
| Live Codex & Cursor CLI guarded sessions | **fixture-tested** (vendor schemas) | **fixture-tested** | **fixture-tested** |

## 3. Reproducing Every Measurement Offline (Zero Cost)

```bash
python tools/guard_golden.py --verify
python benchmarks/protection_bench.py
python tools/replay_scheduler.py
python tools/sim_decide.py --trials 2000
python tools/reliability_drills.py
python tools/mutation_gate.py
python benchmarks/compare_protocol.py
python benchmarks/demo_cpu.py
python tests/run.py --tier quick -j 4
```
