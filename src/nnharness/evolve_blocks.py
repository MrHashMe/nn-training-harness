"""Sub-file region locking via `# EVOLVE-BLOCK-START` / `# EVOLVE-BLOCK-END` markers (Python 3.8+, stdlib only).

Allows autonomous training agents to edit designated regions inside large monorepo or
coupled model/training files while cryptographically locking all surrounding scaffold code
(data loading, evaluation hooks, logging, invariants) against unauthorized changes.

Supported comment delimiters:
  - Python / shell / YAML: `# EVOLVE-BLOCK-START`, `# EVOLVE-BLOCK-START:name`, `# EVOLVE-BLOCK-END`
  - C / CUDA / JS / TS:    `// EVOLVE-BLOCK-START`, `// EVOLVE-BLOCK-START:name`, `// EVOLVE-BLOCK-END`

Fail-closed design:
  - Unclosed, nested, orphan, mismatched-name, or malformed markers always return `ok=False`.
  - Marker lines themselves are part of the outer skeleton hash, so deleting, renaming,
    adding, or splitting blocks is always detected as an outside-block modification.
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_START_PREFIX_RE = re.compile(r"^\s*(?:#|//)\s*EVOLVE-BLOCK-START(?:\b|[:\s]|$)")
_END_PREFIX_RE = re.compile(r"^\s*(?:#|//)\s*EVOLVE-BLOCK-END(?:\b|[:\s]|$)")
_START_RE = re.compile(r"^\s*(?:#|//)\s*EVOLVE-BLOCK-START(?:\s*:\s*([A-Za-z0-9_.\-/]+))?\s*$")
_END_RE = re.compile(r"^\s*(?:#|//)\s*EVOLVE-BLOCK-END(?:\s*:\s*([A-Za-z0-9_.\-/]+))?\s*$")

_BODY_SENTINEL = "\x00EVOLVE-BLOCK-BODY\x00"


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _strip_rel_prefix(path_str: str) -> str:
    """Normalize slashes and strip repeated leading `./` while preserving leading `/` and dotfile `.`."""
    s = str(path_str).strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s


def _match_glob(rel: str, pattern: str) -> bool:
    rel_n = _strip_rel_prefix(rel)
    pat_n = _strip_rel_prefix(pattern)
    if pat_n.endswith("/**"):
        base = pat_n[:-3].rstrip("/")
        return rel_n == base or rel_n.startswith(base + "/")
    if "**/" in pat_n:
        tail = pat_n.split("**/", 1)[1]
        if fnmatch.fnmatch(rel_n, tail):
            return True
    return fnmatch.fnmatch(rel_n, pat_n)


def parse_evolve_blocks(text: str) -> Dict[str, Any]:
    """Parse `# EVOLVE-BLOCK-START[:name]` / `# EVOLVE-BLOCK-END` markers and compute outer skeleton SHA-256.

    Returns:
        {
            "ok": bool,
            "error": Optional[str],
            "blocks": [{"name": str, "start_line": int, "end_line": int}],
            "outer_sha256": str,
            "has_blocks": bool,
        }
    Fails closed (`ok=False`) on nested, unclosed, orphan, mismatched, or malformed markers.
    """
    if not isinstance(text, str):
        return {
            "ok": False,
            "error": "input must be a string",
            "blocks": [],
            "outer_sha256": "",
            "has_blocks": False,
        }

    norm = _normalize_newlines(text)
    if norm == "":
        return {
            "ok": True,
            "error": None,
            "blocks": [],
            "outer_sha256": hashlib.sha256(b"").hexdigest(),
            "has_blocks": False,
        }

    lines = norm.split("\n")
    blocks: List[Dict[str, Any]] = []
    outer_lines: List[str] = []
    in_block = False
    cur_name: Optional[str] = None
    cur_explicit_name: Optional[str] = None
    cur_start: int = 0

    for lineno, line in enumerate(lines, start=1):
        is_start_prefix = bool(_START_PREFIX_RE.match(line))
        is_end_prefix = bool(_END_PREFIX_RE.match(line))

        if is_start_prefix:
            m = _START_RE.match(line)
            if not m:
                return {
                    "ok": False,
                    "error": f"malformed EVOLVE-BLOCK-START marker on line {lineno}",
                    "blocks": [],
                    "outer_sha256": "",
                    "has_blocks": False,
                }
            if in_block:
                return {
                    "ok": False,
                    "error": (
                        f"nested EVOLVE-BLOCK-START on line {lineno} "
                        f"(block {cur_name!r} opened at line {cur_start} was not closed)"
                    ),
                    "blocks": [],
                    "outer_sha256": "",
                    "has_blocks": False,
                }
            explicit = m.group(1)
            cur_explicit_name = explicit
            cur_name = explicit if explicit else f"block_{len(blocks) + 1}"
            cur_start = lineno
            in_block = True
            outer_lines.append(line)
            outer_lines.append(_BODY_SENTINEL)
            continue

        if is_end_prefix:
            m = _END_RE.match(line)
            if not m:
                return {
                    "ok": False,
                    "error": f"malformed EVOLVE-BLOCK-END marker on line {lineno}",
                    "blocks": [],
                    "outer_sha256": "",
                    "has_blocks": False,
                }
            if not in_block:
                return {
                    "ok": False,
                    "error": f"orphan EVOLVE-BLOCK-END on line {lineno} without matching EVOLVE-BLOCK-START",
                    "blocks": [],
                    "outer_sha256": "",
                    "has_blocks": False,
                }
            end_name = m.group(1)
            if end_name is not None and end_name != cur_name and end_name != cur_explicit_name:
                return {
                    "ok": False,
                    "error": (
                        f"mismatched EVOLVE-BLOCK-END name {end_name!r} on line {lineno} "
                        f"for block {cur_name!r} opened at line {cur_start}"
                    ),
                    "blocks": [],
                    "outer_sha256": "",
                    "has_blocks": False,
                }
            blocks.append({
                "name": str(cur_name),
                "start_line": cur_start,
                "end_line": lineno,
            })
            outer_lines.append(line)
            in_block = False
            cur_name = None
            cur_explicit_name = None
            cur_start = 0
            continue

        if not in_block:
            outer_lines.append(line)

    if in_block:
        return {
            "ok": False,
            "error": f"unclosed EVOLVE-BLOCK-START ({cur_name!r}) opened at line {cur_start}",
            "blocks": [],
            "outer_sha256": "",
            "has_blocks": False,
        }

    outer_payload = "\n".join(outer_lines).encode("utf-8")
    outer_sha = hashlib.sha256(outer_payload).hexdigest()
    return {
        "ok": True,
        "error": None,
        "blocks": blocks,
        "outer_sha256": outer_sha,
        "has_blocks": bool(blocks),
    }


def outer_skeleton_sha256(path: Path) -> Dict[str, Any]:
    """Read `path` and return `parse_evolve_blocks()` result plus `"path"` (fail-closed on I/O or decode error)."""
    p = Path(path)
    if not p.is_file():
        return {
            "ok": False,
            "path": str(p),
            "error": f"file not found: {p}",
            "blocks": [],
            "outer_sha256": "",
            "has_blocks": False,
        }
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return {
            "ok": False,
            "path": str(p),
            "error": f"could not read UTF-8 text from {p}: {e}",
            "blocks": [],
            "outer_sha256": "",
            "has_blocks": False,
        }
    res = parse_evolve_blocks(text)
    res["path"] = str(p)
    return res


def check_proposed_content(old_text: str, new_text: str) -> Dict[str, Any]:
    """Validate whether replacing `old_text` with `new_text` stays strictly inside `# EVOLVE-BLOCK` regions.

    Returns:
        {"allowed": bool, "reason": Optional[str], "changed_outside": bool}
    """
    old_p = parse_evolve_blocks(old_text)
    if not old_p["ok"]:
        return {
            "allowed": False,
            "reason": f"Existing file has invalid EVOLVE-BLOCK markers: {old_p['error']}",
            "changed_outside": True,
        }
    new_p = parse_evolve_blocks(new_text)
    if not new_p["ok"]:
        return {
            "allowed": False,
            "reason": f"Proposed content breaks EVOLVE-BLOCK markers: {new_p['error']}",
            "changed_outside": True,
        }
    if not old_p["has_blocks"]:
        if not new_p["has_blocks"] and old_p["outer_sha256"] == new_p["outer_sha256"]:
            return {"allowed": True, "reason": None, "changed_outside": False}
        return {
            "allowed": False,
            "reason": "Region-locked file has no # EVOLVE-BLOCK regions; entire file is locked.",
            "changed_outside": True,
        }
    if len(old_p["blocks"]) != len(new_p["blocks"]):
        return {
            "allowed": False,
            "reason": (
                f"Proposed edit changed the number of # EVOLVE-BLOCK regions "
                f"({len(old_p['blocks'])} -> {len(new_p['blocks'])})."
            ),
            "changed_outside": True,
        }
    if old_p["outer_sha256"] != new_p["outer_sha256"]:
        return {
            "allowed": False,
            "reason": "Proposed edit modifies code or markers outside # EVOLVE-BLOCK regions.",
            "changed_outside": True,
        }
    return {"allowed": True, "reason": None, "changed_outside": False}


def check_proposed_edits(
    old_text: str,
    edits: Sequence[Tuple[Any, Any, bool]],
) -> Dict[str, Any]:
    """Simulate a sequence of `(old_string, new_string, replace_all)` edits on `old_text`
    and verify every step stays strictly inside `# EVOLVE-BLOCK` regions (fail-closed).
    """
    if not edits:
        return {
            "allowed": False,
            "reason": "No edits provided for region-locked file.",
            "changed_outside": True,
        }
    orig_norm = _normalize_newlines(old_text)
    cur = orig_norm
    for idx, (old_s, new_s, replace_all) in enumerate(edits):
        if not isinstance(old_s, str) or not isinstance(new_s, str):
            return {
                "allowed": False,
                "reason": f"Edit #{idx + 1} is missing old_string/new_string; cannot verify EVOLVE-BLOCK bounds.",
                "changed_outside": True,
            }
        old_n = _normalize_newlines(old_s)
        new_n = _normalize_newlines(new_s)
        if not old_n:
            return {
                "allowed": False,
                "reason": f"Edit #{idx + 1} has empty old_string; cannot verify EVOLVE-BLOCK bounds.",
                "changed_outside": True,
            }
        count = cur.count(old_n)
        if count == 0:
            return {
                "allowed": False,
                "reason": f"Edit #{idx + 1} old_string not found in file; cannot verify EVOLVE-BLOCK bounds.",
                "changed_outside": True,
            }
        if replace_all:
            nxt = cur.replace(old_n, new_n)
            chk = check_proposed_content(orig_norm, nxt)
            if not chk["allowed"]:
                return chk
            cur = nxt
        elif count == 1:
            nxt = cur.replace(old_n, new_n, 1)
            chk = check_proposed_content(orig_norm, nxt)
            if not chk["allowed"]:
                return chk
            cur = nxt
        else:
            # Ambiguous single-occurrence Edit: check EVERY candidate position fail-closed.
            pos = 0
            last_nxt = cur
            while True:
                at = cur.find(old_n, pos)
                if at < 0:
                    break
                cand = cur[:at] + new_n + cur[at + len(old_n):]
                chk = check_proposed_content(orig_norm, cand)
                if not chk["allowed"]:
                    return chk
                last_nxt = cand
                pos = at + 1
            cur = last_nxt
    return check_proposed_content(orig_norm, cur)


def diff_touches_outside_blocks(old_text: str, new_text: str) -> bool:
    """Return True if changing `old_text` -> `new_text` touches anything outside `# EVOLVE-BLOCK`
    regions or breaks markers (fail-closed).
    """
    return not check_proposed_content(old_text, new_text)["allowed"]


def collect_region_locked_files(root: Path, cfg: Optional[Dict[str, Any]]) -> List[str]:
    """Return sorted relative POSIX paths of all existing files matching `cfg['region_locked_paths']`."""
    root = Path(root).resolve()
    patterns = list((cfg or {}).get("region_locked_paths") or [])
    if not patterns:
        return []
    found = set()
    # Direct literal pattern paths (including files in normally skipped dirs if explicitly named)
    for pat in patterns:
        p_norm = _strip_rel_prefix(pat)
        if not any(ch in p_norm for ch in "*?["):
            cand = root / p_norm
            if cand.is_file():
                try:
                    found.add(cand.relative_to(root).as_posix())
                except ValueError:
                    pass
    skip = {".git", "__pycache__", ".venv", "venv", "node_modules", ".claude"}
    runs_dir = str((cfg or {}).get("runs_dir") or "runs").strip("/").split("/")[0]
    if runs_dir:
        skip.add(runs_dir)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for fn in filenames:
            p = Path(dirpath) / fn
            try:
                rel = p.relative_to(root).as_posix()
            except ValueError:
                continue
            if any(_match_glob(rel, pat) for pat in patterns):
                found.add(rel)
    return sorted(found)


def list_evolve_blocks(root: Path, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """List all `region_locked_paths` files and their editable `# EVOLVE-BLOCK` spans."""
    root = Path(root).resolve()
    out: List[Dict[str, Any]] = []
    for rel in collect_region_locked_files(root, cfg):
        info = outer_skeleton_sha256(root / rel)
        out.append({
            "path": rel,
            "ok": info["ok"],
            "error": info["error"],
            "has_blocks": info["has_blocks"],
            "outer_sha256": info["outer_sha256"],
            "blocks": info["blocks"],
        })
    return out
