# How the kit works

For an AI or a person who will read, change or extend the kit. It describes `main` at `842c482`
(3 December 2026), checked against the code on 4 December 2026. Where this page and the code
disagree, the code is right: correct the page in the same commit.

To use the kit, read the [front page](../README.md) and the [guide](GUIDE.md). For every detail of
behaviour and every known limit, read [REFERENCE.md](REFERENCE.md). For the history, read
[the versions compared](upgrade/VERSIONS.md) and the records under `docs/upgrade/`. To take the work
over, read [the hand-over](upgrade/HANDOVER.md).

## 1. What the kit is

A kit that a coding agent (Claude Code, Codex or Cursor) works with when it trains or fine-tunes
neural networks in a user's repository. It trains nothing itself. It gives the agent:

- **a guard**, a hook that answers every tool call with allow, ask or refuse, so that the agent
  does not read the sealed test data, change the frozen evaluation code, run the final evaluation
  more than once, or destroy runs and work by mistake;
- **a run controller**, `expctl`, that starts each training run detached from the session, from an
  immutable copy of the code, under a supervisor that enforces a deadline and records how the run
  ended, so that runs outlive the session and every result names the code that produced it;
- **decisions that know the noise**: `expctl compare` and the loop's keep rule;
- **an unattended loop**, `nnloop`, in which code, not the agent, decides whether a change is kept;
- **remote runs**, `nnremote`, on another machine over ssh or on Hugging Face Jobs, under a cap;
- **a procedure** for the agent: a skill with seven phases and gates, fifteen dated references, two
  read-only subagents, and a block of rules in the project's instruction file.

The guard calls itself "a seatbelt against mistakes, not a sandbox": it stops an agent that errs
or cuts corners, not a determined attacker, because it reads the text of a call and cannot see a
path that a program builds while it runs. Only the loop, on Linux and WSL2, runs inside a sandbox.

Standard library only; Python 3.8 to 3.15; Linux, macOS, Windows and WSL2; MIT licence.

## 2. This repository and an installed project

This repository holds the kit's source, its tests and its records. `install.py` copies the kit into
a user's project, "the target", and everything the agent uses lives there afterwards.

| In this repository | In the target |
|---|---|
| `.claude/hooks/` (4 files) | the same paths, registered in the agent's hook settings |
| `.claude/agents/` (2 files) | the same paths, ported to Codex's and Cursor's forms where those agents are chosen |
| `.claude/skills/nn-training/` (SKILL.md, 15 references, 4 scripts, a journal template) | the same paths; `.md` files get the interpreter's command written in |
| `.claude/nn-training.json` (51 lines) | merged: missing keys added, the user's values kept, new `harness_paths` appended |
| `settings.fragment.json` | merged into `.claude/settings.json`: permissions, the two hooks, the status line |
| `instructions-block.md` | a marked block in `CLAUDE.md`, or in `AGENTS.md` (imported by `CLAUDE.md`) when Codex or Cursor is chosen |
| `.claude/skills/nn-training/templates/JOURNAL.md` | `experiments/JOURNAL.md`, where none exists |
| `mcp.json` | merged into `.mcp.json` with `--mcp` only |
| `install-legacy.json` | not installed: hashes of the files earlier kit versions installed, so an upgrade knows them |
| `KICKOFF_PROMPT.md` | not installed: the prompt the user fills in and pastes to start a project |

The installer records the hash of every file it owns in `.claude/nn-training.manifest.json`. The 27
files of the three copied folders are "the installed kit files": a change to one of them needs its
tests and a run of the installer over an earlier install.

The repository tracks no `.claude/settings.json`, so a session in a fresh clone is not guarded by
the kit. Other folders: `tests/` (section 14), `benchmarks/` (two practice tasks, `charlm` and
`finetune`; `new_project.py`, which makes a practice project; `pilot.py`, which compares an agent with
this kit, with the 23 October kit and with no kit), `docs/`, `.github/workflows/tests.yml`.

## 3. The parts

