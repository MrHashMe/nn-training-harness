"""Zero-leakage filesystem iteration trace archive & BM25/regex search (`nnharness.traces`).

Implements the Meta-Harness filesystem trace pattern (`experiments/traces/<campaign>/iter_<NNNN>.json`)
backed by the canonical `nnharness._scrub` engine (write-time + config-fingerprinted read-time
defense-in-depth scrubbing) and ReDoS-hardened pure-stdlib regex & BM25-lite search.

Python 3.8+, pure standard library only.
"""
from __future__ import annotations

import collections
import json
import math
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ._common import atomic_write_json, is_finite_num, iso_now, load_config
from ._scrub import (
    is_sensitive_path as path_is_sensitive_for_trace,
    parse_diff_git_paths as _parse_diff_git_paths,
    path_or_suffix_sensitive,
    scrub_config_fingerprint,
    scrub_diff_text,
    scrub_obj as _scrub_obj,
    scrub_text as scrub_trace_text,
)

SCHEMA_TRACE = "nnharness.trace/v1"

_CAMPAIGN_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_TOKEN_RE = re.compile(r"[a-z0-9_]+")

_MAX_REGEX_PATTERN_LEN = 200
_MAX_REGEX_DEPTH = 8
_MAX_REGEX_REPEAT = 100
_MAX_REGEX_TOTAL_QUANTS = 5
_MAX_REGEX_WILDCARD_UNBOUNDED = 2

_TRACE_DOC_CACHE_LOCK = threading.Lock()
_TRACE_DOC_CACHE: "collections.OrderedDict[Tuple[str, int, int, int, str], Dict[str, Any]]" = collections.OrderedDict()
_MAX_TRACE_CACHE_ENTRIES = 4096

_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400


def _is_reparse_or_symlink(path: Path) -> bool:
    """Detect POSIX symlinks and Windows reparse points/junctions safely."""
    try:
        from . import _common as _cm  # type: ignore
        if hasattr(_cm, "is_reparse_or_symlink"):
            return bool(_cm.is_reparse_or_symlink(path))
    except ImportError:
        pass
    try:
        if path.is_symlink():
            return True
        st = os.lstat(str(path))
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
            return True
    except OSError:
        return False
    return False

__all__ = [
    "SCHEMA_TRACE",
    "path_is_sensitive_for_trace",
    "scrub_trace_text",
    "scrub_diff_text",
    "record_iteration_trace",
    "search_traces",
    "_parse_diff_git_paths",
]


def _validate_campaign(campaign: str) -> str:
    if not isinstance(campaign, str) or not campaign.strip():
        raise ValueError("campaign must be a non-empty string")
    c = campaign.strip()
    if "/" in c or "\\" in c or ".." in c or c.startswith(".") or "\x00" in c or not _CAMPAIGN_SAFE_RE.match(c):
        raise ValueError(f"invalid campaign name (path traversal blocked): {c!r}")
    return c


def record_iteration_trace(
    root: Path,
    *,
    campaign: str,
    iteration: int,
    commit: str,
    verdict: str,
    score: Any = None,
    delta: Optional[float] = None,
    diff_text: str = "",
    stdout_tail: str = "",
    stderr_tail: str = "",
    profiler: Optional[Dict[str, Any]] = None,
    hypothesis: str = "",
    failure_class: str = "clean",
    cfg: Optional[Dict[str, Any]] = None,
) -> Path:
    """Write a sealed-scrubbed iteration trace JSON bundle to `experiments/traces/<campaign>/iter_<NNNN>.json`."""
    root_p = Path(root).resolve()
    cname = _validate_campaign(campaign)
    cfg_eff = cfg if isinstance(cfg, dict) else load_config(root_p)

    it_num = max(0, int(iteration))
    clean_diff, redacted_files = scrub_diff_text(diff_text, cfg_eff, redact_paths=True)
    clean_stdout = scrub_trace_text(stdout_tail, cfg_eff, redact_paths=True)[-8000:]
    clean_stderr = scrub_trace_text(stderr_tail, cfg_eff, redact_paths=True)[-8000:]
    clean_hyp = scrub_trace_text(hypothesis, cfg_eff, redact_paths=True)[:1200]
    clean_prof = _scrub_obj(profiler, cfg_eff, redact_paths=True) if isinstance(profiler, dict) else None

    traces_dir = (root_p / "experiments" / "traces" / cname).resolve()
    traces_root = (root_p / "experiments" / "traces").resolve()
    if traces_dir.parent != traces_root:
        raise ValueError(f"campaign trace directory escaped experiments/traces: {cname!r}")
    traces_dir.mkdir(parents=True, exist_ok=True)

    trace_path = traces_dir / f"iter_{it_num:04d}.json"
    record: Dict[str, Any] = {
        "schema": SCHEMA_TRACE,
        "ts": round(time.time(), 3),
        "at": iso_now(),
        "campaign": cname,
        "iteration": it_num,
        "commit": str(commit or "").strip()[:64],
        "verdict": str(verdict or "unknown").strip().lower(),
        "score": score,
        "delta": round(float(delta), 8) if (delta is not None and is_finite_num(delta)) else None,
        "failure_class": str(failure_class or "clean").strip().lower(),
        "hypothesis": clean_hyp,
        "diff": clean_diff[:24000],
        "stdout_tail": clean_stdout,
        "stderr_tail": clean_stderr,
        "profiler": clean_prof,
        "sealed_scrubbed": True,
        "scrub_fingerprint": scrub_config_fingerprint(cfg_eff),
        "redacted_files_count": redacted_files,
    }
    atomic_write_json(trace_path, record, indent=2, sort_keys=True)
    return trace_path


