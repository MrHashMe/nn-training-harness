#!/usr/bin/env python3
"""Install, upgrade or remove the nn-training harness in a project (stdlib only, Python 3.8+).

    python install.py --target /path/to/repo --dry-run      # show what would change
    python install.py --target /path/to/repo                # install / upgrade for Claude Code
    python install.py --target /path/to/repo --agents all   # also Codex and Cursor
    python install.py --target /path/to/repo --uninstall    # remove what an install wrote

Options:
    --agents LIST       claude, codex, cursor (comma separated) or all. Default: what the last install
                        chose, else claude. The kit's files always live in .claude/; a port adds only the
                        agent's own hook, agent and instruction files.
    --python-cmd CMD    interpreter written into every command the kit installs (default: the one the last
                        install recorded or wrote into its guard hook, else python3; python on native Windows).
                        It is run once to check it.
    --statusline        also set the Claude Code status line (training progress under the prompt)
    --mcp               register the strictly read-only local nn-training stdio MCP server (off by default)
    --runs-dir DIR      run directory to configure on first install (default: runs)
    --worktrees         also register the guard for Claude Code sessions in the repository's other checkouts
                        (the main checkout and the worktrees git has registered), which otherwise run without
                        it: one hook entry in each one's .claude/settings.local.json that runs this target's
                        guard. Run it again after you add a worktree; --uninstall takes the entries out.

Writes only inside the target project, except with --worktrees (those entries, and one line in the repository's
.git/info/exclude where git does not ignore that file yet). Your own settings are merged key by key, the
instruction file gets one marked block, and every file that changes is first copied to
.claude/backups/nn-training-<timestamp>/ and then replaced whole (written beside it, then given its name).
A kit file that was edited after install is replaced too, and named in the report with its backup.
A settings file of yours that is not valid JSON, or whose hooks are not in the form its agent documents, stops the
installer before anything is changed. Removal takes the hook entries out before the scripts they run.
Restart the agent afterwards so the hooks load.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple

KIT = Path(__file__).resolve().parent
if (KIT / "src" / "nnharness").is_dir() and str(KIT / "src") not in sys.path:
    sys.path.insert(0, str(KIT / "src"))
from nnharness.protection import (  # noqa: E402
    claude_sandbox_settings,
    detect_protection_level,
    generate_airgap_files,
    protection_banner,
)
from nnharness.version import VERSION, kit_commit  # noqa: E402

BEGIN = "<!-- nn-training-harness:begin -->"
END = "<!-- nn-training-harness:end -->"
MCP_TOML_BEGIN = "# nn-training-harness:mcp:begin"
MCP_TOML_END = "# nn-training-harness:mcp:end"
LOCAL_MCP_KEY = "nn-training"
AGY_HOOK_NAME = "nn-training-harness"
GITIGNORE_MARK = "# nn-training harness"
COPY_TREES = [".claude/skills/nn-training", ".claude/agents", ".claude/hooks"]
MANIFEST = ".claude/nn-training.manifest.json"
AGENTS = ("claude", "codex", "cursor", "gemini", "agy")
OPTIONAL_AGENTS = ()
KNOWN_AGENTS = AGENTS
KIT_HOOKS = ("nn_guard.py", "nn_session_status.py", "nn_posttool.py")
LOCAL = ".claude/settings.local.json"
POINTER =("The files of this skill live in `.claude/skills/nn-training/`. Read "
           "`.claude/skills/nn-training/SKILL.md` now and follow it; the `references/` and `scripts/` paths it "
           "names are relative to that folder.\n")
THIN_SKILL_MD = """---
name: nn-training
description: Operating procedure and tools for training, fine-tuning, hyperparameter tuning, monitoring, diagnosing, scoring, exporting, and evaluating neural networks in this repository. Use whenever launching, watching, stopping, resuming, scoring, verifying, or comparing runs, designing experiments, auditing splits, checking learning curves, or running final evaluation.
---

# nn-training — Thin Wheel-Backed Mode (`nn` CLI)

This repository uses `nn-training-harness` in **thin mode** (wheel-backed via `.claude/nnharness_thin_pin.json`).
Hooks live in `.claude/hooks/` (`nn_guard.py`, `nn_posttool.py`, `nn_readonly.py`, `nn_session_status.py`); run all harness commands with the installed `nn` CLI:

| Need | Command |
|---|---|
| Self-check & diagnostics | `nn selftest` · `nn doctor` |
| Live experiment status | `nn status --brief` (drop `--brief` for JSON) |
| Freeze evaluator & kit hashes | `nn freeze --note "protocol v1"` |
| Launch & watch runs | `nn launch --name <n> -- <cmd...>` · `nn watch <run\\|all>` |
| Independent frozen scoring | `nn score <run> --isolate` |
| Compare & verify provenance | `nn compare --a <base> --b <cand> --claim` · `nn verify` |
| Security & OSPO/checkpoint audits | `nn audit-stack` · `nn audit-ckpt audit <file>` |
| Full command catalog | `nn help --all` |

Do not edit frozen evaluators, sealed test data, or `.claude/` guardrails without explicit human approval.
"""
ISOLATED_HOOKS = ("nn_guard.py", "nn_posttool.py")


def _is_reparse_or_symlink(path: Path) -> bool:
    """Return True if `path` is a POSIX symlink or Windows reparse point (junction/symlink)."""
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _path_within(base_real: Path, cand_real: Path) -> bool:
    """Return True iff `cand_real` is equal to or strictly inside `base_real`."""
    try:
        cand_real.relative_to(base_real)
        return True
    except ValueError:
        return False


def _safe_target_path(target_real: Path, rel: str) -> Optional[Path]:
    """Validate a manifest-relative path strictly inside `target_real`, rejecting traversal,
    absolute paths, NUL bytes, symlinks, and Windows reparse points/junctions."""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        return None
    norm = rel.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm) or Path(rel).is_absolute():
        return None
    parts = norm.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    cur = target_real
    for part in parts:
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            return None
    try:
        resolved = Path(os.path.realpath(cur))
    except OSError:
        return None
    if not _path_within(target_real, resolved) or resolved == target_real:
        return None
    return cur


def _check_write_containment(base_real: Path, path: Path) -> Path:
    """Verify `path` and every existing ancestor stay inside `base_real` (blocks symlink/junction escapes)."""
    base_real = Path(os.path.realpath(base_real))
    parent_real = Path(os.path.realpath(path.parent))
    if not _path_within(base_real, parent_real):
        raise ValueError(f"refusing parent directory outside target {base_real}: {path}")
    real = Path(os.path.realpath(path))
    if not _path_within(base_real, real):
        raise ValueError(f"refusing symlink/junction target escaping {base_real}: {path} -> {real}")
    try:
        rel_parts = path.relative_to(base_real).parts
    except ValueError:
        try:
            rel_parts = Path(os.path.abspath(str(path))).relative_to(base_real).parts
        except ValueError:
            rel_parts = real.relative_to(base_real).parts
    if any(p == ".." for p in rel_parts):
        raise ValueError(f"refusing path traversal outside target {base_real}: {path}")
    # Check every ancestor directory for symlink/junction escapes outside base_real
    cur = base_real
    for part in rel_parts[:-1]:
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            anc_real = Path(os.path.realpath(cur))
            if not _path_within(base_real, anc_real):
                raise ValueError(f"refusing symlink/junction directory escaping target {base_real}: {cur}")
    return real


def detect_agents(target: Path) -> Tuple[List[str], List[str]]:
    """Auto-detect installed agent CLIs and existing agent config folders in `target`."""
    detected: List[str] = []
    reasons: List[str] = []
    checks = (
        ("claude", ("claude",), (target / ".claude" / "settings.json", target / "CLAUDE.md")),
        ("codex", ("codex",), (target / ".codex",)),
        ("cursor", ("cursor", "cursor-agent"), (target / ".cursor",)),
        ("gemini", ("gemini",), (target / ".gemini", target / "GEMINI.md")),
        ("agy", ("agy",), (target / ".agents",)),
    )
    for name, bins, markers in checks:
        found_bin = next((b for b in bins if shutil.which(b)), None)
        found_dir = next((m.relative_to(target).as_posix() for m in markers if m.exists()), None)
        if found_bin or found_dir:
            detected.append(name)
            via = [x for x in (f"CLI `{found_bin}`" if found_bin else None,
                               f"project `{found_dir}`" if found_dir else None) if x]
            reasons.append(f"{name} ({', '.join(via)})")
    if not detected:
        return ["claude"], ["claude (default fallback; no agent CLI or config dir detected)"]
    return detected, reasons


def _resolve_auto_sandbox() -> Tuple[str, str]:
    """Select the strongest available OS sandbox for `--sandbox auto` without assuming Docker is present."""
    has_container = bool(shutil.which("docker") or shutil.which("podman"))
    if os.name == "nt":
        if has_container:
            return "container", "Docker/Podman detected on Windows; configuring container air-gap verifier"
        return "winjob", (
            "no docker/podman found on PATH; falling back to Win32 Job Object containment (Protection Level 2). "
            "Install Docker/Podman or run inside WSL2 + bubblewrap for Level 3/4 OS isolation"
        )
    if sys.platform == "darwin" and shutil.which("sandbox-exec"):
        return "native", "macOS Seatbelt (sandbox-exec) detected; configuring native sandbox"
    if shutil.which("bwrap"):
        return "native", "Linux bubblewrap (bwrap) detected; configuring native sandbox"
    if has_container:
        return "container", "no bwrap found; Docker/Podman detected, configuring container air-gap verifier"
    return "none", (
        "no bwrap, sandbox-exec, docker, or podman found on PATH; running without OS sandbox (Protection Level 2). "
        "Install bubblewrap (bwrap) or Docker/Podman for Level 3/4 isolation"
    )


def sha(data: bytes) -> str:
    """Hash with line endings normalised, so a CRLF checkout of an untouched file still counts as untouched."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def exe_text(py: str) -> str:
    """The interpreter as written into a command: forward slashes, quoted when it has spaces."""
    exe = py.replace("\\", "/")
    return '"' + exe.replace('"', '\\"') + '"' if any(ch in exe for ch in ' "\'') else exe


