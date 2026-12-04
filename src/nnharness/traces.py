"""Zero-leakage filesystem iteration trace archive & BM25/regex search (`nnharness.traces`).

Implements the Meta-Harness filesystem trace pattern (`experiments/traces/<campaign>/iter_<NNNN>.json`)
with mechanical write-time AND read-time defense-in-depth scrubbing of:
  - configured `sealed_paths` (including non-ASCII C-quoted git diff headers),
  - `.env` / `.env.*` secret files,
  - OpenSSH / PEM signing keys (`*_ed25519*`, `*.pem`, `*.key`, `signing_key*`, private key blocks),
  - inline credential assignments and configured `sealed_tokens`.

Python 3.8+, pure standard library only.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .alerts import load_config, path_is_sealed, unescape_git_path

SCHEMA_TRACE = "nnharness.trace/v1"

_CAMPAIGN_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_TOKEN_RE = re.compile(r"[a-z0-9_]+")

_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.M,
)
_INLINE_SECRET_RE = re.compile(
    r"\b((?:OPENAI|ANTHROPIC|GEMINI|GOOGLE|HF|HUGGINGFACE|GITHUB|AWS|AZURE|GCP|SLURM|NN)?_?"
    r"(?:API_?KEY|ACCESS_?KEY|SECRET_?KEY|SECRET|AUTH_?TOKEN|ACCESS_?TOKEN|PRIVATE_?KEY|PASSWORD|PASSWD)"
    r"\s*[:=]\s*['\"]?)([^\s'\",;}{]+)",
    re.I,
)
_BARE_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"sk-(?:proj|svcacct|admin|ant)-[A-Za-z0-9_-]{8,}|"
    r"sk-[A-Za-z0-9_-]{16,}|"
    r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{12,}|"
    r"github_pat_[A-Za-z0-9_]{12,}|"
    r"(?:AKIA|ASIA)[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{20,}|"
    r"hf_[A-Za-z0-9]{16,}|"
    r"xox[baprs]-[0-9A-Za-z-]{10,}"
    r")(?![A-Za-z0-9_-])"
)
_BEARER_SECRET_RE = re.compile(
    r"(Authorization\s*:\s*Bearer\s+)([^\s'\"`,;}{]{8,})",
    re.I,
)
_SIGNING_KEY_BASENAME_RE = re.compile(
    r"(?:^|/)(?:id_(?:ed25519|rsa|ecdsa|dsa)|[^/]*_ed25519(?:\.pub)?|[^/]*signing[_-]?key[^/]*|allowed_signers|[^/]+\.(?:pem|key|p12|pfx))$",
    re.I,
)
_QUOTED_PATH_RE = re.compile(r"""(['"])([^'"\r\n]{1,260}[/\\][^'"\r\n]{1,260})\1""")
_PATH_TOKEN_RE = re.compile(
    r"""(?:[A-Za-z]:)?(?:[^\s'"`<>()\[\]{},;:]*/[^\s'"`<>()\[\]{},;:]+|"""
    r"""[^\s'"`<>()\[\]{},;:]*\\[^\s'"`<>()\[\]{},;:]+|"""
    r"""(?<![A-Za-z0-9_])\.env(?:\.[A-Za-z0-9._-]+)?)"""
)
_MAX_REGEX_PATTERN_LEN = 200
_MAX_REGEX_DEPTH = 8
_MAX_REGEX_REPEAT = 100
_MAX_REGEX_UNBOUNDED = 8
_MAX_REGEX_WILDCARD_UNBOUNDED = 3


def _iso(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() if ts is None else ts))


def _validate_campaign(campaign: str) -> str:
    if not isinstance(campaign, str) or not campaign.strip():
        raise ValueError("campaign must be a non-empty string")
    c = campaign.strip()
    if "/" in c or "\\" in c or ".." in c or c.startswith(".") or "\x00" in c or not _CAMPAIGN_SAFE_RE.match(c):
        raise ValueError(f"invalid campaign name (path traversal blocked): {c!r}")
    return c


def path_is_sensitive_for_trace(rel_path: str, cfg: Optional[Dict[str, Any]] = None) -> bool:
    """Return True if `rel_path` is a sealed path, `.env*`, or signing/private key file."""
    norm = unescape_git_path(str(rel_path or "").strip()).replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm:
        return False
    if path_is_sealed(norm, cfg):
        return True
    if _SIGNING_KEY_BASENAME_RE.search(norm):
        return True
    return False