def _parse_quantifier(pattern: str, pos: int) -> Tuple[Optional[Tuple[int, Optional[int]]], int]:
    """Parse regex quantifier at `pos` -> `((min_rep, max_rep_or_None), next_pos)`."""
    n = len(pattern)
    if pos >= n:
        return None, pos
    ch = pattern[pos]
    if ch == "*":
        end = pos + 1
        q: Tuple[int, Optional[int]] = (0, None)
    elif ch == "+":
        end = pos + 1
        q = (1, None)
    elif ch == "?":
        end = pos + 1
        q = (0, 1)
    elif ch == "{":
        m = re.match(r"\{(\d+)(?:,(\d*))?\}", pattern[pos:])
        if not m:
            return None, pos
        lo = int(m.group(1))
        hi_s = m.group(2)
        if hi_s is None:
            hi: Optional[int] = lo
        elif hi_s == "":
            hi = None
        else:
            hi = int(hi_s)
        if lo > _MAX_REGEX_REPEAT or (hi is not None and hi > _MAX_REGEX_REPEAT):
            raise ValueError(f"regex repeat bound exceeds safety cap ({_MAX_REGEX_REPEAT}): {m.group(0)!r}")
        end = pos + m.end()
        q = (lo, hi)
    else:
        return None, pos
    if end < n and pattern[end] == "?":
        end += 1
    return q, end


def _atoms_can_overlap(prev_kind: str, prev_sig: str, cur_kind: str, cur_sig: str) -> bool:
    if prev_kind == "wild" or cur_kind == "wild":
        return True
    if prev_kind == "group" or cur_kind == "group":
        return True
    if prev_sig == cur_sig:
        return True
    # Disjoint shorthand classes like \s vs \d or \s vs \w do not overlap
    if {prev_sig, cur_sig} in ({"\\s", "\\d"}, {"\\s", "\\w"}, {"\\d", "\\D"}, {"\\s", "\\S"}, {"\\w", "\\W"}):
        return False
    if prev_kind == "class" and cur_kind == "class":
        return True
    if prev_kind == "class" or cur_kind == "class":
        return True
    return False


