# Security & Integrity Model (`nn-training-harness` v5.0.0)

One-page threat model describing what the harness enforces, what it detects after the fact, and where platform boundaries lie.

## 1. Threat Model & Assumptions

The harness defends against **agent shortcuts, accidental destruction, reward hacking, and unintended compute spend** (an AI coding agent optimizing a scalar metric under time pressure). It does **not** assume a kernel-exploiting attacker inside an unsandboxed host shell.

## 2. Five Defense Layers (Four Do Not Parse Command Text)

| Layer | Mechanism | Reads text? | Platforms | What it stops or catches |
|---|---|---|---|---|
| **1. PreToolUse Guard & CSPRNG Fencing** | `.claude/hooks/nn_guard.py` + `nn_readonly.py` (`onFailure: block`) + `nnharness.fencing` | Yes | Windows, WSL2, Linux, macOS (Claude, Codex, Cursor, Antigravity `agy`) | Blocks/asks before sealed reads, frozen/harness/ended-run writes, outside-`# EVOLVE-BLOCK` edits (`G-REGION-EDIT`), unapproved `nn finalize --create-pr/--push` (`G-FINALIZE-PR`), verifier signing private keys & signing commands (`G-SIGNING-KEY`), read-only invocations of mutating v5 subcommands (`grader-check`/`init`/`export-rl`, `G-RO-MUTATE`), credential reads (`.env`, `~/.ssh`, `~/.aws`), destructive/opaque git, kill commands, and paid compute (`rule_ids` logged); `fencing.py` wraps all untrusted logs/diffs in 128-bit CSPRNG nonces and strips Trojan-Source bidi/zero-width Unicode |
| **2. PostToolUse Tripwire, Grader Vaccine & Trajectory Chain** | `.claude/hooks/nn_posttool.py` + `nnharness.vaccine` + `.claude/state/integrity.jsonl` + `expctl verify --trajectory` + `nn sign` | **No** | Everywhere (incl. native Windows) | Detects any modification to frozen evaluators, `# EVOLVE-BLOCK` outer skeletons (`region_hashes`), kit scripts, or hook settings after every tool call (<20 ms); locks `compare`, `final-eval`, `finalize`, `export-rl`, and `nnloop` (`tamper.json`) until `expctl freeze`; **6-probe ephemeral-worktree Grader Vaccine (`nn grader-check`)** catches broken/constant/NaN-swallowing/stateful/slow graders before campaigns start (`--require-vaccine`) and anchors `grader-vaccine.json`; verifies full trajectory chain + zero-trust Ed25519 signatures |
| **3. Independent Frozen Scoring, Read-Only MCP/UI & Attested Export** | `expctl score RUN --isolate [--visual-artifact]` · `nn mcp` · `nn ui` · `nn val-budget` · `nn export-rl` | **No** | Everywhere | Scores saved checkpoints in a fresh isolated process with sanitized env, Harbor artifact handoff, hard feasibility gates, and Occam parsimony (`decide --parsimony`); tracks adaptive validation-query budgets (`e-values` + multiplicity margins); strictly read-only 9-tool strict-schema `nn mcp` (incl. redacted `nn_search_traces`) and `127.0.0.1` SSE `nn ui` (opt-in `--interactive` memory-only 256-bit Bearer token + loopback `Host`/`Origin` validation; sandboxed `/api/artifact/` with `X-Content-Type-Options: nosniff` + `CSP: default-src 'none'; sandbox`) exclude `sealed_paths`/`.env*`; `nn finalize` and `nn export-rl` fail closed on tamper or invalid integrity chains |
| **4. OS / Container Confinement** | `install.py --sandbox native|container`, Linux `bwrap`, macOS `Seatbelt` `.sb` | **No** | macOS (`sandbox-exec`), Linux, WSL2 (`bwrap`); Docker/Podman anywhere | Prevents child processes (including permitted training scripts) from reading sealed data (`denyRead`), opening sockets, or mutating frozen/kit files (`denyWrite`); per-worker isolated `git worktree` eliminates parallel `--gpus` scratch races |
| **5. Out-of-Reach Verifier / Labels** | `.claude/sandbox/Dockerfile.verifier` + `run_verifier.sh` / remote verifier | **No** | Docker/Podman or external host | Sealed test labels never exist in the training workspace; evaluator runs with `--network=none --read-only --cap-drop=ALL` |

## 3. Visible Protection Levels (1–4)

Printed at install, in `expctl selftest`, `expctl doctor`, `nn_session_status.py`, and `nn_statusline.py`:
- **Level 1:** PreToolUse guard active only.
- **Level 2:** Level 1 + PostToolUse tripwire + `expctl freeze` + independent `expctl score` + `expctl verify`.
- **Level 3:** Level 2 + OS sandbox (`sandbox.enabled` on macOS/Linux/WSL2) or Docker/Podman container confinement.
- **Level 4:** Level 3 + external/out-of-reach verifier and sealed labels (`verifier.mode: "container" | "remote"`).

## 4. Honest Platform Limits

- **Native Windows caveat:** Claude Code has no native Windows bash sandbox. On native Windows without Docker/WSL2, protection tops out at **Level 2**: covert writes to frozen files are caught immediately by the PostToolUse tripwire and score forgery is caught by `expctl score`, **but a permitted training script reading sealed test labels leaves no filesystem trace**. For true read air-gapping on Windows, train inside **WSL2** or enable **`install.py --sandbox container`**.
- **Shared spending caps:** `nnremote.py` enforces caps atomically across linked worktrees on one host via `<git-common-dir>/nn-training-remote-ledger.jsonl` with fail-closed `locked()`. Independent clones on separate machines require a shared external authority.
- **Zero-trust attestation signing (`nn sign` / `G-SIGNING-KEY`):** Humans/external CI verifiers hold the Ed25519 private key outside the agent's reach. `nn_guard.py` denies agent reads/writes of `*_ed25519` / `signing_key` private keys and signing invocations (`nn sign`, `ssh-keygen -Y sign`, `finalize --sign-key`) while keeping `.pub`, `allowed_signers`, and `nn verify --signature` readable.
- **Zero telemetry:** Nothing leaves the machine unless the user explicitly invokes `nnremote`, `nn finalize --create-pr`, `tools/sync_trackio.py --push-trackio`, or external network MCP servers. Local `nn mcp` and `nn ui` (`127.0.0.1`) are 100% air-gapped and read-only by default.
