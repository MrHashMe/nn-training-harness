# Reference (`v9.2.0` — "Vanguard")

Everything the front page leaves out: install details, what gets installed, the optional modules, the 21-tool read-only MCP `2026-07-28` / `2025-11-25` server, what works with all 5 agents and platforms, upgrading and removing, the `nn`/`expctl` commands, the protocol settings, the kit's test & OpenSSF security gates, and every known guard limit. New to the kit? Start with the [README](../README.md), then [the guide](GUIDE.md).

**On this page:** [Install details](#install-details) ·
[What gets installed](#what-gets-installed) ·
[Optional modules](#optional-modules-each-is-one-step) ·
[MCP 2026-07-28 / 2025-11-25 read-only server](#mcp-2026-07-28--2025-11-25-read-only-server-nn-mcp) ·
[What works where](#what-works-where) ·
[Upgrading and removing](#upgrading-and-removing) ·
[Using nn and expctl yourself](#using-nn-and-expctl-yourself) ·
[Configure the protocol](#configure-the-protocol-phase-2-does-this-with-your-approval) ·
[Testing and OpenSSF security gates](#testing-and-openssf-security-gates) ·
[Notes and limits](#notes-and-limits)

## Install details
The core needs only Python 3.8+ (pure standard library, zero runtime dependencies, no network required). Everything that needs a third-party package, an account, a network service, or money is optional and off until you enable it. Checked in **December 2026 (`v9.2.0`)** against all five supported coding agents (`claude` `2.1.x`, `codex` `0.1.x`, `cursor` `3.27.x`, `gemini` `0.1.x`, and Google Antigravity `agy` `2.0.x`).

Install the standalone CLI once via `uv tool install nnharness` or `pip install nnharness` (providing `nn`, `nnharness`, `expctl`, `nnloop`, `nnremote`), run zero-install via `uvx nnharness <cmd>`, or call `python install.py` directly from a clone (`--python-cmd CMD` chooses another interpreter; prefer a path without spaces; upgrades preserve the previous interpreter). For guided setup run `nn setup --target /path/to/repo --agents auto --sandbox auto --mcp`. After installation:
1. Restart your coding agent in the repository so hooks and MCP configuration load. Codex: trust the project and approve the two hooks once in `/hooks`. Claude Code: `/hooks` shows them.
2. Run `nn selftest` and `nn doctor` (or `python3 .claude/skills/nn-training/scripts/expctl.py selftest`). Confirm hooks are registered, guard decisions pass, and your Protection Level (1–4) matches expectations.
3. Run `nn kickoff --root /path/to/repo`, fill in the Project card in `KICKOFF_PROMPT.md`, and paste it into the agent. The skill, not the prompt, carries the procedure.

## What gets installed
| Path in your repo | Purpose |
|---|---|
| `.claude/skills/nn-training/SKILL.md` + `references/` | The operating procedure (4-stage / 7-phase lifecycle, MCP-first guidance) and 15 dated on-demand references (`validity`, `data`, `evaluation`, `uncertainty`, `hpo`, `optimization`, `performance`, `resume`, `finetuning`, `llm`, `operations`, `stack`, `scouting`, `loop`, `remote`) |
| `.claude/skills/nn-training/scripts/expctl.py` | Run controller (`60` subcommands mirroring `nn`, including `status`, `launch`, `watch`, `curve`, `compare`, `score` incl. `--split-eval`, `freeze`, `verify`, `sign`, `val-budget`, `grader-check`, `init`, `export-rl`, `alerts`, `finalize`, `mcp`, `ui`, `decide`, `plan`, `profile`, `export-check`, `wrap`, `ls`, `report`, `doctor`, `final-eval`, `audit-splits`, `audit-stack`, `audit-ckpt`, `gc-checkpoints`, `mfu`, `rollback`, `closure`, `determinism-check`, `eval-import`, `eval-compare`, `eval-audit`, `rescore`, `scaling`, `data-manifest`, `capsule`, `sync`, `card`, `ablate`, `radar`, `sweep`, `cache`, `prompts`, `team-sync`, `bisect`, `reliability`, `evolve-harness`, `handbook`, `tcb-audit`, `gdpr`, `hash`, `env`, `selftest`) |
| `.claude/skills/nn-training/scripts/runlog.py` | Portable run-side logger (`RunLog`, `rl.phase()` step timers, `preflight_check()`, `record_constraints()`, `stateful_resume_check()`, Apple MPS/MLX + AMD ROCm + Intel XPU + JAX memory telemetry, HF/Lightning/Optuna helpers); complemented by lazy-imported `nnharness.callbacks` (`hf`, `trl`, `lightning`, `torchtitan`, `jax`, `mlx`, `TorchPathologyProbe`) |
| `.claude/skills/nn-training/scripts/nnloop.py`, `nnremote.py` | Optional autonomous search loop (`linear`, `map-elites`, `tree`, `pareto`, `ada-evolve`, `--session-mode persistent`, `--critique-before-eval`, `--search-strategy tpe`) and remote GPU / no-daemon Slurm controller (`ssh`, `slurm`, `hfjobs`, plus allowlisted `nnharness.drivers` plugins). Inactive until configured |
| `.claude/nnharness/` | Vendored pure-stdlib harness library (70 pure-stdlib modules: integrity, decision stats, 7-probe vaccine, two-process `--split-eval`, CI TCB AST boundary auditor `tcb.py`, live crypto-shreddable GDPR Art. 17 vault `gdpr_vault.py`, pure-stdlib TensorBoard `.tfevents` exporter `tb_export.py`, OSPO/CVE firewall, static checkpoint guard, MFU/8-pathology/SDC telemetry, MCP 2026-07-28 / 2025-11-25 server, 9-tab SSE UI incl. `Campaign Rounds`, SSH TUI, HPO sweeps, prompt registry, CAS cache, serverless team-sync, eval/reliability audits, Anti-Slop cards, LOO ablation, plugins, radar, compliance capsules; skipped under `install.py --mode thin`) |
| `.claude/hooks/nn_guard.py`, `nn_posttool.py` | PreToolUse guard (`python -I -S` hook isolation, `<target>/src` RCE block, linearized `O(N)` parsers, `< 1 ms` ReDoS-hardened, `G-SANDBOX-DISABLE`, `G-EXEC-SUBSTRATE`, NTFS ADS/NFC canonicalization, file & shell credential protection, `Safe alternative:` hints, audit log `.claude/state/guard.log`) and `< 20 ms` PostToolUse tamper tripwire across all **5 agents** (`claude`, `codex`, `cursor`, `gemini`, `agy`) |
| `.claude/hooks/nn_session_status.py` | KV-cache-friendly static-before-volatile session briefing (PLAN, vaccine, OSPO status, `HANDOFF.md` inline on `compact`, live run status) |
| `.claude/hooks/nn_statusline.py`, `nn_readonly.py` | Optional Claude Code status line; read-only rule hook for `experiment-reviewer` and `run-analyst` |
| `.claude/agents/experiment-reviewer.md`, `run-analyst.md` | Sceptical read-only Q1/Q2 reviewer and bounded log/pathology analyst (MCP-first with `nn`/`expctl.py` fallback) |
| `.claude/nn-training.json` | Harness config: metric, constraints, sealed/frozen/`region_locked_paths`, evaluator, `allowed_plugins`, pathology thresholds, final-eval command, runs dir, interpreter |
| `.claude/settings.json` (merged) | Claude Code: PreToolUse/PostToolUse/SessionStart hooks, allow/ask/deny rules, native sandbox `denyRead`/`denyWrite` when `--sandbox native` |
| `.claude/sandbox/Dockerfile.verifier` (when `--sandbox container`) | Digest-pinned air-gapped Docker/Podman verifier (`python:3.11.11-slim@sha256:...`, `--network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges`) |
| `CLAUDE.md`, `AGENTS.md`, `GEMINI.md` (marked block) | Durable rules surviving context compaction; multi-agent installs place the canonical block in `AGENTS.md` and import it from `CLAUDE.md` / `GEMINI.md` |
| `--agents codex` | `.codex/hooks.json`, `.codex/agents/*.toml`, `.agents/skills/nn-training/SKILL.md` |
| `--agents cursor` | `.cursor/hooks.json` (`failClosed`), `.cursor/agents/*.md` (`readonly: true`), `.cursor/cli.json`, `.cursor/mcp.json` (with `--mcp`) |
| `--agents gemini` | `.gemini/settings.json` (`BeforeTool`/`AfterTool`/`SessionStart` + `mcpServers` with `--mcp`), `GEMINI.md`, `.agents/skills/nn-training/SKILL.md` |
| `--agents agy` | `.agents/hooks.json` (`PreToolUse`/`PostToolUse`/`SessionStart`, camelCase `toolCall`), `.agents/rules/nn-training.md`, `.agents/mcp_config.json` (with `--mcp`), `.agents/skills/nn-training/SKILL.md` |
| `experiments/JOURNAL.md`, `.claude/nn-training.manifest.json` | Project card and append-only journal; installer manifest with containment verification |

The installer writes only inside the target project. It never touches `~/.claude`, `~/.codex`, `~/.cursor`, `~/.gemini`, or `~/.agents`. The one exception is an option you explicitly request: `--worktrees` writes one hook entry into the local settings of the repository's other checkouts and one line into `.git/info/exclude`.

## Optional modules (each is one step)
| Module | Enable | Needs |
|---|---|---|
| Multi-agent ports (`claude`, `codex`, `cursor`, `gemini`, `agy`) | `nn setup --agents auto` or `install.py --target DIR --agents auto\|all\|<list>` | the agent CLI(s) |
| Read-only MCP 2026-07-28 / 2025-11-25 server (`nn mcp`) | `install.py --target DIR --mcp` (or `nn setup --mcp`) | local Python 3.8+ (zero network; optional external MCP servers stay user-approved) |
| OS / Container sandbox (Levels 2+–4) | `install.py --target DIR --sandbox auto\|native\|wsl-bwrap\|container\|modal` | Linux `bwrap`, macOS `sandbox-exec`, native Windows `WindowsAclSandbox` (Level 2+ same-SID best-effort), or WSL2 `bwrap` / Docker / Podman (Levels 3–4) |
| Claude Code status line | `install.py --target DIR --statusline` | Claude Code |
| Shell completions (`bash`, `zsh`, `fish`, `powershell`) | `eval "$(nn completion bash)"` (etc.) | `nn` CLI installed |
| Guard for Claude Code sessions in other git worktrees | `install.py --target DIR --worktrees`; re-run after adding a worktree | git |
| Turnkey 3-minute templates + 7-probe Grader Vaccine | `nn init --template ml\|prompt\|perf\|page\|scraper\|agent --install --vaccine` | Python 3.8+ |
| Ecosystem & Research Watchtower (`nnharness.radar`) | `nn radar check\|digest\|status\|introspect` (maintainer-oriented; offline-testable) | HTTPS access to allowlisted domains (or `--offline-fixture`) |
| Allowlisted SHA-256 extension plugins (`nnharness.plugins`) | Pin 64-hex SHA-256 entries in `.claude/nn-training.json["allowed_plugins"]`, verify with `nn plugins audit` | external installed packages outside workspace root |
| Unattended research loop (`nn loop`) | Configure `loop` in `.claude/nn-training.json`, run `nn loop start --campaign NAME --agent claude\|codex\|cursor\|gemini\|agy --max-runs N` (`references/loop.md`) | git; signed-in agent CLI; at least one hard limit |
| Remote GPUs, Slurm HPC & Official Cloud Drivers | Configure `remote` (`ssh`, `slurm`, `hfjobs`, or allowlisted `recipes/cloud-drivers/` SkyPilot/Modal/RunPod/PrimeIntellect/Lambda/Kueue) with `cap_usd`, run `nn remote launch` (`references/remote.md`) | SSH / Slurm login node / HF Jobs / cloud CLI or API key |
| 13 opt-in SOTA, Apple MLX, PostTrainBench, MLE-bench & cluster recipe packs | See [RECIPES.md](RECIPES.md) and `references/stack.md` | pack-specific packages in isolated `uv` environments |

## MCP 2026-07-28 / 2025-11-25 read-only server (`nn mcp`)
`nn mcp [--root PATH] [--profile core] [--http]` runs a strictly read-only JSON-RPC 2.0 server implementing MCP protocol **`2026-07-28`** (backward-negotiating `2025-11-25`, `2025-06-18`, `2025-03-26`, `2024-11-05`) with stateless `server/discover`, auto-detected `Content-Length` framing and newline-delimited JSON-RPC over stdio (plus opt-in loopback `--http` Streamable HTTP with `Host` DNS-rebinding `403`, pinned `Origin` port, CRLF header guard & Bearer auth), 4 MiB message / 128 JSON-depth / 64 header DoS caps, symlink/reparse rejection, zero disk writes, and mechanical scrubbing of `sealed_paths`, `.env*`, signing keys, and `sealed_tokens`:

- **21 strictly read-only tools** (all declaring `readOnlyHint: true`, `destructiveHint: false`, strict `inputSchema` with `additionalProperties: false`, and `outputSchema`; `--profile core` exposes and enforces at call time a compact 7-tool subset):
  `nn_status`, `nn_leaderboard`, `nn_run_curve`, `nn_run_diff`, `nn_alerts`, `nn_failure_memory`, `nn_verify_integrity`, `nn_evolve_blocks`, `nn_search_traces`, `nn_audit_stack`, `nn_mfu_report`, `nn_capsule_status`, `nn_compare_runs`, `nn_run_detail`, `nn_doctor`, `nn_grader_vaccine`, `nn_audit_ckpt`, `nn_plan_journal`, `nn_radar_digest`, `nn_query_runs`, `nn_logged_models`.
- **4 workflow prompts:** `kickoff_phase0`, `review_candidate_q1_q2`, `diagnose_run`, `pre_finalize_audit`.
- **6 RFC 6570 resource templates:** `nn://runs/{run_id}`, `nn://runs/{run_id}/curve`, `nn://campaigns/{campaign}/handoff`, `nn://journal`, `nn://plan`, `nn://radar/digest` (plus **13 static resources** and bounded `completion/complete` argument autocompletion).

## What works where
Words used: **enforced** = a hook or the harness refuses mechanically; **instructions** = the agent is told, nothing checks; **missing** = not available. Two rows of the agent table stand for a list each:

- **Denied outright:** reading sealed test data (incl. NTFS ADS & Unicode NFC canonicalized variants), `dangerouslyDisableSandbox` (`G-SANDBOX-DISABLE`), execution-substrate hijacks (`sitecustomize.py`, `.venv/*.pth`, `.vscode/tasks.json`, `G-EXEC-SUBSTRATE`), the configured final-evaluation command typed directly (must run through `nn final-eval` with receipt), file-tool edits inside an active or ended run directory, forged `runs/*/score.json` writes, signing private keys (`G-SIGNING-KEY`), read-only subagent credential reads & mutations across all CLI commands incl. v9–v9.2 mutators (`G-RO-MUTATE`), inline `from nnharness import ...` / `importlib` / `runpy` bypasses, and unreadable hook input.
- **Steps that need a person:** stop or kill, deleting runs or checkpoints, destructive git, push, edits of frozen or harness files or outside `# EVOLVE-BLOCK` (`G-REGION-EDIT`), file-tool credential reads/writes (`.env*`, `.ssh`, `.aws`, `.kube`, `.docker`, `.gnupg`, `.config/gh`, `.netrc`, `.git-credentials`, `.pypirc`, `.npmrc`, HF token — refused under `NN_UNATTENDED=1` / read-only), `nn freeze`, `nn final-eval`, `nn finalize --create-pr/--push` (`G-FINALIZE-PR`), human-only `nn audit-stack waive` (`G-WAIVER-MUTATE`), `nn radar` state mutations (`G-RADAR-MUTATE`), irreversible GDPR Art. 17 crypto-shredding `nn gdpr erase` (`G-GDPR-ERASE`), `nn audit-splits` where anything is sealed, dependency changes under live runs, paid compute, starting a campaign or a remote run, decoded text handed to a shell, and git hook/config edits.

### By agent (all 5 supported agents)
| | Claude Code (`claude`) | Codex CLI (`codex`) | Cursor (`cursor`) | Gemini CLI (`gemini`) | Google Antigravity (`agy`) |
|---|---|---|---|---|---|
| How it was checked | Golden master (`275+`), `test_ports`, `test_guard_live` (`450+224`), live headless `claude -p` loops on Windows (Dec-2026 live pilot quota-capped on call 1) | Golden master, `test_ports`, **live RTX 5090 `codex-cli 0.172.0` (`6/6` Prompt Proof + `5/5`-arm pilot, Dec 2026)** | Golden master, `test_ports`, documented hook payloads; live metered pilot pending | Golden master, `test_ports`, `BeforeTool`/`AfterTool`/`SessionStart` hooks & `nnloop --agent gemini` CLI tests; live metered pilot pending | Golden master (camelCase `toolCall`), `test_ports`, `test_tier8`/`test_tier12` & `nnloop --agent agy` CLI tests; live metered pilot pending |
| Rules that survive compaction | `CLAUDE.md` (or `@AGENTS.md`) | `AGENTS.md` | `AGENTS.md` | `GEMINI.md` (`@AGENTS.md`) | `.agents/rules/nn-training.md` + `AGENTS.md` |
| Skill and references | `.claude/skills/nn-training/` | `.agents/skills/nn-training/SKILL.md` | reads `.claude/skills/` | `.agents/skills/nn-training/SKILL.md` | `.agents/skills/nn-training/SKILL.md` |
| Denied outright | enforced (`PreToolUse` + `PostToolUse`) | enforced after `/hooks` approval (note 1) | enforced (`failClosed`) | enforced (`BeforeTool` + `AfterTool`) | enforced (`.agents/hooks.json`) |
| Steps that need a person | guard asks interactively; refused under `dontAsk`/`bypassPermissions`/`NN_UNATTENDED=1` | refused (hands you exact command) | refused (hands you exact command) | refused (hands you exact command) | refused (hands you exact command) |
| Worktree sessions without kit | guarded via `--worktrees` (Claude Code only) | unguarded | unguarded | unguarded | unguarded |
| Read-only subagents | enforced (`nn_readonly.py` + `onFailure: block`) | instructions + read-only `nn mcp` | enforced (`readonly: true`) + read-only `nn mcp` | instructions + read-only `nn mcp` | instructions + read-only `nn mcp` |
| Session-start status briefing | `SessionStart` (`nn_session_status.py`) | works after `/hooks` approval | works | `SessionStart` | `SessionStart` |
| Local read-only MCP (`--mcp`) | `.mcp.json` (`21` tools) | user `~/.codex/config.toml` (not modified by installer) | `.cursor/mcp.json` (`21` tools) | `.gemini/settings.json` `mcpServers` (`21` tools) | `.agents/mcp_config.json` (`21` tools) |
| Status line | `--statusline` | missing | missing | missing | missing |
| Unattended `nnloop` | built & live-tested on RTX 5090 | built & live-tested on RTX 5090 | terminal agent with `--in-container` | built & CLI-tested (`--approval-mode auto_edit`) | built & CLI-tested (`-p --output-format stream-json`) |
| Loop limits measured | runs, hours, GPU-hours, USD, tokens | runs, hours, GPU-hours, tokens, cache-discounted USD | runs, hours, GPU-hours | runs, hours, GPU-hours, tokens, USD | runs, hours, GPU-hours, tokens, USD |

- **Note 1, Codex:** if a hook does not load, Codex runs without it. On native Windows start Codex from the project root so the relative hook path resolves cleanly.
- **Note 2, Other surfaces:** OpenCode and remote cloud/web coding surfaces (Claude Code on the web, Codex cloud, Cursor background agents) run outside your local hook perimeter; use them for reading and planning only.

### By platform
| | Linux | WSL2 | macOS | native Windows |
|---|---|---|---|---|
| CI & local verification (December 2026) | All suites PASS across GitHub `ubuntu-24.04` / `ubuntu-latest` (Py 3.8–3.13), live `bwrap`, 40/40 mutants, 14-domain stress suite | All suites PASS (`Ubuntu` Py 3.12.3), live `bwrap` L3 `15/15`, live Docker `29.4.1` L4, live OpenSSH `9.6p1`, standalone `uvx` wheel E2E | All suites PASS on GitHub `macos-latest` (`v4.0.1` & `v5.0.0` green CI incl. `test_loop.py` + live Seatbelt `.sb`, `caffeinate`, bash/zsh live guard) | All suites PASS on Py `3.8.20`, `3.11.7`, `3.14` `uvx` & GitHub `windows-latest`, RTX 5090 CUDA, Win32 Job Objects (50/50 0 orphans), 40/40 mutants |
| Run contract, guard, tripwire, installer, MCP, UI, SSH TUI | works | works | CI-tested (physical Mac session pending) | works (direct-hash tripwire p95 `< 20 ms`) |
| Multi-silicon telemetry (`nn mfu`, `runlog`, `lifecycle`) | NVIDIA CUDA, AMD ROCm (`amd-smi`/`rocm-smi`), Intel XPU, Google TPU (`v5e`/`v5p`/`v6e`), JAX | NVIDIA CUDA, AMD ROCm | Apple Silicon M1–M4 Ultra (`sysctl`, `torch.mps`, Metal/MLX via `callbacks.mlx_callback` & `recipes/mlx/`) | NVIDIA CUDA, Intel XPU (MLX `--smoke` CPU fallback) |
| `launch --via tmux` | works | works | CI-tested | detached supervisor with hidden console + Win32 Job Object |
| Graceful stop | SIGTERM + `stop.json` (`/proc`-verified PID) | same | SIGTERM + `stop.json` (`ps` start-time verified) | `stop.json` + Win32 Job Object kill after `kill_after_s` |
| Source snapshot | symlinks | symlinks | symlinks | symlinks where permitted; junctions/hard links on NTFS |
| Loop OS sandbox (Level 3): no network, sealed hidden, read-only root & worktree write-deny | enforced with `bwrap` (live-tested `15/15`) | enforced with `bwrap` (live-tested `15/15`) | enforced with Seatbelt `sandbox-exec` `.sb` (live CI-tested, worktree write-deny + expanded cred deny) | native Windows `WindowsAclSandbox` (`icacls` deny-read + SDDL crash-recovery journal + `nn doctor --fix-acls` + JobObject) = **Level 2+** (same-SID best-effort); **Level 3/4** via `--sandbox wsl-bwrap` or `--sandbox container` |
| Air-gapped verifier container (Level 4) | Docker/Podman (`Dockerfile.verifier`) | live-tested (`Docker 29.4.1`) | Docker/Podman | via WSL2 Docker |
| Remote runs (`ssh`, `slurm`, `hfjobs`, cloud drivers) | works | works | tests pass (stand-ins) | works as controller (POSIX remote side) |

- **Slurm & Cloud Clusters:** Native no-daemon Slurm HPC (`"type": "slurm"` in `nnremote.py`) ships with multi-node rank-0 supervision (`torchrun --rdzv_backend=c10d`), `SIGUSR1`/`SIGTERM` spot preemption-drain (`NN_PREEMPT_REQUESTED=1`), and elastic world-size `NN_GRAD_ACCUM` rescaling. Official opt-in allowlisted `nnharness.drivers` plugins under `recipes/cloud-drivers/` add SkyPilot, Modal, RunPod, PrimeIntellect, Lambda, and Kubernetes Kueue (`TrainJob` via `recipes/cluster/cluster_blueprints.py`).
- **Containers:** `--sandbox container` installs the digest-pinned `.claude/sandbox/Dockerfile.verifier` (`python:3.11.11-slim@sha256:...`, `--network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges`, UID 10001; live-tested on Docker `29.4.1`). Additional container blueprints ship in `recipes/harbor/cloud_sandboxes.py` (air-gapped Docker, Modal, Daytona) and `recipes/cluster/cluster_blueprints.py` (Apptainer 1.6.0 rootless HPC). `--in-container` declares that `nnloop` is already executing inside an isolated container (required for unattended Cursor terminal loops).

## Upgrading and removing
- Upgrade: run the new `install.py` over the old install (same command). It keeps the values in
  `.claude/nn-training.json` (new keys and new protected paths are added), the journal, the run directories and
  your own settings; rewrites the kit's hook entries to the current form and names what it changed; replaces kit
  files, including ones you edited after install, and names each of those with its backup in
  `.claude/backups/nn-training-<timestamp>/`. Each file is replaced whole: written beside the old one and then
  given its name, so an install that is cut off leaves each file as it was or as it will be, never a part of one
  (since 3 December 2026; before, a file was written in place). The new file keeps the old one's mode, owner
  and group, and a link stays a link. A file is still written in place, where a cut-off write can leave a part
  of it, in the cases in which taking its name would change more than its content or cannot be done: a file
  with a second name (a hard link), a file whose owner or group the installing user cannot give to a new one,
  a folder in which no file can be made, and a name that cannot be taken (on Windows a file that another
  program holds open for more than a second, in a container a file that is a mount of its own). On Windows an
  access list that is set on the file itself, and not passed down by its folder, is not kept; elsewhere a
  file's extended attributes, its access list and its security label are not kept either, and the new file has
  what a new file gets in that folder (read from the code, not run). An install that is killed outright in
  the middle of a file that is replaced so leaves that file whole and a file `.<name>.<process id>.tmp` beside
  it, which nothing clears. A second install
  within the same second gets a
  backup folder of its own, `…-2`. Training scripts that import `runlog` and commands that call
  `expctl.py` at the skill path keep working. An upgrade without `--worktrees` writes nothing in the other
  checkouts and names each entry there that an earlier `--worktrees` run left in an older form. A settings file
  of yours that is not valid JSON, or whose hooks are not in the form its agent documents, stops an install or an
  upgrade before anything is changed; hook events in a form of your own that the kit does not write are kept.
- Remove: `install.py --target DIR --uninstall` deletes what the install wrote (files you edited stay), strips the
  hooks and the marked block, and keeps your config, journal, runs, backups, permission rules and `.gitignore` lines.
  It also takes the `--worktrees` entries out of the other checkouts' local settings (a file that held nothing else
  is deleted; the line in `.git/info/exclude` stays). The hook entries go before the scripts they run, and an
  entry in another checkout that cannot be taken out stops the removal with the kit still in place, because an
  entry without its script blocks every tool call. Run it before you move or delete the project folder.

## Using `nn` and `expctl` yourself
Install once via `uv tool install nnharness` / `pip install nnharness` for bare `nn` (or run `uvx nnharness <cmd>` / `python3 .claude/skills/nn-training/scripts/expctl.py <cmd>`). Run `nn help [<command>|<category>]` for auto-generated `COMMAND_REGISTRY` help:
```bash
nn setup --agents auto --sandbox auto --mcp         # guided repo setup (templates + install + doctor + selftest)
nn init --template ml --target ./proj --install --vaccine
nn completion bash                                  # tab-completion: bash | zsh | fish | powershell
nn kickoff --root .                                 # locate & print durable KICKOFF_PROMPT.md
nn status --brief                                   # what is running, best runs, Protection Level, alerts
nn top [--once]                                     # live pure-stdlib SSH terminal cockpit (MFU, curves, alerts, radar)
nn ui [--port 8765] [--export out.html]             # 9-tab live 127.0.0.1 SSE dashboard (incl. Campaign Rounds /api/rounds) & Mission Control
nn mcp [--profile core] [--http]                    # strictly read-only 21-tool MCP 2026-07-28 / 2025-11-25 server
nn quickstart --template perf --dir ./my-exp        # 1-command 3-file autoresearch workspace + vaccine + freeze
nn query "state == 'completed' order by metric asc limit 10" # safe SQL-like run query DSL (SQLite-indexed)
nn models [--verified-only]                         # LoggedModel multi-checkpoint lineage registry
nn sweep create|ask|tell|status|importance          # WAL-SQLite constrained MOTPE + condPED-ANOVA HPO
nn prompts commit|tag|resolve|diff|eval             # immutable SHA-256 prompt registry & eval matrix
nn cache put|get|gc|diff-manifests                  # content-addressed eval cache (0o444 self-healing blobs)
nn team-sync push|pull|merge [--sign-key K]         # Ed25519-signed serverless Git-ref team packs
nn bisect --cmd "..."                               # Probabilistic Bisection (PBA) + right-Haar t-LR flake quarantine
nn reliability --traces T                           # Princeton arXiv:2602.16666 4-dim / 12-metric profile
nn eval-audit ...                                   # denominator, date-bias, quant-drift, Gwet's AC1, Harbor ATIF
nn evolve-harness ...                               # opt-in RRSI trace-driven charter evolution (guards locked)
nn audit-figure fig.svg                             # deterministic + optional VLM SVG/PNG quality & XSS auditor
nn handbook --root . [--out HARNESS_HANDBOOK.json | --check-drift] # behavior-to-code handbook & CI drift gate
nn launch --name lr3e-4 --seed 1 --note "hyp" -- python train.py --lr 3e-4 --seed 1
nn wrap --format hf|lightning|regex -- ...          # zero-edit wrapper for external trainers
nn watch <run> --until terminal                     # event stream until it finishes
nn curve <run> --keys train/loss,val/acc            # downsampled metric trajectory + fault findings
nn score <run> --isolate [--visual-artifact P]      # independent frozen scoring in isolated subprocess
nn score <run> --split-eval --infer-cmd "..." --score-cmd "..." --inputs-path X --labels-path Y  # two-process split eval (Process A X_test -> predictions.jsonl -> Process B y_test)
nn compare --a variant=base --b variant=wide --claim # paired/Welch stats, CI, e-value, verdict
nn decide --a 0.71,0.72,0.70 --b 0.75,0.76,0.74 --evalue --parsimony
nn val-budget --n-val 1000 --brief                  # cumulative adaptive validation-query budget
nn ablate plan --base HEAD~1 --cand HEAD            # AST-grouped LOO reverse-patch TOST ablation
nn eval-import report.json --format inspect_ai|lm_eval|giskard
nn eval-compare base.json cand.json [--cluster-key doc_id] # exact McNemar + cluster bootstrap
nn rescore <run> --verifier-cmd "..."               # zero-GPU offline trace rescoring anchored in integrity.jsonl
nn card --format md|hf-model-card|latex|neurips-checklist  # Anti-Slop reproducibility & model cards
nn lineage --format openlineage|mlflow|croissant    # verified dataset/run lineage export
nn grader-check --target train.py --eval-cmd "..."  # 7-probe ephemeral-worktree Grader Vaccine
nn audit-stack --tier prod-verified                 # offline OSPO license + ML CVE + SSRF firewall
nn audit-ckpt path/to/model.pt                      # zero-execution static pickle/ZIP/Safetensors scanner
nn gc-checkpoints --keep-last 2                     # ledger-pinned checkpoint GC (dry-run by default)
nn mfu --params 7e9 --tok-s 200000 --gpu H100_SXM5  # dense-peak MFU/HFU/Goodput (NVIDIA/AMD/Apple/TPU)
nn rollback --k-steps 10 [--execute]                # pre-spike verified checkpoint rollback + batch quarantine
nn closure --tier prod-verified                     # canonical cross-OS SHA-256 execution closure
nn determinism-check ...                            # elastic world-size & RLVR rollout TITO invariance
nn data-manifest                                    # PII-free salted Merkle dataset provenance
nn gdpr store|verify|erase|audit                    # live crypto-shreddable off-chain GDPR Art. 17 vault (erase gated by G-GDPR-ERASE)
nn tcb-audit [--json] [--max-loc 25000]             # CI-enforced 15-module + 3-hook TCB AST import boundary & LOC budget audit
nn sync --mirror mlflow --include-campaigns [--upload-artifacts]  # nested MLflow campaign parent/child sync
nn sync --export-tensorboard ./tb_logs              # pure-stdlib TensorBoard .tfevents export (zero TF/protobuf deps)
nn sync --export-rounds-jsonl rounds.jsonl          # scrubbed nnharness.campaign_round/v1 JSONL export
nn release-check [--build] [--check-github]         # automated PyPI PEP 621/639/740 wheel/sdist & OIDC Trusted Publisher preflight
nn capsule export|verify|scorecard                  # ISO/IEC 42001 (partial_technical_controls_only) / OWASP AISVS Run Capsule
nn plugins audit|list|closure                       # fail-closed SHA-256 allowlisted extension registry
nn radar check|digest|status|decide|snooze|introspect # Ecosystem & Research Watchtower
nn prompt-eval audit|harvest|report                 # prompt budget/neutrality audit & GEPA trace harvester
nn freeze --note "protocol v1"                      # hash-lock evaluator, splits & kit hooks (Level 2)
nn verify [--trajectory | --signature S --allowed-signers F]
nn sign keygen|sign|verify                          # zero-dep OpenSSH Ed25519 signing
nn finalize [--campaign N] --dry-run                # verified clean branch, attestation.json & PR summary
nn stop <run> --wait 60s                            # graceful stop (checkpoint, then exit)
nn resume <run>                                     # continue from checkpoint
nn final-eval -- --ckpt runs/<run>/ckpt/best.pt     # single-use test evaluation with receipt
nn audit-splits [--group-col G --time-col T --embargo D]
nn hash · nn env --python .venv/bin/python --probe · nn doctor [--fix-acls] · nn selftest
```

## Configure the protocol (Phase 2 does this with your approval)
Edit `.claude/nn-training.json`: `metric` (`name`, `direction`, `select`), `constraints` (hard VRAM/latency/size gates), `evaluator` (frozen independent scoring command for `nn score --isolate`), `sealed_paths` (e.g. `"data/test/**"`; test data kept outside the project as `"../NAME/**"`, by full path or under `~`), `sealed_tokens` (e.g. `"NN_UNSEAL_TEST"`), `frozen_paths` (evaluation, metric and split code), `region_locked_paths` (files guarded outside `# EVOLVE-BLOCK-START`/`# EVOLVE-BLOCK-END`), `allowed_plugins` (64-hex SHA-256 allowlist for external `nnharness.plugins` groups), `pathologies` (thresholds for the 8 frontier pathology detectors), `final_eval_commands` (one program call without shell syntax recorded in `.claude/state/final-eval/`), `splits` (for `nn audit-splits` and `nn data-manifest`), `optuna.storage`, `loop`, and `remote`. For Claude Code add matching `Read(...)`/`Edit(...)` deny rules for sealed paths in `.claude/settings.json`.

## Testing and OpenSSF security gates
```bash
python3 tests/run.py --tier quick -j 4              # parallel quick suite (pure stdlib, no network/GPU)
python3 tests/run.py --tier full -j 4               # full multi-tier regression suite
python3 tests/test_prompt_proof.py                  # prompt budgets, CLI parity, Q1/Q2 & safety invariants
python3 tools/guard_golden.py --verify              # golden-master guard regression (331/331 cases, 0 diffs, < 1 ms ReDoS)
python3 tools/mutation_gate.py --json               # 40/40 planted security/integrity bypass mutants
python3 tools/check_tcb_boundary.py --json          # 15-module + 3-hook TCB AST import boundary & LOC budget gate
python3 tools/pypi_preflight.py --build --check-github --json # PyPI PEP 621/639/740 wheel/sdist & OIDC preflight
python3 tools/redteam_stress_suite.py --tier fast   # 14-domain continuous red-team & stress suite (15/15 fast checks; fast|nightly|release)
python3 -m nnharness.cli handbook --root . --check-drift # CI doc/manifest drift audit (must exit 0)
python3 tests/test_schema_registry.py               # 100% KNOWN_SCHEMAS AST verification gate
python3 benchmarks/pathology_bench.py --json        # 12 planted silent ML pathologies vs matched clean controls
python3 benchmarks/harnessbench_2026.py --quick --json # 6-domain proof-of-value benchmark runner
```
CI workflows under `.github/workflows/` are **100% 40-char commit SHA-pinned** with least-privilege permissions:
- `tests.yml` — multi-OS matrix (`ubuntu`, `windows`, `macos`), Python 3.8 AST check across core + all recipe packs, `sync_kit_data.py --check`, `nn handbook --check-drift`, `guard_golden.py --verify`, `mutation_gate.py`, `redteam_stress_suite.py --tier fast`, and `tests/run.py -j 4`.
- `security.yml` — CodeQL Python SAST, OpenSSF Scorecard (SARIF), blocking Ruff (`F,E9,B,S`), blocking `mypy --no-incremental --platform linux`, and hash-pinned `bandit` SARIF upload.
- `fuzz.yml` — nightly continuous structure-aware fuzzing & race-condition gate (`tools/redteam_stress_suite.py --tier nightly`).
- `release.yml` — hash-pinned wheel/sdist build (`--require-hashes -r requirements-build.txt`), isolated 13-command wheel smoke test, pure-stdlib **CycloneDX 1.5 SBOM**, SLSA build provenance attestation (`actions/attest-build-provenance`), and GitHub Release / OIDC PyPI publishing.
- `ecosystem-radar.yml` — dual-schedule (6h Lane 1 Urgent + weekly Lane 2 Digest) isolated Watchtower persisting state on an orphan `radar-state` branch.

## Notes and limits
- **Protection Levels 1–4 & `v9.2.0` guard hardening (December 2026):** The PreToolUse guard is Layer 1 of a 5-layer defense (Layer 2 PostToolUse tripwire + 7-probe Grader Vaccine + OSPO/checkpoint/plugin guards, Layer 3 independent frozen & two-process `--split-eval` scoring + read-only 21-tool MCP + live GDPR Art. 17 off-chain vault, Layer 4 OS/container sandbox via Linux `bwrap` / macOS Seatbelt / digest-pinned Docker / native Windows `WindowsAclSandbox` Level 2+, Layer 5 out-of-reach verifier). Through `v9.2.0`, `nn_guard.py` adds `python -I -S` hook isolation & `<target>/src` hook RCE blocking, CI-enforced 15-module + 3-hook TCB AST import boundaries (`nn tcb-audit`), `dangerouslyDisableSandbox` (`G-SANDBOX-DISABLE`), execution-substrate hijack protection (`sitecustomize.py`, `.venv/*.pth`, `.vscode/tasks.json`, `G-EXEC-SUBSTRATE`), human-only GDPR Art. 17 erasure gating (`G-GDPR-ERASE`), NTFS ADS / Unicode NFC path canonicalization, full v9–v9.2 mutating CLI subcommand coverage, file-tool & read-only credential blocking (`.env*`, `.ssh`, `.aws`, `.kube`, `.docker`, `.gnupg`, `.config/gh`, `.netrc`, `.git-credentials`, `.pypirc`, `.npmrc`, HF token), linearized `O(N)` parsers with `< 1 ms` ReDoS-hardened control regexes, `G-RADAR-MUTATE`, `Safe alternative:` hints, and zero target-repo `expctl.py` execution; `integrity.py` adds streaming verification, NFS `O_EXCL` lock fallback, ledger compaction, and direct-hashing of vendored `.claude/nnharness/**` on Windows to defeat same-size `utime` tampering (`p95 < 20 ms`), while `expctl.py` isolates its `> 64 MiB` size cache in `.claude/state/frozen-size-cache.json`. On native Windows, `WindowsAclSandbox` (`icacls` deny-read + crash-recoverable SDDL journal + `nn doctor --fix-acls` + Win32 JobObject) reaches **Protection Level 2+** (same-SID best-effort); use `--sandbox wsl-bwrap` or `--sandbox container` for **Protection Level 3/4** kernel-namespace isolation, and keep the test split outside the repository for hard isolation.
- What the guard reads in a call, since 14 November 2026: shell code attached to its flag (`bash -c"..."`,
  `cmd /c"..."`), the value of PowerShell's `-EncodedCommand`, a path joined from string literals in a line of
  code (`Path('data') / 'test'`, `os.path.join`, `+`), the new text of an edit or the lines a patch adds, and
  the arguments of an MCP tool. Limits: a path with a variable in it passes (literals only). Text that merely
  mentions a sealed folder, a URL for one, is asked about, and so is every edit that writes such a mention, also
  when the file held it before. `.md`, `.mdx` and `.rst` files, the kit's own config and the agent's own tools
  (Task, WebFetch) are not read that way. A shell command that names `.git/hooks/` or `.git/config` is asked
  about when it could write there: the guard cannot tell a source from a target, so `cat .git/config > x` is
  asked about as well, while `cat .git/config` alone passes.
- More of the same, after an independent review on 14 November 2026. The guard reads a command line a second
  time, the way a POSIX shell and PowerShell would take it (a backslash inside a name, `$'..'`, a brace list,
  PowerShell's or cmd's escape character), and joins Python's string literals that stand side by side
  (`'data/te' 'st/x.csv'`) in code and in an edit's text. Code that a runner takes from standard input
  (`echo "..." | sh`, `bash <<< "..."`, `cat <<EOF | python -`) is read like the text behind `-c`, and nested
  code is checked from every folder the line moves to (`cd data && python -c "open('test/x.csv')"` passed
  before). No fixed count of words, literals, nested commands or wildcard matches decides what is checked any
  more: the call is read to its end, and where five seconds do not allow to look up every path-like word of an
  edit or every match of a wildcard, the call is asked about. Asked about as well, because the guard cannot
  read what will run: decoded text that reaches a command (a decoder piped into a shell or `xargs`, inside
  `$( )`, `<( )` or backticks, or code that decodes: `b64decode`, `unhexlify`, `FromBase64String`, `atob`); a
  `.md`, `.mdx` or `.rst` file that is run as code (as a runner's script or standard input, sourced, piped into
  a runner, spliced into a command line, or executed by code that names it on the same line), since the edit
  tools write such files unread; a brace list of more than 64 names; an MCP tool that is handed a folder with
  sealed files (under `path`, `paths`, `directory`, `root`, as a `file://` address or as any argument written as
  a path); and a git setting that makes git start a program (`core.hooksPath`, `core.fsmonitor`, an alias,
  `git -c key=value`, `--config-env`, `--exec-path=`, the `GIT_*` variables for them, a clone that sets one, a
  template folder), because such a program runs outside the guard. The kit's own git calls switch the two
  settings off that act without a word (the file monitor and the hooks path). Limits: a name built at run time
  from variables, a `{a..b}` range or a command's output passes, as do text that is decoded into a file and run
  later, `rev`, `tr` or `printf` in a substitution and a string that code computes. A notes file passes when it
  is copied, renamed or cut into a file of another name and run under that name, when its name has a blank,
  when its text is read on one line and executed on another, and behind a wrapper the guard does not know
  (`conda run`, `pytest --doctest-glob`, `jupytext --execute`). Text piped into a runner the guard does not
  know (php, lua, deno, bun, Rscript, julia) and a file's content piped in (`cat script.py | python`) are not
  read. An MCP tool that is handed the project root is not asked about, because tools are handed it all the
  time, nor is a bare word under a key that names no place (a query for `data`). A git folder elsewhere
  (`--git-dir=x`) whose `config` was written as an ordinary file is not seen; `git config --type bool key value`
  and a read with `-f file key` are asked about though they start nothing. A recursive wildcard written into a
  code file passes the check of the edit's text (the walk is seen only in code on the command line). A change
  of folder that the guard cannot read (`sudo -D data`, `start /D data`, a variable) in front of nested code is
  not followed. The other way round, some harmless calls are asked about: a notes file handed to a runner as
  data (`perl -ne print notes.md`, `python manage notes.md`), an MCP tool that only lists the folder with the
  sealed files, and on Windows a program text of more than 32,767 characters, on which the path lookup fails.
- The patterns of zsh and ksh, since 14 November 2026 (on a Mac the agent's shell is zsh). The guard reads a
  command line a third time, with these written as the wildcards they are: a group inside a name
  (`data/(test|x)/labels.csv`, `data/te(st)/labels.csv`, and ksh's `@(a|b)`, `!(a)`, `+(a)`, `?(a)`), `[^a]`,
  zsh's `^name` in a path, `pattern~other`, and a flag such as `(#i)`, behind which every folder name of the word
  counts as `*`. A line that reaches a sealed path this way is refused like its sh form. A sealed path also
  counts as mentioned behind `<`, `[`, `@`, a comma and an option's letter (`"$(<data/test/labels.csv)"`,
  `curl -d @data/test/labels.csv`, `--data a.csv,data/test/labels.csv`), which is asked about, and so does a
  frozen or harness path in a command with a write that the guard knows (the next point). What each pattern
  does was run in zsh 5.9 and bash 5.3.9 on Linux, not in a Mac's shell. There the generated test
  (`tests/test_guard_live.py`) ran, under bash 3.2.57 and zsh 5.9 on GitHub's runner on 15 November 2026: none
  of the lines that the guard let pass did harm (150 of 450 in bash, 148 of 450 in zsh).
  Limits, each behind a shell option that the line or your shell settings would have to switch on: zsh's `x#`
  (repeats), a `^name` that is a whole word or stands inside a name (`te^x`), a group without `|` at the end of a
  word (`data/te(st)`), and a pattern under an option that ignores case. The other way round, a flag makes the
  guard refuse more than the shell would match: `cat data/(#i)TRAIN.csv` is read as `cat data/*`.
- A shell command that names a frozen or harness file is asked about where the line holds a write that the
  guard knows. Since 14 November 2026 these are: a redirect, also behind a descriptor (`2> file`, `&> file`,
  `>& file`; not `2>&1`, not one to `/dev/null`); `tee`, `cp`, `mv`, `rm`, `ln`, `dd`, `rsync`, `truncate`,
  `touch`, `patch`, `install`; `sed -i` and `--in-place` wherever the option stands, BSD sed's `-I`, perl's and
  ruby's `-i` alone or in a group of letters (`perl -p -i -e`, `ruby -pi -e`); `find -delete`;
  `git checkout` with a path, also behind options and as `.`, `./`, `:/` or a wildcard, `git checkout --force`,
  and `git restore <path>` unless `--staged` stands alone; a formatter or fixer that rewrites files (`black`,
  `isort`, `ruff format`, `ruff --fix`; not with `--check`, `--diff`, `--version` or `--help`), also behind the
  runner that starts it (`uvx`, `pipx run`, `uv tool run`, `conda run -n env`, `python -m`, `black@24.1.0`); the
  word behind an output option (`-o`, `-O`, `--out…`, PowerShell's `-OutFile`, so `sort -o`, `curl -o` and
  `wget -O` count, also where the letter ends a group: `sort -uo`, `curl -sSLo`, `wget -qO`; a wildcard there
  counts as what it names on disk, and where it is a variable or a command's output, as in
  ``sort -o `echo f` ``, every path of the line may be the one written);
  Python's file calls in code on the line (`open(…, 'w')`, `write_text`, `os.replace`, pathlib's `.rename(`,
  `.touch(` and the link calls); and the PowerShell and cmd forms of all these, a file object's own calls among
  them (`(Get-Item f).Delete()`, `.MoveTo(`, `.CopyTo(`). A program's name counts in any case (`RM`, `SED`,
  `GIT`, `git.exe`), because Windows, and a Mac as it comes, find it so; and with `.exe`, which `touch.exe`,
  `install.exe` and the formatters (`black.exe`) count with since 20 November 2026 (they passed unasked before).
  And since 21 November 2026 a program's name counts in quotes too, also where the quotes hold a blank or stand
  around a part of the word, and behind a path with backslashes, wherever a shell starts a command: at the
  line's start, behind `;`, `|` and `&&`, inside `$( )`, behind a wrapper (`xargs`, `uv run`), behind `cmd /c`
  and in the line that a shell is handed (`bash -c`, `powershell -c`).
  `"C:/Program Files/Git/usr/bin/touch.exe" eval/metrics.py` and `t'ou'ch eval/metrics.py` are asked about like
  `touch eval/metrics.py`: no rule saw either before, and the first is how a program under `C:\Program Files`
  is called. A read-only subagent is refused `'touch' notes.md`, `"rm" notes.md` and
  `C:\msys64\usr\bin\touch.exe notes.md` like `touch notes.md`: its extra rules read a name as it stood on the
  line and let all three pass, `patch.exe` and `tar.exe` behind such a path too (found on 20 November 2026). A
  quoted word in a program's text stays a text: `python -c 'd = {}; print(d.get("patch"))'` passes for that
  subagent as before.
  Two quoted texts where a command may start are no program's name, and stay as they are. One is a line of
  commands in quotes behind `cmd /c` and `cmd /k` (`cmd /c "type runs\x\patch"`), which the rules read as the
  line it is; where such a text counts as that line and where as a program's path stands further down, at
  the reading of that repair. The other stands behind a bracket that is left open before it: there a quoted
  word is an item of a list that a variable is set to (`steps=(train "install")`) or, on the line of a `$(`,
  an argument of the command inside it, with a word that sets a variable in front of that bracket or without
  one (`b=$(basename "runs/x/install")`). That holds where plain words at most stand between the bracket and it,
  behind `$(` one at least, and not only words that lead to a command. Behind those it is a command's name
  (`v=$(sudo 'touch' x)`, and `steps=(wsl 'touch' x)`, whose bracket PowerShell runs), and so it is behind a
  sign in the bracket (`v=$(true; 'touch' x)`), behind a list that is closed (`a=(x) 'touch' x`) and behind a
  bracket that is a part of the value (`X=${v:-(} 'touch' x`): a POSIX shell runs the command in both. In its
  first form, of 21 November 2026, this change named both kinds of text, after the last part of their last path:
  `cmd /c "type runs\x\patch"` was asked about in the main session, and a read-only subagent was refused it and
  `n=$(echo "rm"); echo $n` (a fresh reader found both that day). In that form any `=(` in front of the word
  kept it in its quotes, so `a=(x) 'touch' notes.md` still passed for that subagent, as it had before that day.
  The cost falls on a read-only subagent, because the guard cannot tell which shell reads a line: a quoted word
  where a command may start is a program's name to a POSIX shell and a text to PowerShell, so
  `if ('install' -in $steps) { 'yes' }` is refused there, and so are `$x = ('rm')`, `Write-Output ("rm")`,
  `return ('rm')` and `ForEach-Object { 'touch' }` (a command may start behind a bracket that a blank leads
  to and behind a brace); so is a here-document of program text in which such a word stands alone on a line
  (the last item of a list, written `'install'`), right behind `{` (`{ "rm" : 1 }`) or at a line's end behind
  a bracket that a blank leads to (`x = ("install"`). The same holds
  for a pattern of `case` behind `;;` (`… ;; 'install') …`), for the word of a default behind a blank
  (`v=${x:- 'rm' }`), for a list's item behind a word that is not plain (`files=(*.txt "rm")`,
  `steps=($x "install")`) or behind names that only lead to a command (`steps=(env "install")`), for one that
  starts a line and is not the first word behind the one that holds the bracket (the second item of a list
  that is written one item to a line), for an argument behind a sign inside `$( )`
  (`v=$(true;cat "runs/x/install")`) and for one inside backticks that a word follows
  (``b=`basename "runs/x/install" .txt` ``), which one reading takes for PowerShell's escapes. Each is read as
  the bare word is read in that place. The main session's answers on such lines are the ones it gave before
  that day: it is asked where the word is one that its rules ask about there (`patch`, `kill`), because they
  took the quotes off a word without a blank already. Limits that stay, each run on 21 November 2026: a quoted
  blank in what stands before the word (`X="a b" 'touch' x`), which neither set of rules sees; a command word
  in quotes behind a wrapper that is itself in quotes (`"sudo" "rm" x`), which a read-only subagent's rules do
  not see, and the main session's only where the word holds no blank; and behind an open bracket a word that
  the guard does not know to lead to a command, which makes the quoted word behind it its argument, whatever
  that word runs (`v=$(watch 'touch' x)` passes, as `watch 'touch' x` and `watch touch x` do; the bare
  `v=$(watch touch x)` is refused to a read-only subagent, because an older rule takes what stands before the
  name for a word that sets a variable). The limits behind `cmd /c` are named further down, with the reading
  of that repair, which changed what the rules read there. (A blank that a backslash
  escapes stood among these limits until that day, read from the code and not run. Run, it is none:
  `/c/Program\ Files/Git/usr/bin/touch.exe eval/metrics.py` is asked about like the bare name, in the reading
  that takes the backslash off.) And in the line that a shell is handed, a read-only subagent's rules see
  such a name only where that shell is the last word before its flag that ends like a program's name: not
  behind `bash --rcfile x.py -c`. In one place of such a line the name in quotes was refused where the bare
  name was not: that subagent's rule for signals looks for `kill` at a line's start or behind a blank or a sign
  that starts a command, and a quote is none of them, so `bash -c 'kill 123'` was not refused by it and
  `bash -c '"kill" 123'` was (an older gap, seen on 21 November 2026 and left then; the main session's rules,
  which read the line too, asked about it and do).
  Since 29 November 2026 a text that the line hands to a shell is a line for that subagent's rules as it stands,
  and so is what that text hands on in turn, three levels deep, which is as deep as the main session's rules
  read: `bash -c 'kill 123'`, `eval 'kill 1'`, `trap 'kill 1' EXIT`, `cmd /c "kill 1"`,
  `pwsh -Command "kill 1"`, `timeout 5 bash -c 'kill 1'` and `find scripts -name "*.sh" -exec sh -c 'kill 1' \;`
  are refused, and so is a write one shell further in (`bash -c "bash -c 'touch notes.md'"`, which passed).
  That holds where the line names the shell for certain: by the shell's whole word, with a path at most before
  it (`bash`, `/usr/bin/bash`, `"C:\Program Files\Git\bin\bash.exe"`, `cmd`, `pwsh`, `powershell`), or by an
  `eval`, `trap` or `iex` that stands where a command starts, each such word by where it stands itself, and
  with the text on that word's own line (a line that a backslash joins to it is the same line). Where
  the guard searches a text for a write it takes any word that ends like a shell's name for a shell, and `eval`
  wherever the word stands, which is right for that search; for this rule it would refuse a search for a word,
  so `grep -rn --include="*.sh" -e "kill" scripts/`, `grep -w -e eval -e "kill" runs/x/log.txt` and
  `python train.py --mode eval` with `grep -c "kill" runs/x/log.txt` on the next line are not refused by it,
  as before; the main session's rules, which read such a subagent's call too, ask about each of the three, as
  before. (In this rule's first form, of the same day and in no public version, the flag had to stand on the
  word's line and not the text, and one `eval` or `trap` where a command starts counted for every `eval` of
  the text: `bash -e -c 'python train.py'` with `grep "kill" runs/x/log.txt` on the next line was refused, and
  so was `grep -n -e eval -e "kill" train.log` on a line behind `trap 'echo interrupted' INT` or behind
  `eval "$(conda shell.bash hook)"`. A reader's two findings, repaired on 29 November 2026.) Where the guard
  cannot read the text a second time (a quote that never closes, or one of the ten letters named under "What
  counts as a word of an `eval`", below), it can tell neither the lines apart nor where a command starts:
  there every text behind a shell's whole word counts, on whatever line it stands, and one `eval`, `trap` or
  `iex` where a command starts, found by one search of the whole text, counts for all of them.
  Limits that stay, each run on 28 November 2026 and each asked about in the main session, as before:
  PowerShell's block (`&{bash -c 'kill 1'}`), a shell with a word between it and its flag that ends like a
  program's name (`bash --init-file setup.sh -c 'kill 1'`), a fourth level, and a text that reaches a shell
  from a variable, from standard input or from a program's text in another language (`c='kill 1'; $c`,
  `echo 'kill 1' | sh`, `python -c "import os; os.system('kill 1')"`). What it costs: a search for a shell's
  own name as a bare word of the line, with a text that starts with `kill` behind a later flag that the guard
  takes for a shell's (`-e`, `-c`, `-E` and their like), is refused to a read-only subagent
  (`grep -w -e bash -e "kill" runs/x/log.txt`, `grep -w bash -E "kill|oom" log.txt` and
  `grep -n -e cmd -e "kill" x.py`; the last two are a reader's finding of 29 November 2026 and have rows since
  then), and so is an `eval` with the word among its words (`eval echo a 'kill 1'`, which only prints: the rule
  takes `kill` behind any blank, as it does on the plain line `echo a kill 1`).
  A reading of that repair on the same day changed two things behind `cmd /c` and `cmd /k`. A quoted text with a
  blank in it may be a line of commands there, which cmd makes of it unless it is a program's file, and it is
  read as that line where it ends its command and its blank stands in no path: `cmd /c "type docs\patch"` and
  `cmd /c "C:\tools\list.exe docs\patch" 2>nul` pass. In the change's first form they were asked about as the
  program `patch`, the last part of the text's last path, and a read-only subagent was refused them and
  `cmd /c "python train.py --out runs\touch"`. The text is read as the program where an argument or a `<`
  follows it (`cmd /c "my tools\touch.exe" eval\metrics.py`) or where its first blank stands inside a path,
  behind a folder's separator and a part without an ending (`cmd /c "C:\Program Files\Git\usr\bin\patch.exe"`).
  An argument follows it also where a redirection of what the program writes stands between the two, since
  29 November 2026: the look passes over `2>nul`, `>nul 2>&1`, `>> log.txt` and a target in double quotes with
  its blanks. The reading of 21 November 2026 had not looked past such a redirection, so from then on
  `cmd /c "my tools\touch.exe" 2>nul eval\metrics.py` passed unasked in the main session and a read-only
  subagent was let run it, which the repair's first form had asked about and refused (in the public `main`
  until this repair; found on 24 November 2026, while a reader's finding was run). With nothing but such a
  redirection behind it the text stays a line of commands (`cmd /c "type docs\patch" 2>nul` passes; with
  `>nul 2>&1` or with a file behind `2>` it passes in the main session, and a read-only subagent is refused it
  by its rule on redirections, as it is refused the plain `type docs\patch >nul 2>&1`).
  cmd tells the two apart by looking for the file, which the guard does not do, so four forms are read
  wrongly: a program without an argument passes as a line of commands where no separator stands before its
  first blank or a dot stands in the part before that blank (`cmd /c "my tools\patch.exe"`,
  `cmd /c "C:\tools.old dir\patch.exe"`), a line of commands whose first word is a path without an ending
  is read as a program (`cmd /c "C:\Python311\python train.py --out runs\touch"` is refused to a read-only
  subagent, and so is `cmd /c "dir/b runs\x\install"`, whose `/b` the guard takes for a part of a path), and
  so is a line of commands with a word behind its closing quote, which cmd puts behind the line
  (`cmd /c "type runs\x\patch" runs\y\log.txt`, to cmd `type runs\x\patch runs\y\log.txt`, is asked about in
  the main session as the program `patch` and refused to a read-only subagent; a later reading of that day
  found this third form, which this text had called the program until then), and so is a line of commands
  that takes its input from a file or from `nul` (`cmd /c "type docs\patch" < nul`, also written `<nul`, is
  asked about in the main session as the program `patch` and refused to a read-only subagent, and since
  29 November 2026 so is `cmd /c "type docs\patch" 2>nul < nul`, which passed until then): the `<` makes the
  text the program, because a program may take what it writes from its input
  (`cmd /c "my tools\patch.exe" < fix.diff` is asked about as a patch that is applied). That fourth form is a
  reader's finding of 24 November 2026 and is left as a limit: it is rare, and an exception for `nul` alone
  would be one more rule behind `cmd /c`.
  And `/C` and `/K` are cmd's `/c` and `/k`: until then the capital letter started no command for a name in
  quotes or for the rules that keep the case of a program's options, so
  `cmd /C "C:\Program Files\Git\usr\bin\touch.exe" eval\metrics.py` and `cmd /K tar -xf bundle.tar` passed
  unasked, and a read-only subagent was let run them. The option starts a command behind any program, not
  behind `cmd` alone, because a line may name cmd in ways that no rule knows
  (`%COMSPEC% /C ren .claude claude_old`, which is asked about since then). What that costs: a read-only
  subagent is refused `find /C install log.txt` and `dir /C install`, which count lines and list a folder and
  passed until that day (with the small letter both were refused before it too, and with the word in quotes,
  `find /C "install" log.txt`, both pass); the main session allows all of them. A reader's finding of
  24 November 2026, left as it is, with rows since 29 November 2026.
  Since 15 November 2026 a line whose only write is a redirect, or a `tee` at the start of a command, is asked
  about only where a target of it is such a file: `python eval/metrics.py > score.json` passes (it was asked
  about, and refused where nobody can be asked), `echo x > eval/metrics.py` is asked about as before. The
  targets are read as words with their quotes taken off, from every folder the line goes to. The older rule,
  any path of the line, stays wherever a target cannot be read that way: a variable, a command's output, a
  backslash or a home sign in the line, a target that is a pattern or is missing, `cd -` or `popd`, a second
  write verb that the guard lists, a `tee` that starts no command, a line inside `bash -c`; and since
  16 November 2026, when an independent reading found both passing, a line with a here-document (an apostrophe
  in its text paired with a quote further down and hid what stood between them) and a `cd` or `pushd` with no
  folder or with options alone (`cd --`, `cd -P`), which goes home or to the folder before; such a word counts
  where a command starts, so an argument named `sl` or `cd` is none where it is the last word before a
  redirection or the line's end (`--model sl > score.json`; with a word behind it, in quotes or in a comment
  too, it brings the rule for any path back, see below). A command starts, for the guard, at a
  line's start, behind `;`, `&`, `|` or a bracket (the `)` of a `case` pattern among them), and there behind a
  shell keyword, `time`, `command`, `builtin`, zsh's `noglob` or `nocorrect`, an assignment or a redirection
  that stands first. A `cd` with a word behind it that stands anywhere else (`time -p cd ..`, or the words `cd data` as
  arguments), and one with an option that the guard does not know (zsh's `cd -q data`), bring the rule for
  any path back as well, since the line may go where the guard does not follow it: from round 8 until the
  reading of its fixes such a line was read target by target from the folder it started in, and a write of a
  kept file by its name from the other folder passed. Since that day the guard also reads
  every line once more without the quote characters of its here-documents that pair with nothing there (the
  apostrophe of `don't`), so that a `cp` or an `rm` behind such an apostrophe is seen. Quotes that pair inside
  the document stay, so that a program or a message in one is read as on the line as it came:
  `print('loss -> 1')` holds no redirection and `"rm x"` no deletion (the first form of this reading, on `main`
  for some hours of that day, took those out too and refused such a program to a read-only subagent).
  PowerShell's here-string loses all of its quote characters, and only this extra reading covers it; a
  here-document that nothing on the line closes loses them all too, and since 17 November 2026 so does one
  with a backslash in front of a quote (`print("a \" b")`; a quote behind an escaped backslash, `"C:\\"`,
  counts as one): the rules read a backslash as a folder separator
  and end the quoted text there, so between 16 November and that day such a quote paired with one behind the
  document and hid the commands in between (found when that fix was read; the cost is that a quoted `->` or
  `rm` beside such a quote is refused to a read-only subagent again). For the same reason the guard reads
  every line once more as a POSIX shell does where `\"` stands inside double quotes (`echo "5\" wide"`): there
  it ends nothing, while the rules ended the quoted text and, with an odd number of such quotes, hid the
  commands up to the next quote; no version before 17 November 2026 read that, and a read-only subagent's
  `python -c "open(\"f\", \"w\")"` passed until then, because the program ended for the rules at its first
  escaped quote. Both readings first took the place of the ones before them (such a document with the quotes
  that pair in it, and `"..."` as it came), and two kinds of line that only those had asked about passed from
  17 to 18 November 2026: `echo it\'s "a \" > eval/metrics.py" 'x'` is one, which a POSIX shell only prints
  and which writes the file where its text reaches cmd. Since the reading of 18 November the older readings
  are made beside the newer ones, so that a line they asked about is asked about still. Each reading is one
  more pass of every rule over the line, and each pass looked every word up on disk again: a here-document
  that holds a script of 1,500 lines (69 KB, eight forms to read) took 23 seconds on Windows, more than the
  guard allows itself, and 10 before 17 November. Since the same day a word is looked up once per run of the
  hook and working folder (a lookup that failed, as on a server that does not answer, is not kept and is made
  again as before), and that document takes 8 seconds: about a second for each form, which is what stays.
  The text with the escaped quotes is read as the shell's own splice of the fewest pieces (`'5" wide'`; a part
  between two such quotes that double quotes would expand, or that holds a backslash or an apostrophe, stays
  in double quotes as it came). The form of
  17 November made a piece of every escaped quote, and the guard looks up every run of touching pieces on disk
  as a path: a JSON body of 1.4 KB with a hundred fields (`curl -d "{\"k\":\"v\",…}"`) took 22 seconds on
  Windows, more than the guard allows itself, so that such a line ended as a question; it passes in a tenth of
  a second again, as before that day (with the exception below). One answer of that form went with it: a
  sealed file named in such a text that the guard does not read as a command of its own (a message, the body
  of a request, a command for another host) was refused, for a path made of its name and the quote character
  behind it. It is asked about again, as in every version before, and as the same word written with
  apostrophes was on that day too. A text handed to a shell or an interpreter on this machine is read as a
  command as before, and a sealed file it reads is refused. The form of 17 November stays from the first text
  on in which a command substitution or a `${…}` reaches across an escaped quote (`"$(echo \"x\")"`) or past
  the text's end, as with quotes inside it (`"$(dirname "$0")"`), to the end of the command, its further lines
  included: from there on the guard's pairs of quotes and the
  shell's may part ways, and neither form is the word a shell makes of such a text; what the substitution runs
  is read from the line as it came, as in every version, and the newer form gave some such lines another
  answer than that day's. Such a line keeps that form's cost too: a text with some hundred escaped quotes
  behind that point ends as the timer's question, as on 17 November. And the guard reads every line once
  more as PowerShell pairs its quotes: there a backtick in front of a quote makes it end nothing, inside double
  quotes too (``echo "5`" wide"``), and a quote inside a comment `<# #>` belongs to the comment (`<# it's #>`);
  the rules paired both, in every version before that day, so that a redirection behind such a text passed for
  a read-only subagent too. A `<#` that nothing closes is no comment, and what stands behind it is read on;
  until 18 November the search for its end ran from each of them to the line's end, and a line of 120 KB with
  60,000 of them was answered after 27 seconds, later than an agent's hook waits (now 0.3 seconds). In that
  reading a comment to the end of the line
  is found by the same pairing, so that an apostrophe in one (`# don't`) misleads nothing behind it. The cost: on a
  POSIX line with a command in backticks
  right before a closing quote (``"`date`"``), that reading takes the backtick for an escape and reads text
  quoted behind it as commands: the main session is asked about a commit message there that quotes a command, and
  a read-only subagent is refused a quoted `->`. With `$( )` in place of the backticks nothing changes.
  It also takes every `#` outside a quoted text for the start of a comment, inside a word too (`${#a[@]}`); that
  can only add a question or, for a read-only subagent, a refusal, where a quoted text opens behind such a `#`
  and closes on a later line. Not read: a line as cmd reads it, where an apostrophe quotes nothing, so two
  apostrophes in text handed to `cmd /c` hide what stands between them from the rules. A
  here-document ends where a shell ends it: the closing word is put together as a shell does (`<<'EOF'`,
  `<<E"O"F`, `<<EOF+`), and a Windows line end behind it counts. A written word that the guard cannot
  place inside the project (Git Bash's `/c/Users/…`, a mounted drive) is searched by name, an output option's
  word among them. Three kinds of line are asked about although they name
  no such file. A line that changes a folder holding such files as a whole: `mv eval old`, `rm -r eval`,
  `git checkout HEAD eval`, a forced `git clean -fd eval`, `Remove-Item eval -Recurse`, and `cp -r` or `rsync`
  with such a folder on either side, because the guard does not tell a source from a target. A line that deletes or edits the files which a
  search of the same line finds in such a folder: `find … -delete`, `find … -exec rm` (or `cp`),
  `… | xargs sed -i`, `sed -i … $(git ls-files '*.py')`, a loop that reads the names
  (`… | while read f; do sed -i … "$f"; done`, `done < <(…)`, also where the loop writes by a redirect into its
  variable), `gci -r -Filter *.py | Remove-Item`, PowerShell's block with the write anywhere in it
  (`| % { $t = gc $_; Set-Content $_ $t }`) and `foreach (…) { … }`; the search's own file filter is
  respected, so `find . -name '*.pyc' -delete` passes. And a formatter that is given such a folder, or none
  (`black .`, `ruff check --fix`), where a frozen or harness `.py`, `.pyi` or `.ipynb` file lies below; since
  15 November 2026 with a reason of its own, which the unattended loop counts as routine like git that discards
  uncommitted work (`references/loop.md`, "Routine refusals"). A forced push carries both reasons, the
  destructive one and the push's. So does a forced `git clean` that names a frozen or harness file or a folder
  holding one (`git clean -f eval/metrics.py`, `git clean -fd eval`): it was asked about as destructive git
  alone and now carries the file's or the folder's reason beside it, so that the loop does not count its
  refusal as routine. Both rules read the `-f` wherever it stands among the options, and written out
  (`git clean -d -f`, `git clean --force`, which passed unasked before).
  Since 19 November 2026 two more kinds are asked about, each with a reason of its own that the loop counts as
  routine as well. A line that unpacks an archive into a folder in which a frozen or harness file, sealed data
  or git's own files lie, because an archive may hold a file of any name: `tar -xf x.tar` and `unzip x.zip` in
  the project folder, `unzip x.zip -d eval`, `7z x`, `cpio -i`, `Expand-Archive`, and Python's `extractall` and
  `shutil.unpack_archive` in code on the line; a folder that a variable or a command's output names counts as
  any folder. Unpacked into a folder of its own (`tar -xf x.tar -C raw`, `unzip x.zip -d raw`) it passes, and
  so does a line that only lists or prints (`tar -tf`, `tar -xOf`, `unzip -l`, `unzip -p`, `7z l`, `7z x -so`).
  And a line that applies a patch (`git apply`, `git am`, `patch`), whatever the patch names, because the
  guard reads the command and not the patch; `git apply --check`, `--stat`, `--numstat` and `--summary`,
  `patch --dry-run` (BSD's `-C` and `--check`), `git am --show-current-patch` and a call for help or the
  version pass (by the option's whole name: `patch --version-control=numbered` is another option, applies the
  patch and is asked about since 20 November 2026; git's `--help-all` is its help). Where the same line takes
  such an option of `git apply` back, git applies the patch (`git apply --check --no-check fix.patch`), so
  since that day any option there that starts with `--no-` is asked about, `--check --no-apply` among them,
  which applies nothing. One limit stays: behind the word `--` an option's name is a file's name to git
  (`git apply fix.patch -- --check` applies the patch), and the guard reads it as the option there, as its
  other rules that let a line pass by an option's name do (found on 20 November 2026, not repaired).
  A word of these two rules ends at a blank or at the sign that ends its command
  (`(cat x.tar | tar x)`, `patch<fix.patch`, `tar -xf x.tar -O; echo done`), so a label `patch)` at the start
  of a line of a shell's `case` is asked about as the command.
  The same day the list of writes grew by program text in languages whose write calls the guard
  keeps no list of (`node -e`, `deno`, `bun`, `perl -e`, `ruby -e`, `php -r`, `lua -e`, `Rscript -e`,
  `julia -e`) and in awk: on a line that runs one, a call whose name holds a word of writing
  (`writeFileSync(`, `unlink(`, `file_put_contents(`, `write.csv(`), a call that starts a command (`system(`,
  `execSync(`), a file opened to be written, and awk's `print > "file"`, `print | "cmd"` and `system(` count
  as a write (a command that a variable holds, `print | cmd`, is not read); and in Python by `os.open(`,
  `FileIO(`, a mode that the text gives by a name (`open(f, mode)`), `fileinput` in place and the two calls
  that unpack; in PowerShell by .NET's streams where a type is written (`[IO.StreamWriter]`,
  `New-Object IO.FileStream`) and by `::Open(` and `::OpenWrite(`, while `::OpenRead(` and `::OpenText(`
  read; and by `gawk -i inplace`. `sponge` names its file as `tee` does and is read as one.
  `sqlite3.connect` in Python code is asked about in the main session where the line names such a file; a
  read-only subagent may open a database, as it reads a study's. A write to the screen is none
  (`process.stdout.write(`, awk's `print > "/dev/stderr"`), nor are node's `createHash(` and
  `createReadStream(`. The guard reads the word and not the language, so some lines that only read are asked
  about where they name such a file, and refused to a read-only subagent: a regular expression's `.exec(` in
  node, a stream given as an argument (PHP's `fwrite(STDERR, …)`, julia's `write(stdout, x)`),
  `Object.create(null)`, perl's `delete $h{k}`, awk's `print (a || "x")`. The shell's own `printf` in front of
  a pipe into awk is no print of awk's (`printf 'x\n' | awk '{print $1}' f 2>&1 | tail -5`); with a redirection
  of its own in front of that pipe, or with another word between the pipe and awk (`| LC_ALL=C awk`,
  `| busybox awk`), it is still read as one.
  A `tee` is read past its own redirections: `tee >/dev/null eval/metrics.py` and
  `tee <<< "{}" eval/metrics.py` passed unasked from 15 November 2026, when a `tee`'s files were first read one
  by one, until that day, because the reading ended at the first redirection. And a program
  that counts where a command starts (`touch`, `patch`, `install`, a formatter, a program that unpacks) is seen
  behind `env -C <folder>` too, as running in that folder: `env -C sub touch ../eval/metrics.py` and
  `env -C sub black ../eval` passed unasked before. What the command behind it reads was followed already.
  Text that runs counts wherever it stands: the text behind a code flag, also where the flag stands in a group
  of letters, is cut short or has options behind it (`sh -ce '…'`, `bash -c -- '…'`, `bash -c -o pipefail '…'`,
  `powershell -com "…"`), every word of an `eval`, the text of a `trap`, a command inside `$(…)` or backticks
  (inside a string in double quotes too, and closed where a shell closes it: a bracket in quotes, a pattern of
  `case` and a command behind a here-document do not end it), the word of `${name:-word}` and `${@:-word}`, a
  text that the line keeps in a variable and may run from there (`c='rm x'; $c`, `d=$c; $d`, `c=rm; $c file`,
  zsh's `${=c}` and `${(e)c}`, `$c = 'del x'; iex $c`), the text that PowerShell makes a script block of
  (`[scriptblock]::Create('…')`, the engine's `InvokeScript('…')`) or runs inside a block (`&{iex '…'}`), a
  command that program text hands to a shell (`os.system('…')`, `subprocess.run([…])`), and a shell inside a
  shell three levels deep; a fourth level is asked about, because the guard does not read it. A message in a
  here-document that no program runs (`git commit -m "$(cat <<'EOF' … EOF)"`) stays unread.
  What counts as a word of an `eval` is read more exactly since 29 November 2026: all that follows it up to
  the end of its command, which is a sign of the line's own (`;`, `&`, `|` and their like, or the bracket that
  closes around the `eval`) or the line's end. A sign in quotes or behind a backslash is a word like any
  other; a redirection among the words is no word and neither is its target, and a number right before it is
  read both ways, as its file number and as a word of eval's; what stands in brackets or in backticks is a
  command of its own, and the words behind it are eval's still. Until then the words ended at the first sign
  that the guard's splitting gave, quoted or not, and went on over a line's end, and with a sign behind a
  backslash anywhere on the line all that followed `eval` counted. So `eval : ';' 'rm eval/metrics.py'`,
  `eval 2>&1 'rm eval/metrics.py'` and `eval $(pick) 'rm eval/metrics.py'` passed unasked in the main session
  and were let through to a read-only subagent (in the public `main` until this repair), while
  `python train.py --mode eval --ckpt runs/x/best.pt` with `echo "kill switch"` on the next line was asked
  about, and 100 lines of `python train.py --mode eval --ckpt runs/rN/best.pt | grep "loss\|acc"` took the
  guard to its limit of time (see the entry on time below). The guard reads the line a second time for this,
  with its quoted and escaped signs set apart, and compares the words of the two readings; where they differ
  it takes all that follows `eval`, and besides that the words up to the first sign of its own splitting,
  which were eval's whole text before (`eval ls sub bash -c 'kill 1' & echo "it's` is asked about through
  them): on a line that holds one of the ten letters that the second reading uses for itself (U+E000 to
  U+E009: nine stand in for the signs and one marks a word), and on a text with a quote that never closes.
  Limits of that reading, each run on 28 November 2026. A word of eval's that may stand for nothing is a word
  to the guard, so the one behind it is read as its argument: `eval "$x" 'touch eval/metrics.py'` passes
  unasked, in the main session and for a read-only subagent, as the plain `$x touch eval/metrics.py` and
  `watch touch eval/metrics.py` do (`touch`, `patch` and `install` count only where a command starts; `rm`
  counts wherever it stands, so `eval "$x" 'rm eval/metrics.py'` is asked about). Where all that follows
  counts, a text behind a redirection is read as an argument (`eval 2>&1 'touch notes.md'` passes for a
  read-only subagent on a line that holds one of those letters, and is refused on any other). On a line with
  one of the ten letters, what follows eval's own command counts too: `eval echo X; echo 'kill switch'`, with
  one of them for X, is asked about and refused to a read-only subagent, where the public version passed it
  (each of the ten run on 29 November 2026; they are letters for private use, which no ordinary line holds).
  A backtick holds a sign only where a later backtick of the text closes its command, and one behind a
  backslash opens none, in double quotes too: ``eval echo "`"; echo 'kill switch'``,
  ``eval echo "\`"; echo 'kill switch'`` and ``eval "echo `date`"; echo 'kill switch'`` pass, as they did
  before this reading. (Its first form, of the same day and in no public version, asked about the three and
  refused them to a read-only subagent; repaired on 29 November 2026.) Two costs stay of it, both on lines that
  the public version passed. The main session's rules read a line a second time with every backslash as a
  folder's separator, and there two backticks behind backslashes are a command's:
  ``eval echo \`; echo 'kill switch'; echo \` `` is asked about in the main session, in double quotes too, and
  passes for a read-only subagent. And another shell's reading of a line takes PowerShell's escape sign off
  before a letter, which leaves one backtick of each command in backticks, and two that are left pair: with
  one such command among eval's words and a second one behind them,
  ``eval "echo `date`"; echo 'kill switch'; echo "`hostname`"`` is asked about and refused to a read-only
  subagent (a reader's finding of 29 November 2026, run and left: the guard does not tell its readings apart
  where it reads eval's words, and with `$(date)` in place of either pair the line passes).
  A text with a word that cannot be read to its end (a quote that never closes, a backslash as the text's
  last character) is split at its blanks alone, for every rule: its words keep their quotes, so a text that
  such a line hands to a shell was not read. A POSIX shell runs the lines in front of the line with that
  word, and all of a line that ends in a lone backslash; of the word's own line it runs nothing (bash and
  dash in WSL and Git Bash, each run on 29 November 2026 with texts that only write empty files; PowerShell
  runs nothing at all of a text with a quote that never closes). So `bash -c 'touch eval/metrics.py'` with
  `echo "it's` on the next line passed unasked, where the first line alone is asked about, and a read-only
  subagent was let run `bash -c 'kill 123'` and `bash -c 'touch notes.md'` in front of such a line (in the
  public `main` until this repair; a program that stands bare on the line was seen all the same). Since
  29 November 2026 the guard reads such a text, and each of its other readings of it, once more up to that
  word, and the read-only rules do so for each text that a line hands to a shell. The cost: that reading
  ends at the word and not at its line, so a line of which no shell runs anything is asked about too and
  refused to a read-only subagent (`bash -c 'touch eval/metrics.py'; echo "it's` on one line), and so is
  such a text for the PowerShell tool, of which PowerShell runs nothing.
  PowerShell's escape character right before a line's end joins that line with the next, and no reading
  took it off there: `iex`, the sign, and `'kill 1'` on the next line were two commands to the guard and one
  to PowerShell, and passed unasked in the main session and for a read-only subagent (in the public `main`
  until this repair, of 29 November 2026). What PowerShell does was asked of its own parser, versions 7.7 and
  5.1, which agree. Where a word could start (behind a blank, at the text's start, behind a closing quote or
  bracket, behind `,`, `|` or `;`) the two lines are joined as by a blank, before a line feed and before a
  carriage return and a line feed. Right behind a character of a bare word, before a plain line feed, the
  line's end becomes a part of that word and the next line's first word goes on in it, quotes and all:
  `bash -c echo`, the sign, and `'kill 1'` on the next line hands bash a text of two lines. Behind a
  parameter, and behind a word's character before a carriage return, the line ends. The guard reads each of
  PowerShell's readings of a line in three more forms: every such sign a blank; only the signs that stand
  apart as blanks; and the signs right behind a word's character before a plain line feed as that glue, the
  others as blanks. With them `eval`, the sign, and a quoted text on the next line is asked about as in the
  public version (the form of eval's reading right before this one, of 29 November and in no public version,
  passed it). A text in single quotes keeps the sign for the shell that gets the text, and the third form of
  the line puts its pair of quotes where they end such a text: `pwsh -c 'iex echo`, the sign, and
  `"kill 1"'` on the next line, which hands `iex` two lines, was asked about in the main session, since the
  repair of 29 November, and passed for a read-only subagent, as it had in every form before and in the
  public `main` of that day (found by a reader of the repair on 29 November 2026 and repaired that day). So
  the read-only rules read each text that a line
  hands to a shell in the three forms of its own, three levels deep (a text that is handed on a fourth time
  in none of them, and no sign or line's end that only an escape inside such a text writes); the main rules
  read each such text with all their readings already. Within one form every sign of the text is read by one
  rule, where PowerShell reads each by its own place, so a text that mixes the places may be read in none of
  the forms as PowerShell reads it. Costs, all on the strict side: a sign inside a text in double quotes is
  read as a join, where PowerShell keeps the line's end (`pwsh -c "iex`, the sign, and `'kill 1'"` on the
  next line is asked about); behind a closing quote or bracket, behind `,`, `|` or `;` and behind a
  parameter a form reads a join or a glue that PowerShell does not make; a sign that the sign before it
  escapes (two of them before a line's end, where PowerShell ends the line, 7.7 and 5.1 asked) is read as
  one that joins all the same; and a POSIX line that ends in a closing backtick is joined with its next line
  in these forms. And time: on the texts measured with line feeds the forms made the main session's check
  1.1 to 2 times as long, and more where the text has carriage returns besides (the figures are under "How
  long it takes", below). cmd's caret before a line's end is read as before.
  A carriage return is a blank to the guard's splitting, and that to no shell (each run on 29 November 2026
  with texts that only write empty files): the Bash tool's shell on Windows (Git Bash) and cmd drop every
  one of a text that they read, inside quotes too; PowerShell (7.7 and 5.1) takes one that stands alone as a
  line's end; bash and dash in WSL keep it as a character of its word. So a backslash before a Windows line
  end joins two lines in Git Bash and joined none in the guard: `bash -c`, a backslash, and `'kill 1'` on the
  next line passed unasked in the main session and for a read-only subagent, and so did `kill` and a kept
  file's name written with a carriage return inside (in the public `main` until this repair); `eval` in the
  same place was asked about in the public version and passed in the two forms of eval's reading before this
  one. Since 29 November 2026 a text with a carriage return is read once more without them and once more
  with each lone one as a line feed, each with all the readings above. They are added readings, so such a
  text answers at least as the same text with plain line feeds does. (The guard's own note until then, that a
  backslash before a Windows line end continues a line in no shell, was wrong for Git Bash.) Three costs. Time:
  a text with Windows line ends is read twice and one with lone carriage returns up to four times, and each
  text that it hands to a shell in the same way again. The main session's check takes about twice as long
  with Windows line ends and three to four times with a lone carriage return besides (the figures are under
  "How long it takes", below); a text without one is read as before. And a line that PowerShell lets end:
  the text without them is read in PowerShell's forms too, since Git Bash drops the carriage return of a
  quoted text as well and PowerShell glues over the plain line feed that is left, so `bash -c echo`,
  PowerShell's sign, a Windows line end and `'kill 1'` on the next line is asked about and refused to a
  read-only subagent, though PowerShell, reading that line itself, ends it there and glues nothing. And one
  refusal that the unattended loop counted as routine: a forced `git clean -f`, a backslash, a Windows line
  end and `-x` on the next line is one line without its carriage return, so the `-x` counts for the clean,
  and the refusal names what git ignores and is not marked routine (it was, until then; a POSIX shell
  elsewhere keeps the two lines apart, and there the answer is more careful than the line). Limits:
  such a reading takes every carriage return of the text by one rule, so a text in which one shell reads
  them by one rule and hands a part on to a shell with another may be read in none of the forms as it runs;
  and one that an escape writes (`$'\r'`, PowerShell's `` `r ``) is read as its letter, as every such escape
  is.
  Limits. Not seen as a write of a frozen file: a git command that replaces the working tree as a whole
  (`git stash`, a change of branch, `pull`, `merge`, `rebase`; `git reset --hard` is asked about as destructive,
  and a change of branch while a run executes from the working tree); the files that an archive or a patch
  holds (since 19 November 2026 the line that unpacks or applies one is asked about, see above, but which file
  it would write the guard cannot say); a download that names only its address (`curl -O`, `wget URL`); a formatter
  the guard does not know (`autopep8 -i`, `yapf -i`, `prettier --write`); a `git clean` without `-f` in a
  repository whose `clean.requireForce` is switched off; a `cd` that `CDPATH` sends to another folder than the
  one below the session's; a `cd` with no folder that stands where the guard knows no command to start
  (`time -p cd`); a write behind an apostrophe in a here-document whose closing word starts with anything
  but a letter, `_`, a quote or a backslash (`<<1`, `<<+x`, `<<$x`);
  the whole project removed under another spelling of its folder (`rm -rf ../proj`); a frozen pattern that
  starts with a wildcard, which counts for the project folder but not for a named folder below it; `tee`
  behind a search (`… | xargs tee`) and a PowerShell block with a block inside it; and any program or script
  that puts the path together while it runs, a script that a loop over a search starts among them. The same
  holds for reading sealed data: a wildcard that program text applies below a folder which it names apart from
  it passes (`Path('data').glob('*/*.csv')`, `os.chdir('data')` before `glob.glob('*/*.csv')`,
  `[IO.Directory]::GetFiles("$PWD\data", '*', 1)`). Deleting sealed data is not reading it: a line that removes
  a folder in which sealed files lie, and no frozen or harness file, is not asked about (`rm -rf data` with
  `data/test/**` sealed; an independent review on 15 November 2026 pointed it out), while a move, a rename or a
  recursive copy of that folder is, and a forced `git clean` of it is asked about as destructive git, which the
  unattended loop counts as routine. For the frozen files, every run's record holds one hash
  over them (`frozen_hash`; `expctl hash` prints the current one, `expctl status` warns when ranked
  runs were made under other frozen files, and the final evaluation's receipt carries it), the loop compares
  the checksums of its protected files at every iteration, and `git status` shows the change where git tracks
  the file. In that hash a text file counts with LF line ends, so that a checkout with CRLF on another machine
  gives the same value. Every frozen file counts with its content. (Until 15 November 2026 at most
  64 MB were read, the smallest files first, and what lay beyond counted by its size alone, so that a change
  inside a large file left the hash as it was.) `expctl launch`, `nnremote launch`, `expctl hash` and the final
  evaluation read every file, so the hash in a run's record depends on nothing that a program could have written
  beside the files. `expctl status` is called often: it reads the smallest files, 64 MB of them, and a file
  beyond those once, and again when its size or one of its times has changed; meanwhile it takes that file's
  hash from `.claude/state/frozen-size-cache.json` (isolated from `integrity.py`'s `.claude/state/frozen-hashes.json` baseline since `v8.0.0`), a harness cache that every full read updates. What remains: a
  program that changes such a large file and writes the file's old hash there, or sets the file's times back, is
  not seen by `status` until the next launch, `expctl hash` or final evaluation. Two runs made under different
  frozen files hold different hashes whatever was written there, so the alert comes with the next run at the
  latest. A run made before that day holds the older hash, which `status` still takes for the same frozen
  files. The loop reads its protected files by a rule of its own:
  one over 64 MB in full once in a campaign's process, again when its size, its times or its first or last MiB
  have changed (before, only the size and those two MiB counted), and in full before every keep, before a
  confirmation's verdict and, on Windows, where a file has no change time, after every evaluation
  (`references/loop.md`, "Large protected files"). A full read of 1 GiB took 0.65 s on
  Windows and 0.44 s in WSL on 15 November 2026, from the system's file cache; a first read takes as long as the
  disk needs. The time grows with the number of frozen files, not only with their bytes: on Windows, measured
  on 15 November 2026 with the tests running beside it, 64 MB in 64 files took 0.1 s, 5,000 small files 2 s and
  20,000 small files 9 s (in WSL, on its own file system: 0.2 s and 0.7 s). The two launch commands, `expctl
  hash` and the final evaluation pay for the bytes and for the files each time; `expctl status` and the status
  at a session's start pay for the files and for the 64 MB they read, once a ranked run carries a hash. That
  hook has 30 s:
  with a frozen data folder of some 60,000 files or more the status at a session's start may not arrive, while
  the guard's protection of those files does not depend on it. The edit tools are asked about. The other way
  round, harmless lines are asked about when they hold such a write anywhere: a redirect to another file beside
  a second write or where its target is not read (`cat eval/metrics.py > out.txt; cp out.txt x.py`,
  `bash -c "cat eval/metrics.py > out.txt"`, PowerShell's `python eval\metrics.py > score.json` with its
  backslash; alone and in sh's spelling it passes since 15 November 2026, above),
  `cp -r eval sub/copy`, `ruff check --fix .`, `ls *.py | xargs black`, a line that names such a file beside a
  word in capitals that is a program's name (`RM`, `CP`, `DD`, `TEE`) or beside a restore of another file, and
  a line whose variable holds a harmful-looking text beside a runner
  (`note='rm -rf runs/old'; python -c "print(1)"`).
  `tests/test_guard_live.py` checks a sample of this list at every test run: it builds command lines from parts
  (a verb, a way to write the path, a wrapper), asks the guard, and gives every line that passes to a real
  shell in a temporary project (bash, zsh where it is installed, PowerShell on Windows). A line that passed
  must not have printed or copied the sealed file or changed a frozen file. It finds what its parts can build
  and nothing else: an independent review on 15 November 2026 found forms that the parts did not hold, which
  the guard now reads and the parts now build.
- Recursive commands over the project root (`grep -r`, `rgrep`, `find`, `ls -R`, `tree`, `du -a`, `tar`, `zip`, `cp -r`,
  `cp -a`, `rsync`, `diff -r`, `git diff --no-index` with two folders, each in any case of its name, a path with `**`
  in it such as `cat **/*.csv`; in PowerShell and cmd.exe `Get-ChildItem -Recurse` with
  its short forms, `dir /s`, `findstr /s`, `tree /f`, cmd's `for /r`, `Copy-Item -Recurse`, `Compress-Archive`, `robocopy`, `xcopy`,
  a .NET call with `AllDirectories`) are asked about when sealed files lie below it on disk, as in every folder
  below the root. So is a move or a rename of a folder that holds sealed files (`mv`, `git mv`, `Move-Item`,
  `Rename-Item`, `ren`): under another name nothing would seal them. A recursive command passes when it names the folders it needs
  (`grep -rn x src tests`, `Get-ChildItem src,tests -Recurse`) or gives a file filter that leaves the sealed files
  out (`--include='*.py'`, `-name '*.py'`, `--exclude-dir=data`, `-Filter '*.py'`, `-Include '*.py','*.md'`). `rg`
  and the agent's own Grep tool pass where git's ignore rules keep ripgrep away from the sealed files. They do not
  when the command turns the rules off (`rg -u`, `--no-ignore`, `git grep --no-index`), follows links (`rg -L`) or
  names files to include that match the sealed files or their ignored folder: `rg -g '*.csv'` reads a csv file that
  git ignores by a rule for the file (`*.csv`), while a rule for the folder (`data/`) holds (compared with ripgrep
  15.1 and Claude Code's Grep tool on Windows, 12 November 2026). Nor do they pass where ripgrep's own files take
  the rule back: a `.ignore` or `.rgignore` file, beside the ignored folder or in a folder above it, with a `!`
  line for its name, or a configuration file named by `RIPGREP_CONFIG_PATH` that turns the rules off, follows
  links or names files to include (`rg --no-config` sets that file aside; compared with ripgrep 15.0, 13 November
  2026). The guard reads each command of a line by
  itself and follows `cd`, `pushd` and `popd`, subshells, `git -C` and `env -C`. A path that names nothing where
  the line runs is read from every folder the line names as well, so that a sealed file reached through a
  program's own change of folder is refused (`sudo -D data cat test/x.csv`, `tar -C data -c test/x.csv`,
  `python train.py --data-dir data --eval-file test/x.csv`). Each tool's filters are read that tool's way (grep's
  `--include` and `--exclude` in their order, find's `-name` with `-o` and `-not`, ripgrep's `-g` and `-t`), and
  the target of a redirection (`2>/dev/null`) or the value of an option does not count as a folder the command
  names. `ls -r` and `dir -s` count as recursive wherever the shell may be PowerShell (Claude Code's PowerShell
  tool, Codex, Cursor, a line that names `powershell`, `pwsh` or `cmd`), and not in Claude Code's Bash tool, which
  runs a POSIX shell. Limits: it does not read depth options (`find -maxdepth 1`, `tree -L 2`, `-Depth 1`; only
  `-Depth 0` is read as one folder), PowerShell's
  `-Exclude`, the exclusions of `tar`, `zip` and `rsync` or a wildcard path (`gci -r *.py`), so those are asked
  about at the root as well, as is a search with a long option the guard does not know in front of its folders;
  behind a wrapper it does not know (`xargs`, `wsl`, `ssh`) a search of the root with a Unix tool is not
  questioned, only one of a folder below it; a path given through a variable (`$DIR/data`) is not followed; a
  command word in quotes is recognised as far as the point above on the writes that the guard knows says
  (`g'r'ep` and `"C:/Program Files/Git/usr/bin/grep.exe"` since 21 November 2026; `sudo -u me "grep"`, which
  stood here as a limit beside them, was asked about before that day already), and a `**` that stands alone is
  not read as a
  path (`ls **` under bash's globstar); a link that one line makes and reads through (`ln -s data d2; cat d2/…`)
  is not followed, as it is in every later call; a heredoc line that starts with `find` or `tree` is read as a command;
  a command line inside one quoted argument (`Start-Process -WorkingDirectory data cmd '/c type test\x.csv'`) is
  not read; and program code that moves the tree (`shutil.move`, .NET's `Directory.Move`) is not parsed. A walk
  in program code is seen in two forms only: a .NET call with `AllDirectories`, and, since 14 November 2026,
  Python code that an interpreter is handed on the line (`python -c`, a here-document or standard input it
  reads) with `os.walk`, `Path.rglob`, `shutil.copytree`, `shutil.make_archive` or a `**` in a string; such a
  walk is asked about also where its folder is a variable or the `**` stands in prose. Not seen: a walk in a
  script file, in another language or through `tarfile`'s `.add()`, a here-document that a command writes into
  a file, and a shell command inside a string of program text (`os.system('find data -type f')`), which is
  checked only for the paths it names. One more limit, measured on 13 November 2026 with 19,000 and with
  20,500 files in front of a sealed one: the look on disk stops after 20,000 files per folder it walks, and a
  sealed file beyond them is not seen, so the command passes. Where a sealed pattern begins with `**/`, that is
  any recursive command or search over a folder, the project root included, in which more than 20,000 files come
  before the sealed one. Where a pattern names some files of a folder (`data/held/*.csv`), it is such a command at
  the project root, or the Grep tool from a folder above, when more than 20,000 other files of that folder come
  first. Where a pattern seals a whole folder (`data/test/**`), the guard walks that folder on beyond the 20,000
  files for up to five seconds of the hook call, and a walk that the time ends counts as reading it, so the
  search is asked about (since 14 November 2026; before, `grep -r --include='*.csv' x .` over a folder of 25,000
  images and a label file passed). A sealed file that a command names is refused at any size.
  Keep a test split of that size outside the repository.
- Other checkouts of the repository: the guard applies the project's rules to run snapshots, to the main checkout
  and to every worktree that git has registered, wherever it lies (it reads the list from git's own files), and
  it combines their configs: what any checkout seals or freezes is sealed or frozen in all of them (closed and
  tested on 12 November 2026). A plain copy of the project, or a second clone in another folder, is a
  different project to the guard: its files are not covered from here. Keep the test split outside the
  repository if copies exist.
- Sessions started in another checkout: those rules reach the other checkouts' files, but they bind only a session
  in which the guard runs. Claude Code reads `.claude/settings.json`, and with it the hooks, from the folder the
  session starts in. A session started in a checkout without the kit's settings (a worktree on a branch without
  the kit, or the main checkout when the kit lives in a worktree) therefore runs unguarded and can read what the
  project seals there; so does one started in a subfolder of the project, so start the agent at the project root.
  `expctl selftest` warns when the repository has checkouts without the guard. `install.py --target DIR
  --worktrees` registers it for them: one hook entry in `.claude/settings.local.json` of each such checkout, and on
  Linux and macOS of the main checkout as well, because Claude Code reads
  that file from the session's folder on Windows and from the main checkout's root on Linux and macOS, and a
  worktree session started from its desktop app takes settings, hooks, skills and agents from the main checkout's
  root (code.claude.com/docs/en/settings and /worktrees, read 13 November 2026). The entry runs this project's guard with this project's config and audit log and does
  nothing in the project's own sessions. Git is told to ignore that file (one line in `.git/info/exclude`); a
  local settings file that git tracks, that cannot be read as settings or that cannot be written is left alone
  and named. Checked live on native Windows with a headless
  session in a worktree without the kit, once with the kit in the main checkout and once with it in another
  worktree (Claude Code 2.1.322, 13 November 2026): the session read a sealed file before the option was run and
  was refused after it, with the refusal in the kit checkout's guard log. Not checked live: Linux and macOS, and
  the desktop app's worktree sessions. Limits: Claude Code only; a worktree
  added later needs the installer again; a desktop-app worktree session gets the guard this way but the skill and
  the subagents only if the main checkout has them; each tool call in those checkouts costs one guard run, and on
  Linux and macOS each call in the project's own sessions one interpreter start; and if the project folder is
  moved or deleted while the entries exist, every tool call in those checkouts is refused, with a message that
  names the entry, until the kit is back or the entries are deleted (`--uninstall` removes them).
- Sealed data behind a link (a symlink or a junction, to storage outside the repository or into another
  checkout) is sealed at the link and at its real place, for reads and for searches. The guard judges a search
  by where the files really lie, as ripgrep does: a search of a linked data folder is refused even where git
  ignores the link (compared with ripgrep 15.2 on Windows, 12 November 2026). So if a link ends in a folder of
  another checkout that git does not ignore there, a search of that whole checkout is refused as well: keep
  linked data in a folder that git ignores, or outside the repository. A hard link to a sealed file cannot be
  told from its path; making one names the sealed file, which the guard refuses. A run's snapshot judges every
  source file by its real place as well as by its name (since 14 November 2026): a sealed file that a junction
  or a link gives a second name (`alias` leads to `data`, and git lists `alias/test/x.csv`) stays out, where it
  was copied in under the link's name before, and a link to a folder that would lead out of the snapshot is
  linked without the sealed paths below it. Where the sealed folder is itself a link to storage elsewhere
  (`data` leads to another drive, `data/test/**` is sealed), a file is also judged by the name the sealed
  pattern has for that storage: a second link to the storage, to `data` or to its sealed folder brings no
  sealed file into a snapshot or a remote run's archive. Where the filesystem ignores case (Windows, macOS), the run tools
  read the sealed, frozen and editable patterns that way too, as the guard did already: `data/Test/x.csv` is
  the file that `data/test/**` names, in snapshots, in the loop's checksums and in a remote run's archive.
  Limits: making a junction or a link to a folder with sealed files is not asked about. A link inside a
  git-ignored folder is not looked into when the sealed pattern begins with a folder's name: with `data/test/**`
  sealed and `cache/alias` leading to `data`, the folder `cache` is linked whole, and a run's own code can reach
  the sealed files through it (a pattern such as `**/test/**` finds them there and keeps them out). And name
  sealed data by its path in the project (`data/test/**`): a sealed pattern written as an absolute path does
  not keep a git-ignored link to that folder out of a snapshot (tried on Windows, 14 November 2026).
- Sealed files that git tracks are a gap. The guard checks the paths a command names (`git show <rev>:<path>`
  is refused), and git prints a tracked file without being given its name: `git log -p`, `git show <commit>`.
  Keep the test split out of git. `expctl selftest` warns when sealed paths are tracked; a line
  `<pattern> -diff` in `.gitattributes` keeps those two commands and `git diff` from printing the content
  (checked with git 2.52), not `git cat-file` or an archive. The loop's Claude Code sessions have no shell.
  Files that git ignores get into its store by a forced add (`git add -f data`, `-Af`, `--force`, a wildcard) or
  a stash of everything (`git stash --all`), from where `git diff --cached`, `git show` and `git stash show -p`
  print them without naming one: the guard asks when sealed files lie below what such a command takes (since
  14 November 2026). An ordinary add and `git stash -u` take only what git does not ignore and stay unasked, so
  keep the sealed files ignored.
- The rule against starting the final evaluation directly compares commands. It knows the configured command
  after `cd`, in a chain and behind `py` or `cmd /c`; a wrapper script or an option with a value
  (`python -X dev ...`) gets past it. `sealed_tokens` is the stronger rule: a command that names the variable
  your evaluator needs for the test split is refused, however the rest of it is spelled.
- It fails safe: an unreadable hook input is refused, also one that is nested too deeply to read (since
  14 November 2026; before, the guard ended with an error there, which an agent program takes for a hook that
  failed); an unreadable config or an internal error turns every
  action, reads included, into a question (a refusal where nobody can be asked). So does a check that takes the
  guard longer than 12 seconds (a path on a server that does not answer, a line with very many different
  searches): its hooks give it 15 to 20, and not every agent blocks a call whose hook ran out of time. The
  12 seconds begin before the guard reads its input (since 3 December 2026; before, when the input had been
  read and the project's folder found, so input that did not end, or a project folder on a server that does
  not answer, got no answer from the guard). Input that has not ended when they are over is refused, as
  unreadable input is: there is nothing to ask about, and it is the input that says whether a question would
  reach a person. An answer that the timer gives before the project's folder is
  found leaves no line in the guard's log, which lies in that folder; and where the timer's answer cannot be
  written at all, the call is refused by the exit code. So is an error that nothing inside the guard caught
  where stderr takes no line for its reason (a stream that is not there, a pipe whose reader is gone), and an
  answer that its own stream does not take: a question or a refusal where stdout is not there, and whatever
  the guard writes to a pipe whose reader is gone. Since the same day: before, the hook ended there with exit
  code 1 or 120, which an agent program takes for a hook that failed, and, where stdout was not there, with
  exit code 0 and no answer. Not covered: where the hook's own file lies on the
  server that does not answer, the guard does not start, and the hook's own time limit applies as before.
  The input is read as UTF-8, which is what the agent programs
  write (since 3 December 2026; before, in the system's encoding, so on Windows a sealed or frozen pattern
  with a name outside ASCII did not match its own files, and a character whose bytes the code page lacks made
  the input unreadable); input whose bytes are no UTF-8 is refused as unreadable, and the refusal says so. With
  that question the guard gives what the sets of rules that had read the call to its end by then have found
  (since 29 November 2026): a read-only subagent's call is read by that subagent's rules and then by the main
  rules, and each set gives what it found when it has read the call to its end. A refusal that is given so
  stays a refusal, as it would if the check had ended, and a question is asked with the timer's; what a set has
  found while it is still reading is not among them. Until then the timer's question stood alone (seen on
  21 November 2026, for a read-only subagent, on a generated line of 7,500 commands that each hand a shell a
  program's name in quotes, `bash -c "'cat' f1.txt";`, with `touch notes.md` behind them: the write, which
  that subagent's rules had refused in about a second, was asked about). An error inside the guard keeps what
  the rules had found before it in the same way. Claude Code
  older than 2.1.295 lacks the `onFailure` setting that blocks tool calls when the hook cannot run at all. Run
  `expctl selftest` after changes.
  The two subagents' own hook carries the same setting, and an error that nothing inside it caught is a refusal
  there too (exit code 2, since 3 December 2026; before, it ended with exit code 1, which only that setting
  turned into a refusal), and so is a guard file beside it that is missing or that a cut-off write left as no
  Python. Claude Code runs a project subagent's own hooks only in a
  folder whose trust dialog was accepted, and never in a `-p` session; the project-wide guard applies the
  read-only rule to their calls either way. That rule refuses the write verbs, redirects, formatters and code
  that writes; it does not read output options, so `sort -o notes.txt notes.txt` passes it (a frozen or harness
  file there is asked about by the guard's own rule). It takes a write verb as a word wherever it stands on the
  line, so `echo rm` and `n=$(echo rm); echo $n` are refused to such a subagent, though they only print (with
  the word in quotes, `echo "rm"`, they pass). That stays as it is (looked at on 28 November 2026): the same
  reading is what refuses the verb behind a program that the guard does not know to lead to a command
  (`watch rm x`). Checked live with the two agents passed through `--agents` (Claude
  Code 2.1.322, native Windows, 12 November 2026): a hook that cannot run blocks the call with the setting and
  lets it through without. Not checked live: the agent files themselves in a trusted folder.
- How long it takes: after 12 seconds the guard answers with a question by itself (the point before this one), and
  that question can come later than the 12 seconds, because the timer cannot answer while one search of a pattern
  runs. A read-only agent's call is put to both sets of rules, one after the other, under that one limit, and
  takes about the two times together. A line with many words that set a variable no longer takes the guard to
  the limit (since 21 November 2026; before, 1,000 of `a=1;` with no blank between them, 3,000 lines that each
  set a variable and read it, or 30 variables set to nothing in front of `echo 'x'` took the main session there):
  20,000 of `a=1;` (80 KB) take the main session about 3 seconds and the read-only rules alone half a second on
  the machine where this was measured. A row of 320 KB is at the limit: 10.5 seconds as the main session, 1.5
  under the read-only rules alone and 12 as a read-only agent's call, which got the question in some runs; with
  other work on the machine the main session got it too.
  Not so in a line in which a word runs up to a quote or a backslash at a place where a command can start: at a
  line's beginning, behind `;`, `&`, `|`, `{` or a backtick, behind an opening bracket that follows no letter,
  digit, `)`, `]` or `=`, or behind cmd's `/c` or `/k`. A quoted text holds such a place too (`"r${i}"`,
  `"a;b"`), and a program that is named by its folder with backslashes is such a word
  (`.\venv\Scripts\python.exe x`). (Until 29 November 2026 this text named the quote and the five signs alone;
  a reader's finding of 24 November.) There the guard reads the whole line for a command word in quotes as it
  did before: in front of a quoted text a row of variables with the square of its length, and variables set to
  nothing 1.6 to 1.7 times as long with each of them. 8,000 of `a=1; ` in front of `echo x "r${i}"` take the
  main session 5 to 5.5 seconds and a read-only agent's call 9.5 to 11.5; in front of
  `.\venv\Scripts\python.exe x` they take 2 seconds and 2.3, and the time grows with the row's length alone
  (0.6 seconds at 2,000); in front of `echo x` they take 0.7 (each measured on 29 November 2026). A
  here-document of 8,000 lines `KEY=value` in front of `echo "r${n}"` takes the main session 11.5 seconds and
  a read-only agent's call to the question (3,000 lines: 2.4 seconds and 3.6); 36 variables set to nothing in
  front of `echo x "r${i}"` take the main session 11 seconds and a read-only agent's call to the question, and
  39 take the main session to it too, after about 45.
  The search that decides this ends in front of such a word and does not read the word itself. That stays as
  it is (looked at on 29 November 2026): it is what keeps a loop of 3,000 lines
  `echo "runs/r${i}_N" "logs/$i-N.txt"` at 2.3 seconds as the main session, where the search that read the
  word too took 8.4 to 8.9 (21 November 2026); its price is on the rows of variables above, which were made up
  to find it. For the same reason the naming of command words in quotes gets no bounded form of its own.
  Since 29 November 2026 two kinds of long loops no longer take the guard to the limit. Lines that name `eval`
  as an argument: 3,000 lines of `python train.py --mode eval --ckpt runs/rN/best.pt | grep "loss\|acc"` take
  the main session 6 seconds, the read-only rules alone 0.7 and a read-only agent's call 6.2 to 6.7; with
  `> logs/eval_N.txt` behind each, which such an agent is refused, its call takes 7 seconds and gets the
  refusal. Until then 25 such lines took the main session 4 to 5 seconds and 50 took it to the limit, because
  the `\|` put every `eval` of the text on the reading that takes all that follows it (see "What counts as a
  word of an `eval`", above), and 3,000 took the read-only rules alone there. And lines that hand a shell a
  text: 3,000 lines of `bash -c "cat sub/fN.txt"` take the main session 3.4 seconds where they took 11.7 or the
  limit, because the words behind a shell's flag were read up to the text's end for every flag; they are read
  now only where an option follows the flag. What the exact reading of eval's words costs: an `eval` with a
  redirection behind a number among its words is read both ways, so 4,000 of `eval echo rN 2>&1 'x';` on one
  line take the main session about 6 seconds where they took 4.4.
  What the readings for a carriage return and for PowerShell's sign before a line's end cost in time, both of
  29 November 2026 and measured that day in two series that agree within half a second (see "A carriage
  return" and "PowerShell's escape character", above): a text with neither takes what it took. On the long
  texts measured the main session took 1.5 to 2.5 times as long with Windows line ends as with line feeds,
  and 2.8 to 4.3 times with a lone carriage return in the text besides, the more where the text hands a text
  to a shell. Of `python train.py --lr 0.001 --seed N --out runs/sN 2>&1 | tail -n 1` 2,000 lines take it
  2.7 seconds, 4.3 and 7.7; a here-document for `python -` of 1,000 lines 1.9, 3.4 and 6.2, and one of 2,000
  lines 3.6, 6.6 and the limit; `bash -c "…"` around 1,000 lines 1.8, 4.0 and 7.4 to 7.9; and 3,000 of the
  lines above that name `eval` as an argument about 6 seconds with line feeds and about 10 with Windows line
  ends. The read-only rules alone take 0.4 to 0.8 seconds on the longest of each kind with line feeds, up to
  1.3 with Windows line ends and up to 2 with both. PowerShell's sign costs by itself: 2,000 commands of two
  lines that it joins take the main session 6.3 seconds as the PowerShell tool's text where they took 5.5,
  and with Windows line ends they take it to the limit where they took 5.6; `pwsh -Command "…"` around 300
  such commands takes 1.7 seconds, 4.2 and 6.8, where it took 1.1 whatever the line ends. Where the main
  rules pass the limit on such a text, a write in it is refused to a read-only agent all the same, since
  that agent's own rules run first (`bash -c "…"` around 2,000 lines and a write, with both kinds of
  carriage return: refused after 12.1 seconds); those rules took about 5 seconds on 4,000 such lines, and
  no longer text was measured.
  Left as they were, each measured on 29 November 2026 and each as slow before that day's repair: a command in
  `$(…)` on every line (of `v=$(cat "runs/rN/best.txt"); echo "$v" | grep "loss\|acc"` 750 lines take the main
  session 3.4 seconds, 1,500 take it about 10 and 3,000 take it to the limit; the read-only rules alone take 0.6
  at 3,000); an `eval` of such a command on every line (of
  `eval "$(python tools/env.py --run rN)"; grep "loss\|acc" runs/rN/train.log` 400 lines take the main session
  1.8 seconds, 1,000 take it 4 and 3,000 take it to the limit, where 100 did until that day); `cmd /c "…"` with
  a redirection behind it (of `cmd /c "type docs\fN.txt" 2>nul` 2,000 on one line take the main session 7 to 8
  seconds, and 4,000 on one line or 3,000 lines of it take it to the limit); and lines that name `eval` in a
  text with a quote that never closes, where all that follows each `eval` counts as before (100 of the lines
  above and a last line `echo "it's` take the main session to the limit).
  Lines made up for it still reach the limit as the main session: 20,000 variables in front of a `cd`, a
  here-string or a quoted command word (the question then came after 14 to 24 seconds); a wrapper's option
  written 8,000 times with no blank (`env -i;env -i;...`; after 14 seconds, and after 32 under the read-only
  rules alone); and a row of words that the guard reads in two ways each, where the time grows 1.6 to 2 times
  with each of them (`a= env a= env ...` reached the limit at 21 pairs, one pair sooner than before this change;
  28 options of `sudo -u -u -u ...` took 3.5 seconds). A run of one sign stays near the limit: 20,000 of `{`
  take the main session 9.5 seconds and the read-only rules alone 6.5 to 7, with the square of the run's length
  (5,000: 0.8 and 0.6), and inside a quoted text 1.4 (seen on 21 November 2026, measured again on 29 November
  and left: no ordinary line holds such a run).
- The receipt of the final evaluation is a record, not a seal: it counts the uses that went through
  `expctl final-eval` in this checkout and in every worktree that git has registered, and a copy of its rows in
  git's common folder (`.git/nn-training-final-eval.jsonl`) keeps the uses of a worktree that was removed.
  Deleting `.claude/state/final-eval/` and that copy resets the count (the guard asks before a command or an edit
  touches either; the journal entry of each use remains). Of two that are started at the same moment, one runs:
  the other finds the first one's row ahead of its own in the record, gives way before it starts the command,
  and stays in the receipt as an attempt, which counts as a use afterwards (since 15 November 2026; both ran
  before).
- A project's launches take turns, since 3 December 2026. `expctl launch` refuses a command that is active already
  on the same source (exit code 4) and a GPU that an active run holds (exit code 5), and a run counts as active only
  once its supervisor has left the record of its process, a second or so into the launch. Launches at the same
  moment each found nothing before, and all started: four of one command, and four on one GPU (run so on Windows and
  in WSL). A launch now holds a lock in the runs folder (`.launch.lock`) from that look to its answer, so one of them
  starts and the others are refused. It waits for the lock for two minutes at most and then goes on without it, as
  on a file system that has none. A run that a launch has made, and whose supervisor has not left its record yet,
  counts for the next launch as an active run does during its first minute: the launch's own look for that record
  ends after five seconds. A launch whose supervisor cannot be started, or whose supervisor's log cannot be opened,
  leaves the run's exit record with that reason: the run reads as failed and holds nothing, and the same command can
  be launched again at once (the second of these ended in a traceback before). Not covered: a supervisor that takes
  longer than that minute, a launch that needs more than the two minutes before its run's folder holds a manifest (a
  very large snapshot), and a start that fails on a disk which takes no write, where the minute stands.
- What `expctl status` reads, and what it says first, since 3 December 2026. Status reads the newest 2,000 run
  folders, by the folders' time, and says in a note how many older ones it did not read; `compare` says so too. A run
  that is named is found among all of them (`status --run`, `stop`, `resume`, `watch`, `curve`, and a run's id in
  `compare`). Before, such a run was "no run" to these commands while its folder was there, and nothing said that the
  counts and the ranking were those of the newest 2,000. The alerts begin with what needs a look now: a run that is
  stalled or past its deadline, a live run's non-finite values, a run whose files cannot be read, lost runs, a GPU
  that several runs share, low disk. What is said of runs that have ended comes after it (non-finite values,
  unreadable files, a seed that the run did not take, a recorded checkpoint that is missing), so the cap on the list
  (`limits.alerts`, 12) cuts that first, and the brief form, which shows five, says how many alerts it left out.
  A run whose state is `unknown` counts as one that needs a look now, however old its folder is.
  Before, the list stood in the order of the code: a dozen old runs with non-finite values pushed a lost run, a
  shared GPU and a nearly full disk off it, and the brief form left out all after its fifth without a word.
- How a launched run's processes are followed, since 20 November 2026. `expctl launch` looks at the supervisor it
  started, for five seconds, and five more where it starts a second one. (Through tmux it starts none itself: it waits
  five seconds for the supervisor's record and answers `ok` with a warning when there is none. The session's name is
  in the manifest from its first writing, since 29 November 2026; before, the launch wrote the manifest a second time
  once the session was there, and where that write failed, as on a full disk, it ended in a traceback with no answer
  while the session had started the run. A launch whose session cannot be made answers with exit code 8 and takes the
  run's folder away again, the manifest with it. On Windows the folder stayed until 29 November 2026, with an empty
  `supervisor.log` that the launch still held open, so a launch that had answered with an error left a run that read
  as `unknown` for good.) A supervisor that ended before it started the command is started once more, and the answer
  (`warning`) and `supervisor.log` say so; if the second one ends too, or the system refuses the second start, the
  launch answers `ok: false` and names both, its own exit code is 9, and the run reads as `failed` with that reason.
  Before it says so, the launch makes the run's log itself, so that a supervisor which comes to the run after that
  starts nothing (since 21 November 2026; before, where what the launch had seen end was the small program of an
  environment's `python.exe` on Windows and its interpreter was still on its way, that one could start the command of
  a run that read as `failed`, which `expctl stop` refuses as not active; run with stand-ins, not seen). (Where the
  launch cannot write that reason into the run's folder, as on a full disk, it answers all the same and says so, and
  the run reads as `unknown`; after a minute, status takes a log that the launch made for a supervisor's and says that
  the command may have run. Since 21 November 2026: before, the launch ended in a traceback with no answer, so the
  loop had no run to count. Run with stand-ins, on no full disk.) One that ended after the run's log was made, the
  first or the second, is not started again, because the command may have run. The launch then looks five seconds more
  for the record of the run's process. Where it comes, from a supervisor that outlived the process the launch held or
  from the first one, whose log the second one found, the launch answers `ok` and says so in `warning` (since 21
  November 2026; before, an error at once, though the run was supervised and went on). Where none comes, the launch
  answers with the error and `command_may_run: true`, says what to look for before a second launch, and writes no exit
  record, so the run reads as `unknown`. The error quotes what `supervisor.log` says last, after that advice, but no
  line of the kit's own: not that of a second supervisor which found the run's log there, which ends "this one starts
  nothing and ends" (since 21 November 2026; before, it was the error's end, and most of the 300 characters that the
  loop kept of a launch's error). Of an error that is longer than its message holds, the loop keeps both ends, the
  first 180 characters and the last 100: what happened, up to whether the command may have started, and what the log
  says last (since 29 November 2026; before, the last 300 characters, which were the advice and the quoted line
  without what had happened where the error of a command that may be running quotes a long line). What goes is the
  advice between them, which is for a caller that launches by hand: the loop waits the run's time out and asks for its
  stop by itself. Of a launch that gave no answer it keeps the end of what was printed. (A supervisor that cannot
  start the command writes the reason as the run's exit record, since 21 November 2026 for any error. Before, only for
  the system's own: a manifest with a null character in a word, which no command line can hold, left the log without a
  record, and a launch reads that as a command that may run.) (A supervisor that cannot write one of the run's
  records, as on a full disk, goes on, since 29 November 2026. It says so in `supervisor.log`, once for each record
  and with what the record would say; it tries the record of the command's process again every two seconds while the
  command runs, and the record of the run's end fifteen times, two seconds apart, and where that one is never written
  its own exit code is 1. Before, the first such write ended it in a traceback, and where that was the record of the
  command's process, the command went on with no supervisor to end it at its deadline or on a stop. While the record
  of the command's process is not written, the launch answers `ok` without a `pid` and with a warning, a run without a
  heartbeat reads as `unknown`, and `expctl stop` refuses it as not active; its supervisor still ends it at its
  deadline. A signal that reaches a supervisor after its command's end, as in the half minute of those fifteen tries,
  is passed on to no process, since the command's number is free by then; until this change a supervisor ended within
  a moment of its command, and a signal in that moment was passed on to that number. Run with stand-ins, and as whole
  launches on Windows and in WSL where a stand-in fails that one write; on no full disk, where the stop's own request
  file could not be written either.) (A supervisor closes its own handle of the run's log once the command has one,
  since 29 November 2026; before, where Python shows its warnings about resources, as in its development mode, it
  wrote three lines about that handle into `supervisor.log` at each supervisor's end.) Where its command writes
  records of its own, the run reads as `running` by its heartbeat and then as its result says; where the command ends
  without a result, as `running` until the last heartbeat is `heartbeat_stale_seconds` old, then as `unknown`. The
  loop waits out the time of such a run and asks for its stop before its next step (since 21 November 2026; for one
  commit it went on at once, with that command still on the machine). The wait is the run's budget, its grace,
  `kill_after_s` and 60 s on the monotonic clock, which leaves out time asleep on Linux and macOS; it counts as
  GPU-hours of the campaign, as a run's time does, and the campaign's limit of hours ends it as it ends a run. With no
  supervisor left, that stop reaches the command only where a heartbeat makes the run read as active: it leaves the
  request that a trainer which polls `RunLog.should_stop()` obeys; on Windows it ends the tree of the process that the
  heartbeat names 20 s later; on Linux and macOS it sends that process a SIGTERM under the rules of a graceful stop
  and kills it 20 s later where it has not ended, with its group where it leads one, and no later process that has its
  number (since 29 November 2026; before, the one signal and no more, so a trainer that did not end on it stayed
  beside the campaign's next run); and a run without a heartbeat it refuses as not active. Of the ways that were open
  this is the one the kit takes: to end the campaign after such a launch would give up a night's work for one
  supervisor, and to kill the group of a process that does not lead it could end programs that are not the run's.
  Under a wrapper (`uv run`, a script with more steps) the process that the heartbeat names is the trainer: the
  wrapper is not ended, and a script goes on with its next step. A command in a process namespace of its own
  (`--unshare-pid` in the run's command) gets the request and no signal. What does not end stays beside the next run
  (not repaired: it takes a place where a stop finds all of a run's processes without the run's supervisor, a job
  object on Windows, a control group on Linux; tried on Windows 11 and in WSL on a trial's own processes). `expctl
  stop` by itself, since 29 November 2026. With no supervisor left and a process that it takes for the run's, it comes
  back when that process has ended, at the latest after the seconds that the run has to end in, when it kills it (on
  Windows as before; on Linux and macOS it came back at once, with the one signal sent). Those seconds are the call's
  `--kill-after`, else the configuration's `kill_after_s`, and 120 where neither names any; a `--wait` counts on top
  of them only where the process is still there after them. So a caller with a limit of its own for one command, as an
  agent's shell has, names a `--kill-after` that is three minutes or more below that limit (the `--wait` of 60 s and
  room for the kill; the skill's row on stopping a run gives the sum) and still long enough for the run to save its
  checkpoint in. For a remote run the call's `--kill-after` counts too, since 2 December 2026: the run's controller
  waits those seconds, on the clock that is never set, before it kills the run on an ssh-type target or cancels a job,
  and it hands them to the run's supervisor there with the request. A later stop that names fewer cuts the wait. One
  that names more, or none (which is the configured seconds again, as for a local run), changes the controller's wait
  alone: the supervisor there keeps the seconds that it was given first. And once a run is a minute past its reserved
  hours, the controller waits the configured seconds at most, whatever the stop names. (Until then both sides waited
  the configuration's `kill_after_s`, whatever the stop named, the controller on the system's clock. Run against the
  two stand-ins of `tests/test_remote.py`, not against a real job, which costs money.) Which request is a stop for a
  controller: every one that names a time, but for one from an earlier controller's time, which the run's folder can
  still hold after an attach. The new controller reads that one at its start, knows it by the time that it names, and
  does not take it, whatever the system's clock says; so a stop that did not get through before a run was lost is
  asked again after the attach. Where that first read fails, the request's time against the controller's start
  decides. (Until 2 December 2026 that comparison decided for every request. After a clock that was set back since
  the controller's start, a stop that came by the file alone, as every stop does on Windows, named a time before that
  start and was not taken, later either: the run went on, on a machine that may be paid for, while the stop's answer
  said that the request was sent, until a stop was asked again once the clock had passed the start's time. And after
  a clock that was set back before an attach, the request from before read as a new one and stopped the run.)
  Since 2 December 2026, later that day: the controller sends a stop to the target at every round that sees the job
  alive, until one call has got through or the kill is due (before: one call, and a run that it did not reach, on a
  line that dropped for a moment or on an ssh-type target that did not have the run on record yet, was killed after
  the wait without having been asked; a call that did not come back in its time is not made again). A stop's and a
  kill's call is given two minutes with either type of target (before: an hour with `hfjobs`, in which the controller
  fetched nothing and watched no reserved time). A stop that reaches the controller before anything was sent starts
  nothing: the run ends as `failed` with the reason `stop requested` (before: the job was started and stopped at the
  first round; a stop that comes while the start is under way is still taken at that round). A run that ends before
  anything was sent makes no call to the target (before: a teardown call, and a target that did not answer held the
  exit record back for as long as that call took). A job counts as gone when two rounds in a row do not see it alive
  (before: two rounds at any distance, so that a liveness check that failed once made the next such round, hours
  later too, the end of a live job). A stop that comes while the job goes away ends the run as stopped, so that no
  automatic resume follows it (before: one that came by the file alone was not read in that round, and a run with
  retries left was started anew after a stop). The controller listens for a stop's
  signal before it goes on record (before: a signal in the moment between ended it, and the run stood without an end
  until an attach). `nnremote attach` says in its answer, under `stop_not_carried_over`, where the folder holds a
  request from before. And on the training side `RunLog.should_stop()` takes a request in a launch's own folder
  whatever its time says, as the launch's supervisor does (before: compared with the launch's time; after a clock
  that was set back since the launch, a stop by the file alone, as on Windows, was not seen by the loop, and the run
  was killed after the wait without its last save). A request in a folder of the script's own under a launch, or in
  a folder that was named by hand without a launch, still counts by its time, since such a folder can hold one of an
  earlier life. (A script under a launch that names another folder in `EXP_RUN_DIR` by hand is taken for the launch's
  own, since the launch's time is still set and nothing tells the two apart: a request of an earlier life counts
  there.) The kill is for a process that was started for the run.
  One that only hosts it, a script that was run directly and goes on with other work, a study's next trial, a
  notebook's kernel, is killed after the wait only where status still takes the run as active then: once it does not,
  as when the run's result is written, the stop leaves the process and comes back, with `--wait` too (before, on
  Windows since the first publication: killed after the wait with all that it had started, though it had ended its run
  on the request). Started for the run is, on Linux, a process with the run's folder in its environment
  (`EXP_RUN_DIR`), which a launch gives its command; on macOS and Windows, where a stop cannot read a process's
  environment, the process of a run whose manifest a launch wrote (`launched_by` is `expctl` or `nnremote`). Where
  RunLog wrote the manifest by itself, or it names no maker, the process hosts the run. Where the manifest gives no
  word on that, because it is not there, cannot be read or holds no object, the supervisor's record says it
  (`pid.json`, which a launch's supervisor and the controller of a remote run write and RunLog does not): the process
  that this record names was started for the run, and one that it does not name, or that has no such record, hosts it.
  On Linux a process whose environment and open files the stop cannot read, as one of another account, is neither:
  nothing proves it the run's, so it gets no signal, and the stop's answer is the error that says so, with the request
  in the file. Of the ways that were open this is the one the kit takes: by the supervisor's record alone, a launched
  run that only its heartbeat names would have lost the kill that it had on Windows; by the manifest every launched
  run keeps it whose manifest says so, and a run that no launch made loses it once it has ended; and by the record
  where the manifest gives no word, a launched run keeps it there too, as it had it on Windows whatever its manifest
  held. A launched run with neither word counts as hosted, as one whose record names a wrapper that has ended while
  the heartbeat names the trainer, and goes as a host does. Where its manifest cannot be read or holds no object, no
  look of the wait tells whether its run goes on, so it is left, and `warning` says so, as below, in its words for a
  process that hosts a run. Where it has no manifest, the looks tell: it is killed after the wait while its run goes
  on, and left once the run has ended. What follows from it: on macOS and Windows the word is a file that the run can
  write; there a script that was run directly in the folder of a launched run counts as started for it, by the
  launch's manifest, and where that gives no word, only if a record that the launch left there names the very number
  that the script's process has got, with no start time that tells the two processes apart (both writers of that
  record name one wherever the system gives it); a command that was started by hand with `EXP_RUN_DIR` naming a folder
  that no launch made counts as started on Linux and as a host elsewhere; and `--kill-after 0s` kills a host at once,
  as asked. (Run as whole commands on Windows, in WSL and in WSL on the copy that answers as a Mac does, each on a
  trial's own processes: a script that was run directly, one with `EXP_RUN_DIR` set, one with a launch's records and
  no supervisor, and one of a launched run that only its heartbeat names, which end their run on the request and go
  on, and one that never ends its run; and the first of them with `--kill-after 0s`. And with a manifest that holds a
  list: a launched run with its supervisor's record that never ends its run, one that ends its run on the request and
  goes on, a script that was run directly, and a launched run whose record names a process that has ended; the first
  also with a manifest that is cut short, and the first two with none, the file under another name. And with no
  manifest: a launched run whose record names a process that has ended, which never ends its run, and which ends it on
  the request and goes on; a launched run with no record, which ends its run and goes on; and a script that was run
  directly whose folder holds a record with its number and no start time, which ends its run and goes on, that one
  also with a manifest that holds a list. On no Mac.) On a Mac it also asks `ps` whether that process has ended with
  its exit not taken by its parent yet, because without psutil such a process still counts as alive there (by the
  manual of macOS's `ps`; run in WSL on a copy of the kit that answers as a Mac does, on no Mac). The kill goes only
  by a look at the wait's end that tells the run's process from a later one with its number, by the key that no step
  of the clock moves where the system has one (Linux), else by the start time. Where the system gave neither for the
  run's process, as on a Mac without psutil at a moment when `ps` gives no answer, the stop sends its signal (on
  Windows it has none to send), waits for no end, kills nothing and says so in `warning`. A look that does not tell
  neither ends the wait nor brings the kill, and a wait that ends on such a look leaves the process, which `warning`
  says too. A look does not tell where the system gives no start time, or on Linux no key, for a process that is there
  (where the process has ended in that moment, the look takes that for its end); and, for a process that only hosts
  the run, where status does not tell whether the run goes on: it gives the state `unknown`, or it names an error for
  one of the run's files as a whole at that look, as where the file cannot be opened or holds no object (with the
  heartbeat unread a live run can read as lost, and with the result unread an ended one as running). That holds also
  where the stop's first look named the same error: such a process is not killed while the file stays unread, and
  `warning` says so. An error for one entry of the heartbeat or of the result, which status sets aside, does not
  count: none of those entries goes into the state. At each half second of the wait the stop reads a hosted run's
  status first and looks at the process last, so that this look is the last thing before a kill. The loop does not
  read the stop's answer: what such a stop leaves stays beside the campaign's next run. (Before, on Windows, since the
  stop compares start times there, 20 November 2026: no start time equalled no start time, so after the wait the tree
  of whatever had the number was killed, and one look that failed between two good ones brought the kill before the
  seconds were over. Run with stand-ins on Windows and in WSL, and in WSL as the whole command on the copy that
  answers as a Mac does, with a `ps` of the trial's own that gives no start time; on no Mac. On Windows the case needs
  a call of the system to fail for a process that it has just shown as alive, and was run with stand-ins alone.) On
  Windows the stop takes the process's start time after status has taken the process for the run's, and the number can
  have gone to another program in between. So status looks at the run once more then, and the stop waits for and kills
  only a process that this second look takes for the run's too. Where it does not, the stop waits for no end and kills
  nothing, and `warning` says which it was: that look could not tell, by the state `unknown` or an error for a file of
  the run as above; or it takes another live process for the run's, by which a further stop goes; or it takes no live
  process for the run's while a process has the number that the first look took, another program's by then or the
  run's still (where none has that number any more, the run's process has ended, and nothing is said). (Before, since
  the stop compares start times there, 20 November 2026: the start time was that of whatever had the number at the
  stop's own read, whose tree was killed after the wait. Run with stand-ins on Windows; not seen.) On a Mac the wait
  and the kill need one thing more, a record of the run, the supervisor's, a manifest of RunLog's or the heartbeat,
  that names the process with a start time within five seconds of the one that the system gives for it: a stop cannot
  read a process's environment there, so a number in a file that the run can write is all that names the process.
  Where no record does, as with the heartbeat of a vendored `runlog.py` of before 20 November 2026, the process gets
  the signal as before, and the stop waits for no end, kills nothing and says so in `warning` (run in WSL as the whole
  command on the copy that answers as a Mac does, with a record with and without a start time; on no Mac). On Windows
  a record without a start time still brings the kill of the tree after the wait: there a process that was created
  after the heartbeat was written does not count as the run's, and the kill of the tree is the only way to end a
  process, which a run that an older `runlog.py` follows would lose. A supervisor that lives and that the run's
  records do not prove, because its record of the command's process could not be written or the run has rewritten it,
  is found on Linux among the parents of the run's process, by its command line, and gets the signal alone, as a
  recorded one does. (Before, for a run that had rewritten its record: the signal went to the run's process too,
  beside the one that such a supervisor sends on the request file, and RunLog takes a second SIGTERM as the order to
  end at once, so a trainer ended at once, before or in the middle of its last save, and left no result. Run in WSL as
  whole commands, a launch whose supervisor cannot write that record and then a stop.) On a Mac, where a stop cannot
  read a command line, the run's process still gets the stop's signal beside the supervisor's (run in WSL on the copy
  that answers as a Mac does, where the trainer ended with no result written; on no Mac). With no supervisor left
  `--kill-after 0s` is a wait of no seconds, as it was with one (on Windows it was read as none named, so the
  configured wait applied; `kill_after_s: 0` in the configuration still reads as the 120 s of one that names none). A
  request file that cannot be written, as on a full disk, no longer ends the stop in a traceback before any signal:
  what needs no file is done all the same, the signals and the kill after the wait, and the answer says in `warning`
  what was not asked. Where the file was the only way, the answer is an error with exit code 1 that says so: to a
  supervisor on Windows; to a process that is not provably the run's, where the error was there before and said that
  the request was in the file; and on Windows with no supervisor, where status takes no live process for the run's, or
  where the stop ended nothing and has a sentence for `warning` that says why, as above, in which case the error
  carries that sentence. In the loop's sandbox the command ends with its supervisor, by bubblewrap's
  `--die-with-parent`, and with it what it started where the box has a process namespace; without one, a process that
  the command started goes on (tried in WSL in both forms). The launch's answer names the supervisor for a caller that
  waits until it has ended (`supervisor_pid`): the process that the launch started; or the one that recorded the run,
  where that process has ended or was the second of two (since 21 November 2026; before, the process started, which
  could be gone while the supervisor was at work), and through tmux, where the launch starts none. Where no record of
  the run's process is there, the number is that of the process started (through tmux there is none), also where that
  process has ended: in the launch's errors after a supervisor's end, after which the loop does not wait on it. The
  loop takes the process with that number for the supervisor only while the system gives it the key, or else the start
  time, that it had at the launch's answer; where the system gave neither then, the loop asks once more when the run's
  exit record is there, and takes a start time that is no later than its first asking, since a process that began
  before then and has the number now had it then too. The bound is as coarse as the start time, whole seconds where
  `ps` gives it (a Mac without psutil) and a tick of the clock on Windows: a later process with the number that began
  within that of the first asking still reads as the supervisor (read from the code, not run). Where it still has
  neither, or the start time is a later one, the loop takes no process for the supervisor, and the run's exit record
  alone ends its wait (since 29 November 2026; before, since 15 November 2026, no start time equalled no start time,
  so a live process with that number of which the system gives no start time kept a run that had ended waiting to the
  end of its time, after which the loop asked for its stop and counted a run that did not end; run with stand-ins, not
  seen). Both are readings of the system's clock. One that is set back between the two askings, by more than the time
  from the first to the start of a later process with the number, can make that process read as the supervisor; one
  that is set forward between them can, on Linux, where a start time is reckoned from the clock, make the supervisor
  read as a later process, after which the exit record alone ends the wait. Not repaired: a small program that ends
  after the answer, ahead of its interpreter, leaves the loop with the number of a process that is gone, and an exit
  record alone then ends the run for it. Nor is this: the record that the launch takes in those cases, for its `ok`
  after the look of five seconds and for the supervisor's number, is a file in the run's folder, which the run's
  command can write. A command that wrote one itself, or rewrote it in the moment after its start, is believed, and
  the loop then waits for the end of a process that the command named. A supervisor makes the run's log and ends when
  the log is there already, so one supervisor at most starts a run's command (since 21 November 2026). This rests on
  the file system making a new file in one step that fails where the file is there, which local file systems do and
  NFS does from version 3 on (Linux's manual for `open`). Tried with eight makers of one file at one moment, of which
  one made it in each of 30 rounds, on NTFS, on ext4 and on a Windows folder as WSL mounts it. It is not established
  for a runs folder on NFS version 2 or on a mount that a program serves (sshfs, a mounted object store), where the
  rule may not hold. (Before 20 November the launch never looked. On Windows under a virtual environment's
  `python.exe`, 2 of 650 runs never started while their launch said `ok`, and they read as `unknown` for good. Why
  those supervisors ended is not established, so the launch deals with what follows from it.) For a launched run that
  has a manifest and no other record after a minute, `expctl status --run <id>` gives a reason and says whether the
  command can have run; it reads that from the records alone, and the overall view only counts such a run. A heartbeat
  names the start time of the process that wrote it (`proc_start`, and `proc_key` on Linux), and the process number in
  it counts as the run's only while the process that holds the number is that one: not a process with another start
  time, and on Windows not one that was created after the heartbeat was written. (Before, any live process with that
  number counted, for `heartbeat_stale_seconds`. Windows gives a number out again within seconds, and where an
  environment's `python.exe` is the run's command the heartbeat's number is never the recorded one (since 20 November
  that is also every launched `python …` where the kit itself runs in an environment: the controller starts the
  `python.exe` beside its own interpreter), so a killed run read as `running` as soon as another program had the
  number; `expctl stop` would then have ended that program after `kill_after_s`, which was read in the code and never
  run.) A vendored `runlog.py` of before that day writes no start time: on Windows the creation time still protects
  its heartbeat, elsewhere its number is taken as before, so copy the new file over it. A heartbeat that names its
  writer's own start time counts as that writer's whatever its time of writing says (since 21 November 2026; for one
  commit, on Windows, a clock that was set back soon after the writer's start made a run that is followed by its
  heartbeat read as `lost` until it wrote a heartbeat after the clock had caught up). A heartbeat without a start time
  still reads so there after such a step. On native Windows the supervisor has a console of its own without a window;
  `expctl stop`, the deadline's kill, and Ctrl+C, Ctrl+Break and a closed terminal on the caller's side behave as
  before (tried on Windows 11 under Python 3.11.7, and under 3.8.20 and 3.15.0rc3 in an environment). On Windows a
  process that was created after a supervisor took the record of the run's process is not that process, and not the
  supervisor: since 29 November 2026 the record names the time at which it was taken (`recorded_ts`), and one without
  it, as an older supervisor and the controller of a remote run write it, is read as before. (Before, the numbers in
  the launch's own record were compared by start time to within five seconds only, so a run that was killed together
  with its supervisor within five seconds of its start read as alive where another program got its number within those
  seconds, and `expctl stop` would have ended that program's tree after `kill_after_s`. Run with two processes of a
  check's own, where the stop's kill is a stand-in that only counts; not seen outside it.) While a launch's supervisor
  is there after the run's process has gone, status does not take the run for ended: the supervisor has yet to write
  the exit record. Status takes a process that has the supervisor's number for the supervisor by the start time that
  the supervisor's record names for it (`supervisor_start`), to within five seconds, as `expctl stop` does, since 1
  December 2026; where the record names none, or names what is no number, by the time of the launch, as before; and on
  Linux by the key first.
  (Before, by the time of the launch alone, which the supervisor takes after its start-up. Where five seconds or more
  lay between the two, as on a loaded machine, a run whose process had gone and that had written no result read as
  `lost` until the exit record was there, on Windows and on a Mac, where there is no key. Run with stand-ins in a
  check, and as the whole command `expctl status --run` with a process of a trial's own for the supervisor, on
  Windows, in WSL and in WSL on the copy that answers as a Mac does; not seen in a real run.) `nnloop start
  --detach` and the controller of a remote run are started as the supervisor is, since 3 December 2026: on Windows
  with a console of their own that has no window. So is the run on a target of the ssh kind, which the kit's copy
  there starts. (Before, without a console: under an environment's `python.exe` each of the first two then had a
  terminal window of its own on the screen for as long as it ran, as the supervisor had; seen beside the loop's and
  the remote module's tests on 21 November 2026.) The tests ask the loop in the background and a remote run's
  controller on Windows for their console and for a window that is shown: both have a console and no such window,
  under Python 3.11.7 and under an environment's `python.exe` made from it (3 December 2026). Not run: the start on
  a Windows machine that is reached over ssh, where the ssh server starts the kit. Not repaired: nothing looks
  whether those two came up.
  On a Mac, what has run of this is the kit's tests on GitHub's macOS runners: 20 of this bullet's
  checks passed there on 24 November 2026, under the system's Python 3.9.6 and under 3.15.2, in the run on `main`.
  What 29 November and 1 December 2026 added had run on no Mac when it was written. Where there is no `/proc`, the
  first heartbeat of a process asks `ps` once for its start time, and a stop with no supervisor left asks `ps` about
  the run's process at each half second of its wait: once, and once more for the start time where psutil is not
  installed; of a process that only hosts the run it reads the run's status at each half second too, which asks `ps`
  again where psutil is not installed.
- A plain `expctl launch` hands the run your whole environment. The loop withholds variables whose names look like
  secrets, and a remote run gets only the variables you name.
- What counts as a run's source, since 14 November 2026: agent configuration (`AGENTS.md`, `.mcp.json`, `.codex/`,
  `.cursor/`, `.agents/`) is left out of the source hash, the snapshots and the remote bundles, so the hash of a
  project that tracks such files, or does not ignore them, changes once. The journal, the search's storage file
  and the runs folder no longer make a tree `dirty`.
- An interpreter path with spaces is quoted in hook commands; PowerShell and Codex on Windows cannot run that form.
- In a virtual environment on Windows, a program that a command names without a folder (`python` in a launched
  command, in a final evaluation command, in the loop's evaluator, in an `on_finish` command, and after
  `env --python`) is looked for first beside the interpreter that runs the kit, as `<name>.exe`. Where the
  interpreter of an environment made by `venv`, virtualenv or uv runs the kit, that is the environment's `Scripts`
  folder: `python` is the environment's interpreter, and so is every other program with an `.exe` there, which the
  commands that pip installs have (`transformers`, `tqdm`), whether or not the environment is activated and
  whatever `PATH` says. A conda environment has its interpreter in its own folder and those commands in its
  `Scripts` folder, so there only `python` and `pythonw` come from beside the interpreter and the commands from
  `PATH` as before (by conda's layout: no conda was at hand to run it). Until 20 November 2026 the base
  interpreter's folder came first instead: `python` and `pythonw` were the base interpreter, which has none of the
  environment's packages, and the environment's other programs were found through `PATH` only. A name with another
  ending than `.exe` and a name with no `.exe` beside the interpreter are found as before; a name with a folder is
  the file at its path (the next entry). Where another interpreter than the environment's runs the kit, `python` is
  that interpreter: name the environment's interpreter by its path. A run that began with the kit as it was before
  and is resumed with it as it is now has its first part from the base interpreter and its second from the
  environment's: where the run logger is used, the two parts' `env.json` name the two, and the kit records a run's
  interpreter nowhere else. A campaign of the loop that goes on across that change starts its later runs and its
  evaluator in the environment's interpreter, and nothing records the evaluator's. The programs of a remote target's
  `exec` and `hf` lists are found as before.
- On Windows the kit starts a command without a shell, and what Windows then finds is narrower than what a shell
  finds (measured on 20 November 2026 on Windows 11, under Python 3.8 to 3.14). A name without an ending is started
  as its `.exe` and as nothing else: a command that only a `.cmd` or `.bat` file answers to (`npm`, for one) needs
  that ending written, and `python3.12` needs its `.exe` written, because Windows takes the `.12` for an ending. A
  program named with a folder (`venv/Scripts/python`) is the `.exe` or `.com` file at that path, `.exe` where the
  name has no ending, and since 20 November 2026 the kit hands that file to Windows itself, so it starts whichever
  way its slashes point. Until then a relative path with forward slashes, and without `./` or `../` in front, was
  not started where the environment holds the variable `NoDefaultCurrentDirectoryInExePath`, which the shells of the
  Claude Code session of that day did. A relative path is read from the same folder on Windows and elsewhere since
  21 November 2026: from the project root for `final-eval`, for a remote target's `on_finish` command and for the
  loop's evaluator, which are settings of the project; for a launched run from the folder it works in; and from the
  folder the command is typed in for the path after `env --python` and after the loop's `--agent-exe`, which are
  typed there. Until then Windows read the evaluator from the folder the loop was called in, which only `--detach`
  made the project root; outside Windows the path after `env --python` was read from the project root; and the
  agent's program was read where the command was typed by the check before the start only: a session, which starts
  in the worktree, read it from there outside Windows and did not find a batch file on Windows, and a loop started
  with `--detach` read it from the project root. (Tried on Windows and in WSL, not on a Mac: `env --python`; the
  evaluator by the loop's own start of it, not by a whole campaign; the agent's program by campaigns with a stand-in
  agent, not with a real one.) A batch file stays Windows' to find and `cmd.exe`'s to run: name it with backslashes
  (`scripts\final.cmd`) or by its full path, because by a relative path with forward slashes it runs only in quotes,
  and only where that variable is not set. And `cmd.exe` reads the path it is given. Where the path has no space, so
  that nothing puts it in quotes, `cmd.exe` ends it at a `&`, a comma, `;`, `=`, an opening bracket and a space sign
  other than a space or a tab (a no-break space, for one), drops a `^` anywhere and an `@` in front, and reads an
  option at a `/` unless the path begins with a drive letter or with `/`. In quotes too it puts a value where a
  variable's name stands between two `%` signs: a variable of the start's environment, or one of seventeen that have
  a value in `cmd.exe` without being there (`CD`, `DATE`, `RANDOM`, `FIRMWARE_TYPE` and others). And in quotes too
  it finds no file by a path that ends in a dot, which Windows, for which dots and spaces at a path's end do not
  count, hands it as the batch file's. The batch file then does not start, or another file does: for `a^b\x.cmd` the
  one at `ab\x.cmd`. Since 21 November 2026 the kit refuses such a path before it starts anything, with a sentence
  that names the sign or the variable: `final-eval` before it records the use, where double quotes around the path
  in `final_eval_commands` make it start (a path that ends in a dot it refuses as not found, by its older check),
  and the loop for its evaluator and for the agent's program, each as the loop will hand it to Windows. (Measured on
  21 November 2026 on Windows 11 under Python 3.8 and 3.11, by 526 starts in each of three settings of that
  variable: set for the kit and for `cmd.exe`, set for the kit alone, and not set. Four of the seventeen names and
  the dot at the end were measured under Python 3.11 alone: `cmd.exe` was asked for 4,316 candidate words with an
  empty environment and for each name of one environment with that name taken out, and the rule agrees with each of
  696 further starts, with that variable set and not set. The refusal is not made for the programs of a launched
  run, of `on_finish`, of `env --python` and of a remote target's `exec` and `hf` lists, nor for the interpreter of
  the `python` setting where the loop starts it itself, to compare the Python files of a change. A path that begins
  `\\?\`, which `cmd.exe` took in no form, is not refused, and neither is one with `.` or `..` as a folder behind
  the file's name (`a\x.cmd\.`), which Windows takes as the file's and `cmd.exe` found in none of 148 starts. And
  `cmd.exe` was measured with delayed expansion off, as it is unless a machine's settings turn it on.) `cmd.exe`
  reads a batch file's arguments too, and they reach it in quotes only where they have a space or a tab, or are
  empty. Outside quotes it ends the command at a `&` and a `|`, reads a redirection at `<` and `>` and drops a `^`;
  every `"` is a quote for it, also one inside an argument, which Python writes as `\"`. In quotes too it ends the
  line at a line break and puts a value for a variable between two `%` signs: for its name, for the name with `:~`
  and numbers or with `:` and a text that has a `=` behind it (`%CD:~0,2%`), and for `%=C:%`, the folder `cmd.exe`
  stands in. The text in front of that `=` may itself hold a `%`, though not as its first sign (`%CD:a%b=c%`):
  `cmd.exe` reads on to the `=` and to the next `%` behind it, across words and quotes. A `%` right behind the colon
  ends a name instead, with the colon as its last letter: `%CD:%b=c%` arrives as written unless a variable is named
  `CD:`. The program behind the batch file then gets other arguments, or none, or another command runs. Since 21
  November 2026 the loop's check before a campaign refuses such arguments, with a sentence that names the sign or
  the variable: its evaluator's as `loop.eval_command` gives them, with a run's folder and with the self-test's for
  `{run_dir}`, and the agent's as a session hands them over, once the agent's `--help` has said whether the
  worktree's settings file is among them. By then the agent's batch file has been started once, for `--help`, and
  the evaluator's not at all. The self-test's folders and that file lie in the project, and so does a run's folder
  unless `runs_dir` names a place outside the project or a link to one; a batch file that gets one of them is
  refused where that path holds a variable's name between `%` signs, or a `&` or a `^` and no space. Three things
  are so since 24 November 2026, after a reader had gone through the check. The rule reads a text in front of a `=`
  that holds a `%`: until then it read that text to the first `%` and named nothing for such an argument. The
  sentence names such a variable as far as the `%` behind the `=`, which is the text `cmd.exe` acts on. A run's
  folder is asked by the path a launch reports, which for a link is the folder it leads to: until then it was asked
  by the link's own path, which shows nothing of a sign in that folder's name. And a variable in the agent's
  arguments is one of a session's environment, which is the loop's without the names of a session above the loop
  (`CLAUDECODE` and others) and with the two names the loop gives a session: until then those names were asked too,
  and a `--model` that names one was refused though it arrives as written. Three more are so since 29 November 2026.
  The check refuses a runs folder that the loop cannot use, before anything starts and with what the system says of
  it: one whose path is not to be had, and one that the system does not list for another reason than that it is not
  there. Those are a file in the folder's place, links that lead back to each other, a NUL in a name, a folder that
  may not be read, on Windows a name that Windows refuses and a share's address that Windows calls invalid, and
  outside Windows (tried in WSL) a folder under a file or under a folder that may not be read. Until then each of
  those passed the check, and a campaign was made and stopped at its first launch: the loop ended with exit code 1,
  and the line that says why it stopped carried the end of that launch's traceback (with `--detach` the start had
  returned by then, and the line stood in `loop.log`). A `runs_dir` that is no text is refused with a sentence of
  its own; until then it got to no launch, since the check's last step, `expctl selftest`, failed on it, and the
  start was refused with that step's sentence, which is about the guard. A share that cannot be reached at that
  moment is refused as well, unless Windows only says that the path or the name is not found, and the start works
  once the share is back: until then it passed the check, and the campaign stopped at its first launch if the share
  was still away. No share was taken away to try this; it rests on the class of error that each of the four Pythons
  makes of 17 of Windows' error numbers, asked on 28 November 2026. On Windows the check also refuses a `runs_dir`
  that names a drive and a path that does not begin at that drive's root, where the drive is another than that of
  the project root's full path, as the kit resolves it (`E:runs`). Windows reads such a path from the folder each
  process has on that drive, and a launch's process is not given the loop's: its environment is made from
  `os.environ`, which shows none of the names Windows keeps those folders under. So measured on 28 November 2026
  under Python 3.8, 3.11, 3.12 and 3.14, alike: called where `cmd.exe` had stood in a folder on `E:`, the loop's
  process read `E:runs` as a folder in that one, and a process started the way a launch is read it as `E:\runs`;
  until then the check asked the one folder and a launch used the other. Called from Git Bash, from PowerShell or
  from a `cmd.exe` that had not stood on `E:`, both read it as `E:\runs` (measured under the same four Pythons, from
  PowerShell that day and from the other two on 29 November 2026): there such a setting worked, and it is refused
  now as well, so that the answer does not depend on where the prompt has been. The refusal names the cure, a
  forward slash behind the colon (`E:/runs`). The settings file is JSON, where a backslash begins an escape:
  `"E:\runs"` there is `E:`, a carriage return and `uns`, which gets the same refusal, and `"E:\Runs"` is no JSON at
  all. Of a settings file that cannot be read the loop says so, with the error, since 29 November 2026; until then
  it said that the "loop" section lacked every entry, the kit's defaults having none. It speaks of backslashes by
  the error's own words. Where the error is an escape's, it says that a backslash is written twice. Where it is of
  a text that does not end, it says first that a text which ends in a single backslash is read so: in `"E:\"` the
  quotation mark behind the backslash counts as part of the text. Of the 23 kinds of such a file that a start was
  tried with that day (22 of them on Windows too), the two with a wrong escape got the one sentence, the one with a
  tab inside a text both, and the others neither. Of ten kinds in which a text ends in one backslash, eight Pythons
  told eight as a control character in a text (the line's end) or as a text that is not ended, and a start gave
  those both sentences; the two with a further text behind it on the same line were told as a missing comma and got
  neither. A file whose JSON is no object (`[1]`, `"x"`, `5`, `true`) counts as one that cannot be read since that
  day: until then the loop's start and `expctl status` ended with a traceback on it, and with an empty one (`[]`,
  `0`, `""`, `false`) the kit took its defaults without a word of the file: the loop's start said that the "loop"
  section lacked every entry, and `expctl status` said nothing (run on Windows and in WSL, with the kit of the
  commit before and with this one). A command that does not ask whether the file was read goes on with the kit's
  defaults, on such a file as on one that is no JSON: `expctl launch`, tried on both systems that day with four
  such files and one that is no JSON, started its run in the default `runs` folder each time, kept no sealed file
  out of the run's snapshot and said nothing of the settings file, where until that day it ended with a traceback
  on three of the four (`[1]`, `"x"` and the settings inside a list); `expctl status`, the session's status hook
  and the loop's start name the file. Inside the object, `runs_dir` and `loop.seeds` are checked for their kind. A
  "loop" section and a `metric` are not: of the kinds a start was tried with on both systems that day, `[1]`,
  `"x"`, `5` and `true` end the start with a traceback, as the one and as the other; `[]`, `""`, `0`, `false` and
  `null` read as a "loop" section without entries, and as a `metric` let the start go on where the "loop" section
  names its `direction`; and a "loop" section written as a list of pairs is read as the section. An object whose
  own key `_error` or `_config_error` holds a text is told as a file that cannot be read, with that text for the
  error (an empty one under `_config_error` is passed over). A file that holds `null` reads as no file. On
  the drive of the root's full path both read a path without a root from the project root, and it passes. A folder
  that is not there passes as before, also one two levels down: a launch makes it. And a campaign is still made, and
  stops at its first launch, where the check, which lists the folder and writes nothing, finds no fault: with a
  folder that can be listed and not written or one that is not there in such a folder (tried in WSL), and on Windows
  with one under a file, on a drive or a share that is not there, and, depending on the Python, one named as a
  device (`NUL`) or behind a junction to a folder that is not there. For the path of the agent's batch file a
  variable is one of either start that gets it, `--help` with the loop's own environment and a session with its own:
  until then the loop's alone counted, and with a batch file in a folder named with one of the two names the loop
  gives a session (`%NN_GUARD_BEACON%`) a campaign was made in which no session started. And the loop refuses a
  start where the agent's `--help` ends with an exit code other than 0, unless the agent is Claude Code and the text
  names `--restricted`; the refusal gives the code and what the program wrote to its error stream, or to its output
  where that stream is empty, of a long text the first and the last 300 characters. Until then only the text was
  read, and a program that did not get as far as its help passed as an agent without `--restricted`. `final-eval`
  needed no change: its older check refuses each of those signs, as needing a shell, in its command and in the
  arguments behind it. (Measured on 21 November 2026 on Windows 11 under Python 3.8 and 3.11, alike under both:
  7,597 starts of three batch files, with 144 signs and words in up to nineteen forms of an argument list. 2,835 of
  them were of a batch file that hands on all its arguments (`%*`): the rule names something in each start where
  they did not arrive as written, and in 77 where they did, because it refuses whatever follows `:~` behind a name
  (`%CD:~x%`) and `%=D:%` for every drive. The rule as repaired answers each of those starts as before. On 22
  November 2026, 83 further starts of such a batch file, alike under both Pythons, had a `%` in the text in front of
  the `=` and the other words a reader had asked about. In 21 of them the arguments were changed and the rule named
  nothing; it names each since the repair. In two the kit's rules still name nothing, one for an argument and one
  for a batch file's path: there the start inherits an environment with `=ExitCode`, a name that `cmd.exe` sets once
  it has run a program and that Python's `os.environ` does not show, so the environments the loop makes for its
  evaluator and for a session lack it. Of the starts read here only the agent's `--help` inherits the loop's
  environment: where the loop is called at such a prompt and the agent's batch file lies in a folder named with
  `%=ExitCode%` and a space, `--help` finds no file. Until 29 November 2026 the check said nothing then, the loop
  took the agent for one without `--restricted`, and a session ran without it; since that day the start is refused
  by how `--help` ended. And the rule refuses nine that arrived as written: two with `:~` behind a name, one with a
  name that only an environment made for the trial had (`%=::%`), and six whose name has a letter that Python's
  capitals change and Windows' do not (`ß`, for one). It compares names by Python's capitals, which put together
  every pair of letters that Windows' own table does (973 in the first plane, all tried), so no name is missed that
  way. A run's folder was put to the check as a full path outside the project and behind a junction; a symbolic
  link, which Windows did not let the trial make, and a share on another machine reach it by reading alone. On 24
  November 2026, 18 further starts, alike under both Pythons, asked what may follow the colon (a `%` at once, a `*`,
  a `~`, a `=`); the rule fits each. And a runs folder whose path is not to be had was put to the check on Windows
  and in WSL, under four Pythons on each (3.8, 3.11, 3.12 and 3.14 on Windows; 3.8, 3.12, 3.13 and 3.14 in WSL): a
  number and a list, which give no path under any of them; two links that lead back to each other, which give none
  up to 3.12; a name with a NUL, which gives none under any but 3.14 on Windows; and on Windows a name that Windows
  refuses and a folder that cannot be read, which give none under 3.8, and a share's address that Windows calls
  invalid, which gives none under any of the four. The check ended on none of them that day, and refuses each since
  29 November 2026. What a campaign did with them was seen in 60 real starts with a stand-in agent, nine of them
  with a plain runs folder, before that day's changes and after them. For the refusals of 29 November 2026, 197
  further real starts with a stand-in agent were made on 24 November, with the kit before that change and with it:
  each kind of runs folder named here (the system's own folder that may not be read with the changed kit alone), on
  Windows under Python 3.11 and 3.14, and under 3.8 the kinds on which no run is launched, and in WSL under 3.8,
  3.12 and 3.14; and on Windows under 3.11 and 3.14 an agent's batch file in a folder named with one of a session's
  two names, and one in a folder named with `%=ExitCode%` and a space, with the loop called by a batch file. How
  `--help` ends was measured that day for the agents installed: Claude Code's and Codex's end with 0 where the
  program runs (both on Windows, Claude Code's in WSL too; the `codex` that WSL found was the Windows installation's
  file, which lacks its Linux part and ends with 1 there, for `--version` too, and is refused now); Cursor's agent
  was not installed, and how its `--help` ends was not measured. With `--detach` the check runs a second time, in
  the loop in the background, which stands in the project root, on Windows with a console of its own that has no
  window (until 3 December 2026 without a console) and in a session of its own elsewhere; a refusal that comes there
  alone stands in `loop.log`, after the start has answered. The installed agents' `--help` ended there as in the
  foreground (measured on 28 November 2026 on Windows and in WSL, with the loop started as it was then). That loop
  is handed the project root and the agent's program as the call read them, since 29 November 2026 the root too:
  until then a relative `--root`, typed in another folder than the project root, was handed on as typed, the start
  answered `"ok": true`, and the loop in the background read another folder: with `--root proj` typed in the folder
  above the project it found no settings there and ended with one line in `loop.log` (the one case tried, on 28
  November 2026). And `--detach` is taken out in whichever length it was typed:
  until then `--det`, which the kit's parser reads as `--detach`, was handed on, so that the loop in the background
  would have started a further one, and that one the next (read in the code, and seen in what one call hands on;
  no such chain was started). Not
  refused: a comma, `;`, `=` and a space sign other than a space, which change nothing there and part two arguments
  for a batch file that reads them by number (`%1`), which is that file's own affair; and the arguments of the other
  starts named above, which no check reads. The agent's arguments were put to the check for Claude Code, with a
  stand-in agent; Codex's and Cursor's lists were put to the rule alone, with and without a model, and hold no sign
  of their own. Delayed expansion was off here too.) The agent's program, and the loop's evaluator where the loop is
  called outside the project root, need
  no backslashes since 21 November 2026: the kit makes their relative path a full one, so the program, a batch
  file too, starts whichever way its slashes point, where the full path is none that is refused. Called in the
  project root, as a loop started with `--detach` is, the evaluator's path goes to Windows as written, so a
  batch-file evaluator named with forward slashes is refused there. `final-eval` checks its program before it
  records the use, and since 20 November 2026 the check asks as the start will. It refuses, with nothing recorded, a
  name that only a batch file answers to, a name with a dot that only an `.exe` stands behind, a script named
  without its interpreter (`eval.py`), a batch file by a relative path with forward slashes and, where that variable
  is set, a program named without a folder that lies in the project root only; where Python's own search
  (`shutil.which`) finds a file for the name, the refusal names that file and says what Windows starts. Which names
  get that hint differs with Python's version: only from 3.12 a name with a folder that needs an ending added
  (`tools\final`), only up to 3.11 the program in the project root where that variable is set. Until then those
  passed: the use was recorded, the start failed, and the next call needed `--again` with that reason; and under
  Python 3.11 and older the check refused `venv\Scripts\python`, which would have started. What the check leaves:
  Windows also looks beside the running program (in a virtual environment, the base interpreter's folder) and in its
  own folders before `PATH`, and the check does not, so a program that only they hold is refused (System32 and the
  Windows folder are on an ordinary `PATH`); it sees that a file is there and not whether Windows can start it, so a
  file that is no program under a program's ending fails at the start with the use recorded, and the Microsoft
  Store's `python3` alias on a machine without the Store's Python starts, prints a hint and ends; and a batch file
  that the kit's `PATH` holds is looked for once more by `cmd.exe`, by the `PATH` of the command. The check also
  refuses, before any use, three kinds of name that Windows starts: a name with a dot behind a folder, where the
  path is a full one or begins with `.\` or `..\` (`.\tools\tool3.11`) and Windows adds the `.exe` itself, so write
  the `.exe`; a program under another ending than `.exe`, `.com`, `.bat` or `.cmd` (tried with `.scr`); and a name
  with a dot or a space at its end, where `tools\tool.` is Windows' name for a program file without an ending. A
  `PATH=...` written in front of the command reaches the program that is started and not the search for it, which
  goes by the `PATH` the kit runs with. Outside Windows the start searches by that `PATH=...`, and since that day
  the check does too (tried on Linux); an empty `PATH=` it refuses, though the start then looks in the current
  folder.
- Not verified live with real paid API/cloud spend (December 2026): live multi-arm coding-agent pilots for Cursor, Gemini CLI, and Google Antigravity (`agy`) (hooks, ports, and CLI runners are verified in CI and golden masters; Claude Code and Codex CLI ran live on RTX 5090 — see [EVIDENCE.md](EVIDENCE.md)); multi-task (`N >= 5`) live-LLM generalization; paid Hugging Face Jobs and live cloud-driver billing runs (all cloud drivers are dry-run/mock-tested); and physical MacBook sleep/closed-lid drills or live Apple Silicon Metal training beyond `macos-latest` CI and `recipes/mlx/mlx_train.py --smoke`.
- A campaign's best score is selected among many tries on one validation split, so it is biased upward. A campaign
  that kept something therefore ends with a confirmation: the loop trains the start and the kept version on fresh
  seeds and reports whether the gain holds. Once a change is kept, the loop holds back the runs for that from the
  run and time limits (two seed panels), so a small run limit leaves fewer iterations; `"confirm": false` in the
  `loop` section turns it off. It uses the validation split, so follow Phase 5 before you claim a result.
- The loop's keep rule is strict when a campaign is young. With three seeds a change must gain 2.3 run-to-run
  deviations at first and 1.7 after eight seed panels. A gain above two thirds of that margin is measured on a
  second seed panel and decided on all seeds; late in a campaign that can use the runs the confirmation needs,
  which is then reported as not run until `nnloop resume` with a higher limit. In simulation one comparison keeps a change without effect in
  2.1 to 2.3 % of cases and a real gain of two deviations in about 60 % at a campaign's first change and about
  80 % once several panels are behind the noise estimate. The confirmation is a single look and
  confirms such a gain in about half of the cases. More seeds buy power, at the cost of runs
  (`references/loop.md`, "The keep rule").
