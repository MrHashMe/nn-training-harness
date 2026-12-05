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

import ast
import hashlib
import io
import os
import re
import tokenize
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ._common import match_glob as _canonical_match_glob
from ._common import strip_rel_prefix as _strip_rel_prefix

_START_PREFIX_RE = re.compile(r"^\s*(?:#|//)\s*EVOLVE-BLOCK-START(?:\b|[:\s]|$)")
_END_PREFIX_RE = re.compile(r"^\s*(?:#|//)\s*EVOLVE-BLOCK-END(?:\b|[:\s]|$)")
_START_RE = re.compile(r"^\s*(?:#|//)\s*EVOLVE-BLOCK-START(?:\s*:\s*([A-Za-z0-9_.\-/]+))?\s*$")
_END_RE = re.compile(r"^\s*(?:#|//)\s*EVOLVE-BLOCK-END(?:\s*:\s*([A-Za-z0-9_.\-/]+))?\s*$")

_BODY_SENTINEL = "\x00EVOLVE-BLOCK-BODY\x00"


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _match_glob(rel: str, pattern: str) -> bool:
    """Match relative POSIX path against glob pattern preserving directory prefixes (`src/**/*.py`)."""
    return _canonical_match_glob(rel, pattern)


def _has_trailing_line_continuation(line: str) -> bool:
    """Return True if `line` ends with an odd number of backslashes (C/Python line continuation)."""
    stripped = line.rstrip("\r\n")
    bs = 0
    i = len(stripped) - 1
    while i >= 0 and stripped[i] == "\\":
        bs += 1
        i -= 1
    return (bs % 2) == 1


def _block_region_map(total_lines: int, blocks: Sequence[Dict[str, Any]]) -> Tuple[List[int], Dict[int, int]]:
    """Map 1-based line numbers -> region id (`0`=outer, `k`=inside block k, `-k`=marker line of block k)."""
    regions = [0] * (total_lines + 1)
    inner_to_block: Dict[int, int] = {}
    for idx, blk in enumerate(blocks, start=1):
        s_ln = int(blk["start_line"])
        e_ln = int(blk["end_line"])
        if 1 <= s_ln <= total_lines:
            regions[s_ln] = -idx
        if 1 <= e_ln <= total_lines:
            regions[e_ln] = -idx
        for ln in range(s_ln + 1, e_ln):
            if 1 <= ln <= total_lines:
                regions[ln] = idx
                inner_to_block[ln] = idx
    return regions, inner_to_block


def _extract_python_outer_tokens(
    norm_text: str,
    blocks: Sequence[Dict[str, Any]],
) -> Tuple[bool, Optional[str], List[Tuple[int, str, int]]]:
    """Tokenize full Python file, verify no token crosses block boundaries, and return outer token signature."""
    lines = norm_text.split("\n")
    regions, _ = _block_region_map(len(lines), blocks)
    outer_tokens: List[Tuple[int, str, int]] = []
    skip_types = {
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENDMARKER,
    }
    if hasattr(tokenize, "ENCODING"):
        skip_types.add(tokenize.ENCODING)
    try:
        for tok in tokenize.generate_tokens(io.StringIO(norm_text + "\n").readline):
            s_ln = tok.start[0]
            e_ln = tok.end[0]
            if tok.type in (tokenize.ENDMARKER,):
                continue
            if 1 <= s_ln <= len(lines) and 1 <= e_ln <= len(lines):
                reg_s = regions[s_ln]
                if e_ln != s_ln:
                    for ln in range(s_ln, e_ln + 1):
                        if regions[ln] != reg_s:
                            return (
                                False,
                                f"lexical token ({tokenize.tok_name.get(tok.type, tok.type)}) "
                                f"spans across EVOLVE-BLOCK boundary (lines {s_ln}-{e_ln})",
                                [],
                            )
                if reg_s <= 0 and tok.type not in skip_types:
                    outer_tokens.append((tok.type, tok.string, tok.start[1]))
    except (tokenize.TokenError, IndentationError) as exc:
        return False, f"unclosed string/delimiter or indentation error in Python source: {exc}", []
    return True, None, outer_tokens