| File | Lines | What it is | Where to start reading |
|---|---|---|---|
| `.claude/hooks/nn_guard.py` | 3,521 | The guard | `run`, `main`, `calls_from`, `Ctx`, `check_bash`, `check_path_tool`, `check_readonly`, `respond` |
| `.claude/hooks/nn_readonly.py` | 30 | The read-only subagents' hook | calls `nn_guard.run(argv + ["--readonly"])` |
| `.claude/hooks/nn_session_status.py` | 67 | At session start: the runs' status, the sealed and frozen paths | `expctl.build_status`, `expctl.brief_text` |
| `.claude/hooks/nn_statusline.py` | 128 | Claude Code's status line (`install.py --statusline`) | |
| `scripts/expctl.py` | 4,304 | The run controller | the `cmd_*` functions, `launch_run`, `cmd_supervise`, `load_run`, `build_status` |
| `scripts/runlog.py` | 768 | What a training script uses to report | `RunLog`, `hf_callback`, `lightning_callback` |
| `scripts/nnloop.py` | 2,471 | The unattended loop | `Campaign.run`, `iteration`, `margin`, `confirm` |
| `scripts/nnremote.py` | 1,239 | Remote runs | `cmd_launch`, `op_control`, `reserve`, `Ssh`, `HfJobs` |
| `install.py` | 781 | Installer, upgrade and removal | `install`, `uninstall`, `Plan`, `merge_settings`, `guard_elsewhere` |

`scripts/` is `.claude/skills/nn-training/scripts/`. Line counts are those of `842c482`. Find a
function with `grep -n "def NAME"`: line numbers move with every commit, so the documents name
functions, not lines.

## 4. Words used throughout

| Word | Meaning |
|---|---|
| sealed path | A glob of files the agent must not read: the test split, its labels (`sealed_paths`) |
| sealed token | A string that stands for sealed data; a call that names one is refused (`sealed_tokens`) |
| frozen path | Files the agent must not change: the evaluation code, the split files (`frozen_paths`) |
| harness path | The kit's files and the agents' settings; an edit is asked about (`harness_paths`, 15 by default) |
| final-eval command | The command that scores the test split (`final_eval_commands`). Typed directly it is refused; `expctl final-eval` runs it, once |
| run | One training process started by `expctl launch`, with a folder of its own under `runs_dir` |
| snapshot | The copy of the source in a run's `src/`, which is first on `PYTHONPATH`; sealed files are never copied |
| source hash | What identifies the code a run started from: the commit and the uncommitted diff, or the files' hashes outside git |
| supervisor | The detached `expctl _supervise` process that starts, watches and ends one run |
| campaign | One session of the loop, under limits, with its own folder and ledger |
| seed panel | The seeds on which every version in a campaign is trained (`loop.seeds`) |
| keep rule | The test that decides whether a change is kept (section 9) |
| ledger | An append-only JSON-lines file whose rows are chained by hashes: the loop's, and the remote spending cap's |
| receipt | The hash-chained record of final evaluations |
| unattended | Nobody can answer a question: Codex, Cursor, `NN_UNATTENDED=1`, Claude Code's permission modes `bypassPermissions` and `dontAsk`. What would be asked is refused |

## 5. A tool call through the guard

### Wiring

- **Claude Code**: `PreToolUse` with the matcher `*`, a 20-second timeout and `onFailure: "block"`.
  The command is `python3 -c "import os,runpy;runpy.run_path(...)"`, which runs
  `.claude/hooks/nn_guard.py` under the folder in `CLAUDE_PROJECT_DIR`. `SessionStart` (matcher
  `startup|resume|clear|compact|fork`, 30 seconds) runs `nn_session_status.py`.
- **Codex**: `.codex/hooks.json` with `PreToolUse` (`nn_guard.py --agent codex`) and
  `SessionStart`. Codex runs a project's hooks only after the user trusts the project and approves
  each hook once in `/hooks`.
- **Cursor**: `.cursor/hooks.json` with `beforeShellExecution`, `beforeReadFile` and `preToolUse`
  (`nn_guard.py --agent cursor`, `failClosed`) and `sessionStart`; `.cursor/cli.json` gets deny
  rules for `.env*`, the hooks, the configuration and `.cursor/hooks.json`.
- **The read-only subagents** (`experiment-reviewer`, `run-analyst`; tools Read, Grep, Glob, Bash)
  register `nn_readonly.py` in their own front matter. It runs the guard with `--readonly`, and the
  guard also treats a call as read-only when the payload's `agent_type` names one of them.

