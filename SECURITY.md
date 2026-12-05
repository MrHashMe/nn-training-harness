# Security Policy

## Threat Model vs. Vulnerability Disclosure

- For the full technical architecture, 5 defense layers, Protection Levels 1–4, and explicit single-host / OS trust boundaries, read [docs/SECURITY.md](docs/SECURITY.md).
- This document defines how to responsibly report security vulnerabilities in `nn-training-harness`.

## Supported Versions

| Version | Supported |
|---|---|
| `7.x` / `8.x` / `main` | Yes |
| `6.x` | Security fixes backported for critical issues only |
| `< 6.0` | No (please upgrade) |

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues or pull requests.**

Instead, report them privately via **GitHub Security Advisories**:

- Open a private advisory at: `https://github.com/MrHashMe/nn-training-harness/security/advisories/new`

Please include:

1. Affected file(s), version/commit SHA, OS, Python version, and coding agent (`claude`, `codex`, `cursor`, `gemini`, `agy`).
2. A minimal reproducible proof-of-concept (command, hook payload, diff, SVG, or fixture).
3. Which defense layer is bypassed (`L1` guard, `L2` tripwire/vaccine/trajectory, `L3` independent score/MCP/UI/export, `L4` OS/container sandbox, or CI `verify-ml-pr`).

## Response Timeline

- **Acknowledgment:** Within 72 hours.
- **Triage & reproduction:** Within 7 days.
- **Fix & coordinated disclosure:** Target 14–30 days for High/Critical issues, with credit in `CHANGELOG.md` and the Security Advisory unless you prefer anonymity.

## Scope & Known Structural Ceilings

In-scope security surfaces include:
- PreToolUse / PostToolUse guard & tripwire bypasses (`.claude/hooks/nn_guard.py`, `nn_posttool.py`, `src/nnharness/integrity.py`)
- Cryptographic signing, verification, and CI attestation binding (`src/nnharness/signing.py`, `finalize.py`, `.github/actions/verify-ml-pr/action.yml`)
- Sealed-path / credential leakage in MCP, traces, WebUI, or RL export (`mcp_server.py`, `traces.py`, `webui.py`, `rl_export.py`)
- Visual artifact / WebUI XSS, CSRF, or ReDoS (`score.py`, `webui.py`, `traces.py`)
- OS / container sandbox escapes (`protection.py`, `recipes/harbor/cloud_sandboxes.py`, `Dockerfile.verifier`)

Explicit non-goals documented in [docs/SECURITY.md](docs/SECURITY.md):
- Native Windows without WSL2/Docker cannot confine arbitrary permitted Python scripts at the OS syscall layer (local ceiling is Layer 2).
- On a single host where an attacker holds write access to both `.claude/state/` and the Ed25519 private signing key, local state can be forged; zero-trust guarantees require an out-of-reach verifier and CI/HSM-held signing keys.
