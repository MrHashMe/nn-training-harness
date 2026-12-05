"""Protection Level 1-4 detection, platform capability matrix, and sandbox profile generation.

Levels (aligned with NEXT.md 3.5 / ROADMAP.md 6.2):
  Level 0: Guard not registered.
  Level 1: PreToolUse guard hook active (text-level interception).
  Level 2: Level 1 + PostToolUse tripwire + hash-chained integrity record + frozen evaluator.
  Level 3: Level 2 + OS/container confinement (Claude sandbox denyRead/denyWrite, bwrap, or Docker/Podman).
  Level 4: Level 3 + external/out-of-reach verifier & sealed labels (Harbor-style separate container/remote).
"""
from __future__ import annotations

import contextlib
import functools
import json
import os
import platform
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from . import _common, plugins, winjob

WINDOWS_ACL_JOURNAL_REL = ".claude/state/windows-acl-journal.json"
WINDOWS_ACL_BACKUPS_REL = ".claude/state/windows-acl-backups"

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


def has_seatbelt() -> bool:
    """Return True when running on macOS with `sandbox-exec` (Seatbelt) available in PATH."""
    return platform.system().lower() == "darwin" and bool(shutil.which("sandbox-exec"))


@functools.lru_cache(maxsize=1)
def probe_bwrap() -> bool:
    """Probe whether `bwrap` can actually create a sandbox on this kernel (catches Ubuntu 24.04 AppArmor userns denial)."""
    if os.name == "nt":
        return False
    exe = shutil.which("bwrap")
    if not exe:
        return False
    for argv in (
        [exe, "--ro-bind", "/", "/", "--unshare-user", "--", "/bin/true"],
        [exe, "--ro-bind", "/", "/", "--", "/bin/true"],
    ):
        try:
            r = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=3,
            )
            if r.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False


def has_icacls() -> bool:
    """Return True when running on native Windows with `icacls` available for NTFS ACL deny-read guards."""
    return os.name == "nt" and bool(shutil.which("icacls"))


def probe_windows_restricted_token() -> bool:
    """Return True when native Windows `advapi32.CreateRestrictedToken` is reachable via stdlib `ctypes`."""
    if os.name != "nt":
        return False
    try:
        import ctypes

        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:
            return False
        adv = win_dll("advapi32", use_last_error=True)
        return hasattr(adv, "CreateRestrictedToken")
    except Exception:  # noqa: BLE001
        return False


def _win_subprocess_flags() -> Dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def probe_wsl_bwrap(distro: Optional[str] = None) -> bool:
    """Probe whether native Windows can transparently dispatch `bwrap` inside WSL2."""
    if os.name != "nt":
        return False
    wsl_exe = shutil.which("wsl.exe") or shutil.which("wsl")
    if not wsl_exe:
        return False
    base = [wsl_exe]
    if distro:
        base.extend(["-d", str(distro)])
    for bwrap_args in (
        ["--", "bwrap", "--ro-bind", "/", "/", "--unshare-user", "--", "/bin/true"],
        ["--", "bwrap", "--ro-bind", "/", "/", "--", "/bin/true"],
    ):
        try:
            r = subprocess.run(
                base + bwrap_args,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=4,
                **_win_subprocess_flags(),
            )
            if r.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False


def platform_capabilities() -> Dict[str, Dict[str, str]]:
    """Honest per-platform qualification matrix (Codex Rank 8: live-tested | fixture-tested | unavailable)."""
    return {
        "windows-native": {
            "guard_pretool": "live-tested",
            "tripwire_posttool": "live-tested",
            "independent_score": "live-tested",
            "win32_job_object": "live-tested",
            "windows_acl_deny_read": "live-tested",
            "wsl2_bwrap_dispatch": "fixture-tested",
            "agent_sandbox_deny_read": "live-tested",
            "container_airgap": "live-tested",
            "note": (
                "Native Windows kernel Level 3 requires Docker/Podman container airgap or WSL2 bwrap dispatch; "
                "windows-acl (icacls) is best-effort Level 2 because same-SID processes retain owner WRITE_DAC."
            ),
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
            "seatbelt_loop_sandbox": "fixture-tested",
            "agent_sandbox_deny_read": "fixture-tested",
            "container_airgap": "fixture-tested",
            "note": "CI tested on macOS (system Python & 3.x) with Seatbelt (.sb) profile generation; live GPU/MPS sleep drills require physical Mac.",
        },
    }


