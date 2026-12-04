# The kit's versions, compared

Written on 4 December 2026 (UTC) for the owner and for any AI that takes the work over. It compares
the kit at nine points of its history, says what changed at each, and scores each from 0 to 100.

**What is measured and what is judged.** Sizes and capabilities are read from git at each commit.
Check counts come from the records and from GitHub's job logs. The scores are my judgment by a
stated rubric, not a measurement: another reviewer would give other numbers. Compare the scores
within one column; the steps between versions say more than the absolute values.

**What a version is here.** The repository has no tags or releases, so a version is a milestone
commit. The first three lie in the kit's earlier development history, which is not public (the
records name their commit ids; [docs/README.md](../README.md) says why). From the fourth on they
are on `main`.

## 1. The milestones

| # | Version | Commit | Dates (UTC) | In one line |
|---|---|---|---|---|
| 0 | The 23 October kit | `5ea9659` | built 23 Oct, committed 10 Nov | A skill, a guard and a run controller for Claude Code |
| 1 | The first upgrade | `b7e3046` | 10–11 Nov | Native Windows, Codex and Cursor, the unattended loop, remote runs |
| 2 | Group A and round 2 | `8d53751` | 11–12 Nov | A keep rule that knows the noise; a final evaluation used once |
| 3 | Rounds 3 and 4, first public | `6978b6d` | 12–13 Nov | Search, restarts, controls, the guard in every checkout; published |
| 4 | Rounds 5 and 6 | `adeddcf` | 14 Nov | Another model's review checked claim by claim; readiness for macOS |
| 5 | Rounds 7 and 8 | `3a2bbc9` | 14–18 Nov | Generated command lines run in real shells; CI on three systems |
| 6 | Round 9 and the joined round | `94f763a` | 19–24 Nov | `compare`; Windows process faults; four sessions' work merged |
| 7 | The goal's work | `5cd68b1` | 24 Nov–2 Dec | Stops without a supervisor, stops of remote runs, the guard's open points |
| 8 | The review's ten defects (current) | `842c482` | 3 Dec | D1 to D10 of the review of 3 December repaired |

## 2. Sizes and checks

Lines are the whole lines of each file at the milestone (`git show COMMIT:PATH`). Checks are the
lines of the tests' output that begin with `PASS`, as the records give them; a count can come from
a commit near the milestone, named in the note under the table.

| # | Files | guard | expctl | nnloop | nnremote | runlog | install | Test files, lines | Checks |
|---|---|---|---|---|---|---|---|---|---|
| 0 | 36 | 468 | 2,027 | – | – | 646 | 249 | 3, 828 | 139 on Linux; native Windows stopped at its first launch |
| 1 | 166 | 933 | 2,174 | 1,105 | 921 | 681 | 513 | 7, 2,800 | no count recorded at this commit |
| 2 | 183 | 1,106 | 2,305 | 1,407 | 989 | 681 | 513 | 7, 3,296 | 509 in WSL, 502 on Windows |
| 3 | 201 | 1,563 | 2,347 | 1,729 | 999 | 699 | 691 | 7, 4,497 | 874 in WSL, 864 on Windows |
| 4 | 210 | 2,196 | 2,945 | 1,971 | 1,106 | 743 | 711 | 7, 5,986 | 968 on Windows, 1,229 in WSL |
| 5 | 214 | 2,687 | 3,128 | 2,098 | 1,124 | 743 | 711 | 8, 7,778 | 1,674 in GitHub's ubuntu-latest job |
| 6 | 216 | 3,098 | 3,891 | 2,178 | 1,126 | 759 | 711 | 8, 9,564 | 2,121 to 2,136 a job |
| 7 | 216 | 3,452 | 4,195 | 2,309 | 1,218 | 768 | 711 | 8, 11,630 | 2,366 to 2,384 a job |
| 8 | 216 | 3,521 | 4,304 | 2,471 | 1,239 | 768 | 781 | 8, 12,552 | 2,409 to 2,427 a job |

Where the counts were taken: 0, `docs/upgrade/BASELINE.md` (88 + 38 + 13); 2, `daa8cfc` on
12 Nov; 3, `0450067` (WSL) and `a62db21` (Windows) on 13 Nov; 4, `850020a` (round 5) and round 6's
record; 5, GitHub's run 44375346459 on 18 Nov; 6, runs 45455885298 and 45471455739 on 24 Nov;
7, run 46933289703 on 2 Dec; 8, runs 47210497363 and 47220075220 on 3 Dec. A job's count differs by
system and Python because some checks are skipped where a program (tmux, bubblewrap, PyTorch) is
missing.

## 3. What changed in each

### 0. The 23 October kit (`5ea9659`)

