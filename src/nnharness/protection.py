"""Protection Level 1-4 detection, platform capability matrix, and sandbox profile generation.

Levels (aligned with NEXT.md 3.5 / ROADMAP.md 6.2):
  Level 0: Guard not registered.
  Level 1: PreToolUse guard hook active (text-level interception).
  Level 2: Level 1 + PostToolUse tripwire + hash-chained integrity record + frozen evaluator.
  Level 3: Level 2 + OS/container confinement (Claude sandbox denyRead/denyWrite, bwrap, or Docker/Podman).
  Level 4: Level 3 + external/out-of-reach verifier & sealed labels (Harbor-style separate container/remote).
"""
from __future__ import annotations

import functools
import json
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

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

    sb = settings_claude.get("sandbox") if isinstance(settings_claude.get("sandbox"), dict) else {}
    sb_enabled = bool(sb.get("enabled"))
    has_airgap_profile = (root / ".claude" / "sandbox" / "Dockerfile.verifier").is_file()
    has_bwrap_bin = bool(shutil.which("bwrap")) if os.name != "nt" else False
    has_bwrap = probe_bwrap() if has_bwrap_bin else False
    has_sb_exec = has_seatbelt()
    has_docker = bool(shutil.which("docker") or shutil.which("podman"))

    # Level 3 requires actual sandbox enforcement for the current platform
    sandbox_cfg = cfg.get("sandbox") if isinstance(cfg.get("sandbox"), dict) else {}
    native_sandbox_effective = (sb_enabled and (os.name != "nt")) or (
        sandbox_cfg.get("mode") == "seatbelt" and has_sb_exec
    )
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
    if has_bwrap_bin and not has_bwrap:
        caveats.append("bwrap binary is installed but failed live sandbox probe (e.g. AppArmor userns restriction)")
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
            "bwrap_binary_found": has_bwrap_bin,
            "bwrap_available": has_bwrap,
            "seatbelt_available": has_sb_exec,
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
        ".claude/settings.local.json",
        ".claude/nn-training.json",
        ".claude/nnharness/**",
        ".claude/state/integrity.jsonl",
        ".claude/state/frozen-hashes.json",
        ".claude/state/tamper.json",
        ".claude/state/allowed_signers",
        ".claude/state/grader-vaccine.json",
        ".claude/state/final-eval/**",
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
        elif s.startswith("/tmp/") or s == "/tmp":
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
    if s.startswith("/var/") or s == "/var" or s.startswith("/tmp/") or s == "/tmp":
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
