# Hand-over: taking the work over

Written on 4 December 2026 (UTC) for the next AI, or person, who continues the work on this
repository. It says where things stand, what to read, what comes next, how work is done here, and
what needs the owner's word. The owner is the person who gave you this repository to work on.

## 1. Where things stand

- **The code** is that of `842c482` (3 December 2026). All eight test files passed there in all six
  of GitHub's jobs, on the test branch (run 47210497363) and on `main` (run 47220075220), with 2,409
  to 2,427 checks a job. This page and the three documents written with it came after that code, on
  4 December, in a commit that changed documents and one docstring of `tests/test_kit.py` alone.
- **The branches.** `main` is the public state. `test/round-9` is the test branch: a change is pushed
  there first, all six jobs are read, and then `main` is brought forward to the same commit by a
  fast-forward. `test/round-8` and `test/rounds-6-7` are history. Leave every other branch alone: it
  belongs to other work.
- **The history** is in [VERSIONS.md](VERSIONS.md): nine versions from the 23 October kit to now,
  scored 23 to 72 by my judgment. The full record of every round is [REPORT.md](REPORT.md)
  ("Read this first", points 1 to 85) and [PROGRESS.md](PROGRESS.md).
- **Open defects**: D11, D12 and D13 of the review of 3 December, and the installer's part of D14
  ([NEXT.md](NEXT.md), section 3.1).
- **Never run for real**: an agent session, training, sleep or loop on a Mac; Codex or Cursor live; a
  Hugging Face job against the real service.

## 2. Read in this order

1. [README.md](../../README.md): what the kit is for a user.
2. [docs/ARCHITECTURE.md](../ARCHITECTURE.md): how it works, part by part.
3. This page.
4. [NEXT.md](NEXT.md): what would make it much better, ranked, with reasons.
5. [VERSIONS.md](VERSIONS.md): how it got here.
6. [PROGRESS.md](PROGRESS.md): its head (the reading order of the earlier sessions), "Standing
   decisions" (the owner's words of November with their readings), "Not done, and why" and
   "Questions for the user". It is long: read those parts, not the whole.
7. [REPORT.md](REPORT.md), "Read this first": only the points you need.
8. [docs/REFERENCE.md](../REFERENCE.md) whenever you need a detail of behaviour.

PROGRESS.md says to read `docs/upgrade/PROMPT.md` first. That file is the task of November 2026 and
is kept out of git on purpose, because it describes the machine the upgrade ran on. If your
checkout lacks it, the owner has it; the work that is open now is on this page.

## 3. The next work, in order

1. The first steps of a test runner (`tests/kitlib.py`, a filter for one group), CI hygiene, and D13
   (NEXT.md 3.2): three parts, each finished and committed on its own.
2. D11, D12 and the installer's part of D14 (NEXT.md 3.1).
3. `expctl score`: scores computed by the frozen evaluator (NEXT.md 3.3).
4. The tripwire after each tool call (NEXT.md 3.4).
5. A version, a changelog and a first release (NEXT.md 3.9); the tag needs the owner's word.
6. The protection benchmark and the evidence page (NEXT.md 3.6).
7. The demo without PyTorch and `expctl doctor` (NEXT.md 3.10).
8. The sandbox trial on the MacBook (NEXT.md 3.5), when the owner says the words in section 7.

If the owner names other work, theirs comes first. Each item is finished when its changes are
committed with checks in the tests' own style, the test files that cover it pass, the records say
what was done and what was not verified, and the owner has a report.

**Questions open with the owner.** Ask each once, plainly, when it blocks you, and not again in the
same form:

- whether the tests' second try for a guard row that hit the guard's 12-second limit stays (the
  `NOTE` lines, since `0c51b5f` on 2 December);
- the records policy: freeze REPORT.md and PROGRESS.md as history, or go on as now (NEXT.md,
  section 7);
- a first tagged release;
- whether the longer plan of 3 December goes into git;
- each metered or paid step, and each install or account.

## 4. How work is done here

**Code.**

- Standard library only, nothing that Python 3.8 lacks; Linux, macOS, Windows and WSL2.
- The kit is the owner's: make the smallest change that does the job, and keep the design rules of
  ARCHITECTURE.md, section 15.
- Tests go into the kit's own files and style (`check(cond, msg)`, `PASS`/`FAIL` lines, `RESULT:`).
  Make each new check fail on a copy of the code without the change (an "altered copy") before you
  trust it.
- The guard is the most sensitive file. Before refactoring it, build the golden master of NEXT.md
  3.8. Have one fresh, read-only reader check a guard or loop change for correctness before the
  full test run. Put made-up commands to the guard for its decision only, never run them, and do
  not search for ways past it beyond what the kit's own tests do.
- For a change to the guard or `expctl`, run `tests/test_kit.py` on Linux or WSL as well as on
  Windows before the commit; after a guard commit, run all eight test files. On Windows,
  `wsl.exe -l -q` lists WSL's distributions; where there is none, say that the Linux run is missing.