def _check_python_block_neutrality(
    norm_text: str,
    lines: List[str],
    blocks: Sequence[Dict[str, Any]],
) -> Optional[str]:
    """Enforce standalone per-block Python lexical neutrality + full-file token & AST ownership invariants."""
    open_delims = {"(": ")", "[": "]", "{": "}"}
    close_delims = {")": "(", "]": "[", "}": "{"}

    for blk in blocks:
        s_ln = int(blk["start_line"])
        e_ln = int(blk["end_line"])
        bname = str(blk["name"])
        body_lines = lines[s_ln : e_ln - 1]
        if not body_lines:
            continue
        if _has_trailing_line_continuation(body_lines[-1]):
            return f"EVOLVE-BLOCK {bname!r} ends with trailing line continuation '\\' escaping block boundary"

        body_text = "\n".join(body_lines) + "\n"
        stack: List[str] = []
        try:
            for tok in tokenize.generate_tokens(io.StringIO(body_text).readline):
                if tok.type == tokenize.OP:
                    if tok.string in open_delims:
                        stack.append(tok.string)
                    elif tok.string in close_delims:
                        if not stack or stack[-1] != close_delims[tok.string]:
                            return (
                                f"EVOLVE-BLOCK {bname!r} has unmatched closing delimiter {tok.string!r}"
                            )
                        stack.pop()
        except (tokenize.TokenError, IndentationError) as exc:
            return f"EVOLVE-BLOCK {bname!r} violates lexical neutrality: {exc}"
        if stack:
            return f"EVOLVE-BLOCK {bname!r} leaves unclosed delimiter(s) {stack!r} crossing block boundary"

    ok_tok, err_tok, _ = _extract_python_outer_tokens(norm_text, blocks)
    if not ok_tok:
        return err_tok

    # AST ownership check when text parses as Python: no block-origin AST node may swallow/decorate outer code
    try:
        tree = ast.parse(norm_text)
    except SyntaxError:
        tree = None

    if tree is not None:
        _, inner_to_block = _block_region_map(len(lines), blocks)
        for node in ast.walk(tree):
            n_ln = getattr(node, "lineno", None)
            if n_ln is None:
                continue
            n_end = getattr(node, "end_lineno", n_ln)
            blk_id = inner_to_block.get(n_ln)
            if blk_id is not None:
                if n_end is not None and inner_to_block.get(n_end) != blk_id:
                    return (
                        f"AST node {type(node).__name__} starting inside EVOLVE-BLOCK (line {n_ln}) "
                        f"extends across block boundary to line {n_end}"
                    )
                for child in ast.iter_child_nodes(node):
                    c_ln = getattr(child, "lineno", None)
                    if c_ln is not None and inner_to_block.get(c_ln) != blk_id:
                        return (
                            f"AST node {type(node).__name__} inside EVOLVE-BLOCK (line {n_ln}) "
                            f"encloses outer frozen code at line {c_ln}"
                        )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                for dec in getattr(node, "decorator_list", ()) or ():
                    d_ln = getattr(dec, "lineno", None)
                    if d_ln is not None and d_ln in inner_to_block:
                        return (
                            f"decorator inside EVOLVE-BLOCK (line {d_ln}) attaches to outer "
                            f"{type(node).__name__} {node.name!r} (line {n_ln})"
                        )
    return None


