"""Canonical audited diff & text scrubber for `nnharness` (Python 3.8+, pure stdlib).

Single source of truth used across `traces.py`, `mcp_server.py`, `webui.py`, `rl_export.py`,
and exporters so security fixes never drift across copies. Mechanically scrubs in strict linear time:
- Configured `sealed_paths` (including non-ASCII C-quoted git paths and space-in-filename paths),
- `.env` / `.env.*` / `*.env` secret files,
- Signing/private key files (`*_ed25519*`, `id_rsa`, `*.pem`, `*.key`, `allowed_signers`) &
  both closed AND truncated/unclosed PEM/OpenSSH private key blocks,
- Inline credentials, `Authorization: Bearer ...`, and bare API keys (`sk-*`, `ghp_*`, `AKIA*`, `AIza*`, `hf_*`, `xox*`),
- Configured `sealed_tokens` (both literal strings AND live `os.environ.get(tok)` values),
- Environment dictionaries (`SECRET_ENV_RE` & `scrub_env_dict`),
- Both `diff --git` diffs AND standalone `--- `/`+++ ` unified diffs + `rename`/`copy`/`Binary files` headers.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ._common import path_is_sealed, strip_rel_prefix, unescape_git_path

MAX_PEM_BLOCK_BYTES = 16384  # Bounds PEM key block matching strictly O(N)

_PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")
_DIFF_NEXT_RE = re.compile(r"(?:\r?\n)diff --git ")
_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]{0,16384}?-----END [A-Z0-9 ]*PRIVATE KEY-----",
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
# Strict O(N) linear delimiter tokenizer (eliminates quadratic ReDoS on unbroken non-path strings)
_DELIM_TOKEN_RE = re.compile(r"""(?:[A-Za-z]:)?[^\s'"`<>()\[\]{},;:]+""")
_BINARY_FILES_RE = re.compile(r"^Binary files (.+) and (.+) differ$")

# Canonical secret environment variable name matcher (used by vaccine.py, nnremote.py, score.py, etc.)
SECRET_ENV_RE = re.compile(
    r"(?:"
    r"API_?KEY|ACCESS_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_?KEY|CREDENTIAL|"
    r"AUTH_?HEADER|AUTH_?KEY|COOKIE|SESSION_?ID|SIGNING_?KEY|SSH_AUTH_SOCK|"
    r"^OPENAI_|^ANTHROPIC_|^GEMINI_|^GOOGLE_API|^GOOGLE_APPLICATION_CREDENTIALS$|"
    r"^HF_TOKEN$|^HUGGING_?FACE_?HUB_?TOKEN$|^GH_TOKEN$|^GITHUB_TOKEN$|"
    r"^AWS_(?:ACCESS|SECRET|SESSION|SECURITY|WEB_IDENTITY)|"
    r"^AZURE_(?:CLIENT_SECRET|STORAGE_KEY|SUBSCRIPTION|TENANT|API)|"
    r"^GCP_|^SLURM_JWT$|^WANDB_API_KEY$|^COMET_API_KEY$|^NEPTUNE_API_TOKEN$|"
    r"^MLFLOW_TRACKING_(?:TOKEN|PASSWORD|USERNAME)$|"
    r"^NPM_TOKEN$|^PYPI_TOKEN$|^TWINE_PASSWORD$|^DOCKER_PASSWORD$|^KUBECONFIG$|"
    r"_DSN$|DATABASE_URL$|REDIS_URL$"
    r")",
    re.I,
)


def scrub_env_dict(
    env: Mapping[str, str],
    *,
    extra_sealed_tokens: Optional[Sequence[str]] = None,
    keep_keys: Optional[Sequence[str]] = None,
) -> Dict[str, str]:
    """Return a sanitized copy of `env` stripping secret env vars, sealed tokens, and bare credential values."""
    keep_set = {str(k) for k in (keep_keys or ())}
    sealed_set = {str(t).strip() for t in (extra_sealed_tokens or ()) if str(t or "").strip()}
    out: Dict[str, str] = {}
    for raw_k, raw_v in env.items():
        k = str(raw_k)
        v = str(raw_v)
        if k in keep_set:
            out[k] = v
            continue
        if k in sealed_set or SECRET_ENV_RE.search(k):
            continue
        if "PRIVATE KEY-----" in v or _BARE_SECRET_RE.search(v):
            continue
        out[k] = v
    return out


def _scrub_private_keys_linear(text: str) -> str:
    """Strict linear O(N) redaction of both closed and unclosed/truncated PEM/OpenSSH private key blocks."""
    if "PRIVATE KEY-----" not in text:
        return text
    has_diff_hdr = "diff --git " in text
    out: List[str] = []
    pos = 0
    n = len(text)
    m_beg = _PEM_BEGIN_RE.search(text, pos)
    while m_beg is not None:
        out.append(text[pos:m_beg.start()])
        body_start = m_beg.end()
        m_next_beg = _PEM_BEGIN_RE.search(text, body_start)
        # Bound every inner search to at most `m_next_beg.start()` so every byte is scanned O(1) times!
        limit_for_next = m_next_beg.start() if m_next_beg is not None else n
        end_window = min(limit_for_next, body_start + MAX_PEM_BLOCK_BYTES)
        m_end = _PEM_END_RE.search(text, body_start, end_window)
        m_next_diff = _DIFF_NEXT_RE.search(text, body_start, limit_for_next) if has_diff_hdr else None

        if m_end is not None and (m_next_diff is None or m_end.start() < m_next_diff.start()):
            out.append("[REDACTED_PRIVATE_KEY]")
            pos = m_end.end()
            m_beg = m_next_beg if (m_next_beg is not None and m_next_beg.start() >= pos) else _PEM_BEGIN_RE.search(text, pos)
            continue

        # Unclosed / truncated private key block (e.g., 16 KB diff truncation cut off -----END ...-----):
        # redact conservatively up to the next `diff --git `, next `-----BEGIN `, or EOF.
        out.append("[REDACTED_PRIVATE_KEY]")
        if m_next_diff is not None and m_next_diff.start() < limit_for_next:
            pos = m_next_diff.start()
            m_beg = m_next_beg if (m_next_beg is not None and m_next_beg.start() >= pos) else _PEM_BEGIN_RE.search(text, pos)
        else:
            pos = limit_for_next
            m_beg = m_next_beg
    if pos < n:
        out.append(text[pos:])
    return "".join(out)


def is_sensitive_path(
    rel_path: str,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    sealed_paths: Optional[Sequence[str]] = None,
) -> bool:
    """Return True if `rel_path` matches `sealed_paths`, `.env*`, or signing/private key files."""
    norm = strip_rel_prefix(unescape_git_path(rel_path)).lstrip("/")
    if not norm:
        return False
    if path_is_sealed(norm, cfg, sealed_paths=sealed_paths):
        return True
    if _SIGNING_KEY_BASENAME_RE.search(norm):
        return True
    return False


def path_or_suffix_sensitive(
    raw_path: str,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    sealed_paths: Optional[Sequence[str]] = None,
) -> bool:
    """Check `raw_path` and every trailing path suffix (catches absolute paths in logs/tracebacks)."""
    norm = strip_rel_prefix(unescape_git_path(raw_path))
    if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
        norm = norm[2:]
    norm = strip_rel_prefix(norm).lstrip("/")
    if not norm:
        return False
    if is_sensitive_path(norm, cfg, sealed_paths=sealed_paths):
        return True
    parts = [p for p in norm.split("/") if p]
    for i in range(1, len(parts)):
        if is_sensitive_path("/".join(parts[i:]), cfg, sealed_paths=sealed_paths):
            return True
    return False


def strip_diff_side_prefix(tok: str, expected_side: Optional[str] = None) -> str:
    """Unescape a git diff path token and strip a single `a/`/`b/`/`i/`/`w/`/`c/`/`o/` prefix."""
    p = unescape_git_path(tok.strip())
    if p == "/dev/null":
        return ""
    prefixes = (expected_side,) if expected_side else ("a", "b", "i", "w", "c", "o")
    if len(p) >= 2 and p[1] == "/" and p[0] in prefixes:
        return p[2:]
    if expected_side and len(p) >= 2 and p[1] == "/" and p[0] in ("i", "w", "c", "o"):
        return p[2:]
    return p


def parse_diff_git_paths(header_line: str) -> Tuple[str, str]:
    """Extract unescaped `(a_path, b_path)` from `diff --git ...` handling quotes and spaces."""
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
        return strip_diff_side_prefix(rest[:i], "a"), strip_diff_side_prefix(rest[i:].strip(), "b")
    idx_qb = rest.find(' "')
    if idx_qb > 0 and rest.endswith('"'):
        return strip_diff_side_prefix(rest[:idx_qb], "a"), strip_diff_side_prefix(rest[idx_qb + 1:], "b")
    if " b/" in rest:
        left, right = rest.split(" b/", 1)
        return strip_diff_side_prefix(left, "a"), strip_diff_side_prefix("b/" + right, "b")
    for mid in (" w/", " o/"):
        if mid in rest:
            left, right = rest.split(mid, 1)
            return strip_diff_side_prefix(left), strip_diff_side_prefix(mid.strip() + right)
    parts = rest.split()
    if len(parts) >= 2:
        return strip_diff_side_prefix(parts[0]), strip_diff_side_prefix(parts[1])
    return strip_diff_side_prefix(rest), strip_diff_side_prefix(rest)


def extract_unified_hdr_path(line: str, expected_side: Optional[str] = None) -> str:
    """Extract unescaped path from a `--- ...` or `+++ ...` unified diff header line."""
    raw = line[4:].strip()
    if raw.startswith('"'):
        i = 1
        n = len(raw)
        while i < n:
            if raw[i] == "\\" and i + 1 < n:
                i += 2
                continue
            if raw[i] == '"':
                raw = raw[:i + 1]
                break
            i += 1
    elif "\t" in raw:
        raw = raw.split("\t", 1)[0].strip()
    return strip_diff_side_prefix(raw, expected_side)


def _scrub_sealed_paths_in_text(
    text: str,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    sealed_paths: Optional[Sequence[str]] = None,
) -> str:
    def _repl_quoted(m: Any) -> str:
        q, inner = m.group(1), m.group(2)
        if path_or_suffix_sensitive(inner, cfg, sealed_paths=sealed_paths):
            return f"{q}[REDACTED_SEALED_PATH]{q}"
        return m.group(0)

    def _repl_tok(m: Any) -> str:
        tok = m.group(0)
        if "/" not in tok and "\\" not in tok and ".env" not in tok.lower():
            return tok
        core = tok
        trail = ""
        if not core.lower().startswith(".env") and core.endswith("."):
            core = tok.rstrip(".")
            trail = tok[len(core):]
        if core and path_or_suffix_sensitive(core, cfg, sealed_paths=sealed_paths):
            return "[REDACTED_SEALED_PATH]" + trail
        return tok

    out = _QUOTED_PATH_RE.sub(_repl_quoted, text) if ("'" in text or '"' in text) and ("/" in text or "\\" in text) else text
    return _DELIM_TOKEN_RE.sub(_repl_tok, out)


def scrub_config_fingerprint(cfg: Optional[Dict[str, Any]] = None) -> str:
    """Return a deterministic SHA-256 fingerprint of active scrubbing config + env token values."""
    c = cfg if isinstance(cfg, dict) else {}
    sp = sorted(str(x) for x in (c.get("sealed_paths") or []) if x)
    st = sorted(str(x).strip() for x in (c.get("sealed_tokens") or []) if str(x or "").strip())
    env_pairs = [[t, hashlib.sha256(os.environ[t].encode("utf-8")).hexdigest()[:16]] for t in st if t in os.environ]
    blob = json.dumps({"sp": sp, "st": st, "ev": env_pairs}, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:24]


def scrub_text(
    text: str,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    sealed_paths: Optional[Sequence[str]] = None,
    sealed_tokens: Optional[Sequence[str]] = None,
    redact_paths: bool = True,
) -> str:
    """Scrub private keys (closed & unclosed), inline/bare credentials, sealed tokens, and optionally literal paths."""
    out = str(text or "")
    if not out:
        return ""
    out = _scrub_private_keys_linear(out)
    out = _BEARER_SECRET_RE.sub(r"\1[REDACTED_SECRET]", out)
    out = _INLINE_SECRET_RE.sub(r"\1[REDACTED_SECRET]", out)
    out = _BARE_SECRET_RE.sub("[REDACTED_SECRET]", out)

    toks = list(sealed_tokens) if sealed_tokens is not None else list((cfg or {}).get("sealed_tokens") or [])
    secret_lits: List[str] = []
    seen = set()
    for tok in toks:
        ts = str(tok or "").strip()
        if not ts:
            continue
        ev = os.environ.get(ts)
        if ev and len(ev) >= 4 and ev not in seen:
            seen.add(ev)
            secret_lits.append(ev)
        if ts not in seen:
            seen.add(ts)
            secret_lits.append(ts)
    for lit in sorted(secret_lits, key=len, reverse=True):
        if lit in out:
            out = out.replace(lit, "[REDACTED_SEALED_TOKEN]")

    if redact_paths:
        out = _scrub_sealed_paths_in_text(out, cfg, sealed_paths=sealed_paths)
    return out


def scrub_diff_text(
    diff_text: str,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    sealed_paths: Optional[Sequence[str]] = None,
    sealed_tokens: Optional[Sequence[str]] = None,
    redact_paths: bool = True,
) -> Tuple[str, int]:
    """Drop unified diff sections (git or standalone `--- `/`+++ `) touching sealed/.env/key paths, then scrub text."""
    raw = str(diff_text or "")
    if not raw:
        return "", 0

    lines = raw.replace("\r\n", "\n").splitlines()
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
            p1, p2 = parse_diff_git_paths(ln)
            cur_sensitive = (
                is_sensitive_path(p1, cfg, sealed_paths=sealed_paths)
                or is_sensitive_path(p2, cfg, sealed_paths=sealed_paths)
            )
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
            if is_sensitive_path(extract_unified_hdr_path(ln, "a"), cfg, sealed_paths=sealed_paths):
                cur_sensitive = True
        elif ln.startswith("+++ ") and (cur_has_git_hdr or cur_has_minus_hdr):
            if is_sensitive_path(extract_unified_hdr_path(ln, "b"), cfg, sealed_paths=sealed_paths):
                cur_sensitive = True
            cur.append(ln)
        elif ln.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            rp = ln.split(" ", 2)[2].strip()
            if is_sensitive_path(rp, cfg, sealed_paths=sealed_paths):
                cur_sensitive = True
            cur.append(ln)
        else:
            mb = _BINARY_FILES_RE.match(ln)
            if mb:
                bp1 = strip_diff_side_prefix(mb.group(1), "a")
                bp2 = strip_diff_side_prefix(mb.group(2), "b")
                if is_sensitive_path(bp1, cfg, sealed_paths=sealed_paths) or is_sensitive_path(bp2, cfg, sealed_paths=sealed_paths):
                    cur_sensitive = True
            cur.append(ln)
    _flush()

    cleaned = scrub_text(
        "\n".join(kept),
        cfg,
        sealed_paths=sealed_paths,
        sealed_tokens=sealed_tokens,
        redact_paths=redact_paths,
    )
    return cleaned, redacted_count


def scrub_obj(
    obj: Any,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    sealed_paths: Optional[Sequence[str]] = None,
    sealed_tokens: Optional[Sequence[str]] = None,
    redact_paths: bool = False,
    _depth: int = 0,
    max_depth: int = 64,
) -> Any:
    """Recursively scrub secrets and sealed tokens from BOTH keys and values in nested JSON-like objects."""
    if _depth > max_depth:
        return "[REDACTED_MAX_DEPTH]"
    if isinstance(obj, str):
        return scrub_text(
            obj,
            cfg,
            sealed_paths=sealed_paths,
            sealed_tokens=sealed_tokens,
            redact_paths=redact_paths,
        )
    if isinstance(obj, list):
        return [
            scrub_obj(
                x,
                cfg,
                sealed_paths=sealed_paths,
                sealed_tokens=sealed_tokens,
                redact_paths=redact_paths,
                _depth=_depth + 1,
                max_depth=max_depth,
            )
            for x in obj
        ]
    if isinstance(obj, tuple):
        return [
            scrub_obj(
                x,
                cfg,
                sealed_paths=sealed_paths,
                sealed_tokens=sealed_tokens,
                redact_paths=redact_paths,
                _depth=_depth + 1,
                max_depth=max_depth,
            )
            for x in obj
        ]
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            clean_k = scrub_text(
                str(k),
                cfg,
                sealed_paths=sealed_paths,
                sealed_tokens=sealed_tokens,
                redact_paths=redact_paths,
            )
            out[clean_k] = scrub_obj(
                v,
                cfg,
                sealed_paths=sealed_paths,
                sealed_tokens=sealed_tokens,
                redact_paths=redact_paths,
                _depth=_depth + 1,
                max_depth=max_depth,
            )
        return out
    return obj