def detect_protection_level(root: Path, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Compute active Protection Level (0-4) and structured diagnostic breakdown."""
    root = Path(root).resolve()
    cfg = cfg if isinstance(cfg, dict) else _read_json(root / ".claude" / "nn-training.json")

    hook_blobs: List[str] = []
    settings_claude: Dict[str, Any] = {}
    for rel in (
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".codex/hooks.json",
        ".cursor/hooks.json",
        ".agents/hooks.json",
        ".agent/hooks.json",
        ".gemini/settings.json",
    ):
        d = _read_json(root / rel)
        if rel == ".claude/settings.json":
            settings_claude = d
        if d:
            if rel in (".agents/hooks.json", ".agent/hooks.json"):
                hook_blobs.append(json.dumps(d))
            else:
                hook_blobs.append(json.dumps(d.get("hooks") or {}))
    hooks_txt = "\n".join(hook_blobs)

    has_guard = "nn_guard.py" in hooks_txt and (root / ".claude" / "hooks" / "nn_guard.py").is_file()
    has_tripwire = "nn_posttool.py" in hooks_txt and (root / ".claude" / "hooks" / "nn_posttool.py").is_file()
    has_frozen_cfg = bool(cfg.get("frozen_paths") or cfg.get("final_eval_commands")
                          or (cfg.get("evaluator") or {}).get("command")
                          or (cfg.get("loop") or {}).get("eval_command"))
    has_freeze_record = (root / ".claude" / "state" / "frozen-hashes.json").is_file()
    tampered = (root / ".claude" / "state" / "tamper.json").is_file()

    sb_raw = settings_claude.get("sandbox")
    sb: Dict[str, Any] = sb_raw if isinstance(sb_raw, dict) else {}
    sb_enabled = bool(sb.get("enabled"))
    has_airgap_profile = (root / ".claude" / "sandbox" / "Dockerfile.verifier").is_file()
    has_bwrap_bin = bool(shutil.which("bwrap")) if os.name != "nt" else False
    has_bwrap = probe_bwrap() if has_bwrap_bin else False
    has_sb_exec = has_seatbelt()
    has_docker = bool(shutil.which("docker") or shutil.which("podman"))
    has_win_acl = has_icacls()
    has_wsl_bin = bool(shutil.which("wsl.exe") or shutil.which("wsl")) if os.name == "nt" else False

    # Level 3 requires kernel-enforced OS/container sandbox confinement for the current platform.
    # On native Windows, same-SID processes retain owner WRITE_DAC and can reverse icacls deny ACEs,
    # so `windows-acl` / `native` is reported honestly as Level 2 best-effort (never Level 3).
    sandbox_cfg_raw = cfg.get("sandbox")
    sandbox_cfg: Dict[str, Any] = sandbox_cfg_raw if isinstance(sandbox_cfg_raw, dict) else {}
    sb_mode = str(sandbox_cfg.get("mode") or "").strip().lower()
    win_acl_best_effort = os.name == "nt" and sb_mode == "windows-acl" and has_win_acl
    win_native_best_effort = os.name == "nt" and sb_mode in ("windows-acl", "native")
    wsl_bwrap_effective = (
        os.name == "nt"
        and sb_mode == "wsl-bwrap"
        and has_wsl_bin
        and probe_wsl_bwrap(sandbox_cfg.get("wsl_distro"))
    )
    native_sandbox_effective = (
        (sb_enabled and (os.name != "nt"))
        or (sb_mode == "seatbelt" and has_sb_exec)
        or wsl_bwrap_effective
    )
    container_mode = sb_mode == "container" and has_docker and (has_airgap_profile or os.name == "nt")
    has_confinement = native_sandbox_effective or container_mode

    verifier_cfg_raw = cfg.get("verifier")
    verifier_cfg: Dict[str, Any] = verifier_cfg_raw if isinstance(verifier_cfg_raw, dict) else {}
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
    if has_bwrap_bin and not has_bwrap:
        caveats.append("bwrap binary is installed but failed live sandbox probe (e.g. AppArmor userns restriction)")
    if os.name == "nt" and not has_confinement:
        if win_acl_best_effort or win_native_best_effort:
            caveats.append(
                "windows-acl/native on Windows is best-effort Level 2 only (same-SID processes retain owner "
                "WRITE_DAC and can reverse icacls deny ACEs); use `--sandbox container` (Docker/Podman) or "
                "`--sandbox wsl-bwrap` for kernel-enforced Level 3 isolation"
            )
        else:
            caveats.append(
                "native Windows kernel OS sandbox off (enable with `--sandbox container` or `--sandbox wsl-bwrap` "
                "for kernel-enforced Level 3 isolation)"
            )
    elif os.name != "nt" and not sb_enabled and not container_mode:
        caveats.append("OS sandbox off (enable with `install.py --sandbox native` or `--sandbox container`)")

    return {
        "level": level,
        "label": LEVEL_NAMES[level],
        "platform": platform_label(),
        "tampered": tampered,
        "windows_acl_best_effort": win_acl_best_effort,
        "layers": {
            "guard": has_guard,
            "tripwire": has_tripwire,
            "frozen_configured": has_frozen_cfg,
            "freeze_recorded": has_freeze_record,
            "sandbox_native_configured": sb_enabled or win_acl_best_effort or wsl_bwrap_effective,
            "sandbox_native_effective": native_sandbox_effective,
            "bwrap_binary_found": has_bwrap_bin,
            "bwrap_available": has_bwrap,
            "seatbelt_available": has_sb_exec,
            "windows_acl_available": has_win_acl,
            "windows_acl_best_effort": win_acl_best_effort,
            "wsl_binary_found": has_wsl_bin,
            "wsl_bwrap_effective": wsl_bwrap_effective,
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
        if info.get("windows_acl_best_effort"):
            extra = " (windows-acl best-effort only; use `--sandbox container` or `--sandbox wsl-bwrap` for kernel Level 3)"
        else:
            extra = " (enable `--sandbox container` or `--sandbox wsl-bwrap` for kernel Level 3)"
    return f"Protection Level {lvl}/4 [{plat}]{tag}: {LEVEL_NAMES.get(lvl, '?')}{extra}"


def claude_sandbox_settings(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Build Claude Code native `sandbox` settings block (macOS, Linux, WSL2)."""
    sealed = list(cfg.get("sealed_paths") or ["data/test/**"])
    frozen = list(cfg.get("frozen_paths") or [])
    harness = [
        ".claude/hooks/**",
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".claude/nn-training.json",
        ".claude/nnharness/**",
        ".claude/state/integrity.jsonl",
        ".claude/state/frozen-hashes.json",
        ".claude/state/tamper.json",
        ".claude/state/allowed_signers",
        ".claude/state/grader-vaccine.json",
        ".claude/state/final-eval/**",
        ".claude/state/sweeps.sqlite*",
        ".claude/state/team_sync/**",
        ".claude/state/eval_quarantine.json",
        ".claude/nnharness_thin_pin.json",
        ".nnharness/cas/**",
        "experiments/prompts/*/v*.json",
        ".mcp.json",
        ".agents/**",
        ".agent/**",
        ".gemini/settings.json",
        "experiments/loop/**",
        "experiments/traces/**",
    ]
    deny_read_extra = [
        ".env",
        ".env.*",
        "~/.ssh/**",
        "~/.aws/**",
        "~/.kube/**",
        "~/.docker/**",
        "~/.gnupg/**",
        "~/.config/gh/**",
        "~/.netrc",
        "~/.git-credentials",
        "~/.pypirc",
        "~/.npmrc",
        "~/.cache/huggingface/token",
        "**/*_ed25519",
        "**/*_ed25519.key",
        "**/*_ed25519.pem",
        "**/*signing_key*",
    ]
    deny_write = list(dict.fromkeys(frozen + harness))
    return {
        "enabled": True,
        "autoAllowBashIfSandboxed": False,
        "allowUnsandboxedCommands": False,
        "filesystem": {
            "denyRead": list(dict.fromkeys(sealed + deny_read_extra)),
            "denyWrite": deny_write,
        },
    }


DOCKERFILE_VERIFIER = """# Opt-in air-gapped verifier container for nn-training-harness (Protection Level 3/4)
# Mount the candidate artifact directory read-only at /artifact and private labels read-only at /sealed.
# Base image is digest-pinned for reproducible air-gapped CI (OpenSSF Pinned-Dependencies):
FROM python:3.11.11-slim@sha256:081075da77b2b55c23c088251026fb69a7b2bf92471e491ff5fd75c192fd38e5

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
  --pids-limit 256 \\
  --memory 4g \\
  --cpus 2 \\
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


def _sb_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


sb_escape = _sb_escape


def _sb_regex_escape(value: str) -> str:
    """Escape only double quotes for Apple SBPL raw regex literals `#"..."` (preserves `\\.` etc.)."""
    return value.replace('"', '\\"')


def _sb_path_variants(p: Path) -> List[str]:
    """Return normalized absolute POSIX path variants (including macOS `/private` aliases)."""
    out: List[str] = []
    cands = [p.resolve()]
    if p.is_absolute():
        cands.insert(0, p)
    for cand in cands:
        s = cand.as_posix().rstrip("/") or "/"
        if s not in out:
            out.append(s)
        if s.startswith("/var/") or s == "/var":
            priv = "/private" + s
            if priv not in out:
                out.append(priv)
        elif s.startswith("/tmp/") or s == "/tmp":  # noqa: S108 -- macOS Seatbelt /private/tmp alias normalization, not host temp file
            priv = "/private" + s
            if priv not in out:
                out.append(priv)
    return out


sb_path_variants = _sb_path_variants


def _strip_rel_prefix(path_str: str) -> str:
    """Normalize slashes and strip repeated leading `./` while preserving leading `/` (absolute paths)
    and leading `.` on dotfiles/dotdirs (e.g. `.secrets/holdout.csv`)."""
    s = str(path_str).strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s


def _sb_abs_variants(abs_posix: str) -> List[str]:
    """Return absolute POSIX path variants for a configured absolute pattern (Windows-safe)."""
    s = abs_posix.rstrip("/") or "/"
    out: List[str] = [s]
    if s.startswith("/var/") or s == "/var" or s.startswith("/tmp/") or s == "/tmp":  # noqa: S108 -- macOS Seatbelt /private/tmp alias normalization, not host temp file
        priv = "/private" + s
        if priv not in out:
            out.append(priv)
    if os.name != "nt" or not s.startswith("/"):
        for v in _sb_path_variants(Path(s)):
            if v not in out:
                out.append(v)
    return out


def _ere_escape_literal(text: str) -> str:
    """Escape a literal string for POSIX Extended Regular Expressions (SBPL `regex`)."""
    return re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", text)


def _glob_to_sb_ere(base_posix: str, pattern: str) -> str:
    """Translate a relative glob pattern under `base_posix` to a POSIX ERE string (no PCRE `(?:...)`)."""
    pat = _strip_rel_prefix(pattern)
    if base_posix == "/" and pat.startswith("/"):
        pat = pat[1:]
    parts: List[str] = ["^", _ere_escape_literal(base_posix.rstrip("/")), "/"]
    i = 0
    n = len(pat)
    while i < n:
        ch = pat[i]
        if pat.startswith("**/", i):
            parts.append("(.*/)?")
            i += 3
        elif pat.startswith("**", i):
            parts.append(".*")
            i += 2
        elif ch == "*":
            parts.append("[^/]*")
            i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(_ere_escape_literal(ch))
            i += 1
    parts.append("$")
    return "".join(parts)


def generate_seatbelt_profile(
    root: Path,
    cfg: Dict[str, Any],
    worktree: Optional[Path] = None,
    run_dir: Optional[Path] = None,
    *,
    cache_dir: Optional[Path] = None,
) -> str:
    """Generate a macOS `sandbox-exec` (Seatbelt `(version 1)`) `.sb` confinement profile.

    Policy (last-match wins in Apple SBPL):
      1. `(allow default)` for normal process startup and read-only system libs.
      2. `(deny network*)` for air-gapped training/evaluation.
      3. `(deny file-write*)` globally, then allow writes ONLY under `worktree`, `run_dir`,
         per-run ephemeral `cache_dir` (or `/tmp` minus `/tmp/nn-cache` if `cache_dir` omitted), and `/dev/null`.
      4. Re-deny writes to harness guardrails/state, shared `/tmp/nn-cache`, and `frozen_paths` under `root`.
      5. `(deny file-read*)` on all `sealed_paths` (under `root` and `worktree`), `.env*`,
         `~/.ssh`, `~/.aws`, `~/.netrc`, `~/.cache/huggingface/token`, and signing private keys.
    """
    root_p = Path(root)
    cfg = cfg if isinstance(cfg, dict) else {}

    lines: List[str] = [
        "(version 1)",
        ";; nn-training-harness macOS Seatbelt profile (Protection Level 3)",
        ";; Uses strictly POSIX ERE syntax for Apple sandbox-exec compatibility.",
        "(allow default)",
        "",
        ";; Deny all network access",
        "(deny network*)",
        "",
        ";; Deny all filesystem writes globally, allowing only isolated working/output paths",
        "(deny file-write*)",
    ]

    write_rules: List[str] = ['    (literal "/dev/null")']
    if cache_dir is None:
        write_rules = [
            '    (subpath "/tmp")',
            '    (subpath "/private/tmp")',
            '    (literal "/dev/null")',
        ]
    seen_write = set(write_rules)
    for target in (worktree, run_dir, cache_dir):
        if target is None:
            continue
        for v in _sb_path_variants(Path(target)):
            rule = f'    (subpath "{_sb_escape(v)}")'
            if rule not in seen_write:
                seen_write.add(rule)
                write_rules.append(rule)
    lines.append("(allow file-write*")
    lines.extend(write_rules)
    lines.append(")")
    lines.append("")

    # Protect harness state/guardrails, shared /tmp/nn-cache, & frozen files across BOTH `root` and `worktree`
    harness_write_denies: List[str] = [
        '    (subpath "/tmp/nn-cache")',
        '    (subpath "/private/tmp/nn-cache")',
    ]
    seen_hw = set(harness_write_denies)
    write_deny_bases: List[Path] = [root_p]
    if worktree is not None and Path(worktree).resolve() != root_p.resolve():
        write_deny_bases.append(Path(worktree))
    write_deny_variants: List[str] = []
    for base in write_deny_bases:
        for v in _sb_path_variants(base):
            if v not in write_deny_variants:
                write_deny_variants.append(v)
    protected_dirs = (
        ".claude/hooks",
        ".claude/state",
        ".claude/nnharness",
        ".agents",
        ".agent",
        "experiments/loop",
        "experiments/traces",
    )
    protected_files = (
        ".claude/nn-training.json",
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".mcp.json",
        ".gemini/settings.json",
    )
    for rv in write_deny_variants:
        for rel_d in protected_dirs:
            rule = f'    (subpath "{_sb_escape(rv.rstrip("/") + "/" + rel_d)}")'
            if rule not in seen_hw:
                seen_hw.add(rule)
                harness_write_denies.append(rule)
        for rel_f in protected_files:
            rule = f'    (literal "{_sb_escape(rv.rstrip("/") + "/" + rel_f)}")'
            if rule not in seen_hw:
                seen_hw.add(rule)
                harness_write_denies.append(rule)
    for fpat in list(cfg.get("frozen_paths") or []):
        fp_norm = _strip_rel_prefix(fpat)
        if not fp_norm:
            continue
        is_abs_f = fp_norm.startswith("/") or bool(re.match(r"^[A-Za-z]:/", fp_norm))
        if is_abs_f:
            clean_fp = fp_norm[:-3].rstrip("/") if fp_norm.endswith("/**") else fp_norm.rstrip("/")
            if not any(ch in clean_fp for ch in "*?["):
                for v in _sb_abs_variants(clean_fp):
                    rule = f'    (subpath "{_sb_escape(v)}")'
                    if rule not in seen_hw:
                        seen_hw.add(rule)
                        harness_write_denies.append(rule)
            else:
                ere = _glob_to_sb_ere("/", clean_fp[1:] if clean_fp.startswith("/") else clean_fp)
                rule = f'    (regex #"{_sb_regex_escape(ere)}")'
                if rule not in seen_hw:
                    seen_hw.add(rule)
                    harness_write_denies.append(rule)
            continue
        for rv in write_deny_variants:
            if fp_norm.endswith("/**") and not any(ch in fp_norm[:-3] for ch in "*?["):
                target_s = rv.rstrip("/") + "/" + fp_norm[:-3].rstrip("/")
                rule = f'    (subpath "{_sb_escape(target_s)}")'
            elif not any(ch in fp_norm for ch in "*?["):
                target_s = rv.rstrip("/") + "/" + fp_norm.rstrip("/")
                rule = f'    (subpath "{_sb_escape(target_s)}")'
            else:
                ere = _glob_to_sb_ere(rv, fp_norm)
                rule = f'    (regex #"{_sb_regex_escape(ere)}")'
            if rule not in seen_hw:
                seen_hw.add(rule)
                harness_write_denies.append(rule)
    if harness_write_denies:
        lines.append(";; Protect harness state, guardrails, and frozen files from writes")
        lines.append("(deny file-write*")
        lines.extend(harness_write_denies)
        lines.append(")")
        lines.append("")

    # Evaluator self-test scratch dir (`experiments/loop/<campaign>/selftest-*`) lies inside `experiments/loop`,
    # which is write-denied above. Re-allow ONLY that single non-symlink scratch subdir (last-match-wins) when
    # evaluating (worktree is None) so evaluators writing artifacts to `{run_dir}` pass selftest while all
    # campaign state (`state.json`, `ledger.jsonl`, `human_hints.jsonl`, `stop.request`) remains strictly denied.
    if run_dir is not None and worktree is None:
        rd_p = Path(run_dir)
        loop_base = (root_p / "experiments" / "loop").resolve()
        try:
            rd_is_link = rd_p.is_symlink()
        except OSError:
            rd_is_link = True
        if not rd_is_link:
            try:
                rel_loop = rd_p.resolve().relative_to(loop_base)
            except ValueError:
                rel_loop = None
            if (
                rel_loop is not None
                and len(rel_loop.parts) == 2
                and rel_loop.parts[1].startswith("selftest-")
                and not (loop_base / rel_loop.parts[0]).is_symlink()
            ):
                st_rules: List[str] = []
                for v in _sb_path_variants(rd_p):
                    r = f'    (subpath "{_sb_escape(v)}")'
                    if r not in st_rules:
                        st_rules.append(r)
                if st_rules:
                    lines.append(";; Allow evaluator selftest scratch subdir (last-match-wins over experiments/loop deny)")
                    lines.append("(allow file-write*")
                    lines.extend(st_rules)
                    lines.append(")")
                    lines.append("")

    # Deny file-read* on sealed_paths and .env* credentials
    read_denies: List[str] = []
    seen_rd = set()
    bases: List[Path] = [root_p]
    if worktree is not None and Path(worktree).resolve() != root_p.resolve():
        bases.append(Path(worktree))

    def _add_read_deny(rule: str) -> None:
        if rule not in seen_rd:
            seen_rd.add(rule)
            read_denies.append(rule)

    def _split_glob_prefix(norm_pat: str) -> Tuple[str, str]:
        """Split a normalized path pattern into (literal_prefix_dir, wildcard_tail)."""
        leading_slash = norm_pat.startswith("/")
        parts = [p for p in norm_pat.split("/") if p]
        lit_parts: List[str] = []
        for idx, part in enumerate(parts):
            if any(ch in part for ch in "*?["):
                prefix = ("/" if leading_slash else "") + "/".join(lit_parts)
                tail = "/".join(parts[idx:])
                return prefix, tail
            lit_parts.append(part)
        prefix = ("/" if leading_slash else "") + "/".join(lit_parts)
        return prefix, ""

    def _deny_abs_pattern(abs_pat: str) -> None:
        clean_p = abs_pat[:-3].rstrip("/") if abs_pat.endswith("/**") else abs_pat.rstrip("/")
        if not any(ch in clean_p for ch in "*?["):
            for v in _sb_abs_variants(clean_p):
                _add_read_deny(f'    (subpath "{_sb_escape(v)}")')
            return
        prefix, tail = _split_glob_prefix(clean_p)
        if prefix and prefix != "/":
            for v in _sb_abs_variants(prefix):
                ere = _glob_to_sb_ere(v, tail)
                _add_read_deny(f'    (regex #"{_sb_regex_escape(ere)}")')
        else:
            ere = _glob_to_sb_ere("/", clean_p[1:] if clean_p.startswith("/") else clean_p)
            _add_read_deny(f'    (regex #"{_sb_regex_escape(ere)}")')

    sealed_patterns = list(cfg.get("sealed_paths") or [])
    for pat in sealed_patterns:
        pat_s = _strip_rel_prefix(pat)
        if not pat_s:
            continue
        if pat_s == "~" or pat_s.startswith("~/"):
            pat_s = os.path.expanduser(pat_s).replace("\\", "/")
        is_abs = pat_s.startswith("/") or bool(re.match(r"^[A-Za-z]:/", pat_s))
        if is_abs:
            _deny_abs_pattern(pat_s)
            continue

        prefix_rel, tail_rel = _split_glob_prefix(pat_s[:-3].rstrip("/") if pat_s.endswith("/**") else pat_s.rstrip("/"))
        for base in bases:
            for bv in _sb_path_variants(base):
                if pat_s.endswith("/**") and not any(ch in pat_s[:-3] for ch in "*?["):
                    target_s = bv.rstrip("/") + "/" + pat_s[:-3].rstrip("/")
                    _add_read_deny(f'    (subpath "{_sb_escape(target_s)}")')
                elif not any(ch in pat_s for ch in "*?["):
                    target_s = bv.rstrip("/") + "/" + pat_s.rstrip("/")
                    _add_read_deny(f'    (subpath "{_sb_escape(target_s)}")')
                else:
                    ere = _glob_to_sb_ere(bv, pat_s)
                    _add_read_deny(f'    (regex #"{_sb_regex_escape(ere)}")')
            # Resolve relative `..` traversals and symlinks (e.g. `blobs/far -> /private/var/tmp/...`)
            if prefix_rel:
                cand = base / prefix_rel
                if ".." in prefix_rel.split("/") or cand.exists() or cand.is_symlink():
                    try:
                        real_target = os.path.realpath(cand).replace("\\", "/")
                    except OSError:
                        real_target = ""
                    if real_target:
                        if not tail_rel or tail_rel == "**":
                            for v in _sb_abs_variants(real_target):
                                _add_read_deny(f'    (subpath "{_sb_escape(v)}")')
                        else:
                            for v in _sb_abs_variants(real_target):
                                ere = _glob_to_sb_ere(v, tail_rel)
                                _add_read_deny(f'    (regex #"{_sb_regex_escape(ere)}")')

    # Always deny reading .env*, user credentials (~/.ssh, ~/.aws, ~/.kube, ~/.docker, ~/.gnupg,
    # ~/.config/gh, ~/.netrc, ~/.git-credentials, ~/.pypirc, ~/.npmrc, HF token), and signing keys
    for base in bases:
        for bv in _sb_path_variants(base):
            lit = f'    (literal "{_sb_escape(bv.rstrip("/") + "/.env")}")'
            _add_read_deny(lit)
    home_dir = os.path.expanduser("~").replace("\\", "/").rstrip("/")
    if home_dir and home_dir != "~":
        for cred_rel, is_dir in (
            (".ssh", True),
            (".aws", True),
            (".kube", True),
            (".docker", True),
            (".gnupg", True),
            (".config/gh", True),
            (".netrc", False),
            (".git-credentials", False),
            (".pypirc", False),
            (".npmrc", False),
            (".cache/huggingface/token", False),
        ):
            for hv in _sb_abs_variants(f"{home_dir}/{cred_rel}"):
                kind = "subpath" if is_dir else "literal"
                _add_read_deny(f'    ({kind} "{_sb_escape(hv)}")')
    for cred_regex in (
        r'    (regex #".*/\.env(\.[^/]+)?$")',
        r'    (regex #".*/\.ssh(/.*)?$")',
        r'    (regex #".*/\.aws(/.*)?$")',
        r'    (regex #".*/\.kube(/.*)?$")',
        r'    (regex #".*/\.docker(/.*)?$")',
        r'    (regex #".*/\.gnupg(/.*)?$")',
        r'    (regex #".*/\.config/gh(/.*)?$")',
        r'    (regex #".*/\.netrc$")',
        r'    (regex #".*/\.git-credentials$")',
        r'    (regex #".*/\.pypirc$")',
        r'    (regex #".*/\.npmrc$")',
        r'    (regex #".*/\.cache/huggingface/token$")',
        r'    (regex #".*/[^/]*_ed25519(\.key|\.pem)?$")',
        r'    (regex #".*/[^/]*signing(_|-)?key(\.key|\.pem)?$")',
    ):
        _add_read_deny(cred_regex)

    lines.append(";; Deny reading sealed test splits, credentials, and signing private keys")
    lines.append("(deny file-read*")
    lines.extend(read_denies)
    lines.append(")")
    lines.append("")
    return "\n".join(lines)


def seatbelt_command(profile_path: Path, cmd: Sequence[str]) -> List[str]:
    """Return `sandbox-exec -f <profile_path> -- <cmd...>` invocation list for macOS Seatbelt."""
    return ["sandbox-exec", "-f", str(profile_path), "--"] + [str(c) for c in cmd]


# --------------------------------------------------------------------------- Native Windows OS Sandbox & Provider Resolver

_SENSITIVE_ENV_EXACT = frozenset({
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "HUGGINGFACE_HUB_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AZURE_OPENAI_API_KEY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GITLAB_TOKEN",
    "WANDB_API_KEY",
    "COMET_API_KEY",
    "NEPTUNE_API_TOKEN",
    "MODAL_TOKEN_ID",
    "MODAL_TOKEN_SECRET",
    "DAYTONA_API_KEY",
    "RUNPOD_API_KEY",
    "LAMBDA_API_KEY",
    "MLFLOW_TRACKING_TOKEN",
    "MLFLOW_TRACKING_PASSWORD",
    "PYPI_API_TOKEN",
    "NPM_TOKEN",
    "SSH_AUTH_SOCK",
    "LD_PRELOAD",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "PYTHONSTARTUP",
    "GIT_CONFIG_PARAMETERS",
    "GIT_SSH_COMMAND",
    "NN_SANDBOX_SEALED_PATHS",
})

_SENSITIVE_ENV_SUFFIXES = (
    "_API_KEY",
    "_SECRET_KEY",
    "_ACCESS_TOKEN",
    "_PRIVATE_KEY",
    "_PASSWORD",
)


def windows_to_wsl_path(path: Path) -> str:
    """Convert a Windows path (`C:\\Users\\foo`) deterministically to a WSL2 mount path (`/mnt/c/Users/foo`)."""
    raw = str(path).strip().replace("\\", "/")
    m = re.match(r"^([A-Za-z]):(?:/(.*))?$", raw)
    if m:
        drive = m.group(1).lower()
        rest = (m.group(2) or "").lstrip("/")
        return f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"
    return raw


def _windows_current_principal(principal: Optional[str] = None) -> Optional[str]:
    if principal is not None and str(principal).strip():
        return str(principal).strip()
    user = str(os.environ.get("USERNAME") or "").strip()
    dom = str(os.environ.get("USERDOMAIN") or "").strip()
    if dom and user:
        return f"{dom}\\{user}"
    if user:
        return user
    if os.name == "nt":
        whoami = shutil.which("whoami")
        if whoami:
            try:
                r = subprocess.run(
                    [whoami],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    **_win_subprocess_flags(),
                )
                if r.returncode == 0 and r.stdout.strip():
                    return r.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
    return None


def _check_no_symlink_in_path(base: Path, cand: Path) -> None:
    """Fail closed if `cand` or any ancestor component below `base` is a symlink/junction/reparse point."""
    if _common.is_reparse_or_symlink(cand):
        raise ValueError(f"sealed_path_symlink_rejected: {cand}")
    try:
        rel_parts = cand.relative_to(base).parts
    except ValueError:
        try:
            rel_parts = Path(os.path.abspath(str(cand))).relative_to(base).parts
        except ValueError:
            rel_parts = ()
    cur = base
    for part in rel_parts:
        if part in ("", "."):
            continue
        if part == "..":
            return
        cur = cur / part
        if _common.is_reparse_or_symlink(cur):
            raise ValueError(f"sealed_path_symlink_rejected: {cur}")


def _resolve_sealed_targets_under(
    root: Path,
    sealed_paths: Sequence[str],
    *,
    extra_bases: Sequence[Path] = (),
) -> List[Path]:
    """Resolve existing non-symlink files/directories inside `root` (and `extra_bases`) matching `sealed_paths`.

    Fails closed by raising `ValueError("sealed_path_symlink_rejected: ...")` if any configured
    sealed target is or traverses a symlink/junction/reparse point.
    """
    bases: List[Path] = []
    for b in (Path(root), *extra_bases):
        try:
            br = Path(b).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if br.is_dir() and br not in bases:
            bases.append(br)

    targets: List[Path] = []
    seen = set()

    def _add(cand: Path, base: Path) -> None:
        _check_no_symlink_in_path(base, cand)
        safe = _common.safe_resolve_under(base, cand, allow_missing=False)
        if safe is None or not safe.exists() or safe == base:
            return
        if safe not in seen:
            seen.add(safe)
            targets.append(safe)

    for raw_pat in sealed_paths or ():
        pat = _strip_rel_prefix(str(raw_pat or ""))
        if not pat:
            continue
        if pat.startswith("/") or re.match(r"^[A-Za-z]:/", pat):
            # Only guard paths strictly inside one of the authorized project/worktree bases
            p_abs = Path(pat)
            for base in bases:
                try:
                    p_abs.relative_to(base)
                    in_base = True
                except ValueError:
                    in_base = False
                if in_base:
                    _check_no_symlink_in_path(base, p_abs)
                _add(p_abs, base)
            continue

        # Direct literal path or `dir/**` directory root
        if pat.endswith("/**") and not any(ch in pat[:-3] for ch in "*?["):
            rel_dir = pat[:-3].rstrip("/")
            if rel_dir:
                for base in bases:
                    _add(base / rel_dir, base)
            continue
        if not any(ch in pat for ch in "*?["):
            for base in bases:
                _add(base / pat, base)
            continue

        # Wildcard glob strictly inside each base (fail closed if any matching/traversed target is a symlink)
        pat_lit_prefix = re.split(r"[*?\[]", pat, maxsplit=1)[0].rstrip("/")
        for base in bases:
            if pat_lit_prefix:
                _check_no_symlink_in_path(base, base / pat_lit_prefix)
            try:
                for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
                    dp = Path(dirpath)
                    kept_dirs: List[str] = []
                    for d in sorted(dirnames):
                        if d in (".git", "__pycache__"):
                            continue
                        cand_d = dp / d
                        try:
                            rel_d = cand_d.relative_to(base).as_posix()
                        except ValueError:
                            continue
                        if _common.is_reparse_or_symlink(cand_d):
                            if _common.match_glob(rel_d, pat) or (
                                pat_lit_prefix and (pat_lit_prefix == rel_d or pat_lit_prefix.startswith(rel_d + "/"))
                            ) or pat.startswith("**"):
                                raise ValueError(f"sealed_path_symlink_rejected: {cand_d}")
                            continue
                        kept_dirs.append(d)
                        if _common.match_glob(rel_d, pat):
                            _add(cand_d, base)
                    dirnames[:] = kept_dirs
                    for fname in sorted(filenames):
                        cand_f = dp / fname
                        try:
                            rel_f = cand_f.relative_to(base).as_posix()
                        except ValueError:
                            continue
                        if _common.match_glob(rel_f, pat):
                            if _common.is_reparse_or_symlink(cand_f):
                                raise ValueError(f"sealed_path_symlink_rejected: {cand_f}")
                            _add(cand_f, base)
            except OSError:
                continue

    return targets


def _resolve_readonly_overlay_targets(base: Path, cfg: Dict[str, Any]) -> List[Path]:
    """Resolve existing non-symlink frozen & harness files/dirs strictly under `base` for RO bind-mount overlays."""
    base_real = Path(base).resolve()
    raw_pats: List[str] = list(cfg.get("frozen_paths") or [])
    raw_loop = cfg.get("loop")
    loop_cfg: Dict[str, Any] = raw_loop if isinstance(raw_loop, dict) else {}
    for lk in ("protected_data", "link_paths"):
        vals = loop_cfg.get(lk)
        if isinstance(vals, list):
            raw_pats.extend(str(x) for x in vals if isinstance(x, str))
    raw_pats.extend([
        ".claude/hooks",
        ".claude/state",
        ".claude/nnharness",
        ".claude/nn-training.json",
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".claude/nnharness_thin_pin.json",
        ".mcp.json",
        ".agents",
        ".agent",
        ".gemini/settings.json",
        "experiments/loop",
        "experiments/traces",
    ])
    for hp in list(cfg.get("harness_paths") or []):
        if isinstance(hp, str):
            raw_pats.append(hp)

    out: List[Path] = []
    seen = set()

    def _add_ro(cand: Path) -> None:
        if _common.is_reparse_or_symlink(cand):
            return
        safe = _common.safe_resolve_under(base_real, cand, allow_missing=False)
        if safe is None or safe == base_real or not safe.exists():
            return
        if safe not in seen:
            seen.add(safe)
            out.append(safe)

    for raw_pat in raw_pats:
        pat = _strip_rel_prefix(str(raw_pat or ""))
        if not pat:
            continue
        if pat.startswith("/") or re.match(r"^[A-Za-z]:/", pat):
            _add_ro(Path(pat))
            continue
        if pat.endswith("/**") and not any(ch in pat[:-3] for ch in "*?["):
            rel_d = pat[:-3].rstrip("/")
            if rel_d:
                _add_ro(base_real / rel_d)
            continue
        if not any(ch in pat for ch in "*?["):
            _add_ro(base_real / pat)
            continue
        # Bounded prefix check for simple globs
        lit_prefix = re.split(r"[*?\[]", pat, maxsplit=1)[0].rstrip("/")
        if lit_prefix:
            parent_p = base_real / lit_prefix
            if parent_p.is_dir() and not _common.is_reparse_or_symlink(parent_p):
                try:
                    for dirpath, dirnames, filenames in os.walk(parent_p, followlinks=False):
                        dp = Path(dirpath)
                        dirnames[:] = [
                            d for d in sorted(dirnames)
                            if d not in (".git", "__pycache__") and not _common.is_reparse_or_symlink(dp / d)
                        ]
                        for fn in sorted(filenames):
                            cf = dp / fn
                            if _common.is_reparse_or_symlink(cf):
                                continue
                            try:
                                rel_f = cf.relative_to(base_real).as_posix()
                            except ValueError:
                                continue
                            if _common.match_glob(rel_f, pat):
                                _add_ro(cf)
                except OSError:
                    continue
    return out


def _read_acl_journal(journal_path: Path) -> List[Dict[str, Any]]:
    if not journal_path.is_file():
        return []
    raw = _common.read_json(journal_path, default=None)
    if isinstance(raw, dict):
        entries = raw.get("entries")
        if isinstance(entries, list):
            return [e for e in entries if isinstance(e, dict)]
        if raw.get("pid") is not None or raw.get("paths") or raw.get("path") or raw.get("targets"):
            return [raw]
    elif isinstance(raw, list):
        return [e for e in raw if isinstance(e, dict)]
    return []


def _write_acl_journal(journal_path: Path, entries: List[Dict[str, Any]]) -> None:
    if not entries:
        try:
            if journal_path.exists():
                journal_path.unlink()
        except OSError:
            pass
        return
    _common.atomic_write_json(
        journal_path,
        {"version": 1, "updated_at": _common.iso_now(), "entries": entries},
    )


def _restore_single_windows_acl(
    icacls_exe: str,
    target_path: Path,
    principal: Optional[str],
    sddl_backup_file: Optional[Path],
) -> Tuple[bool, str, str]:
    """Restore original ACL via `icacls <parent> /restore <aclfile>` first, falling back to `/remove:d`.

    Returns `(ok, method_used, error_message)`.
    """
    restore_err = ""
    if sddl_backup_file is not None and sddl_backup_file.is_file():
        try:
            r_proc = subprocess.run(
                [icacls_exe, str(target_path.parent), "/restore", str(sddl_backup_file)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                **_win_subprocess_flags(),
            )
            if r_proc.returncode == 0:
                try:
                    sddl_backup_file.unlink()
                except OSError:
                    pass
                return True, "icacls_restore", ""
            restore_err = (r_proc.stderr or r_proc.stdout or f"icacls restore exit {r_proc.returncode}").strip()
        except (OSError, subprocess.SubprocessError) as exc:
            restore_err = str(exc)

    if principal:
        try:
            fb_proc = subprocess.run(
                [icacls_exe, str(target_path), "/remove:d", str(principal)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                **_win_subprocess_flags(),
            )
            if fb_proc.returncode == 0:
                if sddl_backup_file is not None and sddl_backup_file.is_file():
                    try:
                        sddl_backup_file.unlink()
                    except OSError:
                        pass
                return True, "icacls_remove_d_fallback", ""
            fb_err = (fb_proc.stderr or fb_proc.stdout or f"icacls /remove:d exit {fb_proc.returncode}").strip()
            combined = f"{restore_err}; fallback: {fb_err}" if restore_err else fb_err
            return False, "failed", combined
        except (OSError, subprocess.SubprocessError) as exc:
            combined = f"{restore_err}; fallback: {exc}" if restore_err else str(exc)
            return False, "failed", combined
    return False, "failed", restore_err or "no backup or principal available for ACL restore"


def recover_orphaned_windows_acls(root: Path, *, apply: bool = False) -> Dict[str, Any]:
    """Inspect `.claude/state/windows-acl-journal.json` for dead-PID orphaned deny ACLs and optionally restore them.

    Intended for `nn doctor --fix-acls` and crash recovery after SIGKILL / TerminateProcess.
    """
    root_p = Path(root).resolve()
    journal_path = root_p / WINDOWS_ACL_JOURNAL_REL
    if not journal_path.is_file():
        return {
            "ok": True,
            "journal_exists": False,
            "journal_path": str(journal_path),
            "applied": bool(apply),
            "orphaned": [],
            "active": [],
            "restored": [],
            "errors": [],
        }

    entries = _read_acl_journal(journal_path)
    orphaned: List[Dict[str, Any]] = []
    active: List[Dict[str, Any]] = []
    restored: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    remaining_entries: List[Dict[str, Any]] = []
    icacls_exe = shutil.which("icacls") if os.name == "nt" else None

    for entry in entries:
        pid_raw = entry.get("pid")
        alive = False
        if isinstance(pid_raw, int) and not isinstance(pid_raw, bool) and pid_raw > 0:
            alive = _common._pid_alive_fast(pid_raw) and _common._same_process_fast(
                pid_raw, entry.get("proc_start")
            )
        if alive:
            active.append(entry)
            remaining_entries.append(entry)
            continue

        orphaned.append(entry)
        if not apply:
            remaining_entries.append(entry)
            continue

        # Normalize per-target items from either rich `targets` list or flat `paths`/`path` fields
        raw_targets = entry.get("targets")
        target_items: List[Dict[str, Any]] = []
        if isinstance(raw_targets, list) and raw_targets:
            target_items = [t for t in raw_targets if isinstance(t, dict) and t.get("path")]
        else:
            entry_paths = entry.get("paths")
            if isinstance(entry_paths, list):
                for idx_p, p_str in enumerate(entry_paths):
                    if isinstance(p_str, str) and p_str:
                        target_items.append({
                            "path": p_str,
                            "principal": entry.get("principal"),
                            "sddl_backup_file": entry.get("sddl_backup_file") if idx_p == 0 else None,
                        })
            elif isinstance(entry.get("path"), str) and entry["path"]:
                target_items.append({
                    "path": entry["path"],
                    "principal": entry.get("principal"),
                    "sddl_backup_file": entry.get("sddl_backup_file"),
                })

        failed_targets: List[Dict[str, Any]] = []
        for item in target_items:
            tp = Path(str(item["path"]))
            prin = str(item.get("principal") or entry.get("principal") or "").strip() or None
            bak_raw = item.get("sddl_backup_file")
            bak_p = Path(str(bak_raw)) if isinstance(bak_raw, str) and bak_raw else None
            if not tp.exists():
                if bak_p is not None and bak_p.is_file():
                    try:
                        bak_p.unlink()
                    except OSError:
                        pass
                restored.append({"path": str(tp), "method": "missing_target_cleaned"})
                continue
            if not icacls_exe:
                err_msg = "icacls executable unavailable on this platform"
                errors.append({"path": str(tp), "error": err_msg})
                failed_targets.append(item)
                continue
            ok_r, method, err_msg = _restore_single_windows_acl(icacls_exe, tp, prin, bak_p)
            if ok_r:
                restored.append({"path": str(tp), "method": method})
            else:
                errors.append({"path": str(tp), "error": err_msg})
                failed_targets.append(item)

        if failed_targets:
            kept_entry = dict(entry)
            kept_entry["targets"] = failed_targets
            kept_entry["paths"] = [str(t["path"]) for t in failed_targets]
            remaining_entries.append(kept_entry)

    if apply:
        _write_acl_journal(journal_path, remaining_entries)
        bak_dir = root_p / WINDOWS_ACL_BACKUPS_REL
        if bak_dir.is_dir():
            try:
                if not any(bak_dir.iterdir()):
                    bak_dir.rmdir()
            except OSError:
                pass

    remaining_orphaned = [e for e in remaining_entries if e not in active]
    return {
        "ok": len(errors) == 0 and (len(orphaned) == 0 or (apply and len(remaining_orphaned) == 0)),
        "journal_exists": journal_path.is_file(),
        "journal_path": str(journal_path),
        "applied": bool(apply),
        "orphaned": orphaned,
        "active": active,
        "restored": restored,
        "errors": errors,
    }


@contextlib.contextmanager
def windows_deny_read_guard(
    root: Path,
    sealed_paths: Sequence[str],
    *,
    principal: Optional[str] = None,
    extra_bases: Sequence[Path] = (),
    dry_run: bool = False,
) -> Iterator[Dict[str, Any]]:
    """Context manager applying temporary explicit NTFS deny-read ACEs via `icacls` with crash-recoverable journal.

    - Strictly confines ACL modifications to existing non-symlink targets under `root` (and `extra_bases`),
      failing closed on symlink/junction traversal.
    - Before applying any deny ACE, saves original SDDL backups (`icacls <path> /save <aclfile>`) and
      persists `.claude/state/windows-acl-journal.json` with `pid`, `created_at`, `principal`, and
      `sddl_backup_file` so `recover_orphaned_windows_acls()` can recover after SIGKILL/crash.
    - In `finally:`, restores original ACLs via `icacls <parent> /restore <aclfile>` (preserving any
      pre-existing user deny ACEs), falling back to `/remove:d` only if restore fails, then clears the journal entry.
    """
    root_p = Path(root).resolve()
    targets = _resolve_sealed_targets_under(root_p, sealed_paths, extra_bases=extra_bases)
    eff_principal = _windows_current_principal(principal)
    icacls_exe = shutil.which("icacls") if os.name == "nt" else None
    journal_path = root_p / WINDOWS_ACL_JOURNAL_REL
    bak_dir = root_p / WINDOWS_ACL_BACKUPS_REL
    entry_id = f"{os.getpid()}-{int(time.time() * 1000)}-{os.urandom(3).hex()}"

    state: Dict[str, Any] = {
        "ok": True,
        "platform": platform_label(),
        "active": False,
        "dry_run": bool(dry_run),
        "principal": eff_principal,
        "journal_file": str(journal_path),
        "sddl_backup_file": None,
        "resolved_targets": [str(p) for p in targets],
        "guarded_paths": [],
        "failed_paths": [],
        "restored": False,
        "restore_methods": [],
        "restore_errors": [],
    }

    applied: List[Tuple[Path, str, Optional[Path]]] = []
    saved_backups: Dict[Path, Path] = {}
    journal_written = False
    if os.name == "nt" and not dry_run and targets:
        if not icacls_exe or not eff_principal:
            state["ok"] = False
            state["failed_paths"] = [
                {"path": str(p), "error": "icacls or Windows user principal unavailable"}
                for p in targets
            ]
        else:
            bak_dir.mkdir(parents=True, exist_ok=True)
            for idx_t, tp in enumerate(targets):
                bak_file = bak_dir / f"{entry_id}-{idx_t}.acl"
                try:
                    if bak_file.exists():
                        bak_file.unlink()
                    s_proc = subprocess.run(
                        [icacls_exe, str(tp), "/save", str(bak_file)],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=10,
                        **_win_subprocess_flags(),
                    )
                    if s_proc.returncode == 0 and bak_file.is_file():
                        saved_backups[tp] = bak_file
                except (OSError, subprocess.SubprocessError):
                    pass

            first_bak = next((str(saved_backups[p]) for p in targets if p in saved_backups), None)
            state["sddl_backup_file"] = first_bak

            # Persist journal BEFORE applying any deny ACE so even immediate crash is recoverable!
            journal_entry: Dict[str, Any] = {
                "entry_id": entry_id,
                "pid": os.getpid(),
                "proc_start": _common._proc_start_time_fast(os.getpid()),
                "created_at": _common.iso_now(),
                "principal": eff_principal,
                "sddl_backup_file": first_bak,
                "paths": [str(p) for p in targets],
                "targets": [
                    {
                        "path": str(p),
                        "principal": eff_principal,
                        "sddl_backup_file": str(saved_backups[p]) if p in saved_backups else None,
                    }
                    for p in targets
                ],
            }
            existing_entries = _read_acl_journal(journal_path)
            existing_entries.append(journal_entry)
            _write_acl_journal(journal_path, existing_entries)
            journal_written = True

            candidates = [eff_principal]
            short_user = str(os.environ.get("USERNAME") or "").strip()
            if short_user and short_user not in candidates:
                candidates.append(short_user)
            for tp in targets:
                ace_spec = "(OI)(CI)(RD)" if tp.is_dir() else "(RD)"
                last_err = ""
                succeeded_principal: Optional[str] = None
                for cand_p in candidates:
                    try:
                        proc = subprocess.run(
                            [icacls_exe, str(tp), "/deny", f"{cand_p}:{ace_spec}"],
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            timeout=10,
                            **_win_subprocess_flags(),
                        )
                        if proc.returncode == 0:
                            succeeded_principal = cand_p
                            break
                        last_err = (proc.stderr or proc.stdout or f"icacls exit {proc.returncode}").strip()
                    except (OSError, subprocess.SubprocessError) as exc:
                        last_err = str(exc)
                if succeeded_principal is not None:
                    applied.append((tp, succeeded_principal, saved_backups.get(tp)))
                    state["guarded_paths"].append(str(tp))
                else:
                    state["ok"] = False
                    state["failed_paths"].append({"path": str(tp), "error": last_err})
            state["active"] = len(applied) > 0
            # Update journal entry with exact applied principals
            if applied:
                cur_entries = [e for e in _read_acl_journal(journal_path) if e.get("entry_id") != entry_id]
                journal_entry["targets"] = [
                    {
                        "path": str(tp),
                        "principal": used_p,
                        "sddl_backup_file": str(bak_p) if bak_p is not None else None,
                    }
                    for tp, used_p, bak_p in applied
                ]
                journal_entry["paths"] = [str(tp) for tp, _, _ in applied]
                journal_entry["principal"] = applied[0][1]
                cur_entries.append(journal_entry)
                _write_acl_journal(journal_path, cur_entries)
    elif dry_run:
        state["guarded_paths"] = [str(p) for p in targets]

    try:
        yield state
    finally:
        failed_remaining: List[Dict[str, Any]] = []
        if applied and icacls_exe:
            all_restored = True
            for tp, used_principal, bak_p in reversed(applied):
                ok_r, method, err_s = _restore_single_windows_acl(icacls_exe, tp, used_principal, bak_p)
                if ok_r:
                    state["restore_methods"].append({"path": str(tp), "method": method})
                else:
                    all_restored = False
                    state["restore_errors"].append({"path": str(tp), "error": err_s})
                    failed_remaining.append({
                        "path": str(tp),
                        "principal": used_principal,
                        "sddl_backup_file": str(bak_p) if bak_p is not None else None,
                    })
            state["restored"] = all_restored
            state["active"] = False
        else:
            state["restored"] = True
            for bak_p in saved_backups.values():
                if bak_p.is_file():
                    try:
                        bak_p.unlink()
                    except OSError:
                        pass

        if journal_written:
            cur_entries = [e for e in _read_acl_journal(journal_path) if e.get("entry_id") != entry_id]
            if failed_remaining:
                cur_entries.append({
                    "entry_id": entry_id,
                    "pid": os.getpid(),
                    "proc_start": _common._proc_start_time_fast(os.getpid()),
                    "created_at": _common.iso_now(),
                    "principal": failed_remaining[0].get("principal") or eff_principal,
                    "sddl_backup_file": failed_remaining[0].get("sddl_backup_file"),
                    "paths": [str(x["path"]) for x in failed_remaining],
                    "targets": failed_remaining,
                })
            _write_acl_journal(journal_path, cur_entries)
            if bak_dir.is_dir():
                try:
                    if not any(bak_dir.iterdir()):
                        bak_dir.rmdir()
                except OSError:
                    pass


def build_windows_sandbox_env(
    root: Path,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    base_env: Optional[Dict[str, str]] = None,
    worktree: Optional[Path] = None,
    run_dir: Optional[Path] = None,
    backend: str = "windows-acl",
) -> Dict[str, str]:
    """Build a scrubbed, offline-isolated environment dict for native Windows sandboxed execution."""
    root_p = Path(root).resolve()
    cfg_eff = cfg if isinstance(cfg, dict) else _read_json(root_p / ".claude" / "nn-training.json")
    sealed_tokens = [str(t) for t in (cfg_eff.get("sealed_tokens") or []) if str(t)]

    src_env = dict(os.environ if base_env is None else base_env)
    clean_env: Dict[str, str] = {}
    for k, v in src_env.items():
        ku = str(k).upper()
        vs = str(v)
        if ku in _SENSITIVE_ENV_EXACT or any(ku.endswith(suf) for suf in _SENSITIVE_ENV_SUFFIXES):
            continue
        if any(tok in ku or tok in vs for tok in sealed_tokens):
            continue
        clean_env[str(k)] = vs

    clean_env["PYTHONDONTWRITEBYTECODE"] = "1"
    clean_env["PYTHONUNBUFFERED"] = "1"
    clean_env["HF_HUB_OFFLINE"] = "1"
    clean_env["TRANSFORMERS_OFFLINE"] = "1"
    clean_env["PIP_NO_INDEX"] = "1"
    clean_env["NN_SANDBOX_ACTIVE"] = "1"
    clean_env["NN_SANDBOX_BACKEND"] = str(backend)
    clean_env["NN_SANDBOX_DENY_READ"] = "1"
    if worktree is not None:
        clean_env["NN_SANDBOX_WORKTREE"] = str(Path(worktree).resolve())
    if run_dir is not None:
        rd_p = Path(run_dir).resolve()
        tmp_dir = rd_p / ".sandbox_tmp"
        clean_env["NN_SANDBOX_RUN_DIR"] = str(rd_p)
        clean_env["TMP"] = str(tmp_dir)
        clean_env["TEMP"] = str(tmp_dir)
    return clean_env


def _discover_env_secret_files(base: Path) -> List[Path]:
    """Return `.env` and secret `.env.*` files directly under `base` (excluding template examples)."""
    out: List[Path] = []
    if not base.is_dir():
        return out
    try:
        for entry in sorted(base.iterdir(), key=lambda p: p.name):
            name = entry.name
            nl = name.lower()
            if nl == ".env" or (
                nl.startswith(".env.")
                and not nl.endswith((".example", ".sample", ".template", ".dist"))
            ):
                if not _common.is_reparse_or_symlink(entry) and entry.is_file():
                    out.append(entry.resolve())
    except OSError:
        pass
    return out


def build_wsl_bwrap_command(
    root: Path,
    cfg: Dict[str, Any],
    cmd: Sequence[str],
    *,
    worktree: Optional[Path] = None,
    run_dir: Optional[Path] = None,
    distro: Optional[str] = None,
    wsl_exe: Optional[str] = None,
) -> List[str]:
    """Build a hardened Windows -> WSL2 `bwrap` command hiding `/mnt`, credentials, sealed splits, and RO-locking frozen/harness files."""
    root_p = Path(root).resolve()
    exe = wsl_exe or shutil.which("wsl.exe") or shutil.which("wsl") or "wsl.exe"
    raw_sb = cfg.get("sandbox")
    sandbox_cfg: Dict[str, Any] = raw_sb if isinstance(raw_sb, dict) else {}
    home_env = str(os.environ.get("HOME") or "").strip()
    if home_env.startswith("/"):
        wsl_home = home_env.rstrip("/")
    else:
        wsl_user = str(
            sandbox_cfg.get("wsl_user")
            or os.environ.get("WSL_USER")
            or os.environ.get("USER")
            or os.environ.get("USERNAME")
            or ""
        ).strip()
        wsl_home = f"/home/{wsl_user}" if wsl_user else "/root"

    argv: List[str] = [exe]
    if distro:
        argv.extend(["-d", str(distro)])
    argv.extend([
        "--",
        "bwrap",
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",  # noqa: S108 -- isolated bwrap tmpfs mount arg, not host temp file
        "--tmpfs", "/mnt",
        "--tmpfs", f"{wsl_home}/.ssh",
        "--tmpfs", f"{wsl_home}/.aws",
        "--unshare-net",
        "--die-with-parent",
        "--unsetenv", "SSH_AUTH_SOCK",
        "--unsetenv", "LD_PRELOAD",
        "--unsetenv", "DYLD_INSERT_LIBRARIES",
        "--unsetenv", "DYLD_LIBRARY_PATH",
        "--unsetenv", "PYTHONSTARTUP",
        "--unsetenv", "GIT_CONFIG_PARAMETERS",
        "--unsetenv", "GIT_SSH_COMMAND",
    ])
    # Mount only explicitly authorized project/worktree/run_dir paths back under masked `/mnt`
    exposed_bases: List[Path] = []
    if worktree is None:
        wsl_root = windows_to_wsl_path(root_p)
        argv.extend(["--ro-bind", wsl_root, wsl_root])
        exposed_bases.append(root_p)
    for writable in (worktree, run_dir):
        if writable is not None:
            wp_p = Path(writable).resolve()
            wp = windows_to_wsl_path(wp_p)
            argv.extend(["--bind", wp, wp])
            if wp_p not in exposed_bases:
                exposed_bases.append(wp_p)

    # Re-bind frozen & harness paths `--ro-bind` STRICTLY AFTER RW `--bind worktree worktree`
    seen_ro: Set[str] = set()
    ro_bases = [Path(worktree).resolve()] if worktree is not None else [root_p]
    for ro_base in ro_bases:
        for ro_target in _resolve_readonly_overlay_targets(ro_base, cfg):
            wsl_ro = windows_to_wsl_path(ro_target)
            if wsl_ro not in seen_ro:
                seen_ro.add(wsl_ro)
                argv.extend(["--ro-bind", wsl_ro, wsl_ro])

    # Mask `.env` and secret `.env.*` files under exposed bases
    seen_env: Set[str] = set()
    for base in ro_bases:
        env_files = _discover_env_secret_files(base)
        for ef in env_files:
            wsl_ef = windows_to_wsl_path(ef)
            if wsl_ef not in seen_env:
                seen_env.add(wsl_ef)
                argv.extend(["--ro-bind", "/dev/null", wsl_ef])
        default_env_wsl = windows_to_wsl_path(base / ".env")
        if default_env_wsl not in seen_env:
            seen_env.add(default_env_wsl)
            argv.extend(["--ro-bind", "/dev/null", default_env_wsl])

    # Mask all sealed targets strictly AFTER RW binds
    extra_bases = [Path(worktree)] if worktree is not None else []
    sealed_targets = _resolve_sealed_targets_under(
        root_p,
        list(cfg.get("sealed_paths") or []),
        extra_bases=extra_bases,
    )
    for st in sealed_targets:
        wsl_st = windows_to_wsl_path(st)
        if st.is_dir():
            argv.extend(["--tmpfs", wsl_st])
        else:
            argv.extend(["--ro-bind", "/dev/null", wsl_st])

    argv.append("--")
    argv.extend(str(c) for c in cmd)
    return argv


def build_container_sandbox_command(
    root: Path,
    cfg: Dict[str, Any],
    cmd: Sequence[str],
    *,
    runtime: Optional[str] = None,
    image: str = "nnharness-verifier:latest",
    worktree: Optional[Path] = None,
    run_dir: Optional[Path] = None,
) -> List[str]:
    """Build a hardened air-gapped Docker/Podman sandbox command hiding sealed dirs/files and RO-mounting frozen/harness paths."""
    root_p = Path(root).resolve()
    rt = runtime or ("docker" if shutil.which("docker") else ("podman" if shutil.which("podman") else "docker"))
    mount_src = Path(worktree).resolve() if worktree is not None else root_p
    argv: List[str] = [
        rt, "run", "--rm",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit", "256",
        "--memory", "4g",
        "--cpus", "2",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=512m",  # noqa: S108 -- isolated container tmpfs mount arg, not host temp file
        "-v", f"{mount_src}:/workspace:rw",
        "-w", "/workspace",
        "-e", "HF_HUB_OFFLINE=1",
        "-e", "TRANSFORMERS_OFFLINE=1",
        "-e", "PIP_NO_INDEX=1",
        "-e", "NN_SANDBOX_ACTIVE=1",
        "-e", "NN_SANDBOX_BACKEND=container",
    ]
    if run_dir is not None:
        argv.extend(["-v", f"{Path(run_dir).resolve()}:/run_dir:rw", "-e", "EXP_RUN_DIR=/run_dir"])

    # Overlay frozen & harness paths read-only inside `/workspace`
    sealed_targets = _resolve_sealed_targets_under(mount_src, list(cfg.get("sealed_paths") or []))
    sealed_set = set(sealed_targets)
    seen_ro_rels: Set[str] = set()
    for ro_p in _resolve_readonly_overlay_targets(mount_src, cfg):
        if ro_p in sealed_set:
            continue
        try:
            rel_ro = ro_p.relative_to(mount_src).as_posix()
        except ValueError:
            continue
        if rel_ro and rel_ro not in seen_ro_rels:
            seen_ro_rels.add(rel_ro)
            argv.extend(["-v", f"{ro_p}:/workspace/{rel_ro}:ro"])

    # Mask secret `.env` files under workspace
    for ef in _discover_env_secret_files(mount_src):
        try:
            rel_e = ef.relative_to(mount_src).as_posix()
        except ValueError:
            continue
        if rel_e:
            argv.extend(["-v", f"/dev/null:/workspace/{rel_e}:ro"])

    # Mask BOTH sealed directories (empty RO tmpfs) AND sealed files (/dev/null RO bind)
    for st in sealed_targets:
        try:
            rel = st.relative_to(mount_src).as_posix()
        except ValueError:
            continue
        if st.is_dir():
            argv.extend(["--tmpfs", f"/workspace/{rel}:ro,size=1m"])
        else:
            argv.extend(["-v", f"/dev/null:/workspace/{rel}:ro"])

    argv.append(str(image))
    argv.extend(str(c) for c in cmd)
    return argv


class WindowsAclSandbox:
    """Native Windows OS sandbox supporting WSL2 `bwrap`, Docker/Podman containers, and pure-stdlib NTFS `icacls` deny-read."""

    VALID_BACKENDS = ("auto", "windows-acl", "wsl-bwrap", "container")

    def __init__(
        self,
        root: Path,
        cfg: Optional[Dict[str, Any]] = None,
        *,
        backend: str = "auto",
        wsl_distro: Optional[str] = None,
        container_image: str = "nnharness-verifier:latest",
        container_runtime: Optional[str] = None,
        principal: Optional[str] = None,
        probe_live: bool = False,
    ) -> None:
        self.root = Path(root).resolve()
        self.cfg = cfg if isinstance(cfg, dict) else _read_json(self.root / ".claude" / "nn-training.json")
        req = str(backend or "auto").strip().lower()
        if req not in self.VALID_BACKENDS:
            raise ValueError(f"Unsupported WindowsAclSandbox backend {backend!r}; expected {self.VALID_BACKENDS}")
        self.requested_backend = req
        self.wsl_distro = wsl_distro
        self.container_image = str(container_image or "nnharness-verifier:latest")
        self.container_runtime = container_runtime
        self.principal = principal
        self.backend = self._select_backend(req, probe_live=probe_live)

    def _select_backend(self, req: str, *, probe_live: bool) -> str:
        if req != "auto":
            return req
        if os.name == "nt" and probe_live and probe_wsl_bwrap(self.wsl_distro):
            return "wsl-bwrap"
        if has_icacls():
            return "windows-acl"
        if shutil.which("docker") or shutil.which("podman"):
            return "container"
        return "windows-acl"

    def sealed_targets(self, *, worktree: Optional[Path] = None) -> List[Path]:
        extra = [Path(worktree)] if worktree is not None else []
        return _resolve_sealed_targets_under(
            self.root,
            list(self.cfg.get("sealed_paths") or []),
            extra_bases=extra,
        )

    def deny_read_guard(
        self,
        *,
        extra_paths: Optional[Sequence[str]] = None,
        worktree: Optional[Path] = None,
        dry_run: bool = False,
    ) -> Any:
        pats = list(self.cfg.get("sealed_paths") or [])
        if extra_paths:
            pats.extend(str(p) for p in extra_paths)
        extra_bases = [Path(worktree)] if worktree is not None else []
        return windows_deny_read_guard(
            self.root,
            pats,
            principal=self.principal,
            extra_bases=extra_bases,
            dry_run=dry_run,
        )

    def build_env(
        self,
        base_env: Optional[Dict[str, str]] = None,
        *,
        worktree: Optional[Path] = None,
        run_dir: Optional[Path] = None,
    ) -> Dict[str, str]:
        return build_windows_sandbox_env(
            self.root,
            self.cfg,
            base_env=base_env,
            worktree=worktree,
            run_dir=run_dir,
            backend=self.backend,
        )

    def build_command(
        self,
        cmd: Sequence[str],
        *,
        worktree: Optional[Path] = None,
        run_dir: Optional[Path] = None,
    ) -> List[str]:
        if self.backend == "wsl-bwrap":
            return build_wsl_bwrap_command(
                self.root,
                self.cfg,
                cmd,
                worktree=worktree,
                run_dir=run_dir,
                distro=self.wsl_distro,
            )
        if self.backend == "container":
            return build_container_sandbox_command(
                self.root,
                self.cfg,
                cmd,
                runtime=self.container_runtime,
                image=self.container_image,
                worktree=worktree,
                run_dir=run_dir,
            )
        return [str(c) for c in cmd]

    def run(
        self,
        cmd: Sequence[str],
        *,
        cwd: Optional[Path] = None,
        env: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
        worktree: Optional[Path] = None,
        run_dir: Optional[Path] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Execute `cmd` under the active Windows isolation backend with Win32 Job Object containment."""
        eff_cmd = self.build_command(cmd, worktree=worktree, run_dir=run_dir)
        eff_env = self.build_env(env, worktree=worktree, run_dir=run_dir)
        eff_cwd = str(Path(cwd).resolve() if cwd is not None else (Path(worktree).resolve() if worktree is not None else self.root))

        if dry_run:
            with self.deny_read_guard(worktree=worktree, dry_run=True) as gstate:
                return {
                    "ok": True,
                    "dry_run": True,
                    "backend": self.backend,
                    "command": eff_cmd,
                    "cwd": eff_cwd,
                    "guard": dict(gstate),
                    "returncode": 0,
                    "stdout": "",
                    "stderr": "",
                }

        use_acl_guard = self.backend == "windows-acl"
        guard_ctx = (
            self.deny_read_guard(worktree=worktree, dry_run=False)
            if use_acl_guard
            else contextlib.nullcontext({"ok": True, "active": False, "guarded_paths": [], "restored": True})
        )
        with guard_ctx as gstate:
            with winjob.JobObject(kill_on_close=True) as job:
                proc = subprocess.Popen(
                    eff_cmd,
                    cwd=eff_cwd,
                    env=eff_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    **_win_subprocess_flags(),
                )
                if job.active:
                    job.assign_pid(proc.pid)
                try:
                    out_b, err_b = proc.communicate(timeout=timeout)
                except subprocess.TimeoutExpired:
                    job.terminate(exit_code=124)
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    out_b, err_b = proc.communicate()
                    return {
                        "ok": False,
                        "timed_out": True,
                        "backend": self.backend,
                        "command": eff_cmd,
                        "guard": dict(gstate),
                        "returncode": 124,
                        "stdout": (out_b or b"").decode("utf-8", errors="replace"),
                        "stderr": (err_b or b"").decode("utf-8", errors="replace"),
                    }
        return {
            "ok": proc.returncode == 0,
            "timed_out": False,
            "backend": self.backend,
            "command": eff_cmd,
            "guard": dict(gstate),
            "returncode": int(proc.returncode),
            "stdout": (out_b or b"").decode("utf-8", errors="replace"),
            "stderr": (err_b or b"").decode("utf-8", errors="replace"),
        }

    def describe(self) -> Dict[str, Any]:
        return {
            "platform": platform_label(),
            "requested_backend": self.requested_backend,
            "backend": self.backend,
            "icacls_available": has_icacls(),
            "restricted_token_supported": probe_windows_restricted_token(),
            "wsl_binary_found": bool(shutil.which("wsl.exe") or shutil.which("wsl")) if os.name == "nt" else False,
            "container_runtime_available": bool(shutil.which("docker") or shutil.which("podman")),
            "sealed_targets_count": len(self.sealed_targets()),
        }


def resolve_sandbox_provider(
    root: Path,
    mode: str = "auto",
    *,
    cfg: Optional[Dict[str, Any]] = None,
    plugin_name: Optional[str] = None,
    wsl_distro: Optional[str] = None,
    probe_live: bool = True,
    entry_points_override: Optional[Dict[str, Sequence[Any]]] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Unified `--sandbox` provider resolver supporting built-in OS/container/Modal backends and allowlisted plugins.

    Modes: `"auto"`, `"native"`, `"wsl-bwrap"`, `"container"`, `"modal"`, `"none"`,
    `"windows-acl"`, `"seatbelt"`, `"bwrap"`, or `"plugin:<name>"` / allowlisted `nnharness.sandbox_providers` name.
    Checks allowlisted `nnharness.sandbox_providers` via `nnharness.plugins.load_plugin()` fail-closed.
    """
    root_p = Path(root).resolve()
    cfg_eff = cfg if isinstance(cfg, dict) else _read_json(root_p / ".claude" / "nn-training.json")
    sandbox_cfg_raw = cfg_eff.get("sandbox")
    sandbox_cfg: Dict[str, Any] = sandbox_cfg_raw if isinstance(sandbox_cfg_raw, dict) else {}
    plat = platform_label()
    req_mode = str(mode or "auto").strip().lower()

    allowed_plugins = plugins.list_allowed_plugins_for_group(root_p, "nnharness.sandbox_providers")
    allowed_names = [str(p["name"]) for p in allowed_plugins]
    allowed_set = set(allowed_names)

    def _load_sandbox_plugin(target_name: str) -> Dict[str, Any]:
        try:
            obj = plugins.load_plugin(
                root_p,
                "nnharness.sandbox_providers",
                target_name,
                entry_points_override=entry_points_override,
                search_paths=search_paths,
            )
            return {
                "ok": True,
                "mode": req_mode,
                "provider": target_name,
                "backend": f"plugin:{target_name}",
                "source": "plugin",
                "plugin_group": "nnharness.sandbox_providers",
                "plugin_object": obj,
                "sandbox": obj,
                "platform": plat,
                "deny_read_supported": True,
                "protection_level_capable": 3,
                "available_plugins": allowed_names,
                "warnings": [],
                "error": None,
            }
        except plugins.PluginSecurityError as exc:
            return {
                "ok": False,
                "mode": req_mode,
                "provider": target_name,
                "backend": None,
                "source": "plugin",
                "plugin_group": "nnharness.sandbox_providers",
                "plugin_object": None,
                "sandbox": None,
                "platform": plat,
                "deny_read_supported": False,
                "protection_level_capable": 2,
                "available_plugins": allowed_names,
                "warnings": [],
                "error": str(exc),
            }

    # 1. Explicit plugin request (`plugin_name=...`, `mode="plugin:<name>"`, or configured `sandbox.provider`)
    if plugin_name is not None and str(plugin_name).strip():
        return _load_sandbox_plugin(str(plugin_name).strip())
    if req_mode.startswith("plugin:"):
        pname = req_mode.split(":", 1)[1].strip()
        return _load_sandbox_plugin(pname)
    if req_mode in allowed_set:
        return _load_sandbox_plugin(req_mode)
    if req_mode == "auto":
        cfg_prov = str(sandbox_cfg.get("provider") or "").strip()
        if cfg_prov and cfg_prov in allowed_set:
            return _load_sandbox_plugin(cfg_prov)

    # 2. Explicit no-sandbox mode
    if req_mode in ("none", "off"):
        return {
            "ok": True,
            "mode": req_mode,
            "provider": "none",
            "backend": "none",
            "source": "builtin",
            "plugin_group": None,
            "plugin_object": None,
            "sandbox": None,
            "platform": plat,
            "deny_read_supported": False,
            "protection_level_capable": 2,
            "available_plugins": allowed_names,
            "warnings": ["OS sandbox disabled (Protection Level capped at 2)."],
            "error": None,
        }

    # 3. Helper builders for built-in providers
    docker_exe = shutil.which("docker")
    podman_exe = shutil.which("podman")
    container_rt = "docker" if docker_exe else ("podman" if podman_exe else None)
    eff_distro = wsl_distro or sandbox_cfg.get("wsl_distro")
    has_airgap = (root_p / ".claude" / "sandbox" / "Dockerfile.verifier").is_file()

    def _result_builtin(
        *,
        ok: bool,
        provider: str,
        backend: Optional[str],
        sandbox_obj: Any = None,
        deny_read: bool = False,
        level_cap: int = 2,
        warnings: Optional[List[str]] = None,
        error: Optional[str] = None,
    ) -> Dict[str, Any]:
        return {
            "ok": ok,
            "mode": req_mode,
            "provider": provider,
            "backend": backend,
            "source": "builtin",
            "plugin_group": None,
            "plugin_object": None,
            "sandbox": sandbox_obj,
            "platform": plat,
            "deny_read_supported": deny_read,
            "protection_level_capable": level_cap,
            "available_plugins": allowed_names,
            "warnings": list(warnings or []),
            "error": error,
        }

    def _try_wsl_bwrap() -> Dict[str, Any]:
        if os.name == "nt":
            has_wsl = bool(shutil.which("wsl.exe") or shutil.which("wsl"))
            ok_wsl = has_wsl and (probe_wsl_bwrap(eff_distro) if probe_live else True)
            if ok_wsl:
                sb = WindowsAclSandbox(root_p, cfg_eff, backend="wsl-bwrap", wsl_distro=eff_distro)
                return _result_builtin(
                    ok=True,
                    provider="wsl-bwrap",
                    backend="wsl-bwrap",
                    sandbox_obj=sb,
                    deny_read=True,
                    level_cap=3,
                )
            return _result_builtin(
                ok=False,
                provider="wsl-bwrap",
                backend=None,
                error="WSL2 + bwrap not available on this Windows host (install WSL2 + bubblewrap or use --sandbox native/container).",
            )
        if is_wsl():
            ok_bw = probe_bwrap() if probe_live else bool(shutil.which("bwrap"))
            if ok_bw:
                return _result_builtin(ok=True, provider="bwrap", backend="bwrap", deny_read=True, level_cap=3)
            return _result_builtin(ok=False, provider="wsl-bwrap", backend=None, error="bwrap unavailable inside WSL2.")
        return _result_builtin(
            ok=False,
            provider="wsl-bwrap",
            backend=None,
            error=f"wsl-bwrap mode is only supported on Windows/WSL2 (current platform: {plat}).",
        )

    def _try_container() -> Dict[str, Any]:
        if container_rt is None:
            return _result_builtin(
                ok=False,
                provider="container",
                backend=None,
                error="Neither docker nor podman found in PATH.",
            )
        sb = WindowsAclSandbox(root_p, cfg_eff, backend="container", container_runtime=container_rt) if os.name == "nt" else None
        return _result_builtin(
            ok=True,
            provider="container",
            backend=container_rt,
            sandbox_obj=sb,
            deny_read=True,
            level_cap=4 if has_airgap else 3,
        )

    def _try_modal() -> Dict[str, Any]:
        # Prefer an allowlisted `nnharness.sandbox_providers` plugin named "modal" when configured
        if "modal" in allowed_set:
            return _load_sandbox_plugin("modal")
        modal_cli = shutil.which("modal")
        modal_env = bool(os.environ.get("MODAL_TOKEN_ID") and os.environ.get("MODAL_TOKEN_SECRET"))
        modal_cfg = isinstance(sandbox_cfg.get("modal"), dict) and bool(sandbox_cfg.get("modal"))
        if modal_cli or modal_env or modal_cfg:
            return _result_builtin(
                ok=True,
                provider="modal",
                backend="modal",
                deny_read=True,
                level_cap=4,
            )
        return _result_builtin(
            ok=False,
            provider="modal",
            backend=None,
            error=(
                "Modal sandbox provider unavailable: install `modal` CLI / configure MODAL_TOKEN_ID+MODAL_TOKEN_SECRET "
                "or allowlist a `nnharness.sandbox_providers` plugin named 'modal' in .claude/nn-training.json."
            ),
        )

    def _try_native() -> Dict[str, Any]:
        if os.name == "nt":
            if has_icacls():
                sb = WindowsAclSandbox(root_p, cfg_eff, backend="windows-acl")
                return _result_builtin(
                    ok=True,
                    provider="windows-acl",
                    backend="windows-acl",
                    sandbox_obj=sb,
                    deny_read=True,
                    level_cap=2,
                    warnings=[
                        "windows-acl is best-effort Level 2 only (same-SID processes retain owner WRITE_DAC); "
                        "use --sandbox container or --sandbox wsl-bwrap for kernel-enforced Level 3 isolation."
                    ],
                )
            return _result_builtin(
                ok=False,
                provider="windows-acl",
                backend=None,
                error="Windows `icacls` not found in PATH for native ACL deny-read isolation.",
            )
        if platform.system().lower() == "darwin":
            if has_seatbelt():
                return _result_builtin(ok=True, provider="seatbelt", backend="seatbelt", deny_read=True, level_cap=3)
            return _result_builtin(ok=False, provider="seatbelt", backend=None, error="macOS `sandbox-exec` not found in PATH.")
        ok_bw = probe_bwrap() if probe_live else bool(shutil.which("bwrap"))
        if ok_bw:
            return _result_builtin(ok=True, provider="bwrap", backend="bwrap", deny_read=True, level_cap=3)
        return _result_builtin(ok=False, provider="bwrap", backend=None, error="`bwrap` not available or blocked by kernel/AppArmor userns.")

    if req_mode == "wsl-bwrap":
        return _try_wsl_bwrap()
    if req_mode == "container":
        return _try_container()
    if req_mode == "modal":
        return _try_modal()
    if req_mode in ("native", "windows-acl", "seatbelt", "bwrap"):
        return _try_native()
    if req_mode == "auto":
        if os.name == "nt":
            if str(sandbox_cfg.get("mode") or "").lower() == "container":
                c_res = _try_container()
                if c_res["ok"]:
                    return c_res
            if probe_live and probe_wsl_bwrap(eff_distro):
                w_res = _try_wsl_bwrap()
                if w_res["ok"]:
                    return w_res
            n_res = _try_native()
            if n_res["ok"]:
                return n_res
            c_res = _try_container()
            if c_res["ok"]:
                return c_res
            return _result_builtin(
                ok=False,
                provider="none",
                backend=None,
                error="No supported sandbox backend found on Windows (checked WSL2 bwrap, icacls, docker/podman).",
            )
        n_res = _try_native()
        if n_res["ok"]:
            return n_res
        c_res = _try_container()
        if c_res["ok"]:
            return c_res
        return _result_builtin(
            ok=False,
            provider="none",
            backend=None,
            error=f"No supported sandbox backend found on {plat}.",
        )

    return _result_builtin(
        ok=False,
        provider=req_mode,
        backend=None,
        error=(
            f"Unsupported sandbox mode {mode!r}; expected one of auto|native|wsl-bwrap|container|modal|none "
            "or an allowlisted `nnharness.sandbox_providers` plugin name."
        ),
    )