def _scan_c_family_file(lines: List[str]) -> Tuple[List[int], List[bool], List[str]]:
    """Scan C/CUDA/JS/TS/Rust source line-by-line tracking multi-line comments, strings, raw strings, and `\\`.

    Returns `(state_after_line, line_cont_after_line, outer_tokens_per_line)` indexed 0..len(lines)-1.
    Lexical state codes: 0=NORMAL, 1=BLOCK_COMMENT, 2=DQ_STR, 3=SQ_STR, 4=TEMPLATE_STR, 5=RAW_STR.
    """
    state = 0
    raw_end = ""
    line_cont = False
    in_line_comment_cont = False

    states_after: List[int] = []
    conts_after: List[bool] = []
    stripped_code: List[str] = []

    for line in lines:
        i = 0
        n = len(line)
        code_chars: List[str] = []
        if in_line_comment_cont:
            in_line_comment_cont = _has_trailing_line_continuation(line)
            states_after.append(state)
            conts_after.append(in_line_comment_cont)
            stripped_code.append("")
            continue

        line_cont = False
        while i < n:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ""
            if state == 0:
                if ch == "/" and nxt == "/":
                    in_line_comment_cont = _has_trailing_line_continuation(line[i:])
                    break
                if ch == "/" and nxt == "*":
                    state = 1
                    i += 2
                    continue
                # C++/CUDA raw string literal: R"delim(...)delim"
                if ch == "R" and nxt == '"' and (i == 0 or not (line[i - 1].isalnum() or line[i - 1] == "_")):
                    paren = line.find("(", i + 2)
                    if paren != -1:
                        delim = line[i + 2 : paren]
                        if len(delim) <= 16 and not any(c in delim for c in " \t\r\n()\\"):
                            state = 5
                            raw_end = ")" + delim + '"'
                            i = paren + 1
                            continue
                # Rust raw string literal: r#"..."# (with >=1 '#')
                if ch == "r" and nxt == "#" and (i == 0 or not (line[i - 1].isalnum() or line[i - 1] == "_")):
                    j = i + 1
                    while j < n and line[j] == "#":
                        j += 1
                    if j < n and line[j] == '"':
                        hashes = j - (i + 1)
                        state = 5
                        raw_end = '"' + ("#" * hashes)
                        i = j + 1
                        continue
                if ch == '"':
                    state = 2
                    code_chars.append('"')
                    i += 1
                    continue
                if ch == "'":
                    state = 3
                    code_chars.append("'")
                    i += 1
                    continue
                if ch == "`":
                    state = 4
                    code_chars.append("`")
                    i += 1
                    continue
                code_chars.append(ch)
                i += 1
            elif state == 1:  # /* ... */
                if ch == "*" and nxt == "/":
                    state = 0
                    i += 2
                else:
                    i += 1
            elif state in (2, 3, 4):
                quote = '"' if state == 2 else ("'" if state == 3 else "`")
                if ch == "\\":
                    if i + 1 < n:
                        i += 2
                    else:
                        line_cont = True
                        i += 1
                    continue
                if ch == quote:
                    state = 0
                i += 1
            elif state == 5:  # raw string
                end_pos = line.find(raw_end, i)
                if end_pos != -1:
                    state = 0
                    i = end_pos + len(raw_end)
                    raw_end = ""
                else:
                    break

        if state == 0 and not in_line_comment_cont:
            line_cont = _has_trailing_line_continuation(line)
        elif state in (2, 3) and not line_cont:
            # Unterminated single-line "..." or '...' without trailing backslash stays non-zero to fail closed
            pass

        states_after.append(state)
        conts_after.append(line_cont or in_line_comment_cont)
        stripped_code.append("".join(code_chars))

    return states_after, conts_after, stripped_code