### The steps

`run()` is the last net around `main()`: any exception becomes exit code 2 with the reason on
stderr, which every agent takes as a refusal.

1. **A timer starts first.** A thread sleeps `LIMIT = 12` seconds. If the checks have not answered
   by then, it answers "ask" (the guard could not finish checking the call). Whichever of the two
   takes the lock first answers.
2. **The input** is read from stdin as bytes and decoded as UTF-8 JSON. Input it cannot read is
   refused with exit code 2.
3. **The agent** is known by `--agent claude|codex|cursor`, or by `cursor_version` in the payload.
4. **The calls.** `find_root` finds the project; `calls_from` turns the payload into a list of calls
   in Claude Code's vocabulary: Bash (also Codex's and Cursor's shells and PowerShell), Read, Edit,
   Write, Grep, Glob, one call per file of an `apply_patch`, and `Other` for MCP and other tools,
   whose arguments are checked as paths (an MCP tool's whole text and the folders it is handed are
   checked as well). Cursor's events without a tool name become Bash or Read calls. A shape it does
   not know is refused as unreadable.
5. **The context.** `Ctx` loads the configuration, finds the checkouts to protect (the session's
   root, the main checkout of a worktree under `.claude/worktrees/`, and every other checkout of the
   repository) and merges into one set the sealed, frozen, harness and final-eval lists of all their
   configurations, the strictest holding in all. It resolves paths through links. An unreadable
   `.claude/nn-training.json` turns every call except a read of that file into "ask".
6. **The checks.** For a read-only subagent `check_readonly` comes first: any write, signal or
   launch is refused. Shell calls go to `check_bash`, file tools to `check_path_tool`. An internal
   error in a check adds "ask"; so does a wildcard that matches more files than the guard can walk.
7. **The answer.** `respond` joins the answers: refuse beats ask beats allow, and the reasons are
   joined after "nn-training guard:". `nobody_to_ask` turns "ask" into "refuse" in an unattended
   session. Refusals that the loop treats as routine begin with one of the texts in `ROUTINE`.
8. **Out.** Claude Code gets `hookSpecificOutput` with `permissionDecision` and its reason; Cursor
   gets `permission`, `user_message` and `agent_message`; Codex gets the reason on stderr and exit
   code 2. Every checked call is appended to `.claude/state/guard.log`; where `NN_GUARD_BEACON`
   names a file, one line per call goes there too (the tests use it).

### What it refuses and what it asks about

The authoritative list is the docstring at the top of `nn_guard.py`. In short:

- **Refused**: reading a sealed path or naming a sealed token; Edit or Write inside an active run's
  folder; hook input that cannot be read; a read-only subagent's writes, signals and launches; the
  configured final-evaluation command typed directly.
- **Asked**: a mention of a sealed path; a recursive or wildcard sweep over a folder that holds
  sealed data; `expctl final-eval`; `expctl audit-splits` where anything is sealed; edits to frozen
  files, the kit's files, git's own files and git settings that start programs; kill and stop;
  deleting runs or checkpoints; a shell's writes into an active run's folder; destructive git; any
  `git push`; switching branches or pulling while a run executes from the working tree; dependency
  changes while runs or external jobs are live; paid compute started directly; a download piped
  into a shell; decoded text that reaches a shell or an interpreter; a notes file run as code.

`check_bash` reads a command in the forms each shell may give it (bash, zsh, PowerShell, cmd),
follows nested shells, `-c` strings, encoded commands, here-documents and the program text handed
to interpreters, and resolves the paths it finds through links and every checkout. It reads text:
that is its strength (it can explain and ask) and its limit (section 16).

### When something goes wrong, it refuses or asks

| What happens | Answer |
|---|---|
| The guard raises an exception, or cannot be loaded | exit code 2: refused; the settings' `onFailure: "block"` and `failClosed` cover a crash |
| The input cannot be read | refused |
| The configuration cannot be read | ask, except for a read of the configuration |
| A check fails inside | ask |
| A wildcard matches more files than it can walk | ask |
| No answer within 12 seconds | ask |
| Nobody can be asked | every ask becomes a refusal |

## 6. A run's life