- A change to one of the 27 installed kit files needs its tests and the installer's tests
  (`tests/test_ports.py`: install, upgrade over the 23 October version, removal).

**Git and GitHub.**

- Work on a branch of your own: the one your session was started on, if it was made for your work,
  or else a new one from the current `main`; never on a branch that another session made. Commit
  subjects say what changed in plain words, with the area first ("Loop: a signal ends the step in
  flight and stops the campaign"); the body says why, in lines of up to 100 characters.
- Commit under the identity that the recent commits on `main` use (a GitHub no-reply address),
  with dates in UTC (`TZ=UTC` in a POSIX shell). Check: `git log -1 --format=%cI` ends in `Z` or
  `+00:00`.
- Never write a person's name or e-mail address, a path of the machine you run on, a session's id,
  anything shaped like a token, or a time zone or offset from UTC into a public file. Search the diff
  and the commit messages for these before every push.
- Before a push: fetch, and compare `main`, the test branch and your branch with what you started
  from; other sessions may have pushed. Push the test branch first, read all six jobs, then bring
  `main` forward by a fast-forward. Never force-push or rewrite pushed history. The kit's
  development history before `6978b6d` is not public and is never pushed.
- A macOS job can be cancelled with no step run because GitHub found no machine (its notice names
  the capacity of its macOS runners). That is not a test failure: save the other jobs' logs, then
  ask once for that job again (`gh run rerun RUN --failed`).
- Reading a job's log: a check is a line that begins with `PASS` or `FAIL`; a test file ends at its
  `RESULT:` line; count `NOTE` and `SKIP` lines too. The word "Traceback" alone is no failure: one
  passing check quotes the traceback of a missing PyTorch.

**Records.** Until the owner decides the records policy: one numbered point per round in REPORT.md's
"Read this first" and a working entry in PROGRESS.md, both by insertion only, with "(Added on DATE:
...)" notes instead of rewriting; every date in UTC; each claim with its evidence (a test count, a
run id, a commit); what was not verified, and who did not verify it.

## 5. What needs the owner's word

Ask first, and if nobody can answer, leave the action undone and list it in your report:

- any push, to any branch, and any re-run or cancellation of a job on GitHub;
- a tag or a release;
- deleting anything: files, branches, folders, runs, your own scratch files included;
- paid or metered work: a campaign or comparison with real agent sessions, `claude plugin eval`, a
  Hugging Face job, a live `selftest`;
- installing a package; creating an account, a key or any other identity;
- anything in the owner's other repositories or installs of the kit;
- committing the longer plan of 3 December;
- changing the machine's settings (its clock, services, network, disk cleanup).

## 6. Pitfalls the records know

- GitHub's runners differ from a development machine: Windows may create symlinks and gives the
  temporary folder a short (8.3) name; macOS reaches its temporary folder through `/private`;
  Ubuntu 24.04 has no bubblewrap, so the loop's sandbox checks skip there; no runner has PyTorch.
  Compare paths in tests only after resolving both sides.
- Under a virtual environment's `python.exe` on Windows, two faults repaired in November showed as
  a supervisor that never started (an empty `supervisor.log`, the state `unknown`) and a killed run
  that read as `running`. Look for those signs before blaming the change under test. A full test
  pass there opened terminal windows for a moment; whether it still does since 3 December was not
  measured.
- On a busy machine the guard can reach its 12-second limit; the tests then ask once more and print
  `NOTE`.
- WSL's clock can be stepped back and forth on some machines: when a failure in WSL comes and goes,
  look at the clock before blaming the code.
- Never print the value of an environment variable, only whether it is set: a token may be in one.
- A local date can be a day ahead of UTC. Read the UTC clock before writing a date.
- On Windows an agent's Bash tool can fail on every command. Then run script files through
  PowerShell or through Git Bash's own `bash.exe`, and keep long commands in script files.

## 7. The MacBook

The owner has a MacBook Pro and will say "I am on my Macbook pro, continue the testing". Until then
the kit is "not tested on a MacBook": only its tests have run on GitHub's macOS runners. When those
words come, read PROGRESS.md's entry "The MacBook Pro" and follow it.

## 8. Where things are

| What | Where |
|---|---|
| How the kit works | [docs/ARCHITECTURE.md](../ARCHITECTURE.md) |
| What to do next and why | [NEXT.md](NEXT.md) |
| The versions and their scores | [VERSIONS.md](VERSIONS.md) |
| The working record, standing decisions, open questions | [PROGRESS.md](PROGRESS.md) |
| The record of every round | [REPORT.md](REPORT.md) |
| Every candidate considered, with its decision | [LEDGER.md](LEDGER.md) |
| The tests and CI | `tests/`, `.github/workflows/tests.yml` |
| Behaviour in detail, every limit | [docs/REFERENCE.md](../REFERENCE.md) |