def _strip_diff_prefix(tok: str) -> str:
    p = unescape_git_path(tok.strip())
    if p == "/dev/null":
        return ""
    if len(p) >= 2 and p[1] == "/" and p[0] in ("a", "b", "i", "w", "c", "o"):
        return p[2:]
    return p


def _parse_diff_git_paths(header_line: str) -> Tuple[str, str]:
    rest = header_line[len("diff --git "):].strip()
    if rest.startswith('"'):
        i = 1
        n = len(rest)
        while i < n:
            if rest[i] == "\\" and i + 1 < n:
                i += 2
                continue
            if rest[i] == '"':
                i += 1
                break
            i += 1
        return _strip_diff_prefix(rest[:i]), _strip_diff_prefix(rest[i:].strip())
    idx_qb = rest.find(' "')
    if idx_qb > 0 and rest.endswith('"'):
        return _strip_diff_prefix(rest[:idx_qb]), _strip_diff_prefix(rest[idx_qb + 1:])
    if " b/" in rest:
        left, right = rest.split(" b/", 1)
        return _strip_diff_prefix(left), _strip_diff_prefix("b/" + right)
    parts = rest.split()
    if len(parts) >= 2:
        return _strip_diff_prefix(parts[0]), _strip_diff_prefix(parts[1])
    return _strip_diff_prefix(rest), _strip_diff_prefix(rest)


def _path_or_suffix_sensitive(raw_path: str, cfg: Optional[Dict[str, Any]] = None) -> bool:
    norm = unescape_git_path(str(raw_path or "").strip()).replace("\\", "/")
    if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
        norm = norm[2:]
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm:
        return False
    if path_is_sensitive_for_trace(norm, cfg):
        return True
    parts = [p for p in norm.split("/") if p]
    for i in range(1, len(parts)):
        sub = "/".join(parts[i:])
        if path_is_sensitive_for_trace(sub, cfg):
            return True
    return False


def _scrub_sealed_paths_in_text(text: str, cfg: Optional[Dict[str, Any]] = None) -> str:
    def _repl_quoted(m: Any) -> str:
        q, inner = m.group(1), m.group(2)
        if _path_or_suffix_sensitive(inner, cfg):
            return f"{q}[REDACTED_SEALED_PATH]{q}"
        return m.group(0)

    def _repl_tok(m: Any) -> str:
        tok = m.group(0)
        core = tok
        trail = ""
        if not core.lower().startswith(".env") and core.endswith("."):
            core = tok.rstrip(".")
            trail = tok[len(core):]
        if core and _path_or_suffix_sensitive(core, cfg):
            return "[REDACTED_SEALED_PATH]" + trail
        return tok

    out = _QUOTED_PATH_RE.sub(_repl_quoted, text)
    return _PATH_TOKEN_RE.sub(_repl_tok, out)


def _extract_unified_hdr_path(line: str) -> str:
    raw_p = line[4:].strip()
    if "\t" in raw_p and not raw_p.startswith('"'):
        raw_p = raw_p.split("\t", 1)[0].strip()
    return _strip_diff_prefix(raw_p)


def scrub_trace_text(text: str, cfg: Optional[Dict[str, Any]] = None) -> str:
    """Scrub private keys, inline/bare credentials, sealed tokens (literal + env), and literal sealed paths."""
    out = str(text or "")
    if not out:
        return ""
    out = _PRIVATE_KEY_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", out)
    out = _BEARER_SECRET_RE.sub(r"\1[REDACTED_SECRET]", out)
    out = _INLINE_SECRET_RE.sub(r"\1[REDACTED_SECRET]", out)
    out = _BARE_SECRET_RE.sub("[REDACTED_SECRET]", out)
    for tok in ((cfg or {}).get("sealed_tokens") or []):
        ts = str(tok or "").strip()
        if not ts:
            continue
        env_val = os.environ.get(ts)
        if env_val and len(env_val) >= 4 and env_val in out:
            out = out.replace(env_val, "[REDACTED_SEALED_TOKEN]")
        if ts in out:
            out = out.replace(ts, "[REDACTED_SEALED_TOKEN]")
    out = _scrub_sealed_paths_in_text(out, cfg)
    return out