### Launch

```
expctl launch --name NAME --note "HYPOTHESIS" [--seed S] [--gpus 0] [--deadline 6h] [--via tmux] -- CMD...
```

`cmd_launch` holds the lock `<runs_dir>/.launch.lock` (it waits up to two minutes) around
`launch_run`, so two launches take turns. `launch_run` then:

1. checks, each with an exit code of its own: free disk below `min_free_disk_gb` (exit code 3);
   on a resume, source that differs from the run resumed (2); the same command on the same source
   already running (4; `--allow-duplicate`); a requested GPU in use (5; `--share-gpu`); a snapshot
   that fails (6);
2. records provenance: the commit, the uncommitted diff (`src.patch`, up to 5 MB), the frozen files'
   state;
3. copies the source into `src/` (files up to `snapshot.max_file_mb`; sealed files never);
4. writes `manifest.json` (schema `expctl.manifest/v1`): the command, the folder, the seed, the GPUs,
   the deadline, the grace time, `kill_after_s`, the snapshot and the frozen state;
5. starts the supervisor detached: `python expctl.py _supervise RUN_DIR`, on Windows without a
   console window, elsewhere in a session of its own. `--via tmux` starts it inside tmux instead.

### Supervision

`cmd_supervise`:

- creates `stdout.log` exclusively, so a second supervisor for the same run finds it and starts
  nothing;
- starts the command in `src/` (for a snapshot run) with the run's environment, without a console
  window on Windows and in a session of its own elsewhere, and keeps the machine awake where it can;
- writes `pid.json`: the process ids, start times and keys of the run and of itself, and the time
  of the record;
- every 2 seconds checks the deadline plus grace, by the larger of the wall clock and the monotonic
  clock, and `stop.json`. Either sends SIGTERM to the run's first process and, after `kill_after_s`,
  SIGKILL to its group. It ignores SIGHUP and stops the run the same way on its own SIGTERM or
  SIGINT;
- writes `exit.json` (return code, signal, end, duration, why it stopped, whether it had to kill)
  as its last act, retried up to 15 times.

A run gets these variables: `EXP_RUN_DIR`, `EXP_RUN_ID`, `EXP_SOURCE_HASH`, `EXP_PROJECT_ROOT`,
`EXP_SEED`, `EXP_DEADLINE`, `EXP_RESUME_FROM`, `EXP_LAUNCH_TS`, `PYTHONUNBUFFERED`,
`CUDA_VISIBLE_DEVICES`. Paths to shared files (an Optuna database, the data) are built from
`EXP_PROJECT_ROOT`; the training code must use `EXP_SEED`.

### A run's folder

`<runs_dir>/<run_id>/`, with a run id `YYYYMMDD-HHMMSS-<name>-<4 hex>` in the machine's local time:
`manifest.json`, `src/`, `src.patch`, `pid.json`, `stdout.log`, `supervisor.log`, `heartbeat.json`,
`metrics.jsonl`, `env.json`, `config.json`, `result.json`, `exit.json`, `stop.json`, and
`study_heartbeat.json` for a study whose trials log elsewhere.

### What a training script does

`runlog.py` is vendored into the project (copied, for example to `tools/runlog.py`) and wraps the
training loop:

```python
with RunLog(...) as rl:
    for step in ...:
        rl.log(...)                 # metrics.jsonl and the heartbeat
        rl.checkpoint(...)          # where checkpoints go: rl.path(...)
        if rl.should_stop():        # a stop request or the deadline
            break
```

Leaving the block writes `result.json` with the state `completed`; `interrupted` or `timeout` when
`should_stop()` ended the loop (a stop request, the deadline); `failed` with the exception; `pruned`
for Optuna's `TrialPruned`. `hf_callback` and `lightning_callback` adapt the Hugging Face Trainer
and Lightning; `RunLog.for_trial(trial)` serves Optuna. A resumed run loads from `rl.resume_from`.

### States

`load_run` looks at the processes first and reads the records after them (a process that is gone
has written all it ever will):

- `result.json`'s state counts when there is one (unless a live heartbeat is newer: a resume in
  place);
