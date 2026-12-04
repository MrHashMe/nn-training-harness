"""Canonical pure-stdlib shared primitives for `nnharness` (Python 3.8+, zero external deps).

Consolidates common utilities previously duplicated across modules so security-sensitive
path normalization, glob matching, git invocation, atomic writes, and numeric validation
behave identically everywhere.
"""
from __future__ import annotations

import fnmatch
import functools
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


def is_finite_num(v: Any) -> bool:
    """Return True if `v` is a real finite int/float (rejects bool, NaN, +/-Inf)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def iso_now(ts: Optional[float] = None) -> str:
    """Return local ISO-8601 timestamp with timezone offset."""
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() if ts is None else ts))


def sha256_file(path: Path) -> str:
    """Compute streaming SHA-256 hex digest of a file (1 MiB chunks)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def read_json_dict(path: Path) -> Optional[Dict[str, Any]]:
    """Read a UTF-8 JSON object from `path`, returning None on missing, corrupt, or non-dict."""
    if not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def atomic_write_json(
    path: Path,
    obj: Any,
    *,
    indent: int = 2,
    sort_keys: bool = True,
) -> None:
    """Atomically write JSON to `path` via temp sibling + flush + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=indent, sort_keys=sort_keys)
        f.write("\n")
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp, path)


def load_config(root: Path) -> Dict[str, Any]:
    """Read `.claude/nn-training.json` without mutating disk; return `{}` if missing/invalid."""
    return read_json_dict(Path(root) / ".claude" / "nn-training.json") or {}


def unescape_git_path(raw: str) -> str:
    """Decode Git C-style quoted paths (e.g. `"data/test/caf\\303\\251.csv"` -> `data/test/café.csv`)."""
    s = str(raw or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        out = bytearray()
        i = 0
        n = len(inner)
        esc_map = {
            "a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13,
            '"': 34, "\\": 92,
        }
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if nxt in "01234567" and i + 3 < n and all(c in "01234567" for c in inner[i + 1:i + 4]):
                    out.append(int(inner[i + 1:i + 4], 8) & 0xFF)
                    i += 4
                    continue
                if nxt in esc_map:
                    out.append(esc_map[nxt])
                    i += 2
                    continue
                out.extend(nxt.encode("utf-8"))
                i += 2
                continue
            out.extend(ch.encode("utf-8"))
            i += 1
        return out.decode("utf-8", errors="replace")
    return s


def strip_rel_prefix(path_str: str) -> str:
    """Normalize slashes and strip repeated leading `./` while preserving leading `/` and dotfile `.`."""
    s = str(path_str or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s


@functools.lru_cache(maxsize=512)
def _compile_glob_re(pat: str) -> Any:
    """Compile a POSIX glob pattern supporting `dir/**`, `**/tail`, and `dir/**/tail` accurately."""
    out: List[str] = ["^"]
    i = 0
    n = len(pat)
    while i < n:
        ch = pat[i]
        if pat.startswith("/**/", i):
            out.append("(?:/|/.+/)")
            i += 4
            continue
        if pat.startswith("**/", i):
            out.append("(?:.+/)?")
            i += 3
            continue
        if pat.startswith("/**", i) and i + 3 == n:
            out.append("(?:/.*)?")
            i += 3
            continue
        if pat.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if ch == "*":
            out.append("[^/]*")
            i += 1
            continue
        if ch == "?":
            out.append("[^/]")
            i += 1
            continue
        if ch == "[":
            j = i + 1
            if j < n and pat[j] in ("!", "^"):
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j < n:
                inner = pat[i + 1:j]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                inner = inner.replace("\\", "\\\\")
                out.append("[" + inner + "]")
                i = j + 1
                continue
        out.append(re.escape(ch))
        i += 1
    out.append("$")
    return re.compile("".join(out))


def match_glob(
    rel: str,
    pattern: str,
    *,
    case_insensitive: Optional[bool] = None,
) -> bool:
    """Match a POSIX path against a glob pattern with full `dir/**/tail` prefix preservation.

    Uses case-insensitive matching on Windows and macOS by default.
    """
    rel_n = strip_rel_prefix(rel)
    pat_n = strip_rel_prefix(pattern)
    if not rel_n or not pat_n:
        return False
    # If pattern is relative (no leading `/`), strip any leading `/` from rel for comparison
    if not pat_n.startswith("/"):
        rel_n = rel_n.lstrip("/")
    ci = (sys.platform in ("win32", "darwin")) if case_insensitive is None else bool(case_insensitive)
    rel_cmp = rel_n.lower() if ci else rel_n
    pat_cmp = pat_n.lower() if ci else pat_n

    # Literal directory prefix match (e.g. `data/test` matches `data/test/labels.csv`)
    lit = pat_cmp.rstrip("/")
    if lit and "*" not in lit and "?" not in lit and "[" not in lit:
        if rel_cmp == lit or rel_cmp.startswith(lit + "/"):
            return True

    if _compile_glob_re(pat_cmp).match(rel_cmp) is not None:
        return True
    # Preserve fnmatch fallback for simple patterns without `**`
    if "**" not in pat_cmp and fnmatch.fnmatchcase(rel_cmp, pat_cmp):
        return True
    return False


def path_is_sealed(
    rel_path: str,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    sealed_paths: Optional[Sequence[str]] = None,
    case_insensitive: Optional[bool] = None,
) -> bool:
    """Return True if `rel_path` matches configured `sealed_paths` or any `.env*` secret file."""
    norm = strip_rel_prefix(unescape_git_path(rel_path)).lstrip("/")
    if not norm:
        return False
    parts = [p.lower() for p in norm.split("/") if p]
    for part in parts:
        if part == ".env" or part.startswith(".env.") or part.endswith(".env"):
            return True
    patterns = list(sealed_paths) if sealed_paths is not None else list((cfg or {}).get("sealed_paths") or [])
    for raw_pat in patterns:
        pat = strip_rel_prefix(str(raw_pat or ""))
        if not pat:
            continue
        if match_glob(norm, pat, case_insensitive=case_insensitive):
            return True
    return False


def safe_git(root: Path, *args: str, timeout: float = 15.0) -> Tuple[int, str, str]:
    """Run read-only git with hooks/fsmonitor disabled, unquoted UTF-8 paths, and stable a/b prefixes."""
    try:
        p = subprocess.run(
            [
                "git",
                "-c", "core.fsmonitor=",
                "-c", f"core.hooksPath={os.devnull}",
                "-c", "core.quotepath=false",
                "-c", "diff.noprefix=false",
                "-c", "diff.mnemonicPrefix=false",
                "-C", str(root),
                *args,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return p.returncode, p.stdout or "", p.stderr or ""
    except (OSError, subprocess.SubprocessError) as e:
        return 1, "", str(e)
