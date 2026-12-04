# What would make the kit much better

Written on 4 December 2026 (UTC) for the owner and for any AI that takes the work over. It draws on
a deep review and plan of 3 December 2026, a longer file that is not in git (whether it goes in is
the owner's decision), and is brought up to date: ten of the fourteen defects that review confirmed
were repaired the same day ([VERSIONS.md](VERSIONS.md), version 8).

Labels: **[read]** read in the code; **[reader]** found by a fresh reader of the code; **[web V]** a
source a web reader checked on 3 December 2026, not read again since; **[web U]** a source not
verified. Everything else is my judgment, and the efforts are my estimates: **S** is about one
working session of an agent with its tests, **M** two to four, **L** a week or more. Nothing here
costs money or metered usage unless the row says so.

## 1. The answer in short

The kit's engineering is ahead of its evidence. Its guard, run controller, receipts and statistics
are careful, and its documents state null results openly. But nothing shows yet that it makes
outcomes better or safer: two pilots found no edge, and what the guard prevents was never measured.
Its protection reads the text of commands, which every round of readers has got past somewhere.

So: stop making the guard cleverer. Add three layers that do not read text (a check of the project
after every tool call, scores computed by the frozen evaluator, and the agent's own sandbox), then
measure what the kit prevents and what it costs. Present the kit as the integrity layer for
agent-run training, usable beside any loop, not as one more loop.

## 2. Where the kit stands

**Keep.** A guard that fails closed at every level, with one rule set for three agents and three
systems and messages that say what to do instead; Codex and Cursor never get a question they cannot
show [read]. Atomic writes, process keys that survive clock steps, one supervisor per run, a locked
hash-chained receipt for the final evaluation, a spending cap that reserves under a lock, deadlines
by the larger of two clocks [reader]. In the loop, code decides; the evaluator tests itself; the
margin is corrected for few runs; fresh seeds are drawn only for the confirmation [reader]. CI on
three systems with the oldest Python and the Mac's own, pinned actions, no network or accounts;
generated command lines run in real shells; an upgrade over a real old version [reader].

**The eight limits.**

| # | Limit | Evidence |
|---|---|---|
| 1 | No evidence of value | The pilot of five against five runs found no edge (-0.0075, p = 0.28) and could only have shown one above 0.0154 [reader]. Violations prevented, false claims and lost work were never measured. The keep rule's error rates come from simulations whose scripts are not in the repository [read] |
| 2 | Protection reads text where it matters most | Attended sessions on every system, and the loop on macOS and native Windows, have the guard alone. The kit writes no sandbox settings and has no hook after a tool call [read]. `compare` takes its values from the runs' own files [read] |
| 3 | The guard is costly | 3,521 lines; each command is read in many forms per shell; rules have no IDs, and the loop acts on how a reason's text begins [reader]. The file is compiled from source at every call [read]. Its test rows each start a process [reader] |
| 4 | The loop decides little per budget | The smallest gain found four times in five is about 2.3 to 3 standard deviations; about one campaign of pure noise in nine keeps something; the confirmation finds a gain of two deviations one time in two [reader] |
| 5 | Adoption has friction | No version, tag or changelog [read]. The first try needs PyTorch and nothing checks for it [read]. Metrics need a changed training script. No recipes, no report for people |
| 6 | Much never ran for real | No agent session, training, sleep or loop on a Mac. Codex and Cursor never ran live. The stand-ins for the agents, ssh and the jobs service were never compared with the real programs [reader]. No Slurm |
| 7 | Development is expensive | `test_kit.py` is one long `main()` with no way to run one check [read]; a full pass takes 15 to 26 minutes in CI. CI cancels nothing, saves no results and has no nightly run [read]. The records hold over 40,000 lines |
| 8 | It rests on one person | Code and tests come from the same process. Python 3.8 has been out of support since October 2024 |

## 3. The recommendations, ranked

Each names what to build, why, the technique it rests on, when it is done, and its size.

### 3.1 Finish the confirmed defects (S to M; no decision needed)

- **D11**: a run's source hash is taken before its snapshot is copied, and a loop run records the
  main checkout's state, not its worktree's [reader]. Hash what was copied; hash the folder the run
  starts in.
- **D12**: a campaign counts as alive by its process number alone; errors are JSON in some paths and
  plain text in others; records carry no schema version; `status` gets slower with every run ever
  made [reader]. Use a process key as `expctl` does, one error path, a version in every record, and a
  summary file for ended runs; add `expctl ls` by tag, state and metric.
- **D13**: an exception in `test_kit.py` ends the file without a result line and leaves runs alive,
  and four files leave their temporary folders [reader]; a wait that times out returns nothing, and
  twelve calls of `wait_for` in `test_kit.py` drop its result [read]. Part of 3.2.
- **D14, the installer's part**: the installer's last line says to paste `KICKOFF_PROMPT.md` without
  saying that the file is in the kit's folder, not in the project [read]. Name its path. (The
  documents' part was done on 4 December.)

**Done when** each repair has a check in the tests' own style that fails on a copy without it.

### 3.2 A test runner and CI hygiene (L, in S steps)

Shared helpers in `tests/kitlib.py`; stable check IDs; `try/finally` in every file; `main()` of
`test_kit.py` cut along its numbered sections, one commit each; `tests/run.py` with a filter, a
quick and a full tier, and parallel groups; all in the standard library. In CI: cancel superseded
runs, one step per test file with its own time limit, saved logs and a results file, and a nightly
run that adds Python 3.10 and 3.12 and a random seed for the generated command lines.

**Why**: a repair costs a full pass today, and one exception hides the rest. **Done when** one group
runs alone in under a minute, the quick tier in under two, and the set of check IDs is the same
before and after each cut.

### 3.3 Scores computed by the frozen evaluator: `expctl score RUN` (M)

The frozen evaluator scores a run's checkpoint in its own process. `compare` prefers these scores,
says where each value came from, and warns when "best" was picked on the split being compared.

**Why**: in attended sessions the number that decides is the training script's own [read]. Recent
research on agents that do research found reward hacking arising by itself in 30.5 % of open tasks
across 17 models, and names the defence: keep the metric outside the agent's control and compute it
again independently (arXiv 2609.28614) [web V]. **Done when** a run whose files claim more than its
checkpoint earns shows the evaluator's score and a warning.

### 3.4 A tripwire after every tool call, and a record that can be verified (M, Trial)

A hook after each tool call compares the frozen files, the kit's files and the hook settings with
the last state the user approved. On a change it tells the agent to stop and ask, and `compare`,
`final-eval` and the loop refuse until the user freezes again. Beside it, an integrity record: a
hash chain over launches, results, scores, comparisons and re-freezes, claim files for every
comparison, and `expctl verify`.

**Why**: it catches a change by any route, on every system, without reading a command; Claude Code
now offers hook events after each call and after a batch of calls [web V], and the kit uses only
two events today [read]. **Kill test**: more than 20 ms added at the 95th percentile, a write
scenario of 3.6 missed, or a false alarm when real sessions are replayed. **Done when** `verify`
fails on a changed result, a removed line, and a claim without its runs.

### 3.5 The agent's own sandbox for attended sessions (M, Trial)

`install.py --sandbox` writes the agent's sandbox settings: `denyRead` for the sealed paths,
`denyWrite` for the frozen files and the kit. The protection level (1 the guard; 2 plus the tripwire
and evaluator scores; 3 plus a sandbox; 4 plus labels out of the repository's reach) is printed at
install, by `selftest`, in the status line and at session start, so that a missing sandbox is no
longer a sentence in a long text.

**Why**: then a child process cannot read or change those files, whatever its command looked like.
Claude Code's sandbox offers these settings per project on macOS, Linux and WSL2, not on native
Windows, and does not cover the built-in Read tool, so the guard stays; Anthropic's sandbox-runtime
uses Seatbelt on macOS and bubblewrap on Linux, with an alpha for Windows [web V]. **Kill test**: GPU
training fails inside it (CUDA under WSL2, MPS on a Mac), the hooks stop running, or a read through
a child process gets through. Needs Claude Code under WSL2 or the MacBook.

### 3.6 Evidence (M; the real-agent part is metered)

- A protection benchmark: scripted scenarios for the stand-in agent, run on three systems with each
  layer on and off, reporting "stopped before, seen after, not caught" per layer and system. The
  scenarios are the tests' own rows and their smallest variations.
- A replay of the tool calls of recorded real sessions through the guard, counting its questions and
  refusals: the guard's cost to a user, which is unmeasured.
- Reliability drills with stand-ins: kill the supervisor, the run, the controller; step the clock;
  fill the disk; tear a ledger line; resume. Sleep and a closed lid need the MacBook.
- `docs/EVIDENCE.md`: what was measured, how, the numbers and what was not; every sentence of the
  front page's pitch tied to a test, a measurement or "not shown", and the headline changed to match.
- On the owner's yes each time: a `claude plugin eval` suite that runs each case with and without the
  kit, with graders on tool use and file state and a cost cap (billed per run) [web V]: does the
  skill start, does the agent stop at a refusal or rephrase, does it report noise as a gain. Ten
  sessions an arm show 60 % against 10 %; a score difference of 0.9 % needs about 29 an arm [reader].
  Planted faults for the reviewer subagent, whose independence is assumed.

### 3.7 One decision engine (M to L)

The loop's keep rule and `compare` are two implementations with different defaults: the loop does
not pair by seed, `compare` does [reader]. Make them one module of pure functions, offered to any
loop as `expctl decide`. Put the simulator in the repository and run it as a test under normal,
heavy-tailed, unequal and seed-correlated noise, with an A/A mode on real baseline runs, so that the
front page's 2.1 to 2.3 % can be reproduced by one command. Before a campaign, print the smallest
gain it can find four times in five. Let `compare` count the code versions tried on the metric since
the last final evaluation (Trial). Techniques: staged tests with error spending, false-discovery
control for a stream of keep decisions, shrinking a gain for having been selected.

### 3.8 The guard: rule IDs, a golden master, a speed budget (M)

An ID for every rule; one table for the word lists that are written several times; a decision as a
kind, a rule ID and a text, so that the loop reads the kind and not the wording. A golden master
(the old and the new guard decide alike on every test row and on 10,000 generated lines) is the gate
for any refactoring of the guard; without it, do not refactor. Print the median and the 95th
percentile of a call in every CI job, set a budget after two weeks, then read each line once. A
table of small planted changes to the guard, the keep rule and the controller, each of which must
make a check fail, run nightly (mutation testing as a gate).

### 3.9 Versions, a changelog and releases (S to M; the owner's word for a tag)

A version in the programs and in the install manifest with the source commit; `install.py
--version`; shown by `selftest`; `CHANGELOG.md` with a part on the guard's behaviour; a schema
version in every record, with an unknown one refused by a message; upgrade and removal tested from
each release. A tag builds an archive, its SHA-256 sums and an attestation on GitHub [web V], and the
front page installs from a tag. **Why**: nobody can tell which guard a project runs.

### 3.10 Effortless first use (S to M each)

A one-minute demo without PyTorch (`selftest`, two seeds and a change, `compare` says noise, a read of
test data refused), which is also CI's end-to-end campaign; `expctl doctor` (Python, the agents'
versions against those last verified, hooks, sandbox, PyTorch and GPU, git, disk, file locks on a
shared file system, the clock, each line with its repair); `expctl report`, one Markdown and one
HTML page that loads nothing; metrics read from the Hugging Face Trainer's state file and
Lightning's CSV log without changing the script (Trial); `docs/SECURITY.md` on one page,
`docs/RECIPES.md`, "Notes and limits" cut to what holds today, SKILL.md near 80 lines; a notifier for
a run's end, an alert and a campaign's stop; a dry run that lists what a remote run uploads.

### 3.11 A stronger loop, once 3.7's simulator exists (Trials)

A keep rule in up to three stages with error spending and an early stop for hopeless changes; a test
paired by seed where the seed explains much of the variance; a shadow split scored only at the
confirmation; the noise of the evaluation items in the margin; a robust pooled scale; a
confirmation that adds fresh seeds in steps; coarser feedback to the worker (one study found one
bit of feedback enough to find strong models, arXiv 2606.11045 [web V]); near-duplicates in
`audit-splits`. Each has a kill test in
the simulator. Nothing here is built before 3.6 has numbers.

### 3.12 Reach

The MacBook: the steps of PROGRESS.md's entry "The MacBook Pro", then 3.5 and the drills there, when
the owner says the words. Codex and Cursor live, one guarded session each (installs and accounts are
the owner's). A drift canary: each release names the agent versions it was verified with, `doctor`
warns on a newer one, and `selftest --live` makes one short real call (metered). A Slurm target, only
with a cluster to verify it on. A canary on the paid jobs service (paid, cents). The stop on the
remote side when the controller is gone.

### 3.13 The working tools in the repository (S to M)

How to read a CI run, wait for runs, search for private details (its word list stays out of git) and
check the records; `docs/dev/` with the shell pitfalls, the runners' differences and how a guard
repair is verified; static gates in CI (compile under 3.8 with warnings as errors, every documented
command checked against the programs' help, links). **Done when** a fresh session elsewhere can read
a CI run and verify a guard repair from the repository alone.

## 4. The first ten steps

1. ~~D1: the loop ends its agent~~ (done, `f405485`, 3 December).
2. ~~The other repairs of D2 to D10~~ (done, 3 December).
3. `tests/kitlib.py`, a filter for one group, CI hygiene, and D13 (3.2).
4. D11, D12 and the installer's part of D14 (3.1).
5. `expctl score` (3.3).
6. The tripwire (3.4).
7. A version, a changelog and a first tagged release (3.9; the tag on the owner's word).
8. The protection benchmark (3.6).
9. The evidence page and the headline (3.6).
10. The demo and the doctor (3.10); then the sandbox trial on the MacBook (3.5, 3.12).

## 5. Considered and not recommended now

| Candidate | Decision | Why, and what would reopen it |
|---|---|---|
| The guard rewritten on a shell parser | Hold | Three shells, no parser in the standard library for two; a parser does not see what a program does. Reopen when the layers of 3.3 to 3.5 are measured |
| A bytecode cache for the guard | Assess | Saves compile time, adds a file that could be replaced. Decide with 3.8's numbers |
| pytest, a package layout | Reject | 3.2 gives selection, isolation and parallel groups without a dependency. Reopen when outside contributors arrive |
| Moving `docs/upgrade/` out of the tree | Not now | Freeze the records instead; the owner's call |
| A live dashboard; an MCP server | Hold | `expctl report` meets the need without a service |
| Tree search, parallel candidates | Hold | Until 3.11 shows that the search, not the decision, is the limit |
| Anytime-valid tests | Assess | Staged tests are the simpler step; reopen for campaigns past about 50 decisions |
| Thresholdout, rotating validation splits | Reject | They cost data |
| More agent hosts | Hold | Until the three are verified live |
| Python 3.9 as the floor | Assess | When the runner image loses 3.8 or a library feature is needed |
| A sandbox on native Windows | Assess | The known one is an alpha that needs an elevated install [web V] |
| Signed attestations per run | Assess | After the integrity record; needs keys |
| Less specific refusals | Assess | One study found detailed rejections doubled evasion, 40.5 % against 20.3 % (arXiv 2609.28614) [web V]; the messages stay until real-agent runs measure rephrasing |
| A plugin instead of the installer | Reject | A plugin cannot ship permission rules or sandbox settings, and its hook goes when it is disabled. A thin plugin that starts the installer: Assess, once releases exist |

## 6. Risks, and what would change the plan

- Native Windows, where the kit is developed, has no sandbox to use: there the plan ends at the
  tripwire (level 2), and a read of sealed data by a permitted program stays possible.
- The free evidence uses a scripted stand-in. It shows what the kit catches, not what real agents
  try; that needs about thirty metered sessions an arm.
- 3.2 and 3.8 pay back only if later steps happen, and 3.8 touches the most sensitive file. The
  golden master is its safety net.
- **What would flip it**: if GPU training does not work inside the agent's sandbox, confinement
  stays with the loop and 3.3, 3.4 and labels out of reach carry the plan. If real-agent runs show no
  difference in behaviour on a suite of temptations, freeze the guard as it is and present the kit
  as operations, statistics and receipts.

## 7. What needs the owner

1. The records policy: freeze REPORT.md and PROGRESS.md as history and keep a changelog, one-page
   decision records and GitHub issues from here, or go on as now.
2. A first tagged release (a new kind of publication).
3. The MacBook, when the owner says "I am on my Macbook pro, continue the testing".
4. A yes for each metered or paid step (the real-agent suite, the reviewer's planted faults, the drift
   canary's live call, the jobs canary), with its size named beforehand.
5. Installs and accounts: Claude Code under WSL2, Codex, Cursor.
6. Whether the longer plan of 3 December goes into git, and where.

## 8. Comparable projects

Of twelve projects looked at on 3 December 2026, most run a keep-or-discard loop or a tree search;
two check the agent's actions in part; one seals its evaluator and four protect it in part [web V;
some cells of that comparison are unknown]. Worth reading: evo (tree search with parallel
subagents), AI Scientist-v3 (a sealed evaluator, a container per phase), Arbor (merges only above a
held-out margin), pi-autoresearch (an advisory noise score) [web V]. What this kit has and they lack
is integrity: checks on actions, protection of the test set, a decision that knows the noise, and a
spending cap.

## 9. Sources

Inside the repository: [ARCHITECTURE.md](../ARCHITECTURE.md); [REFERENCE.md](../REFERENCE.md)
("What works where", "Notes and limits"); [REPORT.md](REPORT.md) (the proof pilot, round 9's
proposals, point 84); [LEDGER.md](LEDGER.md); GitHub's runs 47210497363 and 47220075220.

Outside, as a web reader gave them on 3 December 2026, not read again since:

- Claude Code's hooks, plugin-evals and sandbox pages at code.claude.com, and its changelog [web V].
- github.com/anthropics/sandbox-runtime [web V].
- arXiv 2609.28614 (23 September 2026), 2609.00069 (30 August 2026), 2606.11045 (9 June 2026)
  [web V]; 2603.11337, 2608.30724, 2611.21251 [web U].
- docs.pypi.org/attestations [web V].
- Comparable projects, as GitHub showed them: karpathy/autoresearch, davebcn87/pi-autoresearch,
  uditgoenka/autoresearch, leo-lilinxiao/codex-autoresearch, evo-hq/evo, WecoAI/aideml,
  alchaincyf/darwin-skill, microsoft/RD-Agent, SakanaAI/AI-Scientist-v3, RUC-NLPIR/Arbor,
  greyhaven-ai/autocontext [web V].