- else `exit.json`: return code 0 with a heartbeat but no result is `incomplete` (the process ended
  without its exit hooks); 0 without either is `completed`; no return code is `failed` (it could not
  start); a signal or the supervisor's kill is `interrupted`; any other code is `failed`;
- else, with a process recorded: alive (or its supervisor still finishing) is `starting`, `running`
  or `stalled` by the heartbeat's age against `heartbeat_stale_seconds` (900 by default); gone is
  `lost`;
- else `running` by a fresh heartbeat, or `unknown`.

A process counts as the run's only where its start time, and on Linux a process key, match the
record: process ids are given out again. Active states: `starting`, `running`, `stalled`. Ended:
`completed`, `failed`, `pruned`, `timeout`, `interrupted`, `incomplete`, `lost`.

### The other commands

| Command | What it does |
|---|---|
| `status [--brief] [--run ID]` | Runs, best results, alerts (most urgent first), GPUs, disk, Optuna studies; JSON without `--brief` |
| `watch RUN\|all --until terminal\|alert --max-time 25m` | One JSON line per event; exits when the runs end, on an alert, or at the time limit |
| `stop RUN --wait 60s` | Writes `stop.json`; the supervisor ends the run. With no supervisor left, `stop` ends the run's processes itself, after checking they are the run's |
| `resume RUN` | A new run that loads the old one's checkpoint; refused when the source changed |
| `curve RUN --keys a,b --points 40` | The learning curve, shortened, with `findings`: signs of common faults, each with its numbers |
| `compare --a RUNS --b RUNS [--tried N]` | The difference with its interval and a verdict; paired by seed where it can, else Welch's test; `--tried N` after picking among N variants; reads only |
| `final-eval [-- ARGS]` | The configured final evaluation, once, with a hash-chained receipt; `--again REASON` for a recorded second use |
| `audit-splits [--key FIELD]` | How many records the splits share: counts only |
| `hash` | Provenance of the working tree |
| `selftest` | Is the harness wired up: hooks registered, the guard deciding, the protocol configured |
| `env --python PY [--probe]` | Environment facts; `--probe` tries CUDA, bf16, flash attention, fused AdamW and `torch.compile` |

## 7. The agent's side

- **SKILL.md** (213 lines): the tools table, then seven phases with gates, each gate's outcome
  written into the journal: 0 reconnaissance (read-only), 1 harness integration, 2 validity audit and
  protocol freeze, 3 baseline and noise floor, 4 improvement loop, 5 confirmation and final
  evaluation, 6 hand-off. Then the run contract, design rules, budget, the final report, when to
  proceed, ask or stop, and the configuration.
