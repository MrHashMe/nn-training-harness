"""Protection Level 1-4 detection, platform capability matrix, and sandbox profile generation.

Levels (aligned with NEXT.md 3.5 / ROADMAP.md 6.2):
  Level 0: Guard not registered.
  Level 1: PreToolUse guard hook active (text-level interception).
  Level 2: Level 1 + PostToolUse tripwire + hash-chained integrity record + frozen evaluator.
  Level 3: Level 2 + OS/container confinement (Claude sandbox denyRead/denyWrite, bwrap, or Docker/Podman).
  Level 4: Level 3 + external/out-of-reach verifier & sealed labels (Harbor-style separate container/remote).
"""
from __future__ import annotations

import json
import os
import platform
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

LEVEL_NAMES = {
    0: "unprotected (guard hook not registered)",
    1: "guard only (text-level PreToolUse interception)",
    2: "guard + tripwire + integrity chain + frozen evaluator",
    3: "guard + tripwire + evaluator + OS/container sandbox",
    4: "guard + tripwire + evaluator + sandbox + out-of-reach verifier/labels",
}


def _read_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def is_wsl() -> bool:
    if os.name == "nt":
        return False
    rel = platform.release().lower()
    return "microsoft" in rel or "wsl" in rel


def platform_label() -> str:
    if os.name == "nt":
        return "windows-native"
    if is_wsl():
        return "linux-wsl2"
    if platform.system().lower() == "darwin":
        return "macos"
    return "linux"


def platform_capabilities() -> Dict[str, Dict[str, str]]:
    """Honest per-platform qualification matrix (Codex Rank 8: live-tested | fixture-tested | unavailable)."""
    return {
        "windows-native": {
            "guard_pretool": "live-tested",
            "tripwire_posttool": "live-tested",
            "independent_score": "live-tested",
            "win32_job_object": "live-tested",
            "agent_sandbox_deny_read": "unavailable",
            "container_airgap": "live-tested",
            "note": "Native Windows has no built-in Claude Code bash sandbox; Level 2 locally, Level 3/4 via Docker (live-tested) or WSL2.",
        },
        "linux-wsl2": {
            "guard_pretool": "live-tested",
            "tripwire_posttool": "live-tested",
            "independent_score": "live-tested",
            "bwrap_loop_sandbox": "live-tested",
            "agent_sandbox_deny_read": "fixture-tested",
            "container_airgap": "fixture-tested",
            "gpu_cuda_training": "live-tested",
            "note": "Full bwrap loop sandbox + RTX CUDA verified live on WSL2.",
        },
        "linux": {
            "guard_pretool": "live-tested",
            "tripwire_posttool": "live-tested",
            "independent_score": "live-tested",
            "bwrap_loop_sandbox": "live-tested",
            "agent_sandbox_deny_read": "fixture-tested",
            "container_airgap": "fixture-tested",
            "note": "CI live-tested on Ubuntu (Python 3.8 & 3.x).",
        },
        "macos": {
            "guard_pretool": "live-tested",
            "tripwire_posttool": "live-tested",
            "independent_score": "live-tested",
            "agent_sandbox_deny_read": "fixture-tested",
            "container_airgap": "fixture-tested",
            "note": "CI tested on macOS (system Python & 3.x); live GPU/MPS sleep drills require physical Mac.",
        },
    }