def scrub_diff_text(diff_text: str, cfg: Optional[Dict[str, Any]] = None) -> Tuple[str, int]:
    """Strip any unified diff hunks (git or standalone `--- `/`+++ `) touching sealed paths, `.env*`, or signing keys."""
    raw = str(diff_text or "")
    if not raw:
        return "", 0

    lines = raw.splitlines()
    kept: List[str] = []
    cur: List[str] = []
    cur_has_git_hdr = False
    cur_has_minus_hdr = False
    cur_sensitive = False
    redacted_count = 0

    def _flush() -> None:
        nonlocal redacted_count
        if not cur:
            return
        if cur_sensitive:
            redacted_count += 1
        else:
            kept.append("\n".join(cur))

    n_lines = len(lines)
    for idx, ln in enumerate(lines):
        next_ln = lines[idx + 1] if (idx + 1) < n_lines else ""
        if ln.startswith("diff --git "):
            _flush()
            cur = [ln]
            cur_has_git_hdr = True
            cur_has_minus_hdr = False
            p1, p2 = _parse_diff_git_paths(ln)
            cur_sensitive = path_is_sensitive_for_trace(p1, cfg) or path_is_sensitive_for_trace(p2, cfg)
        elif ln.startswith("--- ") and (next_ln.startswith("+++ ") or (not cur and next_ln.startswith("@@ "))):
            if (not cur_has_git_hdr) or cur_has_minus_hdr:
                _flush()
                cur = [ln]
                cur_has_git_hdr = False
                cur_has_minus_hdr = True
                cur_sensitive = False
            else:
                cur_has_minus_hdr = True
                cur.append(ln)
            if path_is_sensitive_for_trace(_extract_unified_hdr_path(ln), cfg):
                cur_sensitive = True
        elif ln.startswith("+++ ") and (cur_has_git_hdr or cur_has_minus_hdr):
            if path_is_sensitive_for_trace(_extract_unified_hdr_path(ln), cfg):
                cur_sensitive = True
            cur.append(ln)
        elif ln.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            rp = ln.split(" ", 2)[2].strip()
            if path_is_sensitive_for_trace(rp, cfg):
                cur_sensitive = True
            cur.append(ln)
        else:
            cur.append(ln)
    _flush()

    cleaned = scrub_trace_text("\n".join(kept), cfg)
    return cleaned, redacted_count


def _scrub_obj(obj: Any, cfg: Optional[Dict[str, Any]] = None) -> Any:
    if isinstance(obj, str):
        return scrub_trace_text(obj, cfg)
    if isinstance(obj, list):
        return [_scrub_obj(x, cfg) for x in obj]
    if isinstance(obj, tuple):
        return [_scrub_obj(x, cfg) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _scrub_obj(v, cfg) for k, v in obj.items()}
    return obj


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
    clean_diff, redacted_files = scrub_diff_text(diff_text, cfg_eff)
    clean_stdout = scrub_trace_text(stdout_tail, cfg_eff)[-8000:]
    clean_stderr = scrub_trace_text(stderr_tail, cfg_eff)[-8000:]
    clean_hyp = scrub_trace_text(hypothesis, cfg_eff)[:1200]
    clean_prof = _scrub_obj(profiler, cfg_eff) if isinstance(profiler, dict) else None

    traces_dir = (root_p / "experiments" / "traces" / cname).resolve()
    traces_root = (root_p / "experiments" / "traces").resolve()
    if traces_dir.parent != traces_root:
        raise ValueError(f"campaign trace directory escaped experiments/traces: {cname!r}")
    traces_dir.mkdir(parents=True, exist_ok=True)

    trace_path = traces_dir / f"iter_{it_num:04d}.json"
    record: Dict[str, Any] = {
        "schema": SCHEMA_TRACE,
        "ts": round(time.time(), 3),
        "at": _iso(),
        "campaign": cname,
        "iteration": it_num,
        "commit": str(commit or "").strip()[:64],
        "verdict": str(verdict or "unknown").strip().lower(),
        "score": score,
        "delta": round(float(delta), 8) if isinstance(delta, (int, float)) and not isinstance(delta, bool) and math.isfinite(float(delta)) else None,
        "failure_class": str(failure_class or "clean").strip().lower(),
        "hypothesis": clean_hyp,
        "diff": clean_diff[:24000],
        "stdout_tail": clean_stdout,
        "stderr_tail": clean_stderr,
        "profiler": clean_prof,
        "sealed_scrubbed": True,
        "redacted_files_count": redacted_files,
    }

    tmp = trace_path.with_name(f".{trace_path.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(record, f, indent=2, sort_keys=True)
        f.write("\n")
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp, trace_path)
    return trace_path


def _parse_quantifier(pattern: str, pos: int) -> Tuple[Optional[Tuple[int, Optional[int]]], int]:
    """Parse regex quantifier at `pos` -> `((min_rep, max_rep_or_None), next_pos)`."""
    n = len(pattern)
    if pos >= n:
        return None, pos
    ch = pattern[pos]
    if ch == "*":
        end = pos + 1
        q = (0, None)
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
    # Optional lazy modifier `?`
    if end < n and pattern[end] == "?":
        end += 1
    return q, end