def with_interpreter(command: str, py: str, *, isolated: bool = False) -> str:
    """Swap the leading 'python3 ' of a hook command for the chosen interpreter (optionally with `-I -S`)."""
    if not command.startswith("python3 "):
        return command
    iso = " -I -S" if isolated else ""
    if py == "python3" and not isolated:
        return command
    return exe_text(py) + iso + command[len("python3"):]


def localize(text: str, py: str) -> str:
    """Kit files are written for `python3`; put the chosen interpreter into every command they show or run."""
    if py == "python3":
        return text
    exe = exe_text(py)

    def swap(m):  # in a YAML value in single quotes (the agent files' hook command) an apostrophe is written twice
        line = text[text.rfind("\n", 0, m.start()) + 1:m.start()]
        return exe.replace("'", "''") if re.match(r"\s*[\w-]+: '", line) else exe
    return re.sub(r"(?<![\w./-])python3(?= )", swap, text)


def legacy_python(target: Path):
    """The interpreter in the guard hook of an install that kept no other record of it (the 23 October version)."""
    for groups in (load_json(target / ".claude/settings.json").get("hooks") or {}).values():
        for g in groups if isinstance(groups, list) else []:
            for h in (g.get("hooks") or []) if isinstance(g, dict) else []:
                m = re.match(r'\s*("[^"]+"|\S+)\s.*nn_guard\.py', str(h.get("command", "")) if isinstance(h, dict) else "")
                if m and m.group(1).strip('"') not in ("python", "python3"):
                    return m.group(1).strip('"')
    return None