A skill for Claude Code (`SKILL.md`, 171 lines: phases with gates, and seven references on
fine-tuning, hyperparameter search, performance, resuming, the tool stack, uncertainty and
validity); a guard hook before every tool call; a session-status hook, a status line and a
read-only hook for two read-only subagents (an experiment reviewer and a run analyst); the run
controller `expctl` (launch, status, stop, watch, curve, env, hash, selftest and the supervisor);
the run-side logger `runlog.py`; an installer with six options; a block of rules for CLAUDE.md.

Not there: resuming a run, a final evaluation that can be used only once, an unattended loop,
remote runs, Codex or Cursor, native Windows (its tests stopped at the first launch), CI.

### 1. The first upgrade (`b7e3046`, 10–11 November)

- Native Windows: launch, stop and status work there.
- Codex and Cursor: hooks and agents ported; `install.py --agents`.
- `nnloop`, the unattended keep-or-revert loop, with a practice task (`benchmarks/charlm`).
- `expctl resume`; `nnremote` for runs on another machine over ssh or on Hugging Face Jobs, under
  a spending cap; a scouting step before a campaign.
- Eight more references (data, evaluation, language models, the loop, operations, optimization,
  remote runs, scouting): fifteen in all. `install.py --uninstall` and `--mcp`.
- Four more test files (ports, loop, remote, benchmarks).
- The first pilot (REPORT.md, section 2) found no edge for the kit.

### 2. Group A and round 2 (`8d53751`, 11–12 November)

- The loop keeps a change only when a one-sided test against the noise pooled over all seed
  panels says so, by a margin; the agent may decline a step; the frozen evaluator tests itself
  first; the kept line is confirmed on fresh seeds at the end; a near miss gets a second look.
- `expctl final-eval`: the final evaluation runs once, with a hash-chained receipt.
- The guard covers every worktree of the repository.
- Two guides for people: [GUIDE.md](../GUIDE.md) and [TRAINING_GUIDE.md](../TRAINING_GUIDE.md).
- The campaign of 12 November kept two changes of eleven; on fresh seeds the validation loss went
  from 1.6948 to 1.6407, a gain of 0.054 against a margin of 0.013.

### 3. Rounds 3 and 4, and the first public version (`6978b6d`, 12–13 November)

- Round 3: a numeric search inside the loop (`search_trials`); a restart from an earlier commit
  after a stall (`restart_after`); a fine-tuning practice task (`benchmarks/finetune`); reads
  retried where Windows refuses to open a file.
- Round 4: the guard reads search calls (Grep, Glob); `install.py --worktrees` registers the guard
  in the repository's other checkouts; `controls`, runs that cannot have learned the task, which
  the evaluator's self-test must score no better than their floor; installer faults repaired.
- The front page, the guide's diagrams and the MIT licence; the first public commit.

### 4. Rounds 5 and 6 (`adeddcf`, 14 November)

- Round 5: another model's 22 recommendations were checked claim by claim into 89 ledger rows (37
  adopted and built, 29 rejected, 19 undecided, 4 held; [LEDGER.md](LEDGER.md)). Evaluators are
  harder to fool; five ways past the guard were closed; sealed files stay out of a run's snapshot
  whatever the pattern; `loop.eval_writable`; `expctl audit-splits` counts the records that splits
  share.
- Round 6: readiness for macOS, built without a Mac (eight findings); the guard knows zsh's
  patterns; the test workflow for GitHub.
- The front page was cut to 155 lines and [REFERENCE.md](../REFERENCE.md) took the detail.

### 5. Rounds 7 and 8 (`3a2bbc9`, 14–18 November)

- Round 7: `tests/test_guard_live.py` builds command lines from parts, asks the guard, and runs
  those that pass in a real shell. Before any repair, 185 of 901 lines that passed in bash printed
  or copied the sealed file or changed the frozen file. Four guard holes and three controller
  faults were repaired; an independent review found fifteen faults, all repaired.
- GitHub's workflow runs the tests on Ubuntu, Windows and macOS with the oldest and the newest
  Python each offers: six jobs, the first run on 15 November.
- Round 8: six findings held at least in part (routine refusals marked for the loop, a
  redirection's target read, a lock on the ledger, large frozen files hashed in full, saving under
  `torch.compile`, a margin 13 % too small after a second look), then readings and repairs until
  18 November.

### 6. Round 9 and the joined round (`94f763a`, 19–24 November)

