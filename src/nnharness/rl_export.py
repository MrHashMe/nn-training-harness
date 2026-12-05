"""Attested RLVR / SFT / DPO Trajectory & Preference-Pair Exporter (`nn export-rl`).

Collects tamper-verified campaign ledgers (`experiments/loop/*/ledger.jsonl`), iteration traces
(`experiments/traces/*/*.json`), and independently scored runs (`runs/*/score.json` + `manifest.json`)
and emits deduplicated, sealed-scrubbed training datasets:
  - `sft.jsonl`:  verified kept improvements `(prompt, code_diff, verified_reward, metadata)`
  - `dpo.jsonl`:  paired `(prompt, chosen_kept_diff, rejected_reverted_diff, margin)` from same/comparable bases
  - `rlvr.jsonl`: full rollouts `(prompt, completion_diff, reward, verifiable_checks, trajectory_hash)`
  - `manifest.json`: record counts, SHA-256 digests, `integrity_chain_tip`, and `sealed_scrubbed: true`

Security invariants:
  - Fail-closed when `require_verified=True`: refuses immediately if `.claude/state/tamper.json`
    exists or `integrity.verify_trajectory()` fails (writes zero output files).
  - Mechanically scrubs `sealed_paths`, `.env*`, signing/private keys, `sealed_tokens`, and
    common credential patterns from all exported prompts and diffs.

Python 3.8+, pure standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ._scrub import (
    is_sensitive_path as _canonical_is_sensitive_path,
    scrub_diff_text as _canonical_scrub_diff_text,
    scrub_text as _canonical_scrub_text,
)
from .alerts import (
    extract_manifest_commit,
    load_config,
    read_json_safe,
    safe_git,
    unescape_git_path,
    verify_chain_readonly,
)
from .integrity import read_tamper

SCHEMA_RL_EXPORT = "nnharness.rl_export/v1"
VALID_FORMATS = ("sft", "dpo", "rlvr", "all")

_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
_RAW_DIFF_MAX_CHARS = 2 * 1024 * 1024
_EXPORT_DIFF_MAX_CHARS = 16000

_CAMPAIGN_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_SENSITIVE_PATH_RE = re.compile(
    r"(?:^|/)(?:\.env(?:\.[^/]*)?|[^/]*\.env|\.netrc|id_(?:rsa|ed25519|ecdsa|dsa)[^/]*|"
    r"[^/]*_ed25519(?:\.pub)?|[^/]*_rsa(?:\.pub)?|[^/]*signing[_-]?key[^/]*|"
    r"[^/]*\.pem|[^/]*\.key|credentials[^/]*|[^/]*secret[^/]*|service-account[^/]*\.json)$",
    re.I,
)
_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.M,
)
_SECRET_VALUE_RE = re.compile(
    r"(?:sk-(?:proj-)?[A-Za-z0-9_-]{16,}|gh[po]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|"
    r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,}|"
    r"hf_[A-Za-z0-9]{16,}|xox[baprs]-[A-Za-z0-9-]{12,}|Bearer\s+[A-Za-z0-9._-]{16,})"
)
_ENV_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:\.env(?:\.[A-Za-z0-9_.-]+)?|[A-Za-z0-9_./-]*_(?:ed25519|rsa)(?:\.pub)?|"
    r"[A-Za-z0-9_./-]*signing[_-]?key[A-Za-z0-9_./-]*)(?![A-Za-z0-9_])",
    re.I,
)
_CASE_INSENSITIVE_FS = os.name == "nt" or sys.platform == "darwin"
_KEPT_STATUSES = frozenset({"keep", "kept", "keep_simpler", "promoted", "approve", "approved"})
_REJECTED_STATUSES = frozenset({
    "revert", "reverted", "reject", "rejected", "discard", "discarded",
    "crash", "crashed", "failed", "error", "constraint_failed", "reject_bloat", "duplicate",
})


def _is_finite_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _clean_diff_path(raw: str) -> str:
    p = unescape_git_path(raw.strip()).replace("\\", "/")
    if p == "/dev/null":
        return "/dev/null"
    if len(p) >= 2 and p[1] == "/" and p[0] in ("a", "b", "i", "w", "c", "o"):
        p = p[2:]
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _scan_quoted_token(s: str) -> Tuple[str, str]:
    """Scan a leading C-quoted token `\"...\"` and return (quoted_token, rest)."""
    i = 1
    n = len(s)
    while i < n:
        if s[i] == "\\" and i + 1 < n:
            i += 2
            continue
        if s[i] == '"':
            i += 1
            break
        i += 1
    return s[:i], s[i:].strip()


def _parse_diff_git_paths(header_line: str) -> List[str]:
    """Parse `diff --git <path_a> <path_b>` preserving spaces, C-quoted names, and mnemonic/noprefix modes."""
    rest = header_line[len("diff --git "):].strip()
    if not rest:
        return []
    if rest.startswith('"'):
        tok_a, tail = _scan_quoted_token(rest)
        return [tok_a, tail] if tail else [tok_a]
    idx_qb = rest.find(' "')
    if idx_qb > 0 and rest.endswith('"'):
        return [rest[:idx_qb].strip(), rest[idx_qb + 1:].strip()]
    # Exact symmetric same-path check handles arbitrary spaces, mnemonic prefixes, and noprefix
    if len(rest) % 2 == 1:
        mid = len(rest) // 2
        if rest[mid] == " ":
            left, right = rest[:mid], rest[mid + 1:]
            for p_a, p_b in (("a/", "b/"), ("i/", "w/"), ("c/", "o/"), ("", "")):
                if left.startswith(p_a) and right.startswith(p_b) and left[len(p_a):] == right[len(p_b):]:
                    return [left, right]
    # Prefix-delimited split (include both first and last split if separator appears inside a path)
    for sep, pref in ((" b/", "b/"), (" w/", "w/"), (" o/", "o/"), (" c/", "c/")):
        if sep in rest:
            out: List[str] = []
            l1, r1 = rest.split(sep, 1)
            out.extend([l1.strip(), pref + r1.strip()])
            l2, r2 = rest.rsplit(sep, 1)
            if l2 != l1:
                out.extend([l2.strip(), pref + r2.strip()])
            return out
    parts = rest.split()
    if len(parts) >= 2:
        return [parts[0], parts[1]]
    return [rest]


def _parse_ab_header_path(line: str) -> str:
    """Parse `--- <path>[\\t<ts>]` or `+++ <path>[\\t<ts>]` preserving spaces and C-quoted names."""
    raw = line[4:]
    stripped = raw.lstrip(" ")
    if stripped.startswith('"'):
        tok, _ = _scan_quoted_token(stripped)
        return tok
    if "\t" in stripped:
        stripped = stripped.split("\t", 1)[0]
    return stripped.strip()


def is_sensitive_path(path_str: str, sealed_paths: Sequence[str]) -> bool:
    """Return True if `path_str` matches sealed_paths, .env*, or signing/credential paths."""
    p = _clean_diff_path(path_str)
    if not p or p == "/dev/null":
        return False
    if _canonical_is_sensitive_path(p, sealed_paths=sealed_paths):
        return True
    return bool(_SENSITIVE_PATH_RE.search(p))


def _count_redaction_markers(before: str, after: str, stats: Dict[str, int]) -> None:
    for marker in ("[REDACTED_PRIVATE_KEY]", "[REDACTED_SEALED_TOKEN]", "[REDACTED_SECRET]"):
        delta = after.count(marker) - before.count(marker)
        if delta > 0:
            stats["tokens_redacted"] = int(stats.get("tokens_redacted", 0)) + delta
    for marker in ("[REDACTED_SEALED_PATH]", "[REDACTED_SENSITIVE_PATH]"):
        delta = after.count(marker) - before.count(marker)
        if delta > 0:
            stats["paths_redacted"] = int(stats.get("paths_redacted", 0)) + delta


def scrub_text(
    text: str,
    *,
    sealed_paths: Sequence[str],
    sealed_tokens: Sequence[str],
    stats: Dict[str, int],
) -> str:
    """Delegate to canonical `nnharness._scrub.scrub_text` (wildcard sealed_paths + closed/unclosed PEM keys)."""
    if not text:
        return ""
    raw = str(text)
    out = _canonical_scrub_text(
        raw,
        sealed_paths=sealed_paths,
        sealed_tokens=sealed_tokens,
        redact_paths=True,
    )
    out2 = _ENV_PATH_RE.sub("[REDACTED_SENSITIVE_PATH]", out)
    _count_redaction_markers(raw, out2, stats)
    return out2


def scrub_unified_diff(
    diff_text: str,
    *,
    sealed_paths: Sequence[str],
    sealed_tokens: Sequence[str],
    stats: Dict[str, int],
) -> str:
    """Delegate to canonical `nnharness._scrub.scrub_diff_text` dropping sensitive hunks & scrubbing all secrets."""
    if not diff_text:
        return ""
    raw = str(diff_text)
    cleaned, dropped = _canonical_scrub_diff_text(
        raw,
        sealed_paths=sealed_paths,
        sealed_tokens=sealed_tokens,
        redact_paths=True,
    )
    if dropped > 0:
        stats["hunks_dropped"] = int(stats.get("hunks_dropped", 0)) + dropped
    cleaned2 = _ENV_PATH_RE.sub("[REDACTED_SENSITIVE_PATH]", cleaned)
    _count_redaction_markers(raw, cleaned2, stats)
    return cleaned2


def _git_diff_between(
    root: Path,
    base_sha: Optional[str],
    cand_sha: Optional[str],
    max_chars: int = _RAW_DIFF_MAX_CHARS,
) -> str:
    """Compute unified diff strictly between two validated hex commit SHAs (blocks git flag injection RT-P0-04)."""
    if not base_sha or not cand_sha:
        return ""
    b = str(base_sha).strip()
    c = str(cand_sha).strip()
    if b == c or not _GIT_SHA_RE.match(b) or not _GIT_SHA_RE.match(c):
        return ""
    rc, out, _ = safe_git(
        root,
        "-c", "core.quotepath=false",
        "-c", "diff.noprefix=false",
        "-c", "diff.mnemonicPrefix=false",
        "diff", "--no-color", f"{b}..{c}", "--",
        timeout=15.0,
    )
    if rc != 0 or not out:
        return ""
    return out[:max_chars]


def _compute_reward(
    verdict: str,
    base_score: Optional[float],
    cand_score: Optional[float],
    direction: str,
    constraints_ok: Optional[bool] = None,
) -> Tuple[float, Optional[float]]:
    gain: Optional[float] = None
    if base_score is not None and cand_score is not None and _is_finite_num(base_score) and _is_finite_num(cand_score):
        b, c = float(base_score), float(cand_score)
        gain = round((b - c) if direction == "minimize" else (c - b), 6)

    v = verdict.lower()
    if constraints_ok is False:
        return -1.0, gain
    if v in _KEPT_STATUSES:
        if gain is not None and gain > 0.0:
            return gain, gain
        if v == "keep_simpler":
            return 0.01, gain if gain is not None else 0.0
        return (gain if (gain is not None and gain > 0.0) else 1.0), gain
    if v in ("crash", "crashed", "failed", "error"):
        return -1.0, gain
    if gain is not None and gain < 0.0:
        return gain, gain
    return 0.0, gain


def _collect_records(
    root: Path,
    cfg: Dict[str, Any],
    *,
    campaign_filter: Optional[str],
    sealed_paths: Sequence[str],
    sealed_tokens: Sequence[str],
    stats: Dict[str, int],
) -> List[Dict[str, Any]]:
    mcfg_raw = cfg.get("metric")
    mcfg: Dict[str, Any] = mcfg_raw if isinstance(mcfg_raw, dict) else {}
    default_metric = str(mcfg.get("name") or "score")
    default_dir = str(mcfg.get("direction") or "minimize").lower()
    if default_dir not in ("minimize", "maximize"):
        default_dir = "minimize"

    # Index iteration traces from experiments/traces/<campaign>/*.json first
    traces_by_key: Dict[Tuple[str, int], Dict[str, Any]] = {}
    traces_by_commit: Dict[Tuple[str, str], Dict[str, Any]] = {}
    standalone_traces: List[Dict[str, Any]] = []
    traces_root = root / "experiments" / "traces"
    if traces_root.is_dir():
        camp_dirs = (
            [traces_root / campaign_filter] if campaign_filter
            else sorted(d for d in traces_root.iterdir() if d.is_dir() and not d.name.startswith("."))
        )
        for cdir in camp_dirs:
            if not cdir.is_dir():
                continue
            cname = cdir.name
            for jf in sorted(cdir.glob("*.json")):
                tr = read_json_safe(jf)
                if not isinstance(tr, dict):
                    continue
                tr = dict(tr)
                tr.setdefault("campaign", cname)
                tr_it = tr.get("iteration")
                if isinstance(tr_it, int) and not isinstance(tr_it, bool):
                    traces_by_key[(cname, tr_it)] = tr
                cm = str(tr.get("commit") or "").strip()
                if cm:
                    traces_by_commit[(cname, cm)] = tr
                standalone_traces.append(tr)

    # Index score.json files under runs_dir
    runs_rel = str(cfg.get("runs_dir") or "runs")
    runs_dir = Path(runs_rel) if Path(runs_rel).is_absolute() else (root / runs_rel)
    scores_by_run: Dict[str, Dict[str, Any]] = {}
    manifests_by_run: Dict[str, Dict[str, Any]] = {}
    if runs_dir.is_dir():
        for rdir in sorted(d for d in runs_dir.iterdir() if d.is_dir() and not d.name.startswith((".", "_"))):
            sc = read_json_safe(rdir / "score.json")
            man = read_json_safe(rdir / "manifest.json")
            if isinstance(sc, dict) and sc:
                scores_by_run[rdir.name] = sc
            if isinstance(man, dict) and man:
                manifests_by_run[rdir.name] = man

    records: List[Dict[str, Any]] = []
    consumed_traces: Set[Tuple[str, Optional[int], str]] = set()
    consumed_runs: Set[str] = set()

    # 1. Campaign ledgers (`experiments/loop/<campaign>/ledger.jsonl`)
    loop_root = root / "experiments" / "loop"
    if loop_root.is_dir():
        loop_dirs = (
            [loop_root / campaign_filter] if campaign_filter
            else sorted(d for d in loop_root.iterdir() if d.is_dir() and not d.name.startswith("."))
        )
        for ldir in loop_dirs:
            lp = ldir / "ledger.jsonl"
            if not lp.is_file():
                continue
            cname = ldir.name
            st = read_json_safe(ldir / "state.json")
            st = st if isinstance(st, dict) else {}
            metric_name = str(st.get("metric") or default_metric)
            direction = str(st.get("direction") or default_dir).lower()
            if direction not in ("minimize", "maximize"):
                direction = default_dir
            cur_base_commit = str(st.get("baseline_commit") or st.get("base_commit") or "")
            cur_base_score = st.get("baseline_score") if _is_finite_num(st.get("baseline_score")) else None

            for idx, line in enumerate(lp.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                s = line.strip()
                if not s:
                    continue
                try:
                    row = json.loads(s)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                raw_it = row.get("iter")
                it: int = raw_it if isinstance(raw_it, int) else idx
                verdict = str(row.get("status") or row.get("decision") or row.get("verdict") or "unknown").lower()
                commit = str(row.get("commit") or row.get("sha") or "").strip()
                base_commit = str(row.get("base_commit") or row.get("parent_commit") or cur_base_commit).strip()

                tr = traces_by_key.get((cname, it)) or (traces_by_commit.get((cname, commit)) if commit else None)
                if tr:
                    consumed_traces.add((cname, tr.get("iteration"), str(tr.get("commit") or "")))

                run_ids = [str(r) for r in (row.get("run_ids") or []) if r]
                if row.get("run_id"):
                    run_ids.append(str(row["run_id"]))
                for rid in run_ids:
                    consumed_runs.add(rid)

                indep_scored = False
                constraints_ok: Optional[bool] = None
                cand_score: Optional[float] = None
                for key in ("score", "cand_mean", "mean", "value"):
                    if _is_finite_num(row.get(key)):
                        cand_score = float(row[key])
                        break
                if cand_score is None and tr and _is_finite_num(tr.get("score")):
                    cand_score = float(tr["score"])
                if run_ids:
                    sc_vals = []
                    for rid in run_ids:
                        sc = scores_by_run.get(rid)
                        if sc and sc.get("status") == "ok" and _is_finite_num(sc.get("value")):
                            indep_scored = True
                            sc_vals.append(float(sc["value"]))
                            if isinstance(sc.get("constraints_ok"), bool):
                                constraints_ok = sc["constraints_ok"] if constraints_ok is None else (constraints_ok and sc["constraints_ok"])
                    if sc_vals and cand_score is None:
                        cand_score = round(sum(sc_vals) / float(len(sc_vals)), 6)
                elif row.get("independently_scored") is True:
                    indep_scored = True

                base_score: Optional[float] = None
                for key in ("baseline", "base_mean", "baseline_score"):
                    if _is_finite_num(row.get(key)):
                        base_score = float(row[key])
                        break
                if base_score is None:
                    base_score = cur_base_score

                tr_diff = (tr.get("diff") or tr.get("diff_text")) if tr else ""
                raw_diff = str(row.get("diff") or row.get("diff_text") or tr_diff or "")
                if not raw_diff and base_commit and commit:
                    raw_diff = _git_diff_between(root, base_commit, commit, max_chars=_RAW_DIFF_MAX_CHARS)
                clean_diff = scrub_unified_diff(
                    raw_diff, sealed_paths=sealed_paths, sealed_tokens=sealed_tokens, stats=stats
                )[:_EXPORT_DIFF_MAX_CHARS]

                hyp = str(
                    row.get("hypothesis") or row.get("note") or (tr.get("hypothesis") if tr else "")
                    or f"Optimize {metric_name} ({direction}) at iteration {it}"
                )
                raw_prompt = (
                    f"Campaign: {cname} | Iteration: {it} | Objective: {direction} {metric_name}\n"
                    f"Base commit: {base_commit or 'initial'} | Baseline score: {base_score}\n"
                    f"Hypothesis: {hyp}"
                )
                clean_prompt = scrub_text(
                    raw_prompt, sealed_paths=sealed_paths, sealed_tokens=sealed_tokens, stats=stats
                )

                reward, gain = _compute_reward(verdict, base_score, cand_score, direction, constraints_ok)
                failure_class = str((tr.get("failure_class") if tr else None) or row.get("failure_class") or ("clean" if verdict in _KEPT_STATUSES else verdict))
                records.append({
                    "source": "campaign_ledger",
                    "campaign": cname,
                    "iteration": it,
                    "base_commit": base_commit,
                    "commit": commit,
                    "metric": metric_name,
                    "direction": direction,
                    "baseline_score": base_score,
                    "candidate_score": cand_score,
                    "gain": gain,
                    "verdict": verdict,
                    "kept": verdict in _KEPT_STATUSES,
                    "rejected": verdict in _REJECTED_STATUSES or verdict not in _KEPT_STATUSES,
                    "reward": reward,
                    "prompt": clean_prompt,
                    "diff": clean_diff,
                    "independently_scored": indep_scored,
                    "constraints_ok": True if constraints_ok is None else constraints_ok,
                    "failure_class": failure_class,
                    "run_ids": run_ids,
                })
                if verdict in _KEPT_STATUSES:
                    if commit:
                        cur_base_commit = commit
                    if cand_score is not None:
                        cur_base_score = cand_score

    # 2. Standalone iteration traces not already merged into a campaign ledger
    for tr in standalone_traces:
        cname = str(tr.get("campaign") or "default")
        st_it = tr.get("iteration")
        commit = str(tr.get("commit") or "").strip()
        if (cname, st_it, commit) in consumed_traces:
            continue
        verdict = str(tr.get("verdict") or "unknown").lower()
        base_commit = str(tr.get("base_commit") or "").strip()
        cand_score = float(tr["score"]) if _is_finite_num(tr.get("score")) else None
        delta = float(tr["delta"]) if _is_finite_num(tr.get("delta")) else None
        base_score = None
        if cand_score is not None and delta is not None:
            base_score = round(cand_score - delta, 6) if default_dir == "maximize" else round(cand_score + delta, 6)
        raw_diff = str(tr.get("diff") or tr.get("diff_text") or "")
        if not raw_diff and base_commit and commit:
            raw_diff = _git_diff_between(root, base_commit, commit, max_chars=_RAW_DIFF_MAX_CHARS)
        clean_diff = scrub_unified_diff(
            raw_diff, sealed_paths=sealed_paths, sealed_tokens=sealed_tokens, stats=stats
        )[:_EXPORT_DIFF_MAX_CHARS]
        hyp = str(tr.get("hypothesis") or f"Trace iteration {st_it} in {cname}")
        clean_prompt = scrub_text(
            f"Campaign: {cname} | Iteration: {st_it} | Objective: {default_dir} {default_metric}\n"
            f"Base commit: {base_commit or 'unknown'} | Hypothesis: {hyp}",
            sealed_paths=sealed_paths, sealed_tokens=sealed_tokens, stats=stats,
        )
        reward, gain = _compute_reward(verdict, base_score, cand_score, default_dir)
        records.append({
            "source": "iteration_trace",
            "campaign": cname,
            "iteration": st_it if isinstance(st_it, int) else 0,
            "base_commit": base_commit,
            "commit": commit,
            "metric": default_metric,
            "direction": default_dir,
            "baseline_score": base_score,
            "candidate_score": cand_score,
            "gain": gain,
            "verdict": verdict,
            "kept": verdict in _KEPT_STATUSES,
            "rejected": verdict not in _KEPT_STATUSES,
            "reward": reward,
            "prompt": clean_prompt,
            "diff": clean_diff,
            "independently_scored": True,
            "constraints_ok": True,
            "failure_class": str(tr.get("failure_class") or "clean"),
            "run_ids": [],
        })

    # 3. Standalone independently scored runs (when no campaign filter excludes them)
    if not campaign_filter:
        for rid, sc in sorted(scores_by_run.items()):
            if rid in consumed_runs:
                continue
            man = manifests_by_run.get(rid) or {}
            status = str(sc.get("status") or "unknown").lower()
            metric_name = str(sc.get("metric") or default_metric)
            direction = str(sc.get("direction") or default_dir).lower()
            if direction not in ("minimize", "maximize"):
                direction = default_dir
            val = float(sc["value"]) if _is_finite_num(sc.get("value")) else None
            c_ok = sc.get("constraints_ok") if isinstance(sc.get("constraints_ok"), bool) else True
            commit = extract_manifest_commit(man) or ""
            verdict = "keep" if (status == "ok" and c_ok) else ("constraint_failed" if not c_ok else "failed")
            raw_prompt = (
                f"Run: {rid} ({man.get('name') or rid}) | Objective: {direction} {metric_name}\n"
                f"Note: {man.get('note') or 'standalone scored run'}"
            )
            clean_prompt = scrub_text(
                raw_prompt, sealed_paths=sealed_paths, sealed_tokens=sealed_tokens, stats=stats
            )
            reward = 1.0 if verdict == "keep" else -1.0
            records.append({
                "source": "scored_run",
                "campaign": "standalone",
                "iteration": 0,
                "base_commit": "",
                "commit": commit,
                "metric": metric_name,
                "direction": direction,
                "baseline_score": None,
                "candidate_score": val,
                "gain": None,
                "verdict": verdict,
                "kept": verdict == "keep",
                "rejected": verdict != "keep",
                "reward": reward,
                "prompt": clean_prompt,
                "diff": "",
                "independently_scored": status == "ok",
                "constraints_ok": c_ok,
                "failure_class": "clean" if verdict == "keep" else status,
                "run_ids": [rid],
            })

    return records


def _build_datasets(
    records: Sequence[Dict[str, Any]],
    *,
    chain_tip: str,
    integrity_verified: bool,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    sft_rows: List[Dict[str, Any]] = []
    rlvr_rows: List[Dict[str, Any]] = []
    dpo_rows: List[Dict[str, Any]] = []

    seen_sft: Set[str] = set()
    seen_rlvr: Set[str] = set()
    seen_dpo: Set[str] = set()

    # SFT & RLVR
    for rec in records:
        fp_key = _sha256_text(
            f"{rec['campaign']}|{rec['base_commit']}|{rec['commit']}|{rec['verdict']}|{rec['prompt']}|{rec['diff']}"
        )[:16]
        if rec["kept"] and rec["diff"].strip():
            if fp_key not in seen_sft:
                seen_sft.add(fp_key)
                sft_rows.append({
                    "record_id": f"sft-{fp_key}",
                    "prompt": rec["prompt"],
                    "code_diff": rec["diff"],
                    "verified_reward": rec["reward"],
                    "metadata": {
                        "campaign": rec["campaign"],
                        "iteration": rec["iteration"],
                        "base_commit": rec["base_commit"],
                        "commit": rec["commit"],
                        "metric": rec["metric"],
                        "direction": rec["direction"],
                        "baseline_score": rec["baseline_score"],
                        "candidate_score": rec["candidate_score"],
                        "verdict": rec["verdict"],
                        "independently_scored": rec["independently_scored"],
                        "trajectory_hash": chain_tip,
                    },
                })
        if fp_key not in seen_rlvr:
            seen_rlvr.add(fp_key)
            rlvr_rows.append({
                "record_id": f"rlvr-{fp_key}",
                "prompt": rec["prompt"],
                "completion_diff": rec["diff"],
                "reward": rec["reward"],
                "verifiable_checks": {
                    "integrity_verified": integrity_verified,
                    "independently_scored": rec["independently_scored"],
                    "constraints_ok": rec["constraints_ok"],
                    "verdict": rec["verdict"],
                    "failure_class": rec["failure_class"],
                    "metric": rec["metric"],
                    "direction": rec["direction"],
                    "baseline_score": rec["baseline_score"],
                    "candidate_score": rec["candidate_score"],
                },
                "trajectory_hash": chain_tip,
            })

    # DPO pairs from same/comparable base commits
    by_group: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for rec in records:
        if not rec["diff"].strip():
            continue
        group_key = (rec["campaign"], rec["base_commit"] or rec["metric"])
        by_group.setdefault(group_key, []).append(rec)

    for (camp, base_key), group in sorted(by_group.items()):
        kept_list = [r for r in group if r["kept"]]
        rej_list = [r for r in group if not r["kept"]]
        if not kept_list or not rej_list:
            continue
        for chosen in kept_list:
            scored_pairs: List[Tuple[float, Dict[str, Any]]] = []
            for rejected in rej_list:
                if chosen["diff"] == rejected["diff"]:
                    continue
                if _is_finite_num(chosen["candidate_score"]) and _is_finite_num(rejected["candidate_score"]):
                    cs, rs = float(chosen["candidate_score"]), float(rejected["candidate_score"])
                    margin = round((rs - cs) if chosen["direction"] == "minimize" else (cs - rs), 6)
                else:
                    margin = round(float(chosen["reward"]) - float(rejected["reward"]), 6)
                if margin > 0.0:
                    scored_pairs.append((margin, rejected))
            scored_pairs.sort(key=lambda pair: (-pair[0], pair[1]["iteration"]))
            for margin, rejected in scored_pairs[:3]:
                dp_key = _sha256_text(
                    f"{camp}|{base_key}|{chosen['commit']}|{rejected['commit']}|{chosen['diff']}|{rejected['diff']}"
                )[:16]
                if dp_key in seen_dpo:
                    continue
                seen_dpo.add(dp_key)
                dpo_rows.append({
                    "record_id": f"dpo-{dp_key}",
                    "prompt": chosen["prompt"],
                    "chosen_kept_diff": chosen["diff"],
                    "rejected_reverted_diff": rejected["diff"],
                    "margin": margin,
                    "metadata": {
                        "campaign": camp,
                        "base_commit": chosen["base_commit"] or base_key,
                        "chosen_commit": chosen["commit"],
                        "rejected_commit": rejected["commit"],
                        "chosen_score": chosen["candidate_score"],
                        "rejected_score": rejected["candidate_score"],
                        "chosen_verdict": chosen["verdict"],
                        "rejected_verdict": rejected["verdict"],
                        "direction": chosen["direction"],
                        "trajectory_hash": chain_tip,
                    },
                })

    return sft_rows, dpo_rows, rlvr_rows


def _write_jsonl(path: Path, rows: Sequence[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def export_rl_dataset(
    root: Path,
    out_dir: Path,
    *,
    format: str = "all",
    require_verified: bool = True,
    campaign: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Export attested, sealed-scrubbed SFT/DPO/RLVR JSONL datasets from a verified harness repo."""
    fmt = str(format or "all").strip().lower()
    if fmt not in VALID_FORMATS:
        raise ValueError(f"unsupported export format {format!r}; choose from {', '.join(VALID_FORMATS)}")
    if campaign is not None and not _CAMPAIGN_SAFE_RE.fullmatch(campaign):
        return {"ok": False, "status": "invalid_campaign", "error": f"invalid campaign name {campaign!r}"}

    root_p = Path(root).resolve()
    cfg_eff = cfg if isinstance(cfg, dict) else load_config(root_p)
    camp_dir: Optional[Path] = None
    if campaign:
        cand_loop_dir = root_p / "experiments" / "loop" / campaign
        if (cand_loop_dir / "ledger.jsonl").is_file():
            camp_dir = cand_loop_dir

    # 1. Fail-closed tamper & cryptographic trajectory verification gate
    tamper = read_tamper(root_p)
    if require_verified and tamper is not None:
        return {
            "ok": False,
            "status": "refused_tampered",
            "error": "Refusing RL export: active tamper marker (.claude/state/tamper.json) detected.",
            "tamper": tamper,
        }

    vinfo = verify_chain_readonly(root_p, cfg_eff, campaign_dir=camp_dir)
    chain_tip = str(vinfo.get("chain_tip") or "")
    integrity_ok = bool(vinfo.get("ok")) and (not vinfo.get("tampered")) and (tamper is None)
    if require_verified and not integrity_ok:
        return {
            "ok": False,
            "status": "refused_integrity_failed",
            "error": "Refusing RL export: trajectory/integrity verification failed: "
            + "; ".join((vinfo.get("issues") or ["unverified integrity chain"])[:5]),
            "verification": vinfo,
        }

    sealed_paths = [str(p) for p in (cfg_eff.get("sealed_paths") or []) if p]
    sealed_tokens = [str(t) for t in (cfg_eff.get("sealed_tokens") or []) if t]
    scrub_stats = {"hunks_dropped": 0, "tokens_redacted": 0, "paths_redacted": 0}

    records = _collect_records(
        root_p,
        cfg_eff,
        campaign_filter=campaign,
        sealed_paths=sealed_paths,
        sealed_tokens=sealed_tokens,
        stats=scrub_stats,
    )
    sft_rows, dpo_rows, rlvr_rows = _build_datasets(
        records, chain_tip=chain_tip, integrity_verified=integrity_ok
    )

    odir = Path(out_dir).resolve()
    odir.mkdir(parents=True, exist_ok=True)
    selected = ("sft", "dpo", "rlvr") if fmt == "all" else (fmt,)
    dataset_map = {"sft": sft_rows, "dpo": dpo_rows, "rlvr": rlvr_rows}

    files_meta: Dict[str, Dict[str, Any]] = {}
    counts: Dict[str, int] = {"sft": 0, "dpo": 0, "rlvr": 0}
    for name in selected:
        rows = dataset_map[name]
        fp = odir / f"{name}.jsonl"
        _write_jsonl(fp, rows)
        files_meta[name] = {
            "path": str(fp),
            "count": len(rows),
            "sha256": _sha256_file(fp),
        }
        counts[name] = len(rows)

    manifest: Dict[str, Any] = {
        "schema": SCHEMA_RL_EXPORT,
        "ok": True,
        "status": "exported",
        "root": str(root_p),
        "out_dir": str(odir),
        "format": fmt,
        "campaign": campaign,
        "require_verified": bool(require_verified),
        "integrity_verified": integrity_ok,
        "integrity_chain_tip": chain_tip,
        "sealed_scrubbed": True,
        "scrub_stats": scrub_stats,
        "source_records": len(records),
        "counts": counts,
        "files": files_meta,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    man_p = odir / "manifest.json"
    man_p.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    manifest["manifest_path"] = str(man_p)
    return manifest


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn export-rl",
        description="Export attested RLVR / SFT / DPO trajectories (`nn export-rl`).",
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--out", required=True, help="Output directory for JSONL dataset files + manifest.json")
    ap.add_argument("--format", choices=VALID_FORMATS, default="all", help="Dataset format to export (default: all)")
    ap.add_argument("--campaign", help="Optional single nnloop campaign name to export")
    ap.add_argument("--allow-unverified", action="store_true", help="Allow export without verified integrity chain")
    ap.add_argument("--json", action="store_true", help="Emit structured JSON output")
    a = ap.parse_args(argv)

    try:
        res = export_rl_dataset(
            Path(a.root),
            Path(a.out),
            format=a.format,
            require_verified=not a.allow_unverified,
            campaign=a.campaign,
        )
    except Exception as exc:  # noqa: BLE001
        res = {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {exc}"}

    if a.json:
        print(json.dumps(res, indent=2))
    else:
        if res.get("ok"):
            c = res["counts"]
            print(
                f"Exported attested RL dataset to {res['out_dir']} "
                f"(sft={c['sft']}, dpo={c['dpo']}, rlvr={c['rlvr']}, chain_tip={res['integrity_chain_tip'][:16] or 'none'})"
            )
        else:
            sys.stderr.write(f"nn export-rl refused ({res.get('status')}): {res.get('error')}\n")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
