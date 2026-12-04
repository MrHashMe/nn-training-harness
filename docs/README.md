# Guides and background material

- `GUIDE.md` — the plain guide for the person who uses the kit; start here. How it works in five ideas (with
  diagrams), what was measured, how to start, working with the agent, which tool for which job (this kit,
  autoresearch, Optuna, a trainer library), thirteen scenarios, and a quick reference of commands, limits and
  words.
- `REFERENCE.md` — the detail the front page leaves out: what gets installed, the optional modules, what works with
  which agent and platform, upgrading and removing, the kit's tests, every known limit.
- `ARCHITECTURE.md` — how the kit works inside, for an AI or a person who will change it: the parts, a tool call
  through the guard, a run's life, a campaign, a remote run, the installer, the tests, where to look.
- `TRAINING_GUIDE.md` — how to get the best model without being an expert: the order of work, the tool stack layer
  by layer with the versions of 11 Nov 2026 and what was tried, recipes, the costly mistakes.
- `research-notes/` — the raw research notes (23 Oct 2026) behind the stack choices: Claude Code formats and
  features, skills/plugins/MCP servers, training-technique state of practice, and agent-framework evidence. Each
  note separates cited findings from inferences and lists what could not be verified. Re-check versions before
  relying on them.
- `original-prompt.txt`, `original-brief.txt` — the prompt and brief this kit replaces, kept for comparison.
- `review-findings.md` — the 24 findings of the independent review and how each was fixed and tested.
- `upgrade/HANDOVER.md` — where the work stands and what comes next, for whoever takes it over; with it
  `upgrade/NEXT.md` (what would make the kit much better, ranked) and `upgrade/VERSIONS.md` (the kit's versions
  compared and scored).
- `upgrade/` — the records of the upgrade of November 2026: `REPORT.md` (what changed and why, what was measured
  and how, what is unverified), `PROGRESS.md` (the working record that a new session resumes from), `LEDGER.md`
  (every candidate that was considered, with the decision and its source), `BASELINE.md` (the test results
  before any change), `ROUND2.md` (the brief of the second round), and the research behind the ledger under
  `scout/`. Of the commit ids these records name, those from before the first public commit (`6978b6d`)
  belong to the kit's earlier development history, which is not part of the public repository; the later ones
  are in it.
- `assets/` — the banner of the front page, in a light and a dark variant.