- **references/** (15 files): data, evaluation, fine-tuning, hyperparameter search, language models,
  the loop, operations, optimization, performance, remote runs, resuming, scouting, the tool stack,
  uncertainty, validity. Each is dated; versions in them must be checked again before use.
- **The two subagents**: `experiment-reviewer`, a sceptical reviewer of methods and claims, and
  `run-analyst`, which reads logs and answers one question. Both are read-only by the guard.
- **The rules block** (`instructions-block.md`): the rules every session follows, with the priority
  "protect existing work > validity > honesty > the user's instructions and budget > better metrics >
  speed".
- **At session start** the status hook prints the runs and the sealed and frozen paths. The optional
  status line shows the most recent active run with its progress, metric and time left, and warns
  when a run looks stalled.
- **KICKOFF_PROMPT.md**: the user fills in its Project card and pastes it; it asks for reports at the
  ends of phases 2 and 3 and of the campaign.

## 8. The configuration

`.claude/nn-training.json`. Editing it needs the user's approval, and the guard asks.

| Key | Default | Meaning |
|---|---|---|
| `runs_dir` | `runs` | Where run folders go |
| `journal` | `experiments/JOURNAL.md` | The journal |
| `metric` | name, direction, select | What "best" means |
| `heartbeat_stale_seconds` | 900 | A heartbeat older than this makes a run `stalled` |
| `min_free_disk_gb` | 20 | A launch is refused below it |
| `kill_after_s` | 120 | From SIGTERM to SIGKILL |
| `snapshot` | mode `copy`, `max_file_mb` 50 | How the source is copied |
| `sealed_paths`, `sealed_tokens`, `frozen_paths`, `final_eval_commands`, `splits` | empty | The protocol (section 4) |
| `harness_paths` | 15 globs | The kit's files and the agents' settings |
| `python` | the interpreter | Shown in suggested commands |
| `external_jobs` | empty | Jobs outside `expctl` that count as live |
| `optuna` | storage, studies | Studies shown by `status` |
| `limits` | top 5, failures 5, active 10, recent 5, alerts 12 | How much `status` lists |
| `loop` | absent | The loop's settings (section 9) |
| `remote` | absent | Remote runs' settings, the spending cap (section 10) |

## 9. A campaign (`nnloop`)

```
nnloop start  --campaign NAME --agent claude|codex|cursor --max-runs N [--max-hours H] [--max-gpu-hours G]
              [--max-usd D] [--max-tokens T] [--model M] [--effort E] [--no-scout] [--detach]
nnloop resume --campaign NAME [new totals]      nnloop status [--campaign NAME]      nnloop stop --campaign NAME
```

The project must be a git repository with the kit committed, and the configuration must have a
`loop` section: `task`, `train_command`, `eval_command`, `direction`, `seeds`, `run_budget_s`,
`editable_paths`, `min_margin`, `noise_mult`, `confirm`, `search_trials`, `restart_after`,
`controls`, `protected_data`, `link_paths`, `eval_writable`, and time and failure limits
([references/loop.md](../.claude/skills/nn-training/references/loop.md) explains each). It refuses
to start without a limit, and with a limit it cannot measure.

`Campaign.run` does, in order:

1. **Checks** (`verify`): the evaluator, the data, the harness files and the dependency pins are
   what they were at the start; this is repeated at every run and session.
2. **Baseline** on every seed of the panel, then a **self-test** with known answers before any agent
   usage is spent: the seeds must not all score the same; the evaluator gives a run the same score
   twice, no score to an empty folder or to one with only a run's records, the run's score to a copy
   whose records claim other values; each control run scores no better than its floor.
3. **Scouting**: one session lists hypotheses, unless `--no-scout`.
4. **Iterations**, until a stop: a fresh worktree `.claude/worktrees/nnloop-NAME` at the best commit;
   a fresh headless agent session (`NN_UNATTENDED=1`) that makes one change and commits it on the
   branch `nnloop/NAME`; checks of the commit (`vet`: a tamper scan of the change, the transcript and
   the guard's record, duplicates, no change, compiling); one repair turn where it does not compile
   or its first run failed early; the change on the first seed, then on the rest of the panel; the
   keep rule; a ledger row; the worktree dropped. `search_trials` lets the harness try numeric
   settings; `restart_after` goes back after a stall.
5. **The keep rule** (`margin`, `pool`, `second`): the mean gain over the panel must exceed
   `max(min_margin, t × sd × sqrt(1/c + 1/b))`, where `sd` is the run-to-run deviation pooled over every
   full seed panel of the campaign and `t` is Student's multiplier for the false-keep rate that
   `noise_mult` (default 2, about 2 %) gives with a known deviation. A near miss gets a second look on
   a second panel.
6. **The end**: a limit, `nnloop stop`, a signal, an exhausted search or failures in a row. The best
   commit and the starting one are then trained on seeds no decision has seen (`confirm`: confirmed,
   unclear, not reproduced, not run, unfinished, failed). The stop's ledger row is written before the
   state that says stopped; then the journal entry.

Records: `experiments/loop/NAME/` with `state.json`, the hash-chained `ledger.jsonl`, `loop.log` and
one `iter-NNN/` folder per iteration; each run's `loop_eval.json`. Iteration statuses: keep,
inconclusive, discard, invalid, crash, no_change, agent_error, duplicate, declined, unfinished.

**Agents.** Claude Code runs as `claude -p --permission-mode dontAsk` with an explicit tool list and
no shell; Codex as `codex exec --json --ephemeral -s workspace-write`; Cursor only with
`--in-container`.

**What is enforced where** (the table in references/loop.md, "What is enforced, and where"): with
bubblewrap on Linux and WSL2 a run and the evaluator have no network, a read-only file system apart
from their own folders, the sealed data hidden and a process namespace of their own. On Windows,
macOS and Linux without bubblewrap the same files are checksummed at every run and session and the
change is scanned, so a change is caught at the next check, not prevented.

## 10. A remote run (`nnremote`)

`nnremote launch|resume|attach|status`. A local run folder mirrors the remote run, and a detached
local controller (`op_control`) keeps it in step: it packs a bundle (`.nnremote-bundle.tar.gz`,
its SHA-256 in the manifest), starts the run through a transport (`Ssh`, or `HfJobs` for Hugging
Face Jobs), follows it and pulls its files, so `expctl status`, `curve` and `stop` work on the mirror.
Money: `reserve` books each launch's estimate in `.claude/state/remote-ledger.jsonl` under a lock held
from the read to the write, against `remote.cap_usd`; a launch that would pass the cap is refused.
At the end the last pull compares SHA-256 sums before anything remote is removed.

The ssh route ran once for real (Windows into WSL, 11 November 2026). The Hugging Face route has
run only against a stand-in.

## 11. Install, upgrade, removal

```
python install.py --target PATH [--agents claude,codex,cursor] [--dry-run] [--uninstall] [--statusline]
                  [--mcp | --no-mcp] [--runs-dir DIR] [--python-cmd CMD] [--worktrees]
```

`install()` in order: warnings (not a git repository; an interpreter path with a space or a
quote); the three folders copied; the configuration merged; per agent, Claude Code's settings
merged, Codex's hooks and a pointer skill under `.agents/skills/`, Cursor's hooks and deny rules;
the agents ported; MCP servers with `--mcp` only; the rules block; the journal where missing; the
runs folder in `.gitignore`; files that an earlier version installed and this one does not are
removed only if unchanged, else kept and named; the manifest; with `--worktrees` the guard is
registered in the repository's other checkouts.

`Plan` writes each file whole (a temporary file, then a rename) after a backup of the old one, in
a backup folder of its own per install. `--dry-run` prints the plan and writes nothing. The
installer's own git calls switch off `core.fsmonitor` and git's hooks. Removal takes out what the
manifest owns and is unchanged, the kit's hook entries and the rules block, and keeps every file
the user edited.

## 12. What the kit writes in a project

- `<runs_dir>/<run_id>/`: section 6.
- `experiments/JOURNAL.md`: the journal, which the agent keeps.
- `experiments/loop/NAME/` and, while an iteration runs, `.claude/worktrees/nnloop-NAME/`.
- `.claude/state/guard.log`: every checked call.
- `.claude/state/frozen-hashes.json`: hashes of large frozen files.
- `.claude/state/final-eval/receipt.jsonl` (a copy is kept in git's common folder) and
  `split-audits.jsonl`.
- `.claude/state/remote-ledger.jsonl`: the spending cap's ledger.

Variables the kit reads: `CLAUDE_PROJECT_DIR` (the hook command), `NN_UNATTENDED` (nobody to ask),
`NN_GUARD_BEACON` (a file for one line per checked call). Variables a run gets: section 6.

## 13. Where it runs, and what backs each claim

| Claim | What backs it |
|---|---|
| The tests pass on Ubuntu, Windows and macOS with the oldest and newest Python | GitHub's six jobs, on every push |
| It works on native Windows and in WSL2 | real use on the development machine: runs, campaigns, the pilots, the installer over a real install |
| macOS | GitHub's jobs only: no agent session, training, sleep or loop has run on a real Mac |
| Codex and Cursor | the ports and the guard's answers, tested with stand-ins; neither has run a live session |
| Remote runs over ssh | one real run |
| Hugging Face Jobs | a stand-in only |
| The loop's sandbox | bubblewrap, on Linux and WSL2 only |

The full matrix is in [REFERENCE.md](REFERENCE.md), "What works where".

## 14. Tests and CI

Eight files in `tests/`, run in this order: `test_runlog_units`, `test_kit`, `test_review_fixes`,
`test_ports`, `test_loop`, `test_remote`, `test_benchmarks`, `test_guard_live`.

```bash
for t in test_runlog_units test_kit test_review_fixes test_ports test_loop test_remote test_benchmarks test_guard_live; do python3 tests/$t.py; done
```

- No framework and no packages: each file's `check(cond, msg)` prints a line that begins with
  `PASS` or `FAIL`, and the file ends with `RESULT: ALL PASS` or the failures. `SKIP` lines name
  checks skipped where a program (tmux, bubblewrap, PyTorch) is missing. A `NOTE` line names a guard
  row that was asked a second time after the guard's 12-second limit on a busy machine.
- Stand-ins: `tests/fake_agent.py` (an agent for the loop), `fake_ssh.py`, `fake_hf.py`; five
  fixture files.
- `test_ports` covers the installer (install, upgrade over the 23 October version, removal) and the
  guard's answers for each agent; `test_guard_live` builds command lines from parts, asks the guard
  and runs in a real shell those that pass (`python3 tests/test_guard_live.py SEED COUNT` for another
  sample).
- `.github/workflows/tests.yml`: six jobs (ubuntu-24.04 with Python 3.8, ubuntu-latest 3.x,
  windows-latest 3.8 and 3.x, macos-latest 3.x and the Mac's own `/usr/bin/python3`), pinned
  actions, no network or accounts, a 60-minute limit. On 3 December 2026 a job took 15 to 26
  minutes and ran 2,409 to 2,427 checks (run 47220075220).

How a change is verified in this project:

1. While working, run the one test file or the one group of checks that covers it.
2. Add checks in the tests' own style, and make sure each fails on a copy of the code without the
   change (an "altered copy").
3. For a change to the guard or the controller, run `tests/test_kit.py` on Linux or WSL as well as
   on Windows before the commit; after a guard commit, run all eight files.
4. For a change to the guard or the loop, have one fresh, read-only reader check the diff for
   correctness before the full run.
5. Push to the test branch, read all six jobs, then bring `main` forward.

## 15. Design rules

- Standard library only, and nothing that Python 3.8 lacks.
- Fail closed: an error refuses or asks, never allows.
- Messages in plain words that say what to do instead.
- Writes are atomic (a temporary file, then a rename) and retried where Windows refuses a file.
- A process is the same process only by its id and its start time, and on Linux its key.
- Deadlines count by the larger of the wall clock and the monotonic clock.
- One supervisor per run, by an exclusive file.
- Ledgers are append-only and hash-chained; a cut-off last line is mended and said, not trusted.
- In the loop, code decides, not the agent.
- The installer never overwrites a file the user edited without a backup and a note.
- Records and comments are dated in UTC.

## 16. Known limits

The list that holds is [REFERENCE.md](REFERENCE.md), "Notes and limits". The ones that shape the
design:

- The guard reads text. A program that builds a path while it runs is not seen, and every round of
  independent readers has found commands it misread.
- Attended sessions have the guard alone on every system; only the loop on Linux and WSL2 is
  confined.
- In attended sessions the number that decides comes from the training script's own records.
- Nothing looks at the project after a tool call.
- The tests are long files without a way to run one check; a full pass takes a quarter of an hour
  or more.

[upgrade/NEXT.md](upgrade/NEXT.md) proposes what to do about each.

## 17. Where to look

| To change | Start at |
|---|---|
| What the guard says to a shell command | `check_bash` and its helpers (`readings`, `named`, `reaches_sealed`, `sweeps_sealed`, `inner_code`, `decoded`, `saves`, `git_runs`); rows in `tests/test_kit.py`, `tests/test_review_fixes.py` and `tests/test_guard_live.py` |
| What it says to a file tool | `check_path_tool`, `names_sealed` |
| A new agent or payload shape | `calls_from`, `TOOL_NAMES`, `respond`, `nobody_to_ask`; the installer's `codex_hooks`, `cursor_hooks` |
| What a run records | `launch_run`, `cmd_supervise`, `RunLog` |
| How a run's state is read | `load_run`, `build_status`, `brief_text` |
| Stopping | `cmd_stop`, `signal_leader`, `signal_group`, `same_process` |
| Comparisons | `cmd_compare`, `curve_findings` |
| The keep rule | `Campaign.margin`, `pool`, `unpool`, `second` |
| What a campaign checks in a change | `Campaign.vet`, `scan`, `code` |
| The campaign's end | `Campaign.confirm`, `Campaign.run` |
| Remote money | `reserve`, `ledger`, `book` |
| Installing | `install`, `Plan.put`, `Plan.write`, `merge_settings` |