- Round 9, in one code commit (`b593bd0`): the guard asks about patches and archives, reads the
  program text given to nine more interpreters, and closes a hole in its rule for `tee`;
  `expctl compare` (paired by seed, or Welch's test, with a verdict); findings on a learning curve
  (`curve`).
- Two faults under a virtual environment's Python on Windows repaired: a supervisor that never
  started, and a killed run that read as running.
- A program's name in quotes; repairs of the launcher, of the lookup of programs and of the start
  folder; refusals for batch files; four sessions' branches merged.
- The proof pilot of 20 November found the kit ahead of the bare agent on neither practice task.

### 7. The goal's work (`5cd68b1`, 24 November–2 December)

- A stop works when the run's supervisor is gone; a stop's `--kill-after` reaches a remote run; the
  remote controller's record names its own start time, so a stop finds the right process.
- The guard's open points from the earlier rounds were worked through.
- A guard row that hits the guard's 12-second limit on a busy machine is asked once more, and the
  tests print a `NOTE` line for it.

### 8. The review's ten defects (`842c482`, 3 December, current)

A review of 3 December confirmed fourteen defects, D1 to D14. Ten were repaired in five commits,
each with checks that fail on a copy without the repair (93 such altered copies), after six fresh
readers:

- controller, `b9c5019` (D7, D8, D9): launches take turns under a lock; status begins with what
  needs a look now; a named run is found however old;
- guard, `2fbbd6e` (D2, D3, D4): its 12 seconds begin before the input is read; the input is read as
  UTF-8; no answer is lost to a stream;
- installer, `f547cc0` (D5): each file is replaced whole; a second install within a second keeps
  backups of its own;
- loop, `f405485` (D1, D6, D10): a signal ends the step in flight and stops the campaign; a ledger's
  cut-off last line is mended;
- remote, `c915a8a` (D6, D10): the money ledger's rows stand on lines of their own and reach the
  disk, and a refusal names the line.

D11 to D13 are open; the documents' part of D14 was done on 4 December and the installer's part is
open ([HANDOVER.md](HANDOVER.md)).

## 4. Scores

The rubric is the one of the review of 14 November (REPORT.md, "The review that came first"), kept
so that scores stay comparable:

| Part | Points | What earns them |
|---|---|---|
| Protecting the result | 25 | Sealed data, frozen files and the final evaluation stay out of the agent's reach, by construction where possible |
| Sound keep-or-revert decisions | 15 | Decisions that know the noise, the number of things tried and the power |
| Measured effect on results | 15 | Evidence that the kit makes outcomes better or safer than working without it |
| What it can do | 15 | Run control, the loop, remote runs, search, comparisons, reports |
| Verification | 15 | Tests, CI, live runs on each claimed system and agent, independent readers |
| Agents and platforms | 5 | Claude Code, Codex, Cursor; Linux, Windows, macOS, WSL2 |
| Documentation | 10 | Accurate, findable, short enough to use |

| # | Protection /25 | Decisions /15 | Effect /15 | Capability /15 | Verification /15 | Platforms /5 | Docs /10 | **Total** | Given on 14 Nov |
|---|---|---|---|---|---|---|---|---|---|
| 0 | 6 | 2 | 0 | 6 | 4 | 1 | 4 | **23** | 32 |
| 1 | 8 | 5 | 1 | 11 | 6 | 3 | 5 | **39** | – |
| 2 | 10 | 9 | 4 | 12 | 7 | 3 | 6 | **51** | 61 (`6e01543`) |
| 3 | 11 | 10 | 4 | 13 | 8 | 3 | 7 | **56** | 71 (`920bddd`) |
| 4 | 12 | 11 | 4 | 13 | 9 | 3 | 7 | **59** | 76 (`2666faf`) |
| 5 | 15 | 12 | 4 | 13 | 11 | 4 | 7 | **66** | – |
| 6 | 16 | 13 | 4 | 14 | 12 | 4 | 7 | **70** | – |
| 7 | 17 | 13 | 4 | 14 | 12 | 4 | 7 | **71** | – |
| 8 | 18 | 13 | 4 | 14 | 12 | 4 | 7 | **72** | – |

The review of 14 November scored commits near the milestones, named in brackets (the same commit
for version 0). It also gave 56 to `b7b7652` (11 November, after group A), 62 to `0f23999` (round
3), 68 to `00be575` (round 4) and 76 to `bc96015`.

What moved each step:

- 0 → 1 (+16): what it can do (the loop, remote runs, resuming, three agents) and native Windows.
- 1 → 2 (+12): decisions that know the noise, the confirmation, the evaluator's self-test, the
  receipt of the final evaluation, and the first confirmed gain.
- 2 → 3 (+5): search, restarts, controls, the guard in every checkout.
- 3 → 4 (+3): evaluators harder to fool, five guard holes closed, the split audit.
- 4 → 5 (+7): the generated live test found and closed the largest gap in protection; CI on three
  systems.
- 5 → 6 (+4): `compare`, more interpreters read, the Windows process faults repaired.
- 6 → 7 (+1) and 7 → 8 (+1): stops in corner cases, remote stops, ten confirmed defects repaired.

## 5. Why today's scores are lower than those of 14 November

1. **Faults found later.** Round 7's generated test (15 November) found that the guard of
   14 November let 185 of 901 generated lines through in bash that printed or copied the sealed
   file or changed the frozen file. Every later round's readers found more, and the review of
   3 December found defects that all earlier versions had; the loop, for one, did not end its agent
   when it was interrupted. The review of 14 November could not know these.
2. **The pilots.** The proof pilot of 20 November found the kit ahead of the bare agent on neither
   task, which weighs on the measured effect.
3. **A higher top of the scale.** Full marks now assume layers that were not on the table on
   14 November: the agent's own sandbox in attended sessions, scores computed by the frozen
   evaluator, a check of the project after each tool call, and a measured rate of what the guard
   stops.

## 6. What holds the current version down

- **Measured effect, 4 of 15.** Two pilots found no edge; what the guard prevents was never
  measured; the keep rule's error rates come from simulations whose scripts are not in the
  repository.
- **Protection, 18 of 25.** The guard reads a command's text, and every round of independent
  readers found holes in it. Attended sessions have the guard alone; confinement exists only for
  the loop, on Linux and WSL2; nothing looks at the project after a tool call.
- **Verification, 12 of 15.** No live Codex, Cursor or Mac session; the Hugging Face route never
  ran against the real service; the tests are eight long files with no way to run one check.
- **Documentation, 7 of 10.** The guides are accurate, but the records hold over 40,000 lines, the
  safety model is spread over them, and until 4 December no page described the code for someone
  who changes it.

The documents added on 4 December 2026 (this page, [ARCHITECTURE.md](../ARCHITECTURE.md),
[NEXT.md](NEXT.md) and [HANDOVER.md](HANDOVER.md)) are not scored: I wrote them. What would raise
the score is in NEXT.md; my estimate of the level its plan can reach is about 90, and the measured
effect is the part that decides it.

## 7. Every day on `main`

The last first-parent commit of each UTC day; the days missing had no commit on `main`.

| Day | Commit | Files | guard | expctl | nnloop | nnremote | Test lines |
|---|---|---|---|---|---|---|---|
| 13 Nov | `ca614f7` | 201 | 1,563 | 2,347 | 1,729 | 999 | 4,499 |
| 14 Nov | `adeddcf` | 210 | 2,196 | 2,945 | 1,971 | 1,106 | 5,986 |
| 15 Nov | `8fbec1c` | 214 | 2,546 | 3,128 | 2,085 | 1,124 | 7,424 |
| 16 Nov | `cd01579` | 214 | 2,606 | 3,128 | 2,085 | 1,124 | 7,505 |
| 17 Nov | `413a8c6` | 214 | 2,635 | 3,128 | 2,098 | 1,124 | 7,646 |
| 18 Nov | `3a2bbc9` | 214 | 2,687 | 3,128 | 2,098 | 1,124 | 7,778 |
| 19 Nov | `e587b4f` | 214 | 2,687 | 3,128 | 2,098 | 1,124 | 7,778 |
| 20 Nov | `81634a3` | 216 | 2,889 | 3,638 | 2,112 | 1,125 | 8,620 |
| 21 Nov | `f08b6dd` | 216 | 2,972 | 3,767 | 2,131 | 1,126 | 9,067 |
| 22 Nov | `1bac8d0` | 216 | 3,008 | 3,767 | 2,131 | 1,126 | 9,152 |
| 24 Nov | `b6a30ce` | 216 | 3,098 | 3,903 | 2,194 | 1,126 | 9,650 |
| 29 Nov | `cc325a9` | 216 | 3,098 | 3,907 | 2,273 | 1,133 | 9,875 |
| 1 Dec | `e62a042` | 216 | 3,452 | 4,190 | 2,309 | 1,133 | 11,248 |
| 2 Dec | `5cd68b1` | 216 | 3,452 | 4,195 | 2,309 | 1,218 | 11,630 |
| 3 Dec | `842c482` | 216 | 3,521 | 4,304 | 2,471 | 1,239 | 12,552 |

## 8. How these numbers were made

Read-only git commands, run on 3 and 4 December 2026, which anyone with the public repository can
repeat for the commits from `6978b6d` on:

- files: `git ls-tree -r --name-only COMMIT | wc -l`;
- lines: `git show COMMIT:PATH | wc -l`;
- what each version can do: the `def cmd_*` functions and the `add_argument("--…")` calls of each
  program at each commit, and the test files and references it holds;
- check counts: the records named under the table in section 2, and the logs of GitHub's jobs,
  counting the lines that begin with `PASS` between a file's start and its `RESULT:` line.
