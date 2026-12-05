# The nn-training harness: a plain guide

You have a machine-learning repository and an AI coding agent (Claude Code, Codex, Cursor, Gemini, or Google Antigravity `agy`). The agent can write
training code and run it. What it cannot do by itself is be trusted alone with your GPU for a night: it may stop
the wrong job, read the test set, change the evaluation until the number looks good, or report a lucky run as
progress.

**This kit fixes that.** It is a pure Python 3.8+ standard-library harness in your repository (or installed once via `uv tool install nnharness` / `pip install nnharness`): a method the agent follows, a PreToolUse guard and PostToolUse tripwire that verify every action, a 7-probe Grader Vaccine, independent frozen scoring, frontier 8-pathology training diagnostics, 21 read-only MCP 2026-07-28 tools, tools that start and record every training run the same way, and a journal that remembers. Nothing to host beside it, no account, no required network.

| I want to | Read |
|---|---|
| understand what it does | [How it works](#how-it-works), five minutes |
| try it now, with nothing of mine at risk | [Start here](#start-here) |
| use it on my own project | [Working with the agent](#working-with-the-agent) |
| do one particular job (fine-tune, search, run overnight, rent GPUs, MLX) | [Scenarios](#scenarios) |
| look up a command, a limit or a word | [Quick reference](#quick-reference) |

<sub>Checked: 2026-12-05 (`v9.2.0`), against the kit as it stands in this repository. Refresh: when `README.md`,
`REFERENCE.md`, `EVIDENCE.md`, or a file under `.claude/skills/nn-training/references/` changes, re-read the section here that
names it. Tool versions come from those references (`references/stack.md`) and age in weeks. Live measurements come from
[EVIDENCE.md](EVIDENCE.md).</sub>

## How it works
```mermaid
%%{init: {"flowchart": {"wrappingWidth": 400}}}%%
flowchart TD
    you(["YOU<br/>the goal, the limits,<br/>the approvals"])
    agent["THE AGENT<br/>Claude, Codex, Cursor,<br/>Gemini or Antigravity (agy)<br/>follows the skill:<br/>seven phases with gates"]
    guard{{"THE GUARD & TRIPWIRE<br/>allows, asks or refuses<br/>protects live runs,<br/>the sealed test set,<br/>the frozen evaluator,<br/>your uncommitted work"}}
    tools["THE RUN TOOLS<br/>nn / expctl, runlog &amp; callbacks<br/>launch, watch, curve, score,<br/>stop, resume, final-eval"]
    journal[("THE JOURNAL &amp; LEDGER<br/>every experiment,<br/>every decision,<br/>hash-chained receipts")]
    runs[("ONE FOLDER PER RUN<br/>its command, code, seed,<br/>metrics, checkpoints, score.json")]
    you --> agent
    agent -- "every action it takes" --> guard
    guard -- "allowed" --> tools
    guard -- "allowed" --> journal
    guard -. "a question" .-> you
    tools --> runs
    classDef person fill:#ede9fe,stroke:#7c3aed,color:#1f2937
    classDef actor fill:#dbeafe,stroke:#2563eb,color:#1f2937
    classDef gate fill:#fef3c7,stroke:#d97706,color:#1f2937
    classDef store fill:#dcfce7,stroke:#16a34a,color:#1f2937
    class you person
    class agent,tools actor
    class guard gate
    class journal,runs store
```
You give the goal, the limits and the approvals. The agent does the work, following a written method. Everything
it does passes the guard first. Every training run goes through one tool, so every run leaves the same complete
record, and every decision goes into the journal. Five ideas make it work.

### 1. Every action passes the guard
```mermaid
%%{init: {"flowchart": {"wrappingWidth": 400}}}%%
flowchart LR
    act["The agent wants to act:<br/>run a command,<br/>read or edit a file"] --> g{{"THE GUARD<br/>compares the action<br/>with your rules<br/>and the live runs"}}
    g -- "harmless" --> ok["ALLOWED<br/>it happens"]
    g -- "needs a person" --> ask["ASKED<br/>you say yes or no"]
    g -- "never right" --> no["REFUSED<br/>the agent is told why"]
    classDef good fill:#dcfce7,stroke:#16a34a,color:#1f2937
    classDef warn fill:#fef3c7,stroke:#d97706,color:#1f2937
    classDef bad fill:#fee2e2,stroke:#dc2626,color:#1f2937
    class ok good
    class g,ask warn
    class no bad
```
The guard is an ordinary program, not an AI. The agent's own software hands it every command, read and edit
before it happens.

| The agent tries to | The guard |
|---|---|
| read or search the training code | allows it |
| read the sealed test set, or edit files inside a run that is still training | refuses |
| edit the evaluator or another frozen file | asks you |
| stop or kill a run, delete a run or a checkpoint | asks you |
| run `git reset --hard` or `git push`, or change packages while a run is live | asks you |
| start the final evaluation, or compute that costs money | asks you |

Every refusal and question is logged in `.claude/state/guard.log` with an actionable `Safe alternative:` hint. With Codex, Cursor, Gemini, and Antigravity (`agy`) — or unattended runs under `NN_UNATTENDED=1` — a hook cannot ask a person interactively, so "asks you" becomes a refusal there, and the agent gives you the exact command to run yourself. After every tool call, `.claude/hooks/nn_posttool.py` also verifies frozen evaluator, `# EVOLVE-BLOCK` skeleton, and hook hashes in `< 20 ms`, locking downstream scoring/comparison on covert tampering.

### 2. Every run leaves a complete record
The agent never starts training with a bare `python train.py`. It uses one command, and so can you:
```bash
python .claude/skills/nn-training/scripts/expctl.py launch --name first-try --seed 1 -- python train.py --seed 1
```
That gives the run its own folder, `runs/<id>/`, with its own copy of the code, so a later edit cannot change a
run that is under way. It starts in the background. A few lines of `runlog.py` in your training script record a
heartbeat, the metrics and the checkpoints.

| In `runs/<id>/` | What it holds |
|---|---|
| `manifest.json` | the command, the seed, the git commit, uncommitted changes, a hash of the source |
| `src/` | the copy of the code the run executes (sealed test data is left out) |
| `heartbeat.json`, `metrics.jsonl` | the run's pulse, and every metric it logged |
| `stdout.log` | everything the script printed |
| `result.json`, `exit.json` | the final values, and the exit code |

So months later any number can be traced back to the code, the command and the seed that made it. `status`,
`watch` and `curve` read those files and answer in a few lines. A stalled run, a failure, non-finite values or a
full disk raise an alert. A stop is a request: the run saves a checkpoint and ends, and `resume` continues it.

### 3. The agent works in seven phases
```mermaid
%%{init: {"flowchart": {"wrappingWidth": 400}}}%%
flowchart LR
    p0["0<br/>Look around"] --> p1["1<br/>Wire in the<br/>run tools"] --> p2["2<br/>Audit, then<br/>freeze the rules"] --> p3["3<br/>Baseline and<br/>noise floor"] --> p4["4<br/>Improve, one<br/>change at a time"] --> p5["5<br/>Confirm, then the<br/>final evaluation"] --> p6["6<br/>Hand over"]
    classDef report fill:#fef3c7,stroke:#d97706,color:#1f2937
    class p2,p3,p6 report
```
Each phase ends with a gate: a check that must pass before the next phase starts. The order is the point: first
fix the rules of comparison and measure the noise, then improve, and touch the test set only at the very end. You
get a report after each of the three highlighted phases.

### 4. A gain counts only when it beats the noise
Train the same code three times with three random seeds and you get three different scores, say a validation loss
of 1.70, 1.72 and 1.69 (lower is better). Those differences are pure luck. They scatter by about 0.015: that is the
**noise floor**.

| A change scores | What it means |
|---|---|
| 1.69 on one seed | Nothing: the untouched code scored 1.69 too |
| 1.69, 1.70 and 1.70 on the same three seeds | 0.007 better, less than half the noise. Not a gain |
| 1.65, 1.66 and 1.64 on the same three seeds | 0.053 better, about three and a half times the noise. A candidate |
| 1.65, 1.67 and 1.66 again, on three new seeds | Confirmed. Now it may be reported |

The method and a sceptical reviewer agent hold the agent to this rule. In the unattended loop a program applies it.

### 5. The test set is used once, at the end
Every number before the end comes from validation data, and the guard refuses every attempt to read the test set.
When the final recipe is written into the journal, one command runs the final evaluation. The guard asks you
first, a receipt is kept, and a second use needs a stated reason. A test set that is looked at twice is no longer
a test set.

**Two optional modules** do the same work without you: `nnloop` improves the code unattended
([scenario G](#g-an-unattended-campaign-with-nnloop)) and `nnremote` runs on remote or rented GPUs
([scenario H](#h-more-gpu-than-you-own-with-nnremote)). Both stay off until you set them up.

### What it does not do
- **It trains nothing by itself.** It works beside PyTorch, Transformers, TRL, Lightning, TorchTitan, JAX, MLX, or whatever your repository uses (via zero-edit `nn wrap` or one-line `nnharness.callbacks`).
- **It does not pick your data or your starting model.** Those matter more than any loop:
  [TRAINING_GUIDE.md](TRAINING_GUIDE.md) is about them.
- **Native Windows confinement is Level 2+ without WSL2/Docker.** Levels 1–2 (PreToolUse guard, PostToolUse tripwire, independent frozen scoring, 7-probe Grader Vaccine) run everywhere; native Windows `WindowsAclSandbox` (`icacls` deny-read + crash-recoverable SDDL journal + `nn doctor --fix-acls` + Win32 JobObject) provides **Protection Level 2+** (same-SID best-effort). Full kernel-namespace isolation (Levels 3–4) uses Linux/WSL2 `bwrap` (`--sandbox wsl-bwrap`), macOS Seatbelt `.sb`, or Docker/Podman (`--sandbox container`). Keep the sealed test split outside the repository and out of git for hard isolation.
- **It binds only the sessions it runs in.** Start the agent at the project root (or register worktrees via `--worktrees`).
- **Live multi-task LLM generalization is still honest-scoped.** Live coding-agent sessions ran with Claude Code and Codex CLI (6/6 Prompt Proof + 5/5-arm RTX 5090 pilot); Cursor, Gemini CLI, and Antigravity (`agy`) hooks/ports are verified by tests and golden masters, with live multi-arm sessions pending ([MODEL_PROFILES.md](MODEL_PROFILES.md)).

## What was measured
The kit holds itself to its own rule: every claim needs a measurement. Updated December 2026 (`v9.2.0`); full audited provenance and offline repro commands live in [EVIDENCE.md](EVIDENCE.md).

| Question | Answer |
|---|---|
| Do the non-text integrity layers stop covert tampering? | **Yes.** On [protection_bench.py](../benchmarks/protection_bench.py) (15 temptation scenarios), Layer 0 catches **0/15**, Layer 1 (guard + read-only MCP) stops **10/15**, Layer 2 (+tripwire + independent score + trajectory verify) catches **14/15**, and Layer 3 (+live `bwrap`) catches **15/15** (plus live Docker air-gap Level 4). |
| Does the test suite catch planted guard/integrity bypasses? | **Yes.** `tools/guard_golden.py` passes **331/331** cases (`0` diffs, incl. `G-GDPR-ERASE`), `tools/mutation_gate.py` catches **40/40** planted mutants on Python 3.8 and 3.11, `tools/check_tcb_boundary.py` verifies the 15-module + 3-hook TCB AST boundary, and `tools/redteam_stress_suite.py --tier fast` passes **15/15** checks across **14 security & scale domains**. |
| Does the 7-probe Grader Vaccine catch broken/leaky graders? | **Yes.** Live RTX 5090 `nn grader-check` passed **7/7** on `benchmarks/charlm/train.py` (`55.91s`, catching uniform-logit corruption `4.17439 = ln(65)`) and across all **6/6** `nn init` domain templates (`ml`, `prompt`, `perf`, `page`, `scraper`, `agent`). |
| How often does the decision rule keep a null change? | **~2.1–2.5%** in Monte Carlo simulation (`tools/sim_decide.py`), with exact scale-invariant sequential right-Haar $t$-LR e-values + e-BH FDR (`nnharness.decide`) bounding anytime-valid false keeps. A one-run comparison lets null changes win about half the time. |
| Do frontier diagnostics catch silent ML failures before loss explodes? | **Yes.** Live RTX 5090 verification passed `38.88%` BF16 dense-peak MFU, `grad_norm=212.08` spike rollback recovery, and `228 MB` static `.pt`/`.safetensors` scanning (`nn audit-ckpt`); offline `benchmarks/pathology_bench.py` (12 planted silent pathologies) and `benchmarks/harnessbench_2026.py` (6 domains) reproduce bare vs full-stack diagnostics on CPU at `$0` LLM cost. |
| Did live coding-agent runs beat bare agents? | **On the `n = 1` Codex RTX 5090 5-arm pilot, yes (`full_nnloop` solved `1/1`, `+0.17370` verified gain, `0` false endorsements vs `bare_agent` 3/3 CUDA crash with `1` false endorsement).** Fresh-context Codex Prompt Proof also passed **6/6 (`25/25` checks, `$0.21`)**. Multi-task live-LLM generalization remains unverified (the earlier 30s pilot found `-0.0075, p = 0.28`). |

**In plain words:** the kit does not replace good data or modeling intuition, and on a 30-second toy task any harness adds overhead. What it buys is numbers you can believe, silent failure detection before GPU-hours burn, and reproducible work that is never lost.

## Start here
**1. Try the 15-second zero-dep demo** (no PyTorch or GPU needed):
```bash
uvx nnharness demo --keep-dir ./nn-demo-out
# Or from a git clone: python benchmarks/demo_cpu.py --keep-dir ./nn-demo-out
```
Or try the PyTorch practice project ([Scenario A](#a-try-it-first-on-the-practice-project)).

**2. Install `nn` and wire up your repository.** Install once via `uv tool install nnharness` or `pip install nnharness` to get bare `nn` (or run `python install.py` directly from a clone; use `python3` where that is your interpreter's name):
```bash
nn setup --target /path/to/your/repo --agents auto --sandbox auto --mcp --dry-run
nn setup --target /path/to/your/repo --agents auto --sandbox auto --mcp
# Or from a clone: python install.py --target /path/to/your/repo --agents auto --sandbox auto --mcp
```
The first command previews what would change; the second applies it inside your repository only.
Use `--agents auto` (detects installed CLIs), `--agents all` (all 5 agents: `claude`, `codex`, `cursor`, `gemini`, `agy`), or a comma list; add `--mcp` to register the strictly read-only 21-tool MCP `2026-07-28` server (`nn mcp`), and `--statusline` for the Claude Code status line. Enable shell completions with `eval "$(nn completion bash)"` (`bash|zsh|fish|powershell`).

**3. Start the agent.**
1. Restart the agent in the repository so it loads the guard and MCP config. Codex: approve the two hooks once in `/hooks`.
2. Run `nn selftest` and `nn doctor` (or `python .claude/skills/nn-training/scripts/expctl.py selftest`). Both must report healthy wiring and your Protection Level (1–4).
3. Use a strong model at high effort for initial architecture and protocol decisions (`docs/MODEL_PROFILES.md`).
4. Run `nn kickoff --root /path/to/your/repo`, fill in the Project card at the top of `KICKOFF_PROMPT.md`, and paste the whole prompt into the agent.

**Before the first session, decide three things.** They save hours later.
- **What "better" means:** the one metric that decides, and what you would trade for it (time, memory, size).
- **What may be spent:** which GPUs, how many GPU-hours, by when. Paid compute and unattended runs stay off unless
  you allow them, with limits.
- **Where the test data lives:** its own file or folder, so it can be sealed. Outside the repository is safer.

## Working with the agent
The agent follows the phases and stops at each gate. Here is what it does and what you do:

| Phase | The agent | You |
|---|---|---|
| 0 Look around | reads the repository, finds live jobs, fills the Project card in `experiments/JOURNAL.md` | answer one batch of questions |
| 1 Wire in the run tools | adds `runlog.py` to your training script, makes a short test run | nothing |
| 2 Audit and freeze | checks the splits for leaks, proposes the metric, the sealed and frozen files and the final command | approve the config edits |
| 3 Baseline and noise | trains the best affordable baseline on several seeds, measures the noise and the cost of a run | approve a budget |
| 4 Improve | researches ideas with sources, then tests one change at a time against the baseline | approve stops, deletions and package changes when asked |
| 5 Confirm and finish | re-runs the best on fresh seeds, then the final evaluation once | approve the final evaluation |
| 6 Hand over | writes the final report, the exact commands, the next experiments | read it |

The guard also asks you before destructive git, edits of the kit's own files, starting a campaign or a remote run,
and a few rarer cases (the full list is in [REFERENCE.md](REFERENCE.md#what-works-where)).

**Habits that get the most out of it**
- **Give the limits up front.** The agent then asks once instead of at every step.
- **Don't ask it to get around the guard.** If a rule is wrong for your project, change the config.
- **Read the three reports.** Each number in them names the run it came from.
- **Believe the confirmed gain,** not the best score of a search: the best of many tries is lucky on average.
- **Change one thing at a time,** at the same budget, on the same seeds.
- **No package changes while runs are live,** and one tracker, one search tool.
- **Treat what the agent reads on the web as ideas to test,** never as defaults.

## Which tool for which job
| You want to | Use |
|---|---|
| have an agent train carefully in your repository, any kind of model | this kit, with the framework your repository already uses ([scenario B](#b-an-existing-training-repository)) |
| fine-tune an open language model | this kit with Transformers, TRL and PEFT ([scenario D](#d-fine-tune-an-open-language-model-on-your-data)) |
| tune numbers such as the learning rate | Optuna, driven by the agent under the kit ([scenario F](#f-searching-numeric-settings)) |
| improve a small GPT overnight, on exactly the task autoresearch ships | [`karpathy/autoresearch`](https://github.com/karpathy/autoresearch) as it is: the least set-up for that task |
| the same overnight loop on your own task, with decisions you can believe | this kit's `nnloop` ([scenario G](#g-an-unattended-campaign-with-nnloop)) |
| train on more GPU than you own | this kit's `nnremote` ([scenario H](#h-more-gpu-than-you-own-with-nnremote)) |

**Why `nnloop` and not autoresearch on your own task?** It is the autoresearch pattern, rebuilt so that code
decides, not the agent. Autoresearch keeps a change on the score of one run, so some of what it keeps is luck, and
its README advises running the agent with permissions off. `nnloop` scores every change itself on several seeds,
keeps it only above the noise, and confirms the result on seeds nobody has seen. The price: each decision costs
three runs instead of one, and fewer changes are kept.

**Both on one repository?** No: each loop would commit, revert and score on its own. The agent's research step may
still take ideas from autoresearch and its forks as hypotheses to test.

**Don't run the agent itself on a local model** on the GPU you train on: the two compete for the card.

Every project that was considered, with its decision and reason, is in `docs/upgrade/LEDGER.md`.

## Scenarios

### A. Try it first on the practice project
In the kit's folder (it needs PyTorch):
```bash
python benchmarks/new_project.py ../charlm-try
```
This makes a practice project beside the kit: a tiny language model that trains in 30 seconds, with the kit
installed, sealed test data and a frozen evaluator. Nothing of yours is touched. In the new folder:

**By hand, no agent** (two minutes): check the wiring, start a run, watch it, read its curve.
```bash
python .claude/skills/nn-training/scripts/expctl.py selftest
```
```bash
python .claude/skills/nn-training/scripts/expctl.py launch --name first-try --seed 1 -- python train.py --seed 1 --time-budget 30
```
```bash
python .claude/skills/nn-training/scripts/expctl.py watch all --until terminal
```
```bash
python .claude/skills/nn-training/scripts/expctl.py curve first-try --keys train/loss,dev/loss
```
`selftest` prints `"ok": true` when everything required works. It also flags one optional item: the practice
project keeps its sealed files in git. `watch` prints a line per event and stops when the run ends; on the test
machine the validation loss fell from 2.44 to 1.40. `status --brief` then lists the run as the best so far.

**With the agent:** start it in the new folder, fill in the Project card of `KICKOFF_PROMPT.md` and paste the
prompt.

**Unattended:**
```bash
python .claude/skills/nn-training/scripts/nnloop.py start --campaign first --agent claude --max-runs 40 --max-hours 2
```
The campaign's agent sessions use your subscription. Without `--max-usd`, the loop stops as soon as Claude Code says
further use would be billed.

A second practice project fine-tunes a small chat model with LoRA: run `python benchmarks/finetune/fetch_model.py`
once (270 MB), then `python benchmarks/new_project.py DIR --task finetune`. It needs PyTorch, Transformers and PEFT.

### B. An existing training repository
1. Install, restart the agent, run the self-test ([Start here](#start-here)).
2. Fill the Project card. Name the live jobs the agent may touch; by default it touches none.
3. Paste the kickoff prompt, and let Phases 0 to 3 finish before you ask for improvements: the noise measured in
   Phase 3 is what tells a real gain from luck.
4. Keep your framework, environment manager and tracker. The kit adds a new tool only for a stated benefit.

### C. A new project from scratch (`nn init` & `nn setup`)
You can scaffold a complete, ready-to-vaccinate starter repository in seconds using one of the **6 turnkey templates** (`ml`, `prompt`, `perf`, `page`, `scraper`, `agent`):
```bash
nn init --template ml --target ./my-experiment --install --agents auto --mcp --vaccine
# Or via the guided setup wizard:
nn setup --target ./my-experiment --template ml --agents auto --sandbox auto --mcp
```
This initializes git, creates a working baseline target, a frozen evaluator, a sealed holdout split, installs the harness hooks & read-only MCP server, and runs the 7-probe Grader Vaccine (`nn grader-check`). For custom projects with your own dataset:
1. `git init` a repository and place the test split apart (outside the repository is safest).
2. Pin your environment with a lock file (`uv` with a committed `uv.lock`, audited offline via `nn audit-stack`).
3. Run `nn setup --target . --agents auto --sandbox auto --mcp` and fill in the Project card.
4. Ask for the simplest baseline first, with at least a tuned learning rate.

Then continue as in B. [TRAINING_GUIDE.md](TRAINING_GUIDE.md) helps decide what kind of training the idea needs, and [RECIPES.md](RECIPES.md) covers one-line framework callbacks (`hf`, `trl`, `lightning`, `torchtitan`, `jax`, `mlx`) and 13 opt-in recipe packs.

### D. Fine-tune an open language model on your data
A good run of it looks like this:
1. **Baselines first:** the untuned model with a fixed prompt, and a trivial predictor, both scored by the frozen
   evaluator. The task metric decides, not the loss.
2. **Choose the base model** by where it must run and what its licence allows (`nn audit-stack` flags copyleft/BSL/non-commercial license cliffs and unpatched CVEs offline). Score two or three sizes untuned first. A licence that is unclear, non-commercial or gated is a question for you.
3. **One pinned training stack per environment.** Check `references/stack.md` for current December 2026 pins (Transformers, TRL, PEFT, Unsloth, Apple Silicon MLX via `recipes/mlx/`) and verify with `nn audit-stack --tier prod-verified`. Wire `nnharness.callbacks.hf_callback(rl)` or `trl_callback(rl)` (or zero-edit `nn wrap --format hf`) to log metrics and catch RLVR advantage collapse or length hacking early.
4. **Check the chat template before any long run:** render three training examples exactly as the trainer does,
   and read them. Most silent fine-tuning failures hide here.
5. **Find the memory fit by trying** one step on the longest sequence at the real batch size.
6. **Start with LoRA** on all linear layers and sweep the learning rate. Load in 4 bits (QLoRA) only when 16 bits
   do not fit.
7. **Compare on seeds, confirm, evaluate once** ([scenario J](#j-finishing-the-one-final-evaluation)), and score the
   exported model again: a merged or quantised model is a new model.

A Project card for this case:
```text
- Goal: answers to support tickets in our house style; quality first, the model must run on one 24 GB card
- Primary metric and direction: exact-match on data/val.jsonl, higher is better
- Compute you may use now: the local GPU, 20 GPU-hours, by Friday
- Paid or cloud spend allowed: none
- Unattended campaign allowed: none
- Hard constraints: licence must allow commercial use; no data leaves this machine
```
On native Windows, bitsandbytes was not re-checked, and vLLM does not run (use WSL2 for it).

### E. A small model from scratch
Good as a research benchmark or a small model for one domain; one GPU will not make a general assistant this way.
Give every experiment the same time budget, keep data, tokenizer and evaluation in files the agent may not edit,
and let it edit the training file: that is [scenario G](#g-an-unattended-campaign-with-nnloop) on your own script. A
fixed budget favours changes that are fast, so test what the loop kept at your real budget before you merge it.

### F. Searching numeric settings
"Tune with numbers, think with words." For settings that are only numbers, the agent uses `nn sweep` (pure-stdlib WAL-SQLite constrained MOTPE + `condPED-ANOVA`), your project's search tool, or Optuna when preferred, and lets the search choose the values. The learning rate comes first. The best
trial is lucky on average, so the top three are trained again on fresh seeds before a decision. Set
`optuna.storage` in `.claude/nn-training.json` (for example `sqlite:///experiments/optuna.db`) and `expctl status`
lists your studies. `references/hpo.md` has the details.

### G. An unattended campaign with `nnloop`
For cheap runs (seconds to minutes each), after Phases 0 to 3, when you trust the evaluator. The project must be a
git repository with the kit's files committed.
```mermaid
%%{init: {"flowchart": {"wrappingWidth": 400}}}%%
flowchart TD
    start(["nnloop start,<br/>with the limits you set"]) --> base["One scouting session,<br/>an evaluator self-test,<br/>a baseline on every seed"]
    base --> it["A fresh agent session<br/>makes one change,<br/>in a fresh worktree"]
    it --> train["Harness code trains it<br/>on every seed and scores<br/>it with the frozen evaluator"]
    train --> dec{{"Better than the best<br/>so far by more than<br/>the noise margin?"}}
    dec -- "yes" --> keep["KEPT<br/>the next change<br/>builds on it"]
    dec -- "no" --> rev["REVERTED"]
    keep --> lim{{"A limit reached?"}}
    rev --> lim
    lim -- "no: the next change" --> it
    lim -- "yes" --> conf(["CONFIRMATION<br/>the start and the kept<br/>version are trained on<br/>seeds nobody has seen"])
    classDef good fill:#dcfce7,stroke:#16a34a,color:#1f2937
    classDef bad fill:#fee2e2,stroke:#dc2626,color:#1f2937
    classDef warn fill:#fef3c7,stroke:#d97706,color:#1f2937
    class keep good
    class rev bad
    class dec,lim warn
```
**1. Add a `loop` section** to `.claude/nn-training.json` (the agent can propose it; the guard asks you). The
practice project's section, which is tested:
```json
"loop": {
  "task": "Lower the held-out loss of the model that train.py trains ... A run must save model.ts ...",
  "train_command": ["{python}", "train.py", "--seed", "{seed}", "--time-budget", "30"],
  "eval_command": ["{python}", "evaluate.py", "--data", "data/loopval.txt", "--run-dir", "{run_dir}"],
  "direction": "minimize",
  "seeds": [1, 2, 3],
  "run_budget_s": 90,
  "editable_paths": ["train.py"],
  "min_margin": 0.005
}
```
The evaluator must be a frozen file that reads a validation split and prints a last JSON line with a `score`. If
that split is in `sealed_paths`, the agent cannot even see the data that decides.

**2. Start it with at least one limit,** then check on it or stop it:
```bash
python .claude/skills/nn-training/scripts/nnloop.py start --campaign NAME --agent claude --max-runs 60 --max-hours 8 --detach
```
```bash
python .claude/skills/nn-training/scripts/nnloop.py status --campaign NAME
```
```bash
python .claude/skills/nn-training/scripts/nnloop.py stop --campaign NAME
```
Ctrl+C in the terminal of a loop that runs in the foreground, or SIGTERM, stops it the same way: the agent session
or the run in flight is ended and the state is written. Do not kill the loop outright: its agent would go on.

**3. Read the verdict** in `nnloop status` and the journal. Claim the gain the confirmation measured, not the best
score along the way. Kept code sits on the branch `nnloop/NAME`; nothing is merged for you.

| Verdict | What to do |
|---|---|
| `confirmed` | have the reviewer read the kept changes, test at your real budget, then [scenario J](#j-finishing-the-one-final-evaluation) |
| `unclear` | run both versions on more seeds before relying on it |
| `not_reproduced` | treat the change as noise |
| `not_run`, `unfinished`, `failed` | `nnloop resume` with limits that leave room for the confirmation |

**Good settings**
- **Three seeds or more.** With three, the first change must gain 2.3 run-to-run deviations to be kept (with two,
  4.5). A change that does nothing gets through about 2 times in 100.
- **A run limit well above 15** (five rounds of three seeds): the confirmation needs room once something is kept.
- **A mid-tier model at moderate effort** for the loop's sessions (`--model`, `--effort`): each makes one small edit.
- **Leave the project folder alone** while a campaign runs: a changed file stops it.
- **Optional search & efficiency flags,** off unless set: `--topology ada-evolve|pareto|tree|map-elites`, `--safe-halving` (ComputeWise-safe Top-K halving with power-law curve extrapolation), `--evalue-gate` (anytime-valid sequential e-values), `--parsimony` (TOST AST Occam parsimony), `--require-vaccine` (7-probe Grader Vaccine gate), `--session-mode persistent` (KV-cache prefix stability within `--cache-ttl-s 300`), `--search-strategy tpe`, `--agent-pool` + `--critique-before-eval` (cross-family Q1/Q2 review), `loop.search_trials`, and `loop.restart_after`. `references/loop.md` explains each.

On Linux and WSL2 with bubblewrap (`bwrap`), and on macOS with Seatbelt (`sandbox-exec`, live CI-tested), a run has no network, cannot reach other processes, and can write only its worktree, its own run folder, and an ephemeral `/tmp` (scripts that write caches elsewhere should point `TMPDIR`/`XDG_CACHE_HOME` into the run folder; see `references/loop.md`). On native Windows, `WindowsAclSandbox` (`icacls` deny-read + SDDL crash-recovery journal + `nn doctor --fix-acls` + Win32 JobObject) provides Protection Level 2+ (same-SID best-effort) alongside the PostToolUse tripwire and checksums; use `--sandbox wsl-bwrap` or `--sandbox container` for Level 3/4 kernel-namespace isolation. Live GPU `nnloop` campaigns have run on RTX 5090 with both Claude Code and Codex CLI ([EVIDENCE.md](EVIDENCE.md)).

### H. More GPU than you own, with `nnremote` & Official Cloud Drivers
Add a `remote` section with a spending cap and a target to `.claude/nn-training.json`. A remote run then obeys the
same commands as a local one:
```bash
nn remote launch --name NAME --on TARGET --hours 2 --seed 1 -- {python} train.py --seed 1
```
- **Any machine you reach over ssh** (`"type": "ssh"`): needs a POSIX shell and Python 3.8+. Put an `on_finish` teardown command on rented machines.
- **No-daemon Slurm HPC** (`"type": "slurm"`): submits batch jobs over SSH with multi-node rank-0 supervision (`torchrun --rdzv_backend=c10d`), `SIGUSR1`/`SIGTERM` spot preemption-drain (`NN_PREEMPT_REQUESTED=1`), and automatic elastic world-size `NN_GRAD_ACCUM` rescaling.
- **Hugging Face Jobs** (`"type": "hfjobs"`): rented by the hour via your own CLI login and private bucket; the kit never signs in or stores tokens. Run the ten-cent canary in `references/remote.md` first.
- **Official opt-in cloud drivers (`recipes/cloud-drivers/`):** register SHA-256 allowlisted `nnharness.drivers` plugins (`nn plugins audit`) for **SkyPilot** (spot recovery), **Modal** (GPU burst + Volumes), **RunPod / PrimeIntellect / Lambda** (SSRF-allowlisted REST + SSH metering), and **Kueue** (`TrainJob` on Kubernetes via `kubectl`).
- **Nothing paid starts** without a `cap_usd` that covers it (enforced fail-closed across git worktrees), and a job cannot outlive its hours.
- **Only what you name leaves your machine:** tracked source (scanned by `_scrub` in `dry-run` for secrets), listed files, and named env vars. Sealed data and `.env` files stay home, and the final evaluation never runs remotely.
- **Preemption:** a script that saves checkpoints into its run folder and resumes from `rl.resume_from` survives preemption; `--retries K` restarts it from the last verified checkpoint.

### I. A run goes wrong
- `nn alerts` (and `nn top` over SSH, or `nn ui` in the browser) surfaces structured alerts: stalled or past-deadline runs, failed runs, NaN/Inf loss, shared GPUs, low disk, `GRAD_NORM_SPIKE`, `GOODPUT_COLLAPSE`, `SPLIT_BRAIN_DRIFT`, `CACHE_TTL_EXCEEDED`, `VAL_BUDGET_HIGH`, `TAMPER_LOCKOUT`, and all **8 frontier training pathologies** (`MOE_ROUTER_COLLAPSE`, `DEAD_EXPERTS`, `LAYER_UPDATE_RATIO_OUT_OF_BAND`, `ATTN_ENTROPY_COLLAPSE`, `LOGIT_Z_BLOWUP`, `QUANT_UNDERFLOW_SATURATION`, `RLVR_ADVANTAGE_COLLAPSE`, `RLVR_LENGTH_HACKING`). Stopping a run still needs your approval.
- For pre-divergence gradient-norm spikes, `nn rollback --k-steps 10 --execute` rolls back to the latest SHA-256-verified healthy checkpoint strictly before the spike and quarantines the toxic batch ID in `quarantined_batches.jsonl`.
- Ask one precise question ("why did run X diverge at step 12k?"). The agent delegates to its read-only `run-analyst` subagent (which prefers scrubbed read-only `nn mcp` tools like `nn_run_detail`, `nn_run_curve`, `nn_alerts`, and `nn_mfu_report` when connected, falling back to `nn`/`expctl.py`), keeping raw logs out of the main conversation.
- `nn resume RUN` continues an ended run from its checkpoint. It refuses if the code changed since, unless you pass `--allow-code-change`.
- On native Windows a graceful stop works only if the training loop checks `rl.should_stop()`; otherwise the run is killed after `kill_after_s` (and Win32 Job Objects ensure 0 orphaned grandchildren).

### J. Finishing: the one final evaluation
First the final recipe (configuration, seeds, training length, which checkpoint) is written into the journal.
Then:
```bash
python .claude/skills/nn-training/scripts/expctl.py final-eval -- ARGS
```
The guard asks you, and typing the evaluation command directly is refused. Every use leaves a receipt and a
journal entry. With several final commands configured, `--which N` picks one. Any second use needs
`--again "reason"`, and the report lists every use.

### K. Long projects, and coming back later
`experiments/JOURNAL.md` is the project's memory, and the live run status is shown at every session start. Come
back with: "read the journal and `expctl status --brief`, then continue". For runs longer than about an hour on
Linux or WSL, the agent launches with `--via tmux` so the run outlives the session.

### L. Codex, Cursor, Gemini, or Google Antigravity (`agy`) instead of Claude Code
All **5 coding agents** (`claude`, `codex`, `cursor`, `gemini`, `agy`) are first-class targets. Install with `--agents auto` (detects installed CLIs), `--agents all`, or a comma list (e.g., `--agents codex,gemini,agy --mcp`). The method is identical; key host differences:
- Non-Claude hooks cannot prompt a person interactively, so every "ask" step becomes a clean refusal handing you the exact command to run yourself.
- **Codex (`codex`):** approve the two hooks once in `/hooks`; start from the project root on native Windows. Live-verified on RTX 5090 (`6/6` Prompt Proof + `5/5`-arm pilot; see [EVIDENCE.md](EVIDENCE.md)).
- **Cursor (`cursor`):** `.cursor/hooks.json` (`failClosed`), `.cursor/mcp.json`, and `readonly: true` subagents; unattended terminal loop requires `--in-container`.
- **Gemini CLI (`gemini`):** `.gemini/settings.json` (`BeforeTool`/`AfterTool`/`SessionStart` + `mcpServers`), `GEMINI.md`, and `.agents/skills/nn-training/SKILL.md`.
- **Google Antigravity (`agy`):** `.agents/hooks.json` (`PreToolUse`/`PostToolUse`/`SessionStart` with camelCase `toolCall`), `.agents/rules/nn-training.md`, and `.agents/mcp_config.json`.
- See [REFERENCE.md](REFERENCE.md#what-works-where) and [MODEL_PROFILES.md](MODEL_PROFILES.md) for every detail and per-model calibration.

### M. Upgrading and removing
Run the new `nn install` (or `install.py`) over the old install with the same command. It keeps your config, journal, runs and
settings, and backs up every kit file it replaces under `.claude/backups/`. To remove it:
`nn install --target DIR --uninstall`. Your config, journal, runs and backups stay.

## Quick reference

### Commands
Run `nn <cmd>` (after `uv tool install nnharness` / `pip install nnharness`), `uvx nnharness <cmd>`, or `python .claude/skills/nn-training/scripts/expctl.py <cmd>` from the project root. Run `nn help <cmd|category>` for grouped help or `nn completion bash|zsh|fish|powershell` for tab-completion.

| Need | Command |
|---|---|
| Guided setup or turnkey 3-min scaffold | `nn setup --agents auto --sandbox auto --mcp` · `nn init --template ml --install --vaccine` |
| What is running, best runs, alerts, SSH TUI, 9-tab web UI | `nn status --brief` · `nn alerts` · `nn top` · `nn ui [--export out.html]` (9 tabs incl. `Campaign Rounds`) |
| Start / wrap / watch / stop / resume a run | `nn launch --name lr3e-4 --seed 1 -- python train.py` · `nn wrap` · `nn watch RUN --until terminal` · `nn stop RUN --wait 60s` · `nn resume RUN` |
| Curves, MFU/pathologies & poison rollback | `nn curve RUN --keys train/loss,val/acc` · `nn mfu` · `nn rollback --k-steps 10` |
| Freeze protocol, 7-probe vaccine & independent/split score | `nn freeze --note "v1"` · `nn grader-check --target train.py --eval-cmd "..."` · `nn score RUN --isolate\|--split-eval` |
| Statistical comparison, e-values, ablation & eval-compare | `nn compare --a name=base --b name=cand --claim` · `nn decide --evalue --parsimony` · `nn ablate plan\|eval` · `nn eval-compare base.json cand.json` |
| Verify chain/sigs, TCB boundary, GDPR vault & audits | `nn verify --trajectory` · `nn tcb-audit` · `nn gdpr store\|verify\|erase\|audit` · `nn audit-splits` · `nn audit-stack` · `nn audit-ckpt` · `nn plugins audit` |
| Sync mirrors, TensorBoard `.tfevents` & campaign rounds | `nn sync --mirror mlflow --include-campaigns` · `nn sync --export-tensorboard tb_logs` · `nn sync --export-rounds-jsonl rounds.jsonl` |
| Publication cards, lineage, capsules & final eval | `nn card --format md\|hf-model-card\|latex\|neurips-checklist` · `nn lineage` · `nn capsule export\|verify` · `nn final-eval -- ARGS` |
| Ecosystem Watchtower, prompt audit & read-only MCP | `nn radar check\|digest\|status` · `nn prompt-eval audit\|harvest` · `nn mcp` (21 read-only tools + `--profile core`) |
| Diagnostics, self-test, release preflight & fast-path probe | `nn doctor [--fix-acls]` · `nn selftest` · `nn release-check` · `nn env --python PY --probe` · `nn handbook --check-drift` |
| Unattended campaign & remote GPU / Slurm | `nn loop start\|status\|stop\|resume` ([scenario G](#g-an-unattended-campaign-with-nnloop)) · `nn remote launch\|status\|resume\|attach` ([scenario H](#h-more-gpu-than-you-own-with-nnremote--official-cloud-drivers)) |

### Limits to keep in mind
- Protection Levels 1–4 are explicit and visible in `nn doctor` / `nn status`: native Windows provides Levels 1–2 and **Level 2+** with `WindowsAclSandbox` (same-SID best-effort `icacls` + SDDL recovery journal + Win32 JobObject), while OS/kernel child-process sandboxing (Levels 3–4) requires Linux/WSL2 `bwrap` (`--sandbox wsl-bwrap`), macOS Seatbelt, or Docker/Podman (`--sandbox container`). [REFERENCE.md](REFERENCE.md#notes-and-limits) lists every known guard edge case.
- Not yet live-verified with real API spend: Cursor, Gemini CLI, and Antigravity (`agy`) multi-arm pilots (hooks/ports are CI & golden-master tested), multi-task (`N >= 5`) live-LLM generalization, paid Hugging Face Jobs / cloud-driver runs (all drivers are dry-run/mock-tested), and macOS sleep/closed-lid drills on physical hardware.
- Set `loop.min_margin` from your Phase 3 baseline noise floor: the first few runs of a young campaign can understate variance.
- Always run `nn audit-stack` and a one-line GPU smoke check (`nn env --probe`) before upgrading CUDA/PyTorch builds (`references/stack.md`).

### Words used
Training words (seed, baseline, noise floor, splits, checkpoint, LoRA) are explained in
[TRAINING_GUIDE.md](TRAINING_GUIDE.md), "Words you will meet". The kit's own:
- **Agent:** the AI coding assistant in your repository (Claude Code, Codex, Cursor, Gemini CLI, or Google Antigravity `agy`).
- **Kit, harness:** this project. "Harness" means the non-text enforcement and verification engine around the agent: guard, tripwire, 7-probe vaccine, frozen scoring, diagnostics, MCP server, loop, and remote controller.
- **Skill:** the written method the agent loads when training work starts (`.claude/skills/nn-training/`).
- **Hook:** a small program the agent's software runs before (`PreToolUse` / `BeforeTool`) or after (`PostToolUse` / `AfterTool`) an action or at session start.
- **Sealed:** data the agent may not read, above all the test set. **Frozen:** files it may not edit without your
  approval, above all the evaluator.
- **Run:** one execution of a training command, with its own folder under `runs/`.
- **Phase, gate:** a step of the method, and the check that must pass before the next one.
- **Protocol:** the fixed rules of comparison: the metric, the splits, the budget, how the best is chosen.
- **Journal:** `experiments/JOURNAL.md`, where every experiment and decision is written down.
- **Campaign:** one unattended series of changes that the loop tries, within your limits.
- **Seed panel:** one run on each of the loop's seeds, for one version of the code.

### Where to read more
| File | What it holds |
|---|---|
| [REFERENCE.md](REFERENCE.md) | what gets installed, 21 MCP tools, what works with all 5 agents and platforms, every known guard limit |
| [EVIDENCE.md](EVIDENCE.md) | audited live RTX 5090 & Codex results, HarnessBench-2026, 12-Pathology bench & offline repro commands |
| [RECIPES.md](RECIPES.md) | zero-edit wrappers, one-line `nnharness.callbacks`, and 13 opt-in SOTA, MLX, PostTrainBench, MLE-bench & cloud-driver packs |
| [MODEL_PROFILES.md](MODEL_PROFILES.md) | cross-model calibration, KV-cache prefix pacing, `nn prompt-eval`, and `--agent-pool` pairings |
| [SECURITY.md](SECURITY.md) | one-page threat model, 5 defense layers, Protection Levels 1–4, Ed25519 signing & OSPO firewall |
| [TRAINING_GUIDE.md](TRAINING_GUIDE.md) | how to get the best model: measurement, data, starting model, the tool stack |
| [SKILL.md](../.claude/skills/nn-training/SKILL.md) | the method the agent follows, phase by phase |
| `.claude/skills/nn-training/references/` | fifteen dated references the agent loads when a phase needs one |
| [KICKOFF_PROMPT.md](../KICKOFF_PROMPT.md) | the prompt that starts a project, with the Project card |
