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
_SIGNING_KEY_BASENAME_RE = re.compile(
    r"(?:^|/)(?:id_(?:ed25519|rsa|ecdsa|dsa)|[^/]*_ed25519(?:\.pub)?|[^/]*signing[_-]?key[^/]*|allowed_signers|[^/]+\.(?:pem|key|p12|pfx))$",
    re.I,
)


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


def scrub_trace_text(text: str, cfg: Optional[Dict[str, Any]] = None) -> str:
    """Scrub private keys, inline credentials, and configured `sealed_tokens` from trace text."""
    out = str(text or "")
    if not out:
        return ""
    out = _PRIVATE_KEY_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", out)
    out = _INLINE_SECRET_RE.sub(r"\1[REDACTED_SECRET]", out)
    for tok in ((cfg or {}).get("sealed_tokens") or []):
        ts = str(tok or "")
        if ts and ts in out:
            out = out.replace(ts, "[REDACTED_SEALED_TOKEN]")
    return out


def scrub_diff_text(diff_text: str, cfg: Optional[Dict[str, Any]] = None) -> Tuple[str, int]:
    """Strip any unified diff hunks touching `sealed_paths`, `.env*`, or signing keys, then redact secrets."""
    raw = str(diff_text or "")
    if not raw:
        return "", 0
    if "diff --git " not in raw:
        return scrub_trace_text(raw, cfg), 0

    kept: List[str] = []
    cur: List[str] = []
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

    for ln in raw.splitlines():
        if ln.startswith("diff --git "):
            _flush()
            cur = [ln]
            p1, p2 = _parse_diff_git_paths(ln)
            cur_sensitive = path_is_sensitive_for_trace(p1, cfg) or path_is_sensitive_for_trace(p2, cfg)
        else:
            if ln.startswith(("--- ", "+++ ")):
                raw_p = ln[4:].strip()
                if "\t" in raw_p and not raw_p.startswith('"'):
                    raw_p = raw_p.split("\t", 1)[0].strip()
                if path_is_sensitive_for_trace(_strip_diff_prefix(raw_p), cfg):
                    cur_sensitive = True
            elif ln.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
                rp = ln.split(" ", 2)[2].strip()
                if path_is_sensitive_for_trace(rp, cfg):
                    cur_sensitive = True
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
        try:
            rx = re.compile(q_str, re.I)
        except re.error as e:
            raise ValueError(f"invalid regex pattern {q_str!r}: {e}")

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
