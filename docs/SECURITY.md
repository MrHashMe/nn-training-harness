# Security & Integrity Model (`nn-training-harness` v4.0.0)

One-page threat model describing what the harness enforces, what it detects after the fact, and where platform boundaries lie.

## 1. Threat Model & Assumptions

The harness defends against **agent shortcuts, accidental destruction, reward hacking, and unintended compute spend** (an AI coding agent optimizing a scalar metric under time pressure). It does **not** assume a kernel-exploiting attacker inside an unsandboxed host shell.

## 2. Five Defense Layers (Four Do Not Parse Command Text)

| Layer | Mechanism | Reads text? | Platforms | What it stops or catches |
|---|---|---|---|---|
| **1. PreToolUse Guard** | `.claude/hooks/nn_guard.py` + `nn_readonly.py` (`onFailure: block`) | Yes | Windows, WSL2, Linux, macOS | Blocks/asks before sealed reads, frozen/harness/ended-run writes, outside-`# EVOLVE-BLOCK` edits (`G-REGION-EDIT`), unapproved `nn finalize --create-pr/--push` (`G-FINALIZE-PR`), verifier signing private keys & signing commands (`G-SIGNING-KEY`), credential reads (`.env`, `~/.ssh`, `~/.aws`), destructive/opaque git, kill commands, paid compute, and read-only subagent writes (`rule_ids` logged) |
| **2. PostToolUse Tripwire & Trajectory Chain** | `.claude/hooks/nn_posttool.py` + `.claude/state/integrity.jsonl` + `expctl verify --trajectory` + `nn sign` | **No** | Everywhere (incl. native Windows) | Detects any modification to frozen evaluators, `# EVOLVE-BLOCK` outer skeletons (`region_hashes`), kit scripts, or hook settings after every tool call (<20 ms); locks `compare`, `final-eval`, `finalize`, and `nnloop` (`tamper.json`) until `expctl freeze`; verifies full trajectory chain + zero-trust OpenSSH Ed25519 signatures (`ssh-keygen -Y verify`) |
| **3. Independent Frozen Scoring & Read-Only MCP/UI** | `expctl score RUN --isolate` · `nn mcp` · `nn ui` · `nn val-budget` | **No** | Everywhere | Scores saved checkpoints in a fresh isolated process with sanitized env & Harbor-style artifact handoff and hard feasibility constraints; tracks adaptive validation-query budgets (`e-values` + multiplicity margins); strictly read-only 8-tool `nn mcp` and `127.0.0.1` SSE `nn ui` (opt-in `--interactive` gated by memory-only 256-bit Bearer token + loopback `Host`/`Origin` validation) exclude `sealed_paths`/`.env*`; `nn finalize` refuses on tamper and never auto-merges |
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