def _compile_safe_regex(pattern: str) -> Any:
    """Validate and compile a trace-search regex fail-closed against exponential and polynomial ReDoS.

    Enforces:
    - Pattern length `<= 200`, group nesting depth `<= 8`, repeat bound `<= 100`
    - Total quantified atoms (unbounded `*`/`+`, `?`, AND bounded `{m,n}` with `n >= 2`) `<= 5`
    - Rejects backreferences, lookarounds, nested quantifiers in repeated groups,
      overlapping quantified alternations, and adjacent (including across optional atoms)
      overlapping variable quantifiers (closing `("a{1,50}b?" * 7 + "a{1,50}c")`).
    """
    if len(pattern) > _MAX_REGEX_PATTERN_LEN:
        raise ValueError(f"regex pattern exceeds {_MAX_REGEX_PATTERN_LEN} character safety limit")
    try:
        compiled = re.compile(pattern, re.I)
    except re.error as e:
        raise ValueError(f"invalid regex pattern {pattern!r}: {e}") from e

    n = len(pattern)
    stats = {"total_quants": 0, "wildcard_unbounded": 0}

    def _scan_expr(start: int, depth: int) -> Tuple[int, bool, List[Tuple[bool, Optional[str], bool]]]:
        if depth > _MAX_REGEX_DEPTH:
            raise ValueError(f"regex group nesting exceeds safety depth {_MAX_REGEX_DEPTH}")
        i = start
        expr_has_quant = False
        branches: List[Tuple[bool, Optional[str], bool]] = []

        branch_pure_lit = True
        branch_first: Optional[str] = None
        branch_can_empty = True
        # Track ALL wide variable atoms reachable across nullable/optional gaps (defeats `a+b*a+b*a+!` / `\w+\s*\w+\s*\w+!`)
        reachable_wides: List[Tuple[str, str]] = []

        def _finish_branch() -> None:
            nonlocal branch_pure_lit, branch_first, branch_can_empty, reachable_wides
            branches.append((branch_pure_lit, branch_first, branch_can_empty))
            branch_pure_lit = True
            branch_first = None
            branch_can_empty = True
            reachable_wides = []

        while i < n:
            ch = pattern[i]
            if ch == ")":
                if depth == 0:
                    raise ValueError(f"unmatched ')' in regex pattern {pattern!r}")
                _finish_branch()
                return i + 1, expr_has_quant, branches
            if ch == "|":
                _finish_branch()
                i += 1
                continue

            atom_kind = "lit"
            atom_sig = ""
            atom_can_empty = False
            inner_has_quant = False
            inner_branches: List[Tuple[bool, Optional[str], bool]] = []
            lit_ch: Optional[str] = None

            if ch == "\\":
                if i + 1 >= n:
                    raise ValueError("dangling escape in regex pattern")
                nxt = pattern[i + 1]
                if nxt.isdigit() and nxt != "0":
                    raise ValueError("regex backreferences (\\1..\\9) are disallowed for safety")
                if nxt in ("b", "B", "A", "Z"):
                    atom_kind = "anchor"
                    atom_can_empty = True
                elif nxt in ("s", "S", "d", "D", "w", "W"):
                    atom_kind = "class"
                    atom_sig = "\\" + nxt
                else:
                    atom_kind = "lit"
                    lit_ch = nxt.lower()
                    atom_sig = lit_ch
                i += 2
            elif ch == "[":
                j = i + 1
                if j < n and pattern[j] == "^":
                    j += 1
                if j < n and pattern[j] == "]":
                    j += 1
                while j < n:
                    if pattern[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if pattern[j] == "]":
                        j += 1
                        break
                    j += 1
                cls_body = pattern[i:j]
                is_wild_cls = any(pair in cls_body for pair in ("\\s\\S", "\\S\\s", "\\w\\W", "\\W\\w", "\\d\\D", "\\D\\d"))
                atom_kind = "wild" if is_wild_cls else "class"
                atom_sig = cls_body
                i = j
            elif ch == ".":
                atom_kind = "wild"
                atom_sig = "."
                i += 1
            elif ch in ("^", "$"):
                atom_kind = "anchor"
                atom_can_empty = True
                i += 1
            elif ch == "(":
                j = i + 1
                if j < n and pattern[j] == "?":
                    if pattern.startswith("(?P=", i):
                        raise ValueError("regex named backreferences are disallowed for safety")
                    if pattern.startswith(("(?=", "(?!", "(?<=", "(?<!"), i):
                        raise ValueError("regex lookarounds are disallowed in trace search for ReDoS safety")
                    if pattern.startswith("(?:", i):
                        j = i + 3
                    elif pattern.startswith("(?P<", i):
                        gt = pattern.find(">", i + 4)
                        if gt < 0:
                            raise ValueError("unclosed named group in regex")
                        j = gt + 1
                    else:
                        m_fl = re.match(r"\(\?[aiLmsux]+(?:-[imsx]+)?([:)])", pattern[i:])
                        if not m_fl:
                            raise ValueError(f"unsupported regex group construct near {pattern[i:i+8]!r}")
                        if m_fl.group(1) == ")":
                            i += m_fl.end()
                            continue
                        j = i + m_fl.end()
                end_grp, inner_has_quant, inner_branches = _scan_expr(j, depth + 1)
                atom_kind = "group"
                atom_sig = pattern[i:end_grp]
                atom_can_empty = any(b[2] for b in inner_branches)
                i = end_grp
            elif ch in ("*", "+", "?"):
                raise ValueError(f"unexpected quantifier {ch!r} in regex")
            else:
                atom_kind = "lit"
                lit_ch = ch.lower()
                atom_sig = lit_ch
                i += 1

            q, next_i = _parse_quantifier(pattern, i)
            i = next_i

            if q is not None:
                lo, hi = q
                expr_has_quant = True
                is_repeating = (hi is None) or (hi > 1)
                is_variable = (hi is None) or (hi >= 2) or (lo == 0)
                is_wide = (hi is None) or (hi - lo >= 2)
                if is_variable:
                    stats["total_quants"] += 1
                    if stats["total_quants"] > _MAX_REGEX_TOTAL_QUANTS:
                        raise ValueError(
                            f"regex exceeds max {_MAX_REGEX_TOTAL_QUANTS} quantified atoms (ReDoS guard)"
                        )
                if hi is None and atom_kind == "wild":
                    stats["wildcard_unbounded"] += 1
                    if stats["wildcard_unbounded"] > _MAX_REGEX_WILDCARD_UNBOUNDED:
                        raise ValueError("regex has too many unbounded wildcards (ReDoS guard)")

                if atom_kind == "group" and is_repeating:
                    if inner_has_quant:
                        raise ValueError("nested quantifiers inside a repeated group are disallowed (ReDoS guard)")
                    if atom_can_empty:
                        raise ValueError("repeating a potentially empty group is disallowed (ReDoS guard)")
                    if len(inner_branches) > 1:
                        seen_firsts = set()
                        for is_lit, fch, can_emp in inner_branches:
                            if (not is_lit) or can_emp or (fch is None) or (fch in seen_firsts):
                                raise ValueError("overlapping quantified alternation is disallowed (ReDoS guard)")
                            seen_firsts.add(fch)

                if is_wide:
                    if any(_atoms_can_overlap(pk, ps, atom_kind, atom_sig) for pk, ps in reachable_wides):
                        raise ValueError("adjacent overlapping variable quantifiers are disallowed (ReDoS guard)")
                    if lo > 0 and not atom_can_empty:
                        reachable_wides = [(atom_kind, atom_sig)]
                    else:
                        reachable_wides.append((atom_kind, atom_sig))
                elif lo > 0 and not atom_can_empty:
                    reachable_wides = []

                if lo == 0:
                    atom_can_empty = True
                branch_pure_lit = False
            else:
                if inner_has_quant:
                    expr_has_quant = True
                    if any(_atoms_can_overlap(pk, ps, atom_kind, atom_sig) for pk, ps in reachable_wides):
                        raise ValueError("adjacent overlapping variable quantifiers are disallowed (ReDoS guard)")
                    if atom_can_empty:
                        reachable_wides.append((atom_kind, atom_sig))
                    else:
                        reachable_wides = [(atom_kind, atom_sig)]
                elif atom_kind != "anchor" and not atom_can_empty:
                    reachable_wides = []
                if atom_kind == "lit" and lit_ch is not None:
                    if branch_first is None:
                        branch_first = lit_ch
                elif atom_kind != "anchor":
                    branch_pure_lit = False

            if not atom_can_empty:
                branch_can_empty = False

        _finish_branch()
        return i, expr_has_quant, branches

    _scan_expr(0, 0)
    return compiled


def _extract_snippet(blob: str, needle_pos: int, max_chars: int) -> str:
    if not blob:
        return ""
    cap = max(40, int(max_chars))
    if len(blob) <= cap:
        return blob
    if needle_pos < 0:
        return blob[:cap - 3] + "..."
    half = cap // 2
    start = max(0, needle_pos - half)
    end = min(len(blob), start + cap)
    if end - start < cap:
        start = max(0, end - cap)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(blob) else ""
    return prefix + blob[start:end] + suffix


def _load_trace_doc(tf: Path, root_p: Path, cfg_eff: Dict[str, Any], cur_fp: str) -> Optional[Dict[str, Any]]:
    # Reject symlinks / Windows reparse points on trace file or its parent directory (prevents .env/sealed leaks)
    if _is_reparse_or_symlink(tf) or _is_reparse_or_symlink(tf.parent):
        return None
    traces_root = (root_p / "experiments" / "traces").resolve()
    try:
        real_tf = tf.resolve()
        real_tf.relative_to(traces_root)
    except (OSError, ValueError):
        return None
    try:
        rel_root = real_tf.relative_to(root_p).as_posix()
    except ValueError:
        return None
    if path_is_sensitive_for_trace(rel_root, cfg_eff) or path_or_suffix_sensitive(str(real_tf), cfg_eff):
        return None

    try:
        st = real_tf.stat()
    except OSError:
        return None
    mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
    ino = int(getattr(st, "st_ino", 0))
    cache_key = (str(real_tf), ino, int(st.st_size), mtime_ns, cur_fp)
    with _TRACE_DOC_CACHE_LOCK:
        hit = _TRACE_DOC_CACHE.get(cache_key)
        if hit is not None:
            _TRACE_DOC_CACHE.move_to_end(cache_key)
            return hit

    try:
        raw = json.loads(real_tf.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None

    v_str = str(raw.get("verdict") or "unknown").strip().lower()
    fc_str = str(raw.get("failure_class") or "clean").strip().lower()

    # Always run defense-in-depth read-time scrubbing on every disk read (never trust on-disk
    # `sealed_scrubbed: true` or a forged public `scrub_fingerprint`); repeat queries stay fast
    # via the in-process RAM `_TRACE_DOC_CACHE` keyed by `(path, ino, size, mtime_ns, cur_fp)`.
    clean_diff, _ = scrub_diff_text(str(raw.get("diff") or ""), cfg_eff, redact_paths=True)
    clean_hyp = scrub_trace_text(str(raw.get("hypothesis") or ""), cfg_eff, redact_paths=True)
    clean_out = scrub_trace_text(str(raw.get("stdout_tail") or ""), cfg_eff, redact_paths=True)
    clean_err = scrub_trace_text(str(raw.get("stderr_tail") or ""), cfg_eff, redact_paths=True)
    clean_prof_s = json.dumps(_scrub_obj(raw.get("profiler"), cfg_eff, redact_paths=True), sort_keys=True) if raw.get("profiler") else ""

    searchable = "\n".join(
        part for part in (
            clean_hyp,
            clean_diff,
            clean_err,
            clean_out,
            clean_prof_s,
            f"verdict={v_str} failure_class={fc_str}",
        )
        if part
    )
    try:
        rel_p = tf.relative_to(root_p).as_posix()
    except ValueError:
        rel_p = tf.as_posix()

    doc = {
        "campaign": str(raw.get("campaign") or tf.parent.name),
        "iteration": int(raw.get("iteration") or 0),
        "ts": float(raw.get("ts") or 0.0),
        "commit": str(raw.get("commit") or ""),
        "verdict": v_str,
        "score": raw.get("score"),
        "delta": raw.get("delta"),
        "failure_class": fc_str,
        "hypothesis": clean_hyp,
        "searchable": searchable,
        "tokens": _TOKEN_RE.findall(searchable.lower()),
        "trace_path": rel_p,
    }
    with _TRACE_DOC_CACHE_LOCK:
        if cache_key in _TRACE_DOC_CACHE:
            _TRACE_DOC_CACHE.move_to_end(cache_key)
        else:
            while len(_TRACE_DOC_CACHE) >= _MAX_TRACE_CACHE_ENTRIES:
                _TRACE_DOC_CACHE.popitem(last=False)
        _TRACE_DOC_CACHE[cache_key] = doc
    return doc


def search_traces(
    root: Path,
    *,
    query: str = "",
    campaign: Optional[str] = None,
    verdict: Optional[str] = None,
    failure_class: Optional[str] = None,
    regex: bool = False,
    limit: int = 10,
    max_snippet_chars: int = 600,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Strictly read-only BM25-lite / regex search over `experiments/traces/`, re-scrubbing on read when needed."""
    root_p = Path(root).resolve()
    cfg_eff = cfg if isinstance(cfg, dict) else load_config(root_p)
    traces_root = (root_p / "experiments" / "traces").resolve()
    lim = max(1, min(int(limit), 100))
    snip_cap = max(80, min(int(max_snippet_chars), 4000))

    target_files: List[Path] = []
    if campaign is not None:
        cname = _validate_campaign(campaign)
        cdir = (traces_root / cname).resolve()
        if cdir.parent != traces_root:
            raise ValueError(f"campaign escapes traces root: {cname!r}")
        if cdir.is_dir():
            target_files = sorted(cdir.glob("iter_*.json"))
    elif traces_root.is_dir():
        target_files = sorted(traces_root.glob("*/iter_*.json"))

    want_verdict = str(verdict).strip().lower() if verdict else None
    want_fc = str(failure_class).strip().lower() if failure_class else None

    rx = None
    q_str = str(query or "").strip()
    if regex and q_str:
        rx = _compile_safe_regex(q_str)

    cur_fp = scrub_config_fingerprint(cfg_eff)
    docs: List[Dict[str, Any]] = []
    for tf in target_files:
        doc = _load_trace_doc(tf, root_p, cfg_eff, cur_fp)
        if doc is None:
            continue
        if want_verdict and doc["verdict"] != want_verdict:
            continue
        if want_fc and doc["failure_class"] != want_fc:
            continue
        docs.append(doc)

    scored: List[Tuple[float, float, int, Dict[str, Any], int]] = []
    if not q_str:
        for d in docs:
            scored.append((1.0, d["ts"], d["iteration"], d, 0))
    elif rx is not None:
        for d in docs:
            ms = list(rx.finditer(d["searchable"]))
            if not ms:
                continue
            scored.append((float(len(ms)), d["ts"], d["iteration"], d, ms[0].start()))
    else:
        q_toks = _TOKEN_RE.findall(q_str.lower())
        if not q_toks:
            for d in docs:
                scored.append((1.0, d["ts"], d["iteration"], d, 0))
        else:
            n_docs = max(1, len(docs))
            doc_tok_lists: List[List[str]] = [d["tokens"] for d in docs]
            avgdl = sum(len(tl) for tl in doc_tok_lists) / float(n_docs) if doc_tok_lists else 1.0
            avgdl = max(avgdl, 1.0)
            df: Dict[str, int] = {}
            q_uniq = set(q_toks)
            for tl in doc_tok_lists:
                present = set(tl) & q_uniq
                for t in present:
                    df[t] = df.get(t, 0) + 1

            k1, b = 1.2, 0.75
            for d, tl in zip(docs, doc_tok_lists):
                if not tl:
                    continue
                tf_map: Dict[str, int] = {}
                for t in tl:
                    if t in q_uniq:
                        tf_map[t] = tf_map.get(t, 0) + 1
                if not tf_map:
                    continue
                dl = float(len(tl))
                bm25 = 0.0
                for t in q_toks:
                    term_freq = tf_map.get(t, 0)
                    if term_freq <= 0:
                        continue
                    idf = math.log(1.0 + (n_docs - df.get(t, 0) + 0.5) / (df.get(t, 0) + 0.5))
                    bm25 += idf * (term_freq * (k1 + 1.0)) / (term_freq + k1 * (1.0 - b + b * dl / avgdl))
                if bm25 > 0.0:
                    low = d["searchable"].lower()
                    first_pos = -1
                    for t in q_toks:
                        idx = low.find(t)
                        if idx >= 0 and (first_pos < 0 or idx < first_pos):
                            first_pos = idx
                    scored.append((bm25, d["ts"], d["iteration"], d, first_pos))

    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    matches: List[Dict[str, Any]] = []
    for rel_score, _ts, _it, d, pos in scored[:lim]:
        matches.append({
            "campaign": d["campaign"],
            "iteration": d["iteration"],
            "commit": d["commit"],
            "verdict": d["verdict"],
            "score": d["score"],
            "delta": d["delta"],
            "failure_class": d["failure_class"],
            "hypothesis": d["hypothesis"],
            "relevance": round(rel_score, 4),
            "snippet": _extract_snippet(d["searchable"], pos, snip_cap),
            "trace_path": d["trace_path"],
        })

    return {
        "ok": True,
        "query": q_str,
        "regex": bool(regex),
        "total_scanned": len(docs),
        "total_matched": len(scored),
        "sealed_scrubbed": True,
        "matches": matches,
    }