def _check_c_family_block_neutrality(
    lines: List[str],
    blocks: Sequence[Dict[str, Any]],
) -> Optional[str]:
    """Enforce C/CUDA/JS/TS/Rust per-block lexical neutrality (no `/*`, raw-string, `\\`, or delimiter bleed)."""
    states_after, conts_after, _ = _scan_c_family_file(lines)
    open_delims = {"(": ")", "[": "]", "{": "}"}
    close_delims = {")": "(", "]": "[", "}": "{"}

    for blk in blocks:
        s_ln = int(blk["start_line"])
        e_ln = int(blk["end_line"])
        bname = str(blk["name"])

        entry_state = states_after[s_ln - 2] if s_ln >= 2 else 0
        entry_cont = conts_after[s_ln - 2] if s_ln >= 2 else False
        if entry_state != 0 or entry_cont:
            return f"EVOLVE-BLOCK {bname!r} starts inside an unclosed comment, string, or line continuation"

        body_lines = lines[s_ln : e_ln - 1]
        if not body_lines:
            continue

        # Exit state at last line of block body MUST return to lexical state 0 with no line continuation
        exit_idx = e_ln - 2
        if states_after[exit_idx] != 0 or conts_after[exit_idx]:
            return (
                f"EVOLVE-BLOCK {bname!r} violates lexical neutrality "
                f"(unclosed block comment, string, raw string, or trailing '\\' crossing block boundary)"
            )

        # Standalone scan of block body for delimiter balance outside strings/comments
        b_states, b_conts, b_code = _scan_c_family_file(body_lines)
        if b_states[-1] != 0 or b_conts[-1]:
            return f"EVOLVE-BLOCK {bname!r} leaves unclosed lexical construct at block end"
        stack: List[str] = []
        for cline in b_code:
            for ch in cline:
                if ch in open_delims:
                    stack.append(ch)
                elif ch in close_delims:
                    if not stack or stack[-1] != close_delims[ch]:
                        return f"EVOLVE-BLOCK {bname!r} has unmatched closing delimiter {ch!r}"
                    stack.pop()
        if stack:
            return f"EVOLVE-BLOCK {bname!r} leaves unclosed delimiter(s) {stack!r} crossing block boundary"

    return None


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
    block_styles: Set[str] = set()
    in_block = False
    cur_name: Optional[str] = None
    cur_explicit_name: Optional[str] = None
    cur_start: int = 0
    cur_style: str = "hash"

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
            cur_style = "slash" if line.lstrip().startswith("//") else "hash"
            block_styles.add(cur_style)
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

    # Enforce per-block lexical neutrality (RT-P0-02: defeats triple-quote & /* ... */ multi-block swallows)
    if blocks:
        lex_err: Optional[str] = None
        if "slash" in block_styles:
            lex_err = _check_c_family_block_neutrality(lines, blocks)
        if lex_err is None and "hash" in block_styles:
            lex_err = _check_python_block_neutrality(norm, lines, blocks)
        if lex_err is not None:
            return {
                "ok": False,
                "error": lex_err,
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

    # Verify outer token-stream & Python syntax invariance across the full file (RT-P0-02)
    old_norm = _normalize_newlines(old_text)
    new_norm = _normalize_newlines(new_text)
    old_lines = old_norm.split("\n")
    new_lines = new_norm.split("\n")
    uses_slash = any(
        old_lines[int(b["start_line"]) - 1].lstrip().startswith("//")
        for b in old_p["blocks"]
        if 1 <= int(b["start_line"]) <= len(old_lines)
    )
    if uses_slash:
        st_old, ct_old, code_old = _scan_c_family_file(old_lines)
        st_new, ct_new, code_new = _scan_c_family_file(new_lines)
        reg_old, _ = _block_region_map(len(old_lines), old_p["blocks"])
        reg_new, _ = _block_region_map(len(new_lines), new_p["blocks"])
        sig_old = [(st_old[i], ct_old[i], code_old[i]) for i in range(len(old_lines)) if reg_old[i + 1] <= 0]
        sig_new = [(st_new[i], ct_new[i], code_new[i]) for i in range(len(new_lines)) if reg_new[i + 1] <= 0]
        if sig_old != sig_new:
            return {
                "allowed": False,
                "reason": "Proposed edit alters lexical state or outer code outside EVOLVE-BLOCK regions.",
                "changed_outside": True,
            }
    else:
        old_is_py = False
        try:
            ast.parse(old_norm)
            old_is_py = True
        except SyntaxError:
            old_is_py = False
        if old_is_py:
            try:
                ast.parse(new_norm)
            except SyntaxError as exc:
                return {
                    "allowed": False,
                    "reason": f"Proposed edit introduces Python syntax error across EVOLVE-BLOCK boundary: {exc}",
                    "changed_outside": True,
                }
        ok_o, err_o, toks_o = _extract_python_outer_tokens(old_norm, old_p["blocks"])
        ok_n, err_n, toks_n = _extract_python_outer_tokens(new_norm, new_p["blocks"])
        if not ok_o or not ok_n:
            return {
                "allowed": False,
                "reason": f"Proposed edit breaks lexical neutrality: {err_n or err_o}",
                "changed_outside": True,
            }
        if toks_o != toks_n:
            return {
                "allowed": False,
                "reason": "Proposed edit alters tokenized outer frozen code outside # EVOLVE-BLOCK regions.",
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