def check_python(py: str):
    try:
        r = subprocess.run([py, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                           capture_output=True, text=True, timeout=60)
        ver = tuple(int(x) for x in r.stdout.strip().split(".")) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        ver = None
    if not ver or ver < (3, 8):
        sys.exit(f"install: the interpreter '{py}' does not run or is older than Python 3.8 (on Windows `python3` is "
                 f"often a Microsoft Store stub, and on a Mac without Apple's Command Line Tools it only offers to "
                 f"install them). Pass a working one with --python-cmd; nothing was changed.")


def check_thin_nnharness(py: str) -> str:
    """Verify `nnharness` is importable in `py` before performing a `--mode thin` install."""
    try:
        r = subprocess.run(
            [py, "-c", "import nnharness; print(nnharness.__version__)"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        sys.exit(
            f"install: --mode thin could not verify `nnharness` in interpreter '{py}' ({exc}). "
            "Install `nnharness` into that environment (e.g. `pip install nnharness`) or use `--mode vendored`; "
            "nothing was changed."
        )
    if r.returncode != 0 or not r.stdout.strip():
        err = (r.stderr or r.stdout or "").strip()[:200]
        sys.exit(
            f"install: --mode thin requires `nnharness` to be installed in interpreter '{py}', "
            f"but `import nnharness` failed ({err or f'exit {r.returncode}'}). "
            "Install `nnharness` into that Python environment (`pip install nnharness`) or use `--mode vendored`; "
            "nothing was changed."
        )
    return r.stdout.strip().splitlines()[-1].strip()


class Plan:
    def __init__(self, target: Path, dry: bool, old_manifest: dict):
        self.target, self.dry = target, dry
        self.target_real = Path(os.path.realpath(target))
        stamp, n = f"nn-training-{time.strftime('%Y%m%d-%H%M%S')}", 1
        self.backup_dir = target / ".claude" / "backups" / stamp
        while self.backup_dir.exists():
            # a second install within the second gets a folder of its own (was until 3 December 2026: the same
            # folder, where its copy of a file went over the first install's copy of it)
            n += 1
            self.backup_dir = target / ".claude" / "backups" / f"{stamp}-{n}"
        self.log = []
        self.backed_up = 0
        self.old_files = old_manifest.get("files") or {}
        legacy = KIT / "install-legacy.json"  # hashes of the files earlier kit versions installed
        self.legacy = json.loads(legacy.read_text(encoding="utf-8")) if legacy.exists() else {}
        self.files = {}      # what this install owns: relative path -> hash of what it wrote
        self.replaced = []   # kit files that were not as any install left them

    def rel(self, path: Path, *, allow_outside: bool = False) -> str:
        """The path below the target. Outside paths are refused unless `allow_outside=True` (--worktrees)."""
        if not allow_outside:
            _check_write_containment(self.target_real, path)
            rel_p = path.relative_to(self.target)
            if any(p == ".." for p in rel_p.parts):
                raise ValueError(f"refusing path traversal outside target {self.target}: {path}")
            return rel_p.as_posix()
        try:
            rel_p = path.relative_to(self.target)
            if not any(p == ".." for p in rel_p.parts):
                return rel_p.as_posix()
        except ValueError:
            pass
        return "worktree-backups/" + re.sub(r"[^\w.-]+", "_", path.as_posix()).strip("_")

    def note(self, kind, path, detail=""):
        if isinstance(path, Path):  # a file elsewhere is shown by its full path
            path = os.path.relpath(path, self.target) if self.target in (path, *path.parents) else str(path)
        self.log.append((kind, path, detail))

    def backup(self, path: Path, *, allow_outside: bool = False):
        if self.dry or not path.exists():
            return
        _check_write_containment(self.target_real, self.backup_dir)
        dest = self.backup_dir / self.rel(path, allow_outside=allow_outside)
        _check_write_containment(self.target_real, dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
        self.backed_up += 1

    def put(self, path: Path, data, kind="update", owned=False, *, allow_outside: bool = False):
        """Write one file (bytes, or text that keeps the file's CRLF if it has any). `owned` marks a file that is
        the kit's alone: it goes into the manifest, and a copy that no install wrote is reported when replaced."""
        if not allow_outside:
            _check_write_containment(self.target_real, path)
        old = path.read_bytes() if path.exists() else None
        if isinstance(data, str):
            data = data.replace("\r\n", "\n")
            data = (data.replace("\n", "\r\n") if old and b"\r\n" in old else data).encode("utf-8")
        rel = self.rel(path, allow_outside=allow_outside)
        if owned:
            self.files[rel] = sha(data)
        if old is not None and sha(old) == sha(data):
            self.note("same", path)
            return
        if old is None:
            kind = "create"
        elif owned:
            known = sha(old) in [self.old_files.get(rel)] + self.legacy.get(rel, [])
            kind = "upgrade" if known else "replace"
            if not known:
                self.replaced.append(rel)
        self.note(kind, path, "was edited after install, or is not from this kit; your copy is in the backup"
                  if kind == "replace" else "")
        if self.dry:
            return
        self.backup(path, allow_outside=allow_outside)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.write(path, data, base=None if allow_outside else self.target_real)

    @staticmethod
    def write(path: Path, data: bytes, *, base: Optional[Path] = None):
        """The file's new content whole or not at all: it is written to a file beside it, which then takes its name.
        An install that is cut off in the middle of a file (a full disk, the process ended, the power gone) leaves
        that file as it was. (Was until 3 December 2026: written in place, where a write that was cut off left a
        part of the file or an empty one, and an empty hook file lets every call pass.) A link stays a link, and a
        file keeps its mode, its owner and its group.
        Written in place as before, because taking the name would change more than the content: a file that may
        not be written (the error is the caller's, as it was), a file with a second name (a hard link, whose other
        name would keep the old content), and a file whose mode, owner or group this user cannot give a new one.
        shortcut: in place as well where no file can be made beside it, where its name cannot be taken within a
        second (on Windows: another program has the file open) and where it cannot be taken at all (a file that is
        a mount of its own in a container). Upgrade when an install has to hold there too: then stop instead, and
        name the file and the program to close.
        shortcut: on Windows an access list of the file's own, one that is set on the file and not passed down by
        its folder, is not kept: the new file has its folder's. Upgrade with ReplaceFileW when a project keeps such
        lists on the kit's files. Elsewhere the same holds for what a file has beyond its mode, owner and group
        (extended attributes, an access list, a security label): the new file has what a new file gets in that
        folder. Upgrade with a copy of them when a project keeps such on the kit's files.
        shortcut: an install that is killed outright before the file beside it has taken the old file's place
        leaves that one, `.<name>.<process id>.tmp`, with the old file whole, and nothing clears it. Upgrade when
        such files are seen: the next install clears those whose process is gone."""
        real = _check_write_containment(base, path) if base is not None else Path(os.path.realpath(path))
        try:
            old = os.stat(real)
        except OSError:
            old = None
        if old is not None and (not os.access(real, os.W_OK) or old.st_nlink > 1):
            real.write_bytes(data)
            return
        tmp = real.with_name(f".{real.name}.{os.getpid()}.tmp")
        try:
            f = open(tmp, "wb")
        except OSError:
            f = None
        if f is not None:
            try:
                with f:
                    f.write(data)
                    f.flush()
                    with contextlib.suppress(OSError):  # a file system without it
                        os.fsync(f.fileno())
                tries = 10
                if os.name != "nt" and old is not None:
                    try:
                        shutil.copymode(real, tmp)
                        new = os.stat(tmp)
                        if (new.st_uid, new.st_gid) != (old.st_uid, old.st_gid):
                            os.chown(tmp, old.st_uid, old.st_gid)
                    except OSError:
                        tries = 0  # not this user's to give: in place, which keeps them
                for _ in range(tries):
                    try:
                        os.replace(tmp, real)
                        return
                    except PermissionError:
                        time.sleep(0.1)
                    except OSError:
                        break  # no matter of waiting: a file that is a mount of its own (EBUSY)
            finally:
                with contextlib.suppress(OSError):  # gone where it took the file's name
                    tmp.unlink()
        real.write_bytes(data)

    def remove(self, path: Path, detail="", *, allow_outside: bool = False):
        if not allow_outside:
            _check_write_containment(self.target_real, path)
        self.note("remove", path, detail)
        if not self.dry:
            self.backup(path, allow_outside=allow_outside)
            path.unlink()


def load_json(path: Path):
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except ValueError as e:
        sys.exit(f"install: {path} is not valid JSON ({e}); fix it first, nothing was changed.")
    if not isinstance(data, dict):
        sys.exit(f"install: {path} does not hold a JSON object; fix it first, nothing was changed.")
    return data


@contextlib.contextmanager
def shape_of(path: Path):
    """Around a merge of the kit's entries into a file of the user's: one whose hooks or rules are not in the form
    its agent documents stops the installer, because the entries cannot be put into it."""
    try:
        yield
    except (AttributeError, TypeError):
        sys.exit(f"install: the hooks or permission rules in {path} are not in the form its agent documents, so the "
                 "kit's entries cannot be merged into it; fix it first, nothing was changed.")


def dump(obj) -> str:
    return json.dumps(obj, indent=2) + "\n"


def fill_missing(dst: dict, src: dict):
    """Add keys from src that dst lacks (recursively); never overwrite user values."""
    for k, v in src.items():
        if k not in dst:
            dst[k] = v
        elif isinstance(dst[k], dict) and isinstance(v, dict):
            fill_missing(dst[k], v)
    return dst


def swap_kit_hook(groups, script: str, new_group=None):
    """Hook groups (Claude Code and Codex share the shape) without the kit's entry for `script`, plus the fresh
    one. The user's own hooks stay, also when they share a group with the kit's, and so does whatever is not in
    that shape; a fresh entry cannot be added to an event that is no list. Returns (groups, old entries)."""
    if not isinstance(groups, list):
        if new_group:
            raise TypeError("the hooks of this event are not a list")
        return groups, []
    kept, old = [], []
    for g in groups:
        hs = g.get("hooks") if isinstance(g, dict) else None
        mine = [h for h in hs if script in json.dumps(h)] if isinstance(hs, list) else []
        old += mine
        rest = [h for h in hs if h not in mine] if mine else hs
        if rest or not mine:
            kept.append(dict(g, hooks=rest) if mine else g)
    return kept + ([new_group] if new_group else []), old


def merge_hooks(out: dict, frag_hooks: dict, notes: list):
    hooks = out.setdefault("hooks", {})
    for event, groups in frag_hooks.items():
        for g in groups:
            script = next(s for s in KIT_HOOKS if s in json.dumps(g))
            hooks[event], old = swap_kit_hook(hooks.get(event, []), script, g)
            if old and old != g["hooks"]:
                notes.append(f"{event} hook for {script} brought to the current form (the old entry is in the backup)")


def strip_hooks(out: dict, scripts=KIT_HOOKS):
    """Remove the kit's hook entries (uninstall). Hooks in a form of the user's own are left as they are."""
    hooks = out.get("hooks")
    for event in list(hooks) if isinstance(hooks, dict) else []:
        for script in scripts:
            hooks[event], _ = swap_kit_hook(hooks[event], script)
        if hooks[event] == []:
            del hooks[event]


def merge_settings(existing: dict, frag: dict, statusline: bool, py: str, *, isolated_hooks: bool = False):
    out = json.loads(json.dumps(existing))
    frag = json.loads(json.dumps(frag))
    notes = []
    perms = out.setdefault("permissions", {})
    for key in ("allow", "ask", "deny"):
        for rule in frag.get("permissions", {}).get(key, []):
            lst = perms.setdefault(key, [])
            # the read-only expctl commands are also allowed in the form the installed files show them
            for r in (rule, rule.replace("Bash(python3 ", f"Bash({exe_text(py)} ")):
                if r not in lst:
                    lst.append(r)
    for groups in frag.get("hooks", {}).values():
        for g in groups:
            for h in g.get("hooks", []):
                use_iso = isolated_hooks and any(s in str(h.get("command", "")) for s in ISOLATED_HOOKS)
                h["command"] = with_interpreter(h["command"], py, isolated=use_iso)
    merge_hooks(out, frag.get("hooks", {}), notes)
    sl = dict(frag["statusLine"], command=with_interpreter(frag["statusLine"]["command"], py))
    if "nn_statusline.py" in json.dumps(out.get("statusLine") or ""):
        out["statusLine"] = sl
    elif statusline and not out.get("statusLine"):
        out["statusLine"] = sl
    elif statusline:
        notes.append("statusLine already set by you; left unchanged (edit .claude/settings.json to switch).")
    return out, notes


def codex_hooks(py: str, *, isolated_hooks: bool = False) -> dict:
    """Codex runs a hook from the session's directory: the POSIX form asks git for the root (as its docs do);
    the Windows form is PowerShell-compatible (prefixing `& ` when the interpreter path contains spaces)."""
    unix, win = (py, "python") if os.name != "nt" else ("python3", py)
    win = exe_text(win).replace("/", "\\")  # cmd.exe reads a forward slash in the program path as a switch
    win_call = f"& {win}" if win.startswith('"') else win

    def h(script, extra, timeout):
        iso = " -I -S" if (isolated_hooks and script in ISOLATED_HOOKS) else ""
        return {"type": "command", "timeout": timeout,
                "command": f'{exe_text(unix)}{iso} "$(git rev-parse --show-toplevel)/.claude/hooks/{script}"{extra}',
                "commandWindows": f"{win_call}{iso} .claude\\hooks\\{script}{extra}"}
    return {"PreToolUse": [{"hooks": [h("nn_guard.py", " --agent codex", 20)]}],
            "PostToolUse": [{"hooks": [h("nn_posttool.py", "", 10)]}],
            "SessionStart": [{"hooks": [h("nn_session_status.py", "", 30)]}]}


def cursor_hooks(py: str, *, isolated_hooks: bool = False) -> dict:
    """Cursor runs project hooks from the project root. failClosed: a crashed or timed-out guard blocks."""
    iso = " -I -S" if isolated_hooks else ""
    g = {"command": f"{exe_text(py)}{iso} .claude/hooks/nn_guard.py --agent cursor", "timeout": 20, "failClosed": True}
    pt = {"command": f"{exe_text(py)}{iso} .claude/hooks/nn_posttool.py --agent cursor", "timeout": 10}
    return {"beforeShellExecution": [g], "beforeReadFile": [g], "preToolUse": [g],
            "afterFileEdit": [pt],
            "sessionStart": [{"command": f"{exe_text(py)} .claude/hooks/nn_session_status.py --agent cursor",
                              "timeout": 30}]}


def agy_hooks(py: str, *, isolated_hooks: bool = False) -> dict:
    """Canonical Antigravity (.agents/hooks.json) named hook object.
    Antigravity executes commands with cwd=.agents/ (so paths use ../.claude/hooks/), requires
    matcher='*' on PreToolUse/PostToolUse, and uses a flat handler array for SessionStart."""
    exe = exe_text(py)
    iso = " -I -S" if isolated_hooks else ""
    return {
        AGY_HOOK_NAME: {
            "PreToolUse": [{
                "matcher": "*",
                "hooks": [{"type": "command", "command": f"{exe}{iso} ../.claude/hooks/nn_guard.py --agent agy", "timeout": 20}],
            }],
            "PostToolUse": [{
                "matcher": "*",
                "hooks": [{"type": "command", "command": f"{exe}{iso} ../.claude/hooks/nn_posttool.py --agent agy", "timeout": 10}],
            }],
            "SessionStart": [
                {"type": "command", "command": f"{exe} ../.claude/hooks/nn_session_status.py --agent agy", "timeout": 30},
            ],
        }
    }


def merge_agy_hooks(existing: dict, fresh: dict) -> dict:
    out = json.loads(json.dumps(existing)) if isinstance(existing, dict) else {}
    out.update(json.loads(json.dumps(fresh)))
    return out


def strip_agy_hooks(data: dict) -> None:
    if isinstance(data, dict):
        data.pop(AGY_HOOK_NAME, None)


def gemini_hooks(py: str, *, isolated_hooks: bool = False) -> dict:
    """Gemini CLI (.gemini/settings.json) hooks (BeforeTool, AfterTool, SessionStart)."""
    exe = exe_text(py)
    iso = " -I -S" if isolated_hooks else ""
    return {
        "BeforeTool": [{
            "matcher": "*",
            "hooks": [{"type": "command", "command": f"{exe}{iso} .claude/hooks/nn_guard.py --agent gemini", "timeout": 20000}],
        }],
        "AfterTool": [{
            "matcher": "*",
            "hooks": [{"type": "command", "command": f"{exe}{iso} .claude/hooks/nn_posttool.py --agent gemini", "timeout": 10000}],
        }],
        "SessionStart": [{
            "matcher": "*",
            "hooks": [{"type": "command", "command": f"{exe} .claude/hooks/nn_session_status.py --agent gemini", "timeout": 30000}],
        }],
    }


def merge_cursor_hooks(existing: dict, fresh: dict):
    out = json.loads(json.dumps(existing))
    out.setdefault("version", 1)
    hooks = out.setdefault("hooks", {})
    if not isinstance(hooks, dict) and not fresh:
        return out  # removal: hooks in a form of the user's own are left as they are (an install stops at them)
    for event in list(hooks):  # drop the kit's old entries wherever they are, keep the user's
        if isinstance(hooks[event], list):
            hooks[event] = [h for h in hooks[event] if not any(s in json.dumps(h) for s in KIT_HOOKS)]
    for event, entries in fresh.items():
        hooks[event] = hooks.get(event, []) + entries
    out["hooks"] = {k: v for k, v in hooks.items() if v != []}
    return out


# A repository's settings can make git start a program by itself (core.fsmonitor on every status, a hook on every
# change of the index). The installer's git calls run with the user's rights, outside the agent's session and its
# guard, so they switch both off. Checked with git 2.43 and 2.52: the empty value turns the monitor off
GIT = ["git", "-c", "core.fsmonitor=", "-c", "core.hooksPath=" + os.devnull]


def git_out(cwd: Path, *args):
    """What a git command prints, None when it fails."""
    try:
        r = subprocess.run([*GIT, "-C", str(cwd), *args], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None


def read_settings(path: Path):
    """A settings file of another checkout; None when it cannot be read, so that it is left as it is."""
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}") if path.exists() else {}
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def local_settings(target: Path):
    """Where a Claude Code session in another checkout of the target's repository reads settings of its own:
    .claude/settings.local.json in the folder it starts in (Windows, and versions before 2.1.211), or the one at the
    main checkout's root (other systems, and a worktree session of the desktop app on every system). Source:
    code.claude.com/docs/en/settings and /worktrees, read 13 November 2026.
    Returns (the files that need the guard, every such file)."""
    sub = (git_out(target, "rev-parse", "--show-prefix") or "").strip()
    blocks = [b for b in (git_out(target, "worktree", "list", "--porcelain") or "").strip().split("\n\n")
              if b.startswith("worktree ")]
    tops = [Path(b.split("\n")[0][9:]) for b in blocks if "\nbare" not in b]
    others = [p for p in (top / sub for top in tops) if p.is_dir() and p.resolve() != target]
    bare = [p for p in others
            if "nn_guard.py" not in json.dumps((read_settings(p / ".claude/settings.json") or {}).get("hooks") or {})]
    main = [tops[0] / LOCAL] if blocks and "\nbare" not in blocks[0] else []  # git lists the main checkout first
    # on Windows a session reads the file of its own folder, so the main checkout's file serves the main checkout
    # alone, and is among `bare` where that checkout has no guard of its own
    need = main if bare and os.name != "nt" else []
    return (list(dict.fromkeys([p / LOCAL for p in bare] + need)),
            list(dict.fromkeys([p / LOCAL for p in others] + main)))


def elsewhere_mark(target: Path) -> str:
    """What tells this target's entry in another checkout's settings from every other hook, as JSON spells it."""
    return json.dumps(f"'{target.as_posix()}/.claude/hooks/nn_guard.py'")[1:-1]


def guard_elsewhere(plan: Plan, frag: dict, py: str, every: bool, *, isolated_hooks: bool = False):
    """--worktrees: register the guard for Claude Code sessions in the repository's other checkouts. The entry runs
    this target's guard with this target as the project, so a session there is held to the same rules, and does
    nothing in a session whose project is the target, where .claude/settings.json runs the guard. When the kit is
    gone from the target it blocks the call (exit code 2 does that in every version) and says how to end that.
    Without the flag nothing is written there: an entry of an earlier run that is out of date is named."""
    t = plan.target.as_posix()
    need, known = local_settings(plan.target)
    if every and re.search(r"""["'$`\\\x00-\x1f]""", t):
        return plan.note("warn", plan.target, "--worktrees: the project's path holds a character that a shell or "
                         "Python reads as its own (a quote, $, a backtick or a backslash): no guard was registered "
                         "in the other checkouts")
    group = json.loads(json.dumps(next(g for g in frag["hooks"]["PreToolUse"] if "nn_guard.py" in json.dumps(g))))
    iso = " -I -S" if isolated_hooks else ""
    group["hooks"][0]["command"] = (
        f"{exe_text(py)}{iso} -c \"import os,sys,runpy;t='{t}';g='{t}/.claude/hooks/nn_guard.py';"
        "os.path.isfile(g) or (sys.stderr.write('nn-training guard: '+g+' is missing, so tool calls are blocked here. "
        f"Put the kit back, or delete this hook entry from {LOCAL} of this checkout and of the main checkout.'),"
        "sys.exit(2));os.path.samefile(os.environ.get('CLAUDE_PROJECT_DIR') or '.',t)"
        " or (os.environ.update(CLAUDE_PROJECT_DIR=t),runpy.run_path(g,run_name='__main__'))\"")
    def put(path, data, kind, lost):  # a file outside the target that cannot be written does not end the install
        n = len(plan.log)
        try:
            plan.put(path, data, kind=kind, allow_outside=True)
            return True
        except OSError as e:
            del plan.log[n:]
            plan.note("warn", path, f"could not be written ({e.strerror}): {lost}")

    unignored = False
    for sp in need if every else known:
        cur = read_settings(sp)
        try:
            hooks = cur.setdefault("hooks", {})
            hooks["PreToolUse"], old = swap_kit_hook(hooks.get("PreToolUse", []), elsewhere_mark(plan.target), group)
        except (AttributeError, TypeError):
            if every:  # without the flag nothing was to be written there
                plan.note("warn", sp, "not a settings file in the form Claude Code documents: left as it is, and no "
                                      "guard is registered there")
            continue
        if not every:
            if old and old != group["hooks"]:
                plan.note("warn", sp, "holds the guard entry of an earlier --worktrees run in another form (the "
                                      "interpreter or the kit changed): run the installer with --worktrees")
            continue
        if git_out(sp.parent.parent, "ls-files", "--error-unmatch", LOCAL) is not None:
            plan.note("warn", sp, "tracked in git: an entry with this machine's paths could be committed and would "
                                  "block the agent wherever that commit goes, so no guard is registered there")
            continue
        if put(sp, dump(cur), "merge", "no guard is registered there"):
            unignored = unignored or git_out(sp.parent.parent, "check-ignore", "-q", LOCAL) is None
    common = (git_out(plan.target, "rev-parse", "--git-common-dir") or "").strip()
    if unignored and common:  # Claude Code keeps this file out of git only where it writes the file itself
        ex = plan.target / common / "info" / "exclude"
        was = ex.read_bytes() if ex.exists() else b""  # bytes: nothing says that this file is UTF-8
        line, nl = ("**/" + LOCAL).encode(), b"\r\n" if b"\r\n" in was else b"\n"
        if line not in was.splitlines() and put(ex, was + (nl if was and not was.endswith(b"\n") else b"") + line + nl,
                                                "append", f"keep {LOCAL} out of your commits yourself"):
            plan.note("note", ex, f"git now ignores {LOCAL} in this repository on this machine, so that the entry "
                                  "is not committed by accident")
    if every and not need:
        plan.note("note", plan.target, "--worktrees: no other checkout of this repository is without the guard")


def frontmatter(text: str):
    """(fields, body) of a Claude Code agent file; only the top-level `key: value` lines are read."""
    _, head, body = text.split("---", 2)
    fields = dict(m.groups() for m in re.finditer(r"^(\w+):[ \t]*(\S.*?)[ \t]*$", head, re.M))
    return fields, body.lstrip("\n")


def port_agents(plan: Plan, agents, py: str):
    """The two read-only subagents in each agent's own format, generated from the Claude Code files."""
    for src in sorted((KIT / ".claude" / "agents").glob("*.md")):
        f, body = frontmatter(localize(src.read_text(encoding="utf-8"), py))
        if "cursor" in agents:  # readonly: Cursor itself keeps the subagent from writing
            plan.put(plan.target / ".cursor" / "agents" / src.name,
                     f"---\nname: {f['name']}\ndescription: {f['description']}\nreadonly: true\n---\n\n{body}", owned=True)
        if "codex" in agents:  # a JSON string is a valid TOML basic string
            q = lambda s: json.dumps(s, ensure_ascii=False)  # noqa: E731
            plan.put(plan.target / ".codex" / "agents" / (src.stem + ".toml"),
                     f"name = {q(f['name'])}\ndescription = {q(f['description'])}\n"
                     f"developer_instructions = {q(body)}\n", owned=True)


def put_block(plan: Plan, path: Path, block: str, old_block_hash):
    """Insert or replace the kit's marked block in an instruction file, keeping everything else."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    block = f"{BEGIN}\n{block.strip()}\n{END}"
    if BEGIN in text and END in text:
        pre, rest = text.split(BEGIN, 1)
        old, post = rest.split(END, 1)
        known = [old_block_hash] + plan.legacy.get("block:" + path.name, [])
        if sha((BEGIN + old + END).encode("utf-8")) not in known + [sha(block.encode("utf-8"))]:
            plan.replaced.append(f"the kit's block in {path.name}")
        new = pre + block + post
    else:
        new = (text.rstrip() + "\n\n" if text.strip() else "") + block + "\n"
    plan.put(path, new, kind="merge")
    return sha(block.encode("utf-8"))


def strip_block(plan: Plan, path: Path):
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if BEGIN in text and END in text:
        pre, rest = text.split(BEGIN, 1)
        new = (pre.rstrip() + "\n" + rest.split(END, 1)[1].lstrip("\n")).strip()
        plan.put(path, new + "\n", kind="strip") if new else plan.remove(path, "held only the kit's block")


def ensure_gitignore(plan: Plan, runs_dir: str):
    path = plan.target / ".gitignore"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    raw = text.splitlines()
    rows = [ln.strip() for ln in raw]
    lines = set(rows)
    # .DS_Store: macOS's Finder writes one into any folder a person opens; untracked, it would count as changed source
    want = [p for p in (".claude/state/", ".claude/backups/", ".claude/worktrees/", runs_dir.rstrip("/") + "/", ".DS_Store")
            if p not in lines and p.rstrip("/") not in lines and "/" + p not in lines]
    if not want:
        plan.note("same", path)
        return
    if GITIGNORE_MARK in lines:  # a later run adds to the block that is there, not under a second header
        at = rows.index(GITIGNORE_MARK) + 1
        return plan.put(path, "\n".join(raw[:at] + want + raw[at:]) + "\n", kind="append")
    add = ("\n" if text and not text.endswith("\n") else "") + f"{GITIGNORE_MARK}\n" + "\n".join(want) + "\n"
    plan.put(path, text + add, kind="append")


def local_mcp_entry(py: str, *, include_type: bool = True, target: Optional[Path] = None, thin: bool = False) -> dict:
    """Strictly read-only stdio MCP server entry (`nn mcp` via `nnharness.mcp_server` in thin mode or vendored `expctl.py mcp`)."""
    if thin:
        if target is not None:
            t_pos = Path(target).resolve().as_posix()
            args = ["-m", "nnharness.mcp_server", "--root", t_pos]
        else:
            args = ["-m", "nnharness.mcp_server"]
    elif target is not None:
        t_pos = Path(target).resolve().as_posix()
        args = [f"{t_pos}/.claude/skills/nn-training/scripts/expctl.py", "--root", t_pos, "mcp"]
    else:
        args = [".claude/skills/nn-training/scripts/expctl.py", "mcp"]
    entry = {
        "command": py.replace("\\", "/"),
        "args": args,
    }
    if include_type:
        entry = dict(type="stdio", **entry)
    return entry


def codex_mcp_toml_block(py: str, *, target: Optional[Path] = None, thin: bool = False) -> str:
    cmd_q = json.dumps(py.replace("\\", "/"))
    if thin:
        if target is not None:
            t_pos = Path(target).resolve().as_posix()
            args_list = ["-m", "nnharness.mcp_server", "--root", t_pos]
        else:
            args_list = ["-m", "nnharness.mcp_server"]
    elif target is not None:
        t_pos = Path(target).resolve().as_posix()
        args_list = [f"{t_pos}/.claude/skills/nn-training/scripts/expctl.py", "--root", t_pos, "mcp"]
    else:
        args_list = [".claude/skills/nn-training/scripts/expctl.py", "mcp"]
    args_q = json.dumps(args_list)
    return (
        f"{MCP_TOML_BEGIN}\n"
        "[mcp_servers.nn_training]\n"
        f"command = {cmd_q}\n"
        f"args = {args_q}\n"
        f"{MCP_TOML_END}"
    )


def strip_codex_mcp_block(plan: Plan, path: Path) -> None:
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    if MCP_TOML_BEGIN in text and MCP_TOML_END in text:
        pre, rest = text.split(MCP_TOML_BEGIN, 1)
        new = (pre.rstrip() + "\n" + rest.split(MCP_TOML_END, 1)[1].lstrip("\n")).strip()
        plan.put(path, new + "\n", kind="strip") if new else plan.remove(path, "held only the kit's MCP block")


def strip_json_mcp_entry(plan: Plan, path: Path) -> None:
    if not path.exists():
        return
    data = load_json(path)
    servers = data.get("mcpServers")
    if isinstance(servers, dict) and LOCAL_MCP_KEY in servers:
        del servers[LOCAL_MCP_KEY]
        if not servers:
            del data["mcpServers"]
        plan.put(path, dump(data), kind="strip") if data else plan.remove(path, "held only the kit's MCP entry")


def install(plan: Plan, a, agents, py: str, old: dict):
    target = plan.target
    if not (target / ".git").exists():
        plan.note("warn", target, "not a git repository: provenance falls back to source-file hashing")
    if exe_text(py).startswith('"'):
        plan.note("warn", target, "the interpreter path has a space or a quote, so hook commands quote it; PowerShell and "
                                  "Codex on Windows cannot run that form. Prefer a path without either.")

    install_mode = str(getattr(a, "mode", None) or "vendored").lower()
    is_thin = install_mode == "thin"
    isolated_hooks = not is_thin
    if is_thin:
        # Thin wheel-backed install: write only tiny delegator hooks + concise `nn`-CLI SKILL.md + pin
        # so target ML repos stay clean and Windows PostToolUse tripwire stays < 6 ms.
        for hook_name in ("nn_guard.py", "nn_posttool.py", "nn_readonly.py", "nn_session_status.py", "nn_statusline.py"):
            src_h = KIT / ".claude" / "hooks" / hook_name
            if src_h.is_file():
                plan.put(target / ".claude" / "hooks" / hook_name, src_h.read_bytes(), owned=True)
        plan.put(
            target / ".claude" / "skills" / "nn-training" / "SKILL.md",
            THIN_SKILL_MD,
            owned=True,
        )
        thin_pin = json.dumps({"mode": "thin", "nnharness_version": VERSION, "python": py.replace("\\", "/")}, indent=2) + "\n"
        plan.put(target / ".claude" / "nnharness_thin_pin.json", thin_pin.encode("utf-8"), owned=True)
    else:
        for tree in COPY_TREES:  # the kit's home for every agent
            for src in sorted(p for p in (KIT / tree).rglob("*") if p.is_file() and "__pycache__" not in p.parts):
                data = src.read_bytes()
                if src.suffix == ".md":
                    data = localize(data.decode("utf-8"), py)
                plan.put(target / src.relative_to(KIT), data, owned=True)

        # Install a durable copy of KICKOFF_PROMPT.md inside the project so wheel/uvx installs never reference ephemeral cache paths
        kickoff_src = KIT / "KICKOFF_PROMPT.md"
        if kickoff_src.is_file():
            plan.put(
                target / ".claude" / "skills" / "nn-training" / "KICKOFF_PROMPT.md",
                localize(kickoff_src.read_text(encoding="utf-8"), py),
                owned=True,
            )

        # Vendor pure-stdlib nnharness package recursively (incl. subpackages, static WebUI assets & offline advisory data;
        # excludes _kit_data always and excludes maintainer-only radar/ subpackage unless --with-radar is passed)
        pkg_src = KIT / "src" / "nnharness"
        if not pkg_src.is_dir():
            import nnharness as _nnh
            pkg_src = Path(_nnh.__file__).resolve().parent
        include_radar = bool(getattr(a, "with_radar", False))
        if pkg_src.is_dir():
            for src in sorted(p for p in pkg_src.rglob("*") if p.is_file()):
                rel_p = src.relative_to(pkg_src)
                parts = rel_p.parts
                if "__pycache__" in parts or "_kit_data" in parts or src.suffix in (".pyc", ".pyo"):
                    continue
                if parts and parts[0] == "radar" and not include_radar:
                    continue
                if src.suffix == ".py" or (parts and parts[0] in ("static", "data")) or src.name == "py.typed":
                    plan.put(target / ".claude" / "nnharness" / rel_p, src.read_bytes(), owned=True)

    cfg_path = target / ".claude" / "nn-training.json"
    default_cfg = json.loads((KIT / ".claude" / "nn-training.json").read_text(encoding="utf-8"))
    cur = load_json(cfg_path)
    cfg = fill_missing(json.loads(json.dumps(cur)), default_cfg) if cur else dict(default_cfg, runs_dir=a.runs_dir)
    if a.python_cmd or not cfg.get("python"):
        cfg["python"] = py.replace("\\", "/")  # shown in suggested commands, which must also work in Git Bash
    must_harness = list(default_cfg["harness_paths"]) + [
        ".agents/hooks.json",
        ".agents/mcp_config.json",
        ".agents/rules/**",
        ".agents/skills/nn-training/**",
        ".agent/hooks.json",
        ".agent/mcp.json",
        ".agent/rules/**",
        ".gemini/settings.json",
        ".claude/state/grader-vaccine.json",
        ".claude/state/allowed_signers",
        ".claude/state/waivers.json",
        ".claude/state/waivers.json.sig",
        ".claude/state/audit-stack.json",
        ".claude/state/mirror-drift.json",
        ".claude/state/sweeps.sqlite*",
        ".claude/state/team_sync/**",
        ".claude/state/pii_vault/**",
        ".claude/state/eval_quarantine.json",
        ".claude/nnharness_thin_pin.json",
        ".nnharness/cas/**",
        "experiments/prompts/*/v*.json",
        "experiments/data_manifest.json",
    ]
    added = [p for p in dict.fromkeys(must_harness) if p not in cfg.get("harness_paths", [])]
    if added:  # a list the user may have extended: new protected paths are added, none removed
        cfg["harness_paths"] = list(cfg.get("harness_paths", [])) + added
        if cur:
            plan.note("note", cfg_path, "harness_paths gained: " + ", ".join(added))

    sb_mode = getattr(a, "sandbox", None)
    if sb_mode == "auto":
        sb_mode, sb_why = _resolve_auto_sandbox()
        plan.note("note", cfg_path, f"sandbox auto -> {sb_mode}: {sb_why}")
    if sb_mode == "container":
        cfg["sandbox"] = {"mode": "container", "profile": ".claude/sandbox/Dockerfile.verifier"}
        for rel, body in generate_airgap_files().items():
            plan.put(target / rel, body, owned=True)
    elif sb_mode == "native":
        cfg["sandbox"] = {"mode": "native"}
    elif sb_mode in ("wsl-bwrap", "modal"):
        cfg["sandbox"] = {"mode": sb_mode}
    elif sb_mode in ("winjob", "none"):
        cfg["sandbox"] = {"mode": sb_mode}
    plan.put(cfg_path, dump(cfg), kind="add-missing-keys")

    frag = json.loads((KIT / "settings.fragment.json").read_text(encoding="utf-8"))
    if "claude" in agents:
        sp = target / ".claude" / "settings.json"
        with shape_of(sp):
            merged, notes = merge_settings(load_json(sp), frag, a.statusline, py, isolated_hooks=isolated_hooks)
        if sb_mode == "native":
            merged["sandbox"] = claude_sandbox_settings(cfg)
            notes.append("Claude Code native sandbox configured (denyRead sealed paths, denyWrite frozen/kit files)")
        plan.put(sp, dump(merged), kind="merge")
        for n in notes:
            plan.note("note", sp, n)
    if "codex" in agents:
        hp = target / ".codex" / "hooks.json"
        merged, notes = load_json(hp), []
        with shape_of(hp):
            merge_hooks(merged, codex_hooks(py, isolated_hooks=isolated_hooks), notes)
        plan.put(hp, dump(merged), kind="merge")
        for n in notes + ["Codex runs project hooks only after you trust the project and approve each hook once "
                          "in /hooks (again whenever a hook entry changes)"]:
            plan.note("note", hp, n)
        fm, _ = frontmatter((KIT / ".claude/skills/nn-training/SKILL.md").read_text(encoding="utf-8"))
        plan.put(target / ".agents/skills/nn-training/SKILL.md",
                 f"---\nname: {fm['name']}\ndescription: {fm['description']}\n---\n\n{POINTER}", owned=True)
    if "cursor" in agents:
        hp = target / ".cursor" / "hooks.json"
        with shape_of(hp):
            merged = merge_cursor_hooks(load_json(hp), cursor_hooks(py, isolated_hooks=isolated_hooks))
        plan.put(hp, dump(merged), kind="merge")
        cp = target / ".cursor" / "cli.json"
        cli = load_json(cp)
        deny = cli.setdefault("permissions", {}).setdefault("deny", [])
        deny += [r for r in ("Read(.env*)", "Write(.claude/hooks/**)", "Write(.claude/nn-training.json)",
                             "Write(.cursor/hooks.json)") if r not in deny]
        plan.put(cp, dump(cli), kind="merge")
    if "gemini" in agents or "agy" in agents:
        fm, _ = frontmatter((KIT / ".claude/skills/nn-training/SKILL.md").read_text(encoding="utf-8"))
        plan.put(target / ".agents/skills/nn-training/SKILL.md",
                 f"---\nname: {fm['name']}\ndescription: {fm['description']}\n---\n\n{POINTER}", owned=True)
    if "gemini" in agents:
        gp = target / ".gemini" / "settings.json"
        merged, notes = load_json(gp), []
        with shape_of(gp):
            merge_hooks(merged, gemini_hooks(py, isolated_hooks=isolated_hooks), notes)
        if a.mcp:
            servers = merged.setdefault("mcpServers", {})
            g_mcp = local_mcp_entry(py, include_type=False, target=target, thin=is_thin)
            if servers.get(LOCAL_MCP_KEY) != g_mcp:
                servers[LOCAL_MCP_KEY] = g_mcp
                notes.append(f"added MCP server: {LOCAL_MCP_KEY} (strictly read-only local stdio)")
        plan.put(gp, dump(merged), kind="merge")
        for n in notes:
            plan.note("note", gp, n)
    if "agy" in agents:
        hp = target / ".agents" / "hooks.json"
        merged = merge_agy_hooks(load_json(hp), agy_hooks(py, isolated_hooks=isolated_hooks))
        plan.put(hp, dump(merged), kind="merge")
        agy_rule = (
            "---\n"
            "trigger: always_on\n"
            "description: nn-training-harness integrity, verification & ML experiment rules for Antigravity (agy)\n"
            "---\n\n"
            + POINTER + "\n"
            + localize((KIT / "instructions-block.md").read_text(encoding="utf-8"), py)
        )
        plan.put(target / ".agents" / "rules" / "nn-training.md", agy_rule, owned=True)
    port_agents(plan, agents, py)

    mcp = json.loads((KIT / "mcp.json").read_text(encoding="utf-8")).get("mcpServers", {})
    local_mcp_stdio = local_mcp_entry(py, include_type=True, target=target, thin=is_thin)
    local_mcp_plain = local_mcp_entry(py, include_type=False, target=target, thin=is_thin)
    for name, mp, entry_val in (
        ("claude", target / ".mcp.json", local_mcp_stdio),
        ("cursor", target / ".cursor" / "mcp.json", local_mcp_stdio),
        ("agy", target / ".agents" / "mcp_config.json", local_mcp_plain),
    ):
        cur = load_json(mp) if name in agents else {}
        have_ext = [k for k in mcp if k in cur.get("mcpServers", {})]
        if a.mcp and name in agents:
            servers = cur.setdefault("mcpServers", {})
            changed_local = servers.get(LOCAL_MCP_KEY) != entry_val
            servers[LOCAL_MCP_KEY] = entry_val
            plan.put(mp, dump(cur), kind="merge")
            if changed_local:
                plan.note("note", mp, f"added MCP server: {LOCAL_MCP_KEY} (strictly read-only local stdio)")
        elif have_ext:
            plan.note("note", mp, "MCP servers " + ", ".join(have_ext) + " are configured and were left as they are; "
                                  "they are optional now (network access): remove them here if you do not use them")
    if a.mcp and "codex" in agents:
        cp = target / ".codex" / "config.toml"
        cur_toml = cp.read_text(encoding="utf-8") if cp.exists() else ""
        blk = codex_mcp_toml_block(py, target=target, thin=is_thin)
        if MCP_TOML_BEGIN in cur_toml and MCP_TOML_END in cur_toml:
            pre, rest = cur_toml.split(MCP_TOML_BEGIN, 1)
            new_toml = pre + blk + rest.split(MCP_TOML_END, 1)[1]
        else:
            new_toml = (cur_toml.rstrip() + "\n\n" if cur_toml.strip() else "") + blk + "\n"
        plan.put(cp, new_toml, kind="merge")
        plan.note("note", cp, "registered read-only local MCP server [mcp_servers.nn_training]")

    block = localize((KIT / "instructions-block.md").read_text(encoding="utf-8"), py)
    hashes = dict(old.get("blocks") or {})
    if agents == ["claude"]:
        hashes["CLAUDE.md"] = put_block(plan, target / "CLAUDE.md", block, hashes.get("CLAUDE.md"))
    else:  # one copy of the rules: AGENTS.md, which Codex, Cursor and Gemini read and Claude Code imports
        hashes["AGENTS.md"] = put_block(plan, target / "AGENTS.md", block, hashes.get("AGENTS.md"))
        if "claude" in agents:
            hashes["CLAUDE.md"] = put_block(plan, target / "CLAUDE.md", "The nn-training harness rules are in "
                                            "AGENTS.md, imported here:\n\n@AGENTS.md", hashes.get("CLAUDE.md"))
        if "gemini" in agents:
            hashes["GEMINI.md"] = put_block(plan, target / "GEMINI.md", "The nn-training harness rules are in "
                                            "AGENTS.md, imported here:\n\n@AGENTS.md", hashes.get("GEMINI.md"))

    jp = target / "experiments" / "JOURNAL.md"
    if not jp.exists():
        plan.put(jp, (KIT / ".claude/skills/nn-training/templates/JOURNAL.md").read_bytes())
    else:
        plan.note("same", jp, "kept your journal")
    ensure_gitignore(plan, cfg.get("runs_dir") or a.runs_dir)

    for rel in sorted(set(plan.old_files) - set(plan.files)):  # installed earlier, no longer part of the kit
        p = _safe_target_path(plan.target_real, rel)
        if p is None:
            plan.note("warn", str(rel), "skipped unsafe manifest path outside target or via link")
            continue
        if p.is_file() and sha(p.read_bytes()) == plan.old_files[rel]:
            plan.remove(p, "no longer part of the kit")
        elif p.exists():
            plan.note("keep", p, "no longer part of the kit, but edited after install: left in place")
    plan.put(target / MANIFEST, dump({"version": VERSION, "commit": kit_commit(KIT),
                                      "installed": time.strftime("%Y-%m-%d"), "python": py, "agents": agents,
                                      "blocks": hashes, "files": plan.files}))
    if "claude" in agents:
        guard_elsewhere(plan, frag, py, a.worktrees, isolated_hooks=isolated_hooks)
    elif a.worktrees:
        plan.note("warn", target, "--worktrees registers the guard for Claude Code sessions only, and --agents "
                                  "does not name claude: nothing was registered in the other checkouts")


def uninstall(plan: Plan, old: dict):
    target = plan.target
    if not old:
        sys.exit(f"install: no {MANIFEST} in the target, so the kit's files cannot be told from yours. Run the "
                 f"installer once without --uninstall (it records what it writes), then remove.")
    # The hook entries go before the scripts they run: one that outlives its script blocks every tool call
    for sp in local_settings(target)[1]:  # what --worktrees registered in the repository's other checkouts
        data = read_settings(sp)
        if data and elsewhere_mark(target) in json.dumps(data.get("hooks") or {}):
            strip_hooks(data, (elsewhere_mark(target),))
            if not data["hooks"]:
                del data["hooks"]
            try:
                plan.put(sp, dump(data), kind="strip", allow_outside=True) if data else plan.remove(
                    sp, "held only the kit's entry", allow_outside=True
                )
            except OSError as e:
                sys.exit(f"install: {sp} could not be changed ({e.strerror}), so the kit stays where it is: its guard "
                         "entry in that file would block every tool call there once the kit's files are gone. Make "
                         "the file writable and run --uninstall again.")
    for rel, strip in ((".claude/settings.json", strip_hooks), (".codex/hooks.json", strip_hooks),
                       (".agent/hooks.json", strip_hooks),
                       (".agents/hooks.json", strip_agy_hooks),
                       (".gemini/settings.json", strip_hooks),
                       (".cursor/hooks.json", lambda d: d.update(merge_cursor_hooks(d, {})))):
        p = target / rel
        if p.exists():
            data = load_json(p)
            strip(data)
            if rel == ".gemini/settings.json":
                servers = data.get("mcpServers")
                if isinstance(servers, dict) and LOCAL_MCP_KEY in servers:
                    del servers[LOCAL_MCP_KEY]
                    if not servers:
                        del data["mcpServers"]
                if data.get("hooks") == {}:
                    del data["hooks"]
            if "nn_statusline.py" in json.dumps(data.get("statusLine") or ""):
                del data["statusLine"]
            sb = data.get("sandbox")
            if isinstance(sb, dict) and any(m in json.dumps(sb) for m in (".claude/hooks/**", ".claude/nnharness/**")):
                del data["sandbox"]
            if rel in (".agent/hooks.json", ".agents/hooks.json", ".gemini/settings.json") and (not data or data == {"hooks": {}}):
                plan.remove(p, "held only the kit's hooks")
            else:
                plan.put(p, dump(data), kind="strip")
    safe_manifest_paths: List[Path] = []
    for rel, digest in sorted((old.get("files") or {}).items()):
        p = _safe_target_path(plan.target_real, rel)
        if p is None:
            plan.note("warn", str(rel), "skipped unsafe manifest path outside target or via link")
            continue
        safe_manifest_paths.append(p)
        if p.is_file() and sha(p.read_bytes()) == digest:
            plan.remove(p)
        elif p.exists():
            plan.note("keep", p, "edited after install: left in place")
    for name in ("CLAUDE.md", "AGENTS.md", "GEMINI.md"):
        strip_block(plan, target / name)
    for mp in (
        target / ".mcp.json",
        target / ".cursor" / "mcp.json",
        target / ".agent" / "mcp.json",
        target / ".agents" / "mcp_config.json",
    ):
        strip_json_mcp_entry(plan, mp)
    strip_codex_mcp_block(plan, target / ".codex" / "config.toml")
    plan.remove(target / MANIFEST)
    if not plan.dry:  # bytecode caches of the removed scripts, then the folders that are empty now
        target_real = plan.target_real
        raw_dirs = set()
        for sp_item in safe_manifest_paths:
            cur_d = sp_item.parent
            while cur_d != target_real and target_real in cur_d.parents:
                raw_dirs.add(cur_d)
                cur_d = cur_d.parent
        for extra_rel in (
            ".agent", ".agent/rules", ".agents", ".agents/rules", ".agents/skills/nn-training",
            ".gemini", ".claude/nnharness", ".claude/nnharness/static", ".claude/nnharness/data",
        ):
            cand = _safe_target_path(target_real, extra_rel)
            if cand is not None:
                raw_dirs.add(cand)
        cleanup_dirs = []
        for d in raw_dirs:
            if _is_reparse_or_symlink(d):
                continue
            d_real = Path(os.path.realpath(d))
            if d_real != target_real and target_real in d_real.parents:
                cleanup_dirs.append(d)
        for d in sorted(set(cleanup_dirs), key=lambda p: -len(p.parts)):
            if d.is_dir() and not _is_reparse_or_symlink(d):
                pyc_dir = d / "__pycache__"
                if pyc_dir.is_dir() and not _is_reparse_or_symlink(pyc_dir):
                    pyc_real = Path(os.path.realpath(pyc_dir))
                    if target_real in pyc_real.parents:
                        shutil.rmtree(pyc_dir, ignore_errors=True)
            cur = d
            while cur.is_dir() and not _is_reparse_or_symlink(cur):
                cur_real = Path(os.path.realpath(cur))
                if cur_real == target_real or target_real not in cur_real.parents:
                    break
                if any(cur.iterdir()):
                    break
                cur.rmdir()
                cur = cur.parent
    plan.note("note", target, "kept: .claude/nn-training.json, the journal, run directories, backups, permission "
                              "rules and .gitignore lines. Delete them yourself if you want them gone.")


def main():
    ap = argparse.ArgumentParser(
        prog=os.environ.get("NN_PROG") or None,
        description="Install, upgrade or remove the nn-training harness.",
    )
    ap.add_argument("--version", action="store_true", help="print harness version and kit commit, then exit")
    ap.add_argument("--target", help="project repository root")
    ap.add_argument("--agents",
                    help="comma-separated: claude, codex, cursor, gemini, agy; 'all' installs all 5; "
                         "'auto' detects installed agent CLIs and existing project agent folders")
    ap.add_argument("--dry-run", action="store_true",
                    help="preview all planned file writes, merges, and removals without modifying disk")
    ap.add_argument("--uninstall", action="store_true",
                    help="remove kit-owned files, hooks, instruction blocks, and MCP entries recorded in the manifest")
    ap.add_argument("--statusline", action="store_true",
                    help="configure the Claude Code status line showing live training progress")
    ap.add_argument("--sandbox", choices=("native", "wsl-bwrap", "container", "modal", "auto", "none"),
                    help="configure OS sandbox: native (denyRead/denyWrite on POSIX/Windows), wsl-bwrap (Windows->WSL2), "
                         "container (Docker/Podman), modal (cloud sandbox), auto (probes runtimes), or none")
    ap.add_argument("--mode", choices=("vendored", "thin"), default="vendored",
                    help="install footprint: vendored (air-gapped full copy, default) or thin (wheel-backed minimal hooks)")
    ap.add_argument("--mcp", action="store_true",
                    help="register the strictly read-only local nn-training stdio MCP server (with explicit --root)")
    ap.add_argument("--no-mcp", action="store_true", help=argparse.SUPPRESS)  # the default now; kept for old commands
    ap.add_argument("--runs-dir", default="runs",
                    help="run artifact directory configured on first install (default: runs)")
    ap.add_argument("--python-cmd",
                    help="Python 3.8+ interpreter written into hook and skill commands (auto-detected if omitted)")
    ap.add_argument("--worktrees", action="store_true",
                    help="register the Claude Code guard hook in the repository's other git worktrees")
    ap.add_argument("--with-radar", action="store_true",
                    help="also vendor the maintainer-only nnharness.radar subpackage (off by default)")
    a = ap.parse_args()
    if a.version:
        c = kit_commit(KIT)
        print(f"nn-training-harness {VERSION}" + (f" ({c})" if c else ""))
        return 0
    if not a.target:
        ap.error("--target is required (unless --version is passed)")
    target = Path(a.target).expanduser().resolve()
    if not target.is_dir():
        sys.exit(f"install: target {target} is not a directory")
    if target == KIT:
        sys.exit("install: target is the kit itself; pass your project root")
    old = load_json(target / MANIFEST)
    plan = Plan(target, a.dry_run, old)
    auto_agent_notes: List[str] = []
    if a.uninstall:
        def run(p):
            uninstall(p, old)
    else:
        raw_agents = [x.strip() for x in (a.agents or ",".join(old.get("agents") or ["claude"])).split(",") if x.strip()]
        expanded_raw: List[str] = []
        for tok in raw_agents:
            if tok == "all":
                expanded_raw.extend(KNOWN_AGENTS)
            elif tok == "auto":
                det, reasons = detect_agents(target)
                expanded_raw.extend(det)
                auto_agent_notes.extend(reasons)
            else:
                expanded_raw.append(tok)
        unknown_agents = [x for x in expanded_raw if x not in KNOWN_AGENTS]
        agents = [x for x in KNOWN_AGENTS if x in expanded_raw]
        if not agents or unknown_agents:
            sys.exit(f"install: --agents takes {', '.join(KNOWN_AGENTS)}, all, or auto")
        py = a.python_cmd or old.get("python") or load_json(target / ".claude/nn-training.json").get("python") \
            or legacy_python(target) or ("python" if os.name == "nt" else "python3")
        check_python(py)
        if str(getattr(a, "mode", "vendored") or "vendored").lower() == "thin":
            check_thin_nnharness(py)

        def run(p):
            install(p, a, agents, py, old)
    try:
        if not a.dry_run:
            run(Plan(target, True, old))  # once without writing: a file that stops the installer stops it before any change
        run(plan)
    except ValueError as e:
        sys.exit(f"install: {e}; nothing was changed.")

    width = max(len(k) for k, _, _ in plan.log) if plan.log else 6
    print(("DRY RUN - nothing written\n" if a.dry_run else "") + f"Target: {target}")
    if auto_agent_notes:
        print(f"Auto-detected agents: {', '.join(auto_agent_notes)}")
    for kind, rel, detail in plan.log:
        if kind != "same":
            print(f"  {kind:<{width}}  {rel}" + (f"  - {detail}" if detail else ""))
    same = sum(1 for k, _, _ in plan.log if k == "same")
    if same:
        print(f"  ({same} files already up to date)")
    if plan.replaced:
        print(f"Replaced although edited after install (or not from this kit), {len(plan.replaced)}: "
              + ", ".join(plan.replaced) + ". Re-apply your changes from the backup if you still need them.")
    if not a.dry_run and plan.backed_up:
        print(f"Backups of {plan.backed_up} changed file(s): {os.path.relpath(plan.backup_dir, target)}")
    if not a.dry_run and not a.uninstall:
        rv = target / ".claude" / "sandbox" / "run_verifier.sh"
        if rv.is_file() and os.name != "nt":
            try:
                rv.chmod(rv.stat().st_mode | 0o111)
            except OSError:
                pass
        kit_parts = {p.lower() for p in KIT.parts}
        is_ephemeral_kit = bool(kit_parts & {"_kit_data", "site-packages", "dist-packages", ".cache", "temp", "tmp"})
        durable_kickoff = ".claude/skills/nn-training/KICKOFF_PROMPT.md"
        pinfo = detect_protection_level(target)
        print(f"\n{protection_banner(pinfo)}")
        if str(getattr(a, "mode", "vendored") or "vendored").lower() == "thin":
            print(f"Installed nn-training-harness v{VERSION} (thin mode) for: {', '.join(agents)} (interpreter: {py}). "
                  f"Next: restart the agent in this repository, run `nn selftest` and `nn doctor`, "
                  f"then run `nn kickoff` (or inspect `nn help`).")
        else:
            if is_ephemeral_kit:
                kick_hint = f"`{durable_kickoff}` (or run `nn kickoff`; fill in the Project card first)"
            else:
                kickoff = (KIT / "KICKOFF_PROMPT.md").as_posix()
                kick_hint = f"`{durable_kickoff}` (or kit copy `{kickoff}` — it stays in the kit folder; fill in the Project card first)"
            print(f"Installed nn-training-harness v{VERSION} for: {', '.join(agents)} (interpreter: {py}). Next: restart the agent in this repository, "
                  f"run `{exe_text(py)} .claude/skills/nn-training/scripts/expctl.py selftest`, then paste {kick_hint}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
