# Security & Integrity Model (`nn-training-harness` v2.0.0)

One-page threat model describing what the harness enforces, what it detects after the fact, and where platform boundaries lie.

## 1. Threat Model & Assumptions

The harness defends against **agent shortcuts, accidental destruction, reward hacking, and unintended compute spend** (an AI coding agent optimizing a scalar metric under time pressure). It does **not** assume a kernel-exploiting attacker inside an unsandboxed host shell.

## 2. Five Defense Layers (Four Do Not Parse Command Text)

| Layer | Mechanism | Reads text? | Platforms | What it stops or catches |
|---|---|---|---|---|
| **1. PreToolUse Guard** | `.claude/hooks/nn_guard.py` + `nn_readonly.py` (`onFailure: block`) | Yes | Windows, WSL2, Linux, macOS | Blocks/asks before sealed reads, frozen/harness/ended-run writes, credential reads (`.env`, `~/.ssh`, `~/.aws`), destructive/opaque git, kill commands, paid compute, and read-only subagent writes (`rule_ids` logged) |
| **2. PostToolUse Tripwire & Integrity Chain** | `.claude/hooks/nn_posttool.py` + `.claude/state/integrity.jsonl` + `expctl verify` | **No** | Everywhere (incl. native Windows) | Detects any modification to frozen evaluators, kit scripts, or hook settings after every tool call (<20 ms); locks `compare`, `final-eval`, and `nnloop` (`tamper.json`) until `expctl freeze`; detects edited/deleted receipts or forged claims |
| **3. Independent Frozen Scoring** | `expctl score RUN --isolate` | **No** | Everywhere | Scores the saved checkpoint in a fresh isolated process with sanitized env & Harbor-style artifact handoff; verifies hard constraints (`max_vram_gb`, `max_latency_ms`, `lossless_max_diff`); `compare` prefers `score.json` over trainer `result.json` |
| **4. OS / Container Confinement** | `install.py --sandbox native|container`, Linux `bwrap` | **No** | macOS, Linux, WSL2 (native); Docker/Podman anywhere | Prevents child processes (including permitted Python training scripts) from reading sealed data (`denyRead`) or mutating frozen/kit files (`denyWrite`) |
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
- **Zero telemetry:** Nothing leaves the machine unless the user explicitly invokes `nnremote` or enables optional `--mcp` servers.