def detect_protection_level(root: Path, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Compute active Protection Level (0-4) and structured diagnostic breakdown."""
    root = Path(root).resolve()
    cfg = cfg if isinstance(cfg, dict) else _read_json(root / ".claude" / "nn-training.json")

    hook_blobs: List[str] = []
    settings_claude: Dict[str, Any] = {}
    for rel in (".claude/settings.json", ".claude/settings.local.json", ".codex/hooks.json", ".cursor/hooks.json"):
        d = _read_json(root / rel)
        if rel == ".claude/settings.json":
            settings_claude = d
        if d:
            hook_blobs.append(json.dumps(d.get("hooks") or {}))
    hooks_txt = "\n".join(hook_blobs)

    has_guard = "nn_guard.py" in hooks_txt and (root / ".claude" / "hooks" / "nn_guard.py").is_file()
    has_tripwire = "nn_posttool.py" in hooks_txt and (root / ".claude" / "hooks" / "nn_posttool.py").is_file()
    has_frozen_cfg = bool(cfg.get("frozen_paths") or cfg.get("final_eval_commands")
                          or (cfg.get("evaluator") or {}).get("command")
                          or (cfg.get("loop") or {}).get("eval_command"))
    has_freeze_record = (root / ".claude" / "state" / "frozen-hashes.json").is_file()
    tampered = (root / ".claude" / "state" / "tamper.json").is_file()

    sb = settings_claude.get("sandbox") if isinstance(settings_claude.get("sandbox"), dict) else {}
    sb_enabled = bool(sb.get("enabled"))
    has_airgap_profile = (root / ".claude" / "sandbox" / "Dockerfile.verifier").is_file()
    has_bwrap = bool(shutil.which("bwrap")) if os.name != "nt" else False
    has_docker = bool(shutil.which("docker") or shutil.which("podman"))

    # Level 3 requires actual sandbox enforcement for the current platform
    native_sandbox_effective = sb_enabled and (os.name != "nt")
    sandbox_cfg = cfg.get("sandbox") if isinstance(cfg.get("sandbox"), dict) else {}
    container_mode = sandbox_cfg.get("mode") == "container" and has_airgap_profile and has_docker
    has_confinement = native_sandbox_effective or container_mode

    verifier_cfg = cfg.get("verifier") if isinstance(cfg.get("verifier"), dict) else {}
    out_of_reach = (
        verifier_cfg.get("mode") in ("container", "remote", "harbor")
        and bool(verifier_cfg.get("external_labels") or verifier_cfg.get("endpoint") or verifier_cfg.get("image"))
    )

    level = 0
    if has_guard:
        level = 1
        if has_tripwire and (has_frozen_cfg or has_freeze_record):
            level = 2
            if has_confinement:
                level = 3
                if out_of_reach:
                    level = 4

    caveats: List[str] = []
    if not has_guard:
        caveats.append("guard hook not registered")
    if not has_tripwire:
        caveats.append("PostToolUse tripwire not registered (run install.py)")
    if has_tripwire and not has_freeze_record:
        caveats.append("frozen baseline not recorded yet (run `expctl freeze`)")
    if tampered:
        caveats.append("TAMPERED: a frozen/kit file changed outside approval (re-run `expctl freeze` after review)")
    if os.name == "nt" and not container_mode:
        caveats.append("native Windows: no OS sandbox for Claude Bash; sealed-file reads by permitted Python need WSL2/container")
    elif os.name != "nt" and not sb_enabled and not container_mode:
        caveats.append("OS sandbox off (enable with `install.py --sandbox native` or `--sandbox container`)")

    return {
        "level": level,
        "label": LEVEL_NAMES[level],
        "platform": platform_label(),
        "tampered": tampered,
        "layers": {
            "guard": has_guard,
            "tripwire": has_tripwire,
            "frozen_configured": has_frozen_cfg,
            "freeze_recorded": has_freeze_record,
            "sandbox_native_configured": sb_enabled,
            "sandbox_native_effective": native_sandbox_effective,
            "bwrap_available": has_bwrap,
            "container_runtime_available": has_docker,
            "container_airgap_configured": container_mode,
            "out_of_reach_verifier": out_of_reach,
        },
        "caveats": caveats,
    }


def protection_banner(info: Dict[str, Any]) -> str:
    """Concise single-line protection level banner for install, selftest, status, and session hooks."""
    lvl = info.get("level", 0)
    plat = info.get("platform", platform_label())
    tag = " [TAMPERED!]" if info.get("tampered") else ""
    extra = ""
    if lvl == 1 and info.get("layers", {}).get("tripwire") and not info.get("layers", {}).get("freeze_recorded"):
        extra = " (run `expctl freeze` to activate Level 2)"
    elif lvl <= 2 and plat == "windows-native":
        extra = " (native Windows max=L2 without container/WSL2)"
    return f"Protection Level {lvl}/4 [{plat}]{tag}: {LEVEL_NAMES.get(lvl, '?')}{extra}"


def claude_sandbox_settings(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Build Claude Code native `sandbox` settings block (macOS, Linux, WSL2)."""
    sealed = list(cfg.get("sealed_paths") or ["data/test/**"])
    frozen = list(cfg.get("frozen_paths") or [])
    harness = [
        ".claude/hooks/**",
        ".claude/settings.json",
        ".claude/nn-training.json",
        ".claude/nnharness/**",
        ".claude/state/integrity.jsonl",
        ".claude/state/frozen-hashes.json",
        ".claude/state/final-eval/**",
    ]
    deny_write = list(dict.fromkeys(frozen + harness))
    return {
        "enabled": True,
        "autoAllowBashIfSandboxed": False,
        "filesystem": {
            "denyRead": list(dict.fromkeys(sealed + [".env", ".env.*"])),
            "denyWrite": deny_write,
        },
    }


DOCKERFILE_VERIFIER = """# Opt-in air-gapped verifier container for nn-training-harness (Protection Level 3/4)
# Mount the candidate artifact directory read-only at /artifact and private labels read-only at /sealed.
FROM python:3.11-slim

WORKDIR /verifier
ENV PYTHONDONTWRITEBYTECODE=1 \\
    PYTHONUNBUFFERED=1 \\
    HF_HUB_OFFLINE=1 \\
    TRANSFORMERS_OFFLINE=1 \\
    PIP_NO_INDEX=1

# Drop privileges: candidate artifacts are evaluated as an unprivileged user without network access.
RUN useradd -m -u 10001 verifier
USER verifier

ENTRYPOINT ["python3"]
"""

RUN_VERIFIER_SH = """#!/usr/bin/env bash
# Harbor-style air-gapped verifier launcher for nn-training-harness.
# Usage: .claude/sandbox/run_verifier.sh <artifact_dir> <sealed_data_dir> -- <eval_cmd...>
set -euo pipefail

RUNTIME="${NN_CONTAINER_RUNTIME:-}"
if [[ -z "$RUNTIME" ]]; then
  if command -v docker >/dev/null 2>&1; then RUNTIME=docker
  elif command -v podman >/dev/null 2>&1; then RUNTIME=podman
  else echo "ERROR: neither docker nor podman found in PATH" >&2; exit 127; fi
fi

ARTIFACT_DIR="$1"; shift
SEALED_DIR="$1"; shift
[[ "${1:-}" == "--" ]] && shift
IMAGE="${NN_VERIFIER_IMAGE:-nnharness-verifier:latest}"

exec "$RUNTIME" run --rm \\
  --network=none \\
  --read-only \\
  --cap-drop=ALL \\
  --security-opt=no-new-privileges \\
  --tmpfs /tmp:rw,noexec,nosuid,size=512m \\
  -v "$(cd "$ARTIFACT_DIR" && pwd)":/artifact:ro \\
  -v "$(cd "$SEALED_DIR" && pwd)":/sealed:ro \\
  -e EXP_ARTIFACT_DIR=/artifact \\
  -e EXP_SEALED_DIR=/sealed \\
  -e EXP_SCORE_MODE=independent \\
  "$IMAGE" "$@"
"""


def generate_airgap_files() -> Dict[str, str]:
    """Return relative-path -> file-content map for opt-in container air-gap verifier."""
    return {
        ".claude/sandbox/Dockerfile.verifier": DOCKERFILE_VERIFIER,
        ".claude/sandbox/run_verifier.sh": RUN_VERIFIER_SH,
    }