def _compile_safe_regex(pattern: str) -> Any:
    """Validate and compile a trace-search regex fail-closed against catastrophic backtracking (ReDoS)."""
    if len(pattern) > _MAX_REGEX_PATTERN_LEN:
        raise ValueError(f"regex pattern exceeds {_MAX_REGEX_PATTERN_LEN} character safety limit")
    try:
        compiled = re.compile(pattern, re.I)
    except re.error as e:
        raise ValueError(f"invalid regex pattern {pattern!r}: {e}")

    n = len(pattern)
    stats = {"unbounded": 0, "wildcard_unbounded": 0}

    def _scan_expr(start: int, depth: int) -> Tuple[int, bool, List[Tuple[bool, Optional[str], bool]]]:
        """Parse an alternation sequence until `)` or end-of-string.

        Returns `(next_pos, has_any_quantifier, branch_summaries)` where each branch summary is
        `(is_pure_literal, first_char_lower, can_be_empty)`.
        """
        if depth > _MAX_REGEX_DEPTH:
            raise ValueError(f"regex group nesting exceeds safety depth {_MAX_REGEX_DEPTH}")
        i = start
        expr_has_quant = False
        branches: List[Tuple[bool, Optional[str], bool]] = []

        branch_pure_lit = True
        branch_first: Optional[str] = None
        branch_can_empty = True
        prev_unbounded_atom: Optional[str] = None

        def _finish_branch() -> None:
            nonlocal branch_pure_lit, branch_first, branch_can_empty, prev_unbounded_atom
            branches.append((branch_pure_lit, branch_first, branch_can_empty))
            branch_pure_lit = True
            branch_first = None
            branch_can_empty = True
            prev_unbounded_atom = None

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
                        # Inline flags like (?i) or (?i:...)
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
                is_unbounded = (hi is None) or (hi - lo >= 2)
                if hi is None:
                    stats["unbounded"] += 1
                    if stats["unbounded"] > _MAX_REGEX_UNBOUNDED:
                        raise ValueError(f"regex exceeds max {_MAX_REGEX_UNBOUNDED} unbounded quantifiers (ReDoS guard)")
                    if atom_kind == "wild":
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

                if is_unbounded:
                    if prev_unbounded_atom is not None:
                        if (
                            prev_unbounded_atom in (".", "class", "wild")
                            or atom_kind in ("class", "wild", "group")
                            or prev_unbounded_atom == atom_sig
                        ):
                            raise ValueError("adjacent overlapping unbounded quantifiers are disallowed (ReDoS guard)")
                    prev_unbounded_atom = "wild" if atom_kind == "wild" else ("class" if atom_kind == "class" else atom_sig)
                else:
                    prev_unbounded_atom = None

                if lo == 0:
                    atom_can_empty = True
                branch_pure_lit = False
            else:
                if inner_has_quant:
                    expr_has_quant = True
                if atom_kind != "anchor":
                    prev_unbounded_atom = None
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
    """Strictly read-only BM25-lite / regex search over `experiments/traces/`, re-scrubbing on read."""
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

    docs: List[Dict[str, Any]] = []
    for tf in target_files:
        try:
            raw = json.loads(tf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        v_str = str(raw.get("verdict") or "unknown").strip().lower()
        fc_str = str(raw.get("failure_class") or "clean").strip().lower()
        if want_verdict and v_str != want_verdict:
            continue
        if want_fc and fc_str != want_fc:
            continue

        # Defense-in-depth re-scrubbing on read
        clean_diff, _ = scrub_diff_text(str(raw.get("diff") or ""), cfg_eff)
        clean_hyp = scrub_trace_text(str(raw.get("hypothesis") or ""), cfg_eff)
        clean_out = scrub_trace_text(str(raw.get("stdout_tail") or ""), cfg_eff)
        clean_err = scrub_trace_text(str(raw.get("stderr_tail") or ""), cfg_eff)
        clean_prof_s = json.dumps(_scrub_obj(raw.get("profiler"), cfg_eff), sort_keys=True) if raw.get("profiler") else ""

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

        docs.append({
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
            "trace_path": rel_p,
        })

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
            doc_tok_lists: List[List[str]] = [_TOKEN_RE.findall(d["searchable"].lower()) for d in docs]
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
                    tf = tf_map.get(t, 0)
                    if tf <= 0:
                        continue
                    idf = math.log(1.0 + (n_docs - df.get(t, 0) + 0.5) / (df.get(t, 0) + 0.5))
                    bm25 += idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * dl / avgdl))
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
