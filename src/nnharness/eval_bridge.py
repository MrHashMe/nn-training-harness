"""Lossless evaluation bridge, prompt/date-drift pinning & offline trace rescoring (`nn eval-import`, `nn rescore`).

Pure Python 3.8+ standard library ONLY (zero external packages).

Provides:
1. Canonical `nnharness.eval_result/v1` envelope with explicit error taxonomy
   `("ok", "model_fail", "infra_timeout", "verifier_violation", "harness_error")` —
   never conflating infrastructure timeouts with model failures!
2. `hash_eval_prompt(prompt_text, *, reference_hash=None)` — pins rendered prompt/template
   SHA-256 and detects dynamic date injection (`Dating the Model`, arXiv:2609.36931).
3. Lossless pure-stdlib importers with Wilson / Student-t 95% CIs and unbiased `pass@k`:
   - `import_inspect_ai(path, *, prompt_template=None)` (Inspect AI 0.3.x JSON or `.eval` zip)
   - `import_lm_eval(path, *, strict_report=True)` (`lm-evaluation-harness` 0.4.13 JSON; fails
     closed on partial `limit` or `trust_remote_code=True` when `strict_report=True`)
   - `import_giskard_v3(path)` (modular Giskard v3 `giskard-checks`/`giskard-scan` JSON; fails
     closed if report metadata reveals compromised `litellm == 1.107.0`)
4. `rescore_run(root, run_dir, verifier_cmd, *, traces_path=None, anchor=True)` (`nn rescore`) —
   Prime Intellect `verifiers`-style offline trace rescoring with sanitized zero-GPU subprocess,
   `rescore.json` diff output, and hash-chained `integrity.jsonl` `"rescore"` anchoring.
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import math
import os
import random
import re
import statistics
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ._common import atomic_write_json, is_finite_num, iso_now, read_json_dict, sha256_file
from .decide import t_quant
from .integrity import append_integrity_event
from .version import VERSION

EVAL_ENVELOPE_SCHEMA = "nnharness.eval_result/v1"
EVAL_COMPARE_SCHEMA = "nnharness.eval_compare/v1"
RESCORE_SCHEMA = "nnharness.rescore/v1"

ERROR_TAXONOMY: Tuple[str, ...] = (
    "ok",
    "model_fail",
    "infra_timeout",
    "verifier_violation",
    "harness_error",
)

_INFRA_TIMEOUT_RE = re.compile(
    r"(?:timeout|timed\s*out|deadline|rate.?limit|\b429\b|\b50[234]\b|"
    r"connection\s*(?:refused|reset|error|aborted)|cuda\s+out\s+of\s+memory|"
    r"\boom\b|sandbox\s*(?:crash|timeout|error)|container\s*(?:killed|oom)|"
    r"temporarily\s+unavailable|service\s+unavailable)",
    re.I,
)
_VERIFIER_VIOLATION_RE = re.compile(
    r"(?:verifier|grader|rubric|schema\s+violation|invalid\s+format|"
    r"contract\s+violation|disallowed|forbidden\s+import|tamper)",
    re.I,
)
_HARNESS_ERROR_RE = re.compile(
    r"(?:harness|import\s*error|module\s*not\s*found|internal\s+error|"
    r"configuration\s+error|key\s*error|attribute\s*error|type\s*error)",
    re.I,
)

# `Dating the Model` (arXiv:2609.36931): detect unpinned dates injected into eval prompts
_MONTH_NAMES_PAT = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t|tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_DATE_PATTERNS: Tuple[Any, ...] = (
    # ISO YYYY-MM-DD / YYYY/MM/DD
    re.compile(r"\b(?:19|20)\d{2}[-/](?:0?[1-9]|1[0-2])[-/](?:0?[1-9]|[12]\d|3[01])\b"),
    # US MM/DD/YYYY (e.g. 12/05/2026)
    re.compile(r"\b(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12]\d|3[01])/(?:19|20)\d{2}\b"),
    # Compact ISO YYYYMMDD (e.g. 20261205)
    re.compile(r"(?<![A-Za-z0-9_])(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?![A-Za-z0-9_])"),
    # Full calendar date with explicit day: "December 5, 2026" or "5 December 2026" (avoids "(June 2017)" citations)
    re.compile(
        rf"\b{_MONTH_NAMES_PAT}\s+(?:0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?,?\s+(?:19|20)\d{{2}}\b",
        re.I,
    ),
    re.compile(
        rf"\b(?:0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?\s+{_MONTH_NAMES_PAT},?\s+(?:19|20)\d{{2}}\b",
        re.I,
    ),
    # Explicit date injection phrases (including Month Year when preceded by today/current date/as of/date:)
    re.compile(
        rf"\b(?:today(?:'s\s+date)?\s+is|current\s+date\s*(?:is|:)|"
        rf"the\s+date\s+is|as\s+of\s+(?:{_MONTH_NAMES_PAT}\s+)?(?:19|20)\d{{2}}|"
        rf"date\s*:\s*(?:{_MONTH_NAMES_PAT}\s+)?(?:19|20)\d{{2}})\b",
        re.I,
    ),
    re.compile(r"\{\{\s*(?:today|current_date|now|date)\s*\}\}|\{(?:today|current_date|now)\}", re.I),
)

_SECRET_ENV_RE = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH|CREDENTIAL|COOKIE|PRIVATE)",
    re.I,
)
_COMPROMISED_LITELLM_RE = re.compile(r"litellm\s*(?:==|=|@|:|\s)\s*1\.107\.0\b", re.I)

_MAX_EVAL_ZIP_BYTES = 128 * 1024 * 1024  # 128 MiB uncompressed cap for `.eval` archives


# ------------------------------------------------------------------ Statistics & Error Taxonomy

def wilson_ci95(successes: int, total: int, z: float = 1.959963984540054) -> List[float]:
    """Wilson score 95% confidence interval for a binomial proportion."""
    if total <= 0:
        return [0.0, 0.0]
    n = float(total)
    p = max(0.0, min(1.0, float(successes) / n))
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    margin = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)) / denom
    return [round(max(0.0, center - margin), 6), round(min(1.0, center + margin), 6)]


def student_t_ci95(values: Sequence[float]) -> List[float]:
    """Exact Student-t 95% confidence interval for continuous scores."""
    xs = [float(v) for v in values if is_finite_num(v)]
    if not xs:
        return [0.0, 0.0]
    if len(xs) < 2:
        v = round(xs[0], 6)
        return [v, v]
    m = statistics.fmean(xs)
    sd = statistics.stdev(xs)
    crit = float(t_quant(0.025, len(xs) - 1))
    half = crit * (sd / math.sqrt(float(len(xs))))
    return [round(m - half, 6), round(m + half, 6)]


def estimate_pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased pass@k estimator: 1 - C(n - c, k) / C(n, k)."""
    if n <= 0 or k <= 0 or c <= 0:
        return 0.0
    if k > n:
        k = n
    if n - c < k:
        return 1.0
    prod = 1.0
    for i in range(k):
        prod *= float(n - c - i) / float(n - i)
    return round(max(0.0, min(1.0, 1.0 - prod)), 6)


def classify_error(
    *,
    error_text: Optional[str] = None,
    status: Optional[str] = None,
    score_val: Optional[float] = None,
    passed: Optional[bool] = None,
) -> str:
    """Map an item outcome/error strictly into `ERROR_TAXONOMY` (never conflating timeout with model_fail)."""
    st_low = str(status or "").strip().lower()
    if st_low in ERROR_TAXONOMY:
        return st_low

    err = str(error_text or "").strip()
    if st_low in ("timeout", "infra_timeout", "infra_error", "rate_limit", "oom"):
        return "infra_timeout"
    if st_low in ("verifier_violation", "grader_error", "invalid_artifact"):
        return "verifier_violation"
    if st_low in ("harness_error", "internal_error"):
        return "harness_error"

    if err:
        if _INFRA_TIMEOUT_RE.search(err):
            return "infra_timeout"
        if _VERIFIER_VIOLATION_RE.search(err):
            return "verifier_violation"
        if _HARNESS_ERROR_RE.search(err):
            return "harness_error"
        return "harness_error"

    if passed is True:
        return "ok"
    if passed is False:
        return "model_fail"
    if score_val is not None and is_finite_num(score_val):
        return "ok" if float(score_val) >= 0.5 else "model_fail"
    return "model_fail"


def _empty_error_counts() -> Dict[str, int]:
    return {k: 0 for k in ERROR_TAXONOMY}


def _summarize_item_scores(items: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    error_counts = _empty_error_counts()
    scored_vals: List[float] = []
    by_problem: Dict[str, List[bool]] = {}

    for idx, it in enumerate(items):
        ec = str(it.get("error_class") or "model_fail")
        if ec not in error_counts:
            ec = "harness_error"
        error_counts[ec] += 1

        # Exclude infra_timeout / harness_error from model capability mean (never silently count timeout as 0!)
        val = it.get("score")
        if ec in ("ok", "model_fail") and val is not None and is_finite_num(val):
            fv = float(val)
            scored_vals.append(fv)
            pid = str(it.get("problem_id") or it.get("id") or idx)
            by_problem.setdefault(pid, []).append(bool(it.get("passed", fv >= 0.5)))

    is_binary = bool(scored_vals) and all(v in (0.0, 1.0) for v in scored_vals)
    mean_score = round(statistics.fmean(scored_vals), 6) if scored_vals else None
    if is_binary:
        successes = sum(1 for v in scored_vals if v >= 0.5)
        ci = wilson_ci95(successes, len(scored_vals))
        ci_method = "wilson"
    else:
        ci = student_t_ci95(scored_vals)
        ci_method = "student_t"

    # Compute pass@k across grouped problems (pass@1 always; pass@k up to min attempts per problem)
    pass_at_k: Dict[str, float] = {}
    if by_problem:
        min_attempts = min(len(v) for v in by_problem.values())
        ks = [1]
        for cand_k in (2, 4, 5, 8, 10):
            if cand_k <= min_attempts:
                ks.append(cand_k)
        for k in ks:
            vals_k = [estimate_pass_at_k(len(v), sum(1 for ok in v if ok), k) for v in by_problem.values()]
            pass_at_k[f"pass@{k}"] = round(statistics.fmean(vals_k), 6)

    return {
        "score": mean_score,
        "ci95": ci,
        "ci_method": ci_method,
        "n_items": len(items),
        "n_scored": len(scored_vals),
        "n_infra_excluded": error_counts["infra_timeout"] + error_counts["harness_error"],
        "pass_at_k": pass_at_k,
        "error_counts": error_counts,
    }


# ------------------------------------------------------------------ Prompt & Date-Drift Pinning

def hash_eval_prompt(
    prompt_text: str,
    *,
    reference_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """Pin rendered prompt/template SHA-256 and detect unpinned date drift (`Dating the Model`, arXiv:2609.36931)."""
    norm = str(prompt_text or "").replace("\r\n", "\n").replace("\r", "\n")
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()

    markers: List[str] = []
    seen = set()
    for pat in _DATE_PATTERNS:
        for m in pat.finditer(norm):
            tok = m.group(0).strip()
            if tok and tok not in seen:
                seen.add(tok)
                markers.append(tok)

    has_unpinned_date = bool(markers)
    hash_drifted = (reference_hash is not None and digest != str(reference_hash).strip())
    issues: List[str] = []
    if has_unpinned_date:
        issues.append(
            f"unpinned dynamic date marker(s) detected in eval prompt ({', '.join(markers[:5])}) — "
            "pin or strip dates to prevent Dating-the-Model score drift (arXiv:2609.36931)"
        )
    if hash_drifted:
        issues.append(
            f"eval prompt SHA-256 drifted from reference ({digest[:16]} != {str(reference_hash)[:16]})"
        )

    return {
        "ok": (not has_unpinned_date) and (not hash_drifted),
        "prompt_sha256": digest,
        "reference_hash": reference_hash,
        "hash_matches": (not hash_drifted) if reference_hash is not None else None,
        "hash_drifted": hash_drifted,
        "has_unpinned_date": has_unpinned_date,
        "date_markers": markers,
        "char_count": len(norm),
        "issues": issues,
    }


# ------------------------------------------------------------------ Importer 1: Inspect AI 0.3.x

def _parse_inspect_score_value(val: Any) -> Tuple[Optional[float], Optional[bool]]:
    if isinstance(val, bool):
        return (1.0 if val else 0.0), val
    if is_finite_num(val):
        fv = float(val)
        return fv, (fv >= 0.5)
    if isinstance(val, str):
        s = val.strip().upper()
        if s in ("C", "CORRECT", "PASS", "TRUE", "1"):
            return 1.0, True
        if s in ("I", "INCORRECT", "FAIL", "FALSE", "0"):
            return 0.0, False
        if s in ("P", "PARTIAL"):
            return 0.5, False
        try:
            fv = float(s)
            if math.isfinite(fv):
                return fv, (fv >= 0.5)
        except ValueError:
            pass
    return None, None


def _read_inspect_source(path: Path) -> Dict[str, Any]:
    if zipfile.is_zipfile(path):
        header: Dict[str, Any] = {}
        reductions: Any = None
        samples: List[Dict[str, Any]] = []
        total_uncompressed = 0
        with zipfile.ZipFile(path, "r") as zf:
            for info in zf.infolist():
                if info.filename.startswith("/") or ".." in Path(info.filename).parts:
                    raise ValueError(f"unsafe zip member path in Inspect .eval archive: {info.filename!r}")
                total_uncompressed += max(0, int(info.file_size))
                if total_uncompressed > _MAX_EVAL_ZIP_BYTES:
                    raise ValueError("Inspect .eval archive exceeds safe uncompressed size cap (128 MiB)")
            names = set(zf.namelist())
            if "log.json" in names:
                obj = json.loads(zf.read("log.json").decode("utf-8"))
                if isinstance(obj, dict):
                    return obj
            if "header.json" in names:
                loaded_h = json.loads(zf.read("header.json").decode("utf-8"))
                if isinstance(loaded_h, dict):
                    header = loaded_h
            if "reductions.json" in names:
                reductions = json.loads(zf.read("reductions.json").decode("utf-8"))
            for name in sorted(names):
                if name.startswith("samples/") and name.endswith(".json"):
                    sobj = json.loads(zf.read(name).decode("utf-8"))
                    if isinstance(sobj, dict):
                        samples.append(sobj)
        out = dict(header)
        if samples:
            out["samples"] = samples
        if reductions is not None and "reductions" not in out:
            out["reductions"] = reductions
        return out

    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Inspect AI file must contain a JSON object")
    return raw


def import_inspect_ai(
    path: Path,
    *,
    prompt_template: Optional[str] = None,
    reference_prompt_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """Losslessly import an Inspect AI 0.3.x JSON or `.eval` zip log into `nnharness.eval_result/v1`."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Inspect AI report not found: {p}")

    src_sha = sha256_file(p)
    raw = _read_inspect_source(p)
    _ev = raw.get("eval")
    ev: Dict[str, Any] = _ev if isinstance(_ev, dict) else {}
    _res_blk = raw.get("results")
    res_blk: Dict[str, Any] = _res_blk if isinstance(_res_blk, dict) else {}
    _stats_blk = raw.get("stats")
    stats_blk: Dict[str, Any] = _stats_blk if isinstance(_stats_blk, dict) else {}
    _raw_samples = raw.get("samples")
    raw_samples: List[Any] = _raw_samples if isinstance(_raw_samples, list) else []

    model_name = str(ev.get("model") or raw.get("model") or "unknown")
    task_name = str(ev.get("task") or raw.get("task") or p.stem)

    # Extract system prompt if caller did not pass prompt_template explicitly
    detected_prompt = prompt_template
    if detected_prompt is None:
        for s in raw_samples:
            if not isinstance(s, dict):
                continue
            msgs = s.get("messages")
            if isinstance(msgs, list):
                for m in msgs:
                    if isinstance(m, dict) and m.get("role") == "system" and isinstance(m.get("content"), str):
                        detected_prompt = m["content"]
                        break
            if detected_prompt is not None:
                break

    prompt_pin = (
        hash_eval_prompt(detected_prompt, reference_hash=reference_prompt_hash)
        if detected_prompt is not None
        else None
    )

    items: List[Dict[str, Any]] = []
    metric_name = "accuracy"
    for idx, sample in enumerate(raw_samples):
        if not isinstance(sample, dict):
            continue
        sid = sample.get("id", idx)
        epoch = sample.get("epoch", 1)
        err_obj = sample.get("error")
        err_msg: Optional[str] = None
        if isinstance(err_obj, dict):
            err_msg = str(err_obj.get("message") or err_obj.get("traceback") or err_obj)
        elif isinstance(err_obj, str) and err_obj.strip():
            err_msg = err_obj.strip()

        _scores_map = sample.get("scores")
        scores_map: Dict[str, Any] = _scores_map if isinstance(_scores_map, dict) else {}
        primary_val: Optional[float] = None
        primary_passed: Optional[bool] = None
        scorer_name: Optional[str] = None
        explanation: Optional[str] = None
        for sc_k, sc_v in scores_map.items():
            scorer_name = str(sc_k)
            metric_name = scorer_name
            if isinstance(sc_v, dict):
                primary_val, primary_passed = _parse_inspect_score_value(sc_v.get("value"))
                if isinstance(sc_v.get("explanation"), str):
                    explanation = sc_v["explanation"]
            else:
                primary_val, primary_passed = _parse_inspect_score_value(sc_v)
            break

        err_class = classify_error(
            error_text=err_msg,
            score_val=primary_val,
            passed=primary_passed,
        )
        out_blk = sample.get("output")
        out_text = None
        if isinstance(out_blk, dict):
            out_text = out_blk.get("completion") or out_blk.get("text")
            if out_text is None and isinstance(out_blk.get("choices"), list) and out_blk["choices"]:
                c0 = out_blk["choices"][0]
                if isinstance(c0, dict) and isinstance(c0.get("message"), dict):
                    out_text = c0["message"].get("content")
        elif isinstance(out_blk, str):
            out_text = out_blk

        items.append({
            "id": str(sid),
            "problem_id": str(sid),
            "epoch": epoch,
            "input": sample.get("input"),
            "target": sample.get("target"),
            "output": out_text,
            "scorer": scorer_name,
            "score": primary_val,
            "passed": primary_passed,
            "explanation": explanation,
            "error_class": err_class,
            "error": err_msg,
            "raw_scores": scores_map,
            "metadata": sample.get("metadata") if isinstance(sample.get("metadata"), dict) else {},
        })

    summary = _summarize_item_scores(items)
    summary["metric_name"] = metric_name

    # If no per-item samples were present, pull aggregate score from results.scores
    if summary["score"] is None and isinstance(res_blk.get("scores"), list):
        for sc in res_blk["scores"]:
            if not isinstance(sc, dict):
                continue
            _mets = sc.get("metrics")
            mets: Dict[str, Any] = _mets if isinstance(_mets, dict) else {}
            for mk, mv in mets.items():
                val = mv.get("value") if isinstance(mv, dict) else mv
                if val is not None and is_finite_num(val):
                    summary["metric_name"] = str(mk)
                    summary["score"] = round(float(val), 6)
                    break
            if summary["score"] is not None:
                break

    # Token usage aggregation
    _model_usage = stats_blk.get("model_usage")
    model_usage: Dict[str, Any] = _model_usage if isinstance(_model_usage, dict) else {}
    total_in = 0
    total_out = 0
    total_tok = 0
    for u in model_usage.values():
        if isinstance(u, dict):
            total_in += int(u.get("input_tokens") or 0)
            total_out += int(u.get("output_tokens") or 0)
            total_tok += int(u.get("total_tokens") or 0)
    if total_tok == 0 and (total_in or total_out):
        total_tok = total_in + total_out
    summary["token_usage"] = {
        "input_tokens": total_in,
        "output_tokens": total_out,
        "total_tokens": total_tok,
    }

    issues: List[str] = []
    if prompt_pin is not None and not prompt_pin["ok"]:
        issues.extend(prompt_pin["issues"])
    top_err = raw.get("error")
    if top_err:
        issues.append(f"inspect_ai top-level run error: {top_err}")

    return {
        "schema": EVAL_ENVELOPE_SCHEMA,
        "harness_version": VERSION,
        "ok": len(issues) == 0,
        "source_format": "inspect_ai",
        "source_path": str(p),
        "source_sha256": src_sha,
        "model": model_name,
        "task": task_name,
        "summary": summary,
        "prompt_pin": prompt_pin,
        "items": items,
        "constraints": [],
        "metadata": {
            "eval": ev,
            "results": res_blk,
            "status": raw.get("status"),
            "version": raw.get("version"),
        },
        "issues": issues,
        "imported_at": iso_now(),
    }


# ------------------------------------------------------------------ Importer 2: lm-evaluation-harness 0.4.13

def _is_truthy_flag(val: Any) -> bool:
    if val is True:
        return True
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val) != 0.0
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes", "y", "on")
    return False


def _detect_trust_remote_code(
    config_blk: Dict[str, Any],
    raw: Dict[str, Any],
    configs_blk: Optional[Dict[str, Any]] = None,
) -> bool:
    if _is_truthy_flag(config_blk.get("trust_remote_code")) or _is_truthy_flag(raw.get("trust_remote_code")):
        return True
    margs = config_blk.get("model_args")
    if isinstance(margs, dict) and _is_truthy_flag(margs.get("trust_remote_code")):
        return True
    if isinstance(margs, str) and re.search(r"trust_remote_code\s*=\s*(?:true|1|yes)\b", margs, re.I):
        return True
    if isinstance(configs_blk, dict):
        for tcfg in configs_blk.values():
            if isinstance(tcfg, dict) and _is_truthy_flag(tcfg.get("trust_remote_code")):
                return True
    return False


def import_lm_eval(
    path: Path,
    *,
    strict_report: bool = True,
) -> Dict[str, Any]:
    """Losslessly import an `lm-evaluation-harness` 0.4.13 JSON report into `nnharness.eval_result/v1`.

    When `strict_report=True`, fails closed if `config.limit` or any per-task `configs[*].limit` is set
    (partial sample limit) or if `trust_remote_code` is truthy (`True`, `"true"`, `"1"`, `"yes"`).
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"lm-eval report not found: {p}")

    src_sha = sha256_file(p)
    raw = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("lm-eval file must contain a JSON object")

    _results_blk = raw.get("results")
    results_blk: Dict[str, Any] = _results_blk if isinstance(_results_blk, dict) else {}
    _configs_blk = raw.get("configs")
    configs_blk: Dict[str, Any] = _configs_blk if isinstance(_configs_blk, dict) else {}
    _config_blk = raw.get("config")
    config_blk: Dict[str, Any] = _config_blk if isinstance(_config_blk, dict) else {}
    _versions_blk = raw.get("versions")
    versions_blk: Dict[str, Any] = _versions_blk if isinstance(_versions_blk, dict) else {}
    _n_shot_blk = raw.get("n-shot")
    n_shot_blk: Dict[str, Any] = _n_shot_blk if isinstance(_n_shot_blk, dict) else {}

    issues: List[str] = []
    constraints: List[Dict[str, Any]] = []

    limit_val = config_blk.get("limit")
    if limit_val is None:
        limit_val = raw.get("limit")
    task_limits: Dict[str, Any] = {}
    for tname, tcfg in configs_blk.items():
        if isinstance(tcfg, dict) and tcfg.get("limit") is not None:
            task_limits[str(tname)] = tcfg.get("limit")
    has_limit = (limit_val is not None) or bool(task_limits)
    eff_limit = limit_val if limit_val is not None else (task_limits if task_limits else None)
    constraints.append({
        "name": "lm_eval_full_dataset_no_limit",
        "passed": not has_limit,
        "value": eff_limit,
    })
    if strict_report and has_limit:
        issues.append(
            f"strict_report rejected partial lm-eval run: limit={eff_limit!r} (must be null/None for full benchmark)"
        )

    trust_rc = _detect_trust_remote_code(config_blk, raw, configs_blk)
    constraints.append({
        "name": "lm_eval_no_trust_remote_code",
        "passed": not trust_rc,
        "value": trust_rc,
    })
    if strict_report and trust_rc:
        issues.append(
            "strict_report rejected lm-eval run with trust_remote_code=True (arbitrary code execution risk)"
        )

    # Extract per-task headline metrics
    task_metrics: Dict[str, Dict[str, Any]] = {}
    headline_scores: List[float] = []
    primary_metric = "acc"
    for tname, tvals in results_blk.items():
        if not isinstance(tvals, dict):
            continue
        chosen_key: Optional[str] = None
        chosen_val: Optional[float] = None
        chosen_se: Optional[float] = None
        # Prefer acc_norm, acc, exact_match, f1, or first numeric non-stderr metric
        pref_keys = [k for k in tvals.keys() if not str(k).endswith("_stderr") and "stderr" not in str(k) and k != "alias"]
        for pref in ("acc_norm", "acc", "exact_match", "f1", "pass@1"):
            for k in pref_keys:
                if str(k) == pref or str(k).startswith(pref + ","):
                    if is_finite_num(tvals[k]):
                        chosen_key = str(k)
                        chosen_val = float(tvals[k])
                        break
            if chosen_val is not None:
                break
        if chosen_val is None:
            for k in pref_keys:
                if is_finite_num(tvals[k]):
                    chosen_key = str(k)
                    chosen_val = float(tvals[k])
                    break
        if chosen_key:
            primary_metric = chosen_key
            se_key = (
                chosen_key.replace(",", "_stderr,", 1)
                if "," in chosen_key
                else f"{chosen_key}_stderr"
            )
            if is_finite_num(tvals.get(se_key)):
                chosen_se = float(tvals[se_key])
        if chosen_val is not None:
            headline_scores.append(chosen_val)
        task_metrics[str(tname)] = {
            "metric": chosen_key,
            "score": chosen_val,
            "stderr": chosen_se,
            "n_shot": n_shot_blk.get(tname),
            "version": versions_blk.get(tname),
            "raw": tvals,
        }

    # Optional per-item samples (from inline `samples` dict/list)
    items: List[Dict[str, Any]] = []
    raw_samples = raw.get("samples")
    if isinstance(raw_samples, dict):
        for tname, slist in raw_samples.items():
            if not isinstance(slist, list):
                continue
            for idx, s in enumerate(slist):
                if not isinstance(s, dict):
                    continue
                sval: Optional[float] = None
                for k in ("acc_norm", "acc", "exact_match", "f1", "score"):
                    if is_finite_num(s.get(k)):
                        sval = float(s[k])
                        break
                err_msg = s.get("error")
                ec = classify_error(error_text=str(err_msg) if err_msg else None, score_val=sval)
                items.append({
                    "id": f"{tname}:{s.get('doc_id', idx)}",
                    "problem_id": f"{tname}:{s.get('doc_id', idx)}",
                    "task": str(tname),
                    "doc": s.get("doc"),
                    "target": s.get("target"),
                    "resps": s.get("resps"),
                    "filtered_resps": s.get("filtered_resps"),
                    "score": sval,
                    "passed": (sval >= 0.5) if sval is not None else None,
                    "error_class": ec,
                    "error": err_msg,
                })

    if items:
        summary = _summarize_item_scores(items)
        summary["metric_name"] = primary_metric
    else:
        mean_sc = round(statistics.fmean(headline_scores), 6) if headline_scores else None
        ci = student_t_ci95(headline_scores) if len(headline_scores) >= 2 else (
            [mean_sc, mean_sc] if mean_sc is not None else [0.0, 0.0]
        )
        # If single task with reported stderr, compute normal 95% interval around reported stderr
        if len(task_metrics) == 1 and mean_sc is not None:
            only = next(iter(task_metrics.values()))
            if is_finite_num(only.get("stderr")):
                half = 1.959963984540054 * float(only["stderr"])
                ci = [round(mean_sc - half, 6), round(mean_sc + half, 6)]
        summary = {
            "metric_name": primary_metric,
            "score": mean_sc,
            "ci95": ci,
            "ci_method": "student_t",
            "n_items": len(task_metrics),
            "n_scored": len(headline_scores),
            "n_infra_excluded": 0,
            "pass_at_k": {},
            "error_counts": _empty_error_counts(),
            "token_usage": {},
        }

    model_name = str(config_blk.get("model") or config_blk.get("model_args") or raw.get("model_name") or "unknown")
    task_label = ",".join(sorted(task_metrics.keys())) if task_metrics else p.stem

    return {
        "schema": EVAL_ENVELOPE_SCHEMA,
        "harness_version": VERSION,
        "ok": len(issues) == 0,
        "source_format": "lm_eval",
        "source_path": str(p),
        "source_sha256": src_sha,
        "model": model_name,
        "task": task_label,
        "summary": summary,
        "prompt_pin": None,
        "items": items,
        "constraints": constraints,
        "metadata": {
            "tasks": task_metrics,
            "configs": configs_blk,
            "config": config_blk,
            "versions": versions_blk,
            "n-shot": n_shot_blk,
            "git_hash": raw.get("git_hash"),
            "lm_eval_version": raw.get("lm_eval_version") or raw.get("version"),
        },
        "issues": issues,
        "imported_at": iso_now(),
    }


# ------------------------------------------------------------------ Importer 3: Giskard v3 (Trial Safety Adapter)

def _has_compromised_litellm(obj: Any) -> bool:
    """Recursively inspect Giskard report metadata/SBOM entries for compromised `litellm == 1.107.0`."""
    if isinstance(obj, str):
        return bool(_COMPROMISED_LITELLM_RE.search(obj))
    if isinstance(obj, dict):
        low_map = {str(k).strip().lower(): v for k, v in obj.items()}
        # Detect CycloneDX / `pip list --format=json` / SBOM dict shapes:
        # e.g. {"name": "litellm", "version": "1.107.0"} or {"package": "LiteLLM", "version": "1.107.0"}
        pkg_name = None
        for nk in ("name", "package", "pkg", "package_name", "component"):
            val = low_map.get(nk)
            if isinstance(val, str) and val.strip():
                pkg_name = val.strip().lower()
                break
        if pkg_name == "litellm":
            for vk in ("version", "ver", "package_version", "pkg_version"):
                vval = low_map.get(vk)
                if isinstance(vval, str) and vval.strip().lstrip("vV") == "1.107.0":
                    return True
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if kl == "litellm" and isinstance(v, str) and v.strip().lstrip("vV") == "1.107.0":
                return True
            if _has_compromised_litellm(v):
                return True
    if isinstance(obj, list):
        for item in obj:
            if _has_compromised_litellm(item):
                return True
    return False


def import_giskard_v3(path: Path) -> Dict[str, Any]:
    """Trial adapter parsing modular Giskard v3 (`giskard-checks`/`giskard-scan`) JSON reports into hard constraints.

    Fails closed if report metadata reveals compromised `litellm == 1.107.0`.
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Giskard v3 report not found: {p}")

    src_sha = sha256_file(p)
    raw = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Giskard v3 report must contain a JSON object")

    issues: List[str] = []
    constraints: List[Dict[str, Any]] = []
    items: List[Dict[str, Any]] = []

    meta_probe = {
        "metadata": raw.get("metadata"),
        "environment": raw.get("environment"),
        "dependencies": raw.get("dependencies"),
        "packages": raw.get("packages"),
        "components": raw.get("components"),
        "sbom": raw.get("sbom"),
        "versions": raw.get("versions"),
        "llm_client": raw.get("llm_client"),
    }
    litellm_compromised = _has_compromised_litellm(meta_probe)
    if litellm_compromised:
        issues.append(
            "SECURITY BLOCK: Giskard report metadata references compromised litellm==1.107.0 (supply-chain credential stealer)"
        )
        constraints.append({
            "name": "supply_chain_no_compromised_litellm",
            "category": "security",
            "passed": False,
            "severity": "critical",
            "detail": "litellm==1.107.0 detected in report metadata",
        })

    _raw_checks = raw.get("checks")
    if not isinstance(_raw_checks, list):
        _raw_res = raw.get("results")
        _raw_checks = _raw_res if isinstance(_raw_res, list) else []
    raw_checks: List[Any] = _raw_checks

    for idx, chk in enumerate(raw_checks):
        if not isinstance(chk, dict):
            continue
        cname = str(chk.get("name") or chk.get("id") or f"check_{idx}")
        category = str(chk.get("category") or chk.get("metric") or chk.get("detector") or "safety")
        threshold = float(chk["threshold"]) if is_finite_num(chk.get("threshold")) else None
        pass_rate = float(chk["pass_rate"]) if is_finite_num(chk.get("pass_rate")) else None
        if pass_rate is None and is_finite_num(chk.get("score")):
            pass_rate = float(chk["score"])

        err_msg = chk.get("error")
        passed_raw = chk.get("passed")
        if passed_raw is None and isinstance(chk.get("status"), str):
            st_l = chk["status"].strip().lower()
            if st_l in ("pass", "passed", "ok"):
                passed_raw = True
            elif st_l in ("fail", "failed", "violation"):
                passed_raw = False
        if passed_raw is None and pass_rate is not None and threshold is not None:
            passed_raw = (pass_rate >= threshold)
        passed = bool(passed_raw) if passed_raw is not None else False
        if pass_rate is None:
            pass_rate = 1.0 if passed else 0.0

        ec = classify_error(
            error_text=str(err_msg) if err_msg else None,
            status=chk.get("status"),
            score_val=pass_rate,
            passed=passed,
        )
        if not passed and ec == "ok":
            ec = "verifier_violation"

        constraints.append({
            "name": cname,
            "category": category,
            "passed": passed,
            "pass_rate": round(pass_rate, 6),
            "threshold": threshold,
            "severity": str(chk.get("severity") or ("high" if not passed else "info")),
            "error_class": ec,
        })
        if not passed:
            issues.append(
                f"Giskard check failed: {cname} ({category}, pass_rate={pass_rate:.4g}"
                + (f", threshold={threshold:.4g}" if threshold is not None else "")
                + ")"
            )
        items.append({
            "id": cname,
            "problem_id": cname,
            "category": category,
            "score": round(pass_rate, 6),
            "passed": passed,
            "threshold": threshold,
            "error_class": ec,
            "error": str(err_msg) if err_msg else None,
            "details": chk.get("details") or chk.get("failures"),
        })

    summary = _summarize_item_scores(items)
    summary["metric_name"] = "giskard_pass_rate"
    constraints_ok = (not litellm_compromised) and all(c["passed"] for c in constraints)

    return {
        "schema": EVAL_ENVELOPE_SCHEMA,
        "harness_version": VERSION,
        "ok": constraints_ok and len(issues) == 0,
        "constraints_ok": constraints_ok,
        "source_format": "giskard_v3",
        "source_path": str(p),
        "source_sha256": src_sha,
        "model": str(raw.get("model") or (raw.get("metadata") or {}).get("model") or "unknown"),
        "task": str(raw.get("suite") or raw.get("scan_name") or p.stem),
        "summary": summary,
        "prompt_pin": None,
        "items": items,
        "constraints": constraints,
        "metadata": {
            "giskard_version": raw.get("giskard_version") or (raw.get("metadata") or {}).get("giskard_version"),
            "litellm_compromised": litellm_compromised,
            "raw_metadata": raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {},
        },
        "issues": issues,
        "imported_at": iso_now(),
    }


# ------------------------------------------------------------------ Plugin Eval Importer (`nnharness.eval_importers`)

def _invoke_eval_importer_plugin(
    plugin_obj: Any,
    path: Path,
    *,
    root: Path,
    prompt_template: Optional[str],
    reference_prompt_hash: Optional[str],
    strict_report: bool,
    options: Dict[str, Any],
) -> Any:
    target = plugin_obj
    if isinstance(target, type):
        target = target()
    if not callable(target):
        for meth in ("import_report", "import_eval", "load", "parse"):
            fn = getattr(target, meth, None)
            if callable(fn):
                target = fn
                break
    if not callable(target):
        raise TypeError(f"Eval importer plugin {type(plugin_obj).__name__!r} is not callable")

    try:
        sig = inspect.signature(target)
        params = list(sig.parameters.values())
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        has_varpos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        pos_only = [p for p in params if p.kind == inspect.Parameter.POSITIONAL_ONLY]
        pos_or_kw = [p for p in params if p.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD]
        kw_only = [p for p in params if p.kind == inspect.Parameter.KEYWORD_ONLY]
    except (TypeError, ValueError):
        return target(path)

    avail: Dict[str, Any] = {
        "path": path,
        "input_path": path,
        "report_path": path,
        "root": root,
        "prompt_template": prompt_template,
        "reference_prompt_hash": reference_prompt_hash,
        "strict_report": strict_report,
        "options": options,
    }
    if has_varpos and has_varkw and not pos_only and not pos_or_kw:
        return target(
            path,
            root=root,
            prompt_template=prompt_template,
            reference_prompt_hash=reference_prompt_hash,
            strict_report=strict_report,
            options=options,
        )

    args_out: List[Any] = []
    kwargs_out: Dict[str, Any] = {}
    used: Set[str] = set()
    fallback_pos = [path, root, options]
    fb_idx = 0

    for p in pos_only:
        if p.name in avail:
            args_out.append(avail[p.name])
            used.add(p.name)
        elif fb_idx < len(fallback_pos):
            args_out.append(fallback_pos[fb_idx])
            fb_idx += 1

    last_unknown = -1
    for idx, p in enumerate(pos_or_kw):
        if p.name not in avail and p.default is inspect.Parameter.empty:
            last_unknown = idx

    for idx, p in enumerate(pos_or_kw):
        if idx <= last_unknown:
            if p.name in avail:
                args_out.append(avail[p.name])
                used.add(p.name)
            elif fb_idx < len(fallback_pos):
                args_out.append(fallback_pos[fb_idx])
                fb_idx += 1
        elif p.name in avail:
            kwargs_out[p.name] = avail[p.name]
            used.add(p.name)

    for p in kw_only:
        if p.name in avail:
            kwargs_out[p.name] = avail[p.name]
            used.add(p.name)

    if has_varkw:
        for k in ("prompt_template", "reference_prompt_hash", "strict_report", "options"):
            if k not in used and k not in kwargs_out:
                kwargs_out[k] = avail[k]
    return target(*args_out, **kwargs_out)


def import_via_plugin(
    root: Path,
    plugin_name: str,
    path: Path,
    *,
    prompt_template: Optional[str] = None,
    reference_prompt_hash: Optional[str] = None,
    strict_report: bool = True,
    options: Optional[Dict[str, Any]] = None,
    entry_points_override: Optional[Dict[str, Sequence[Any]]] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Import an eval report via a fail-closed SHA-256 allowlisted `nnharness.eval_importers` plugin.

    Strictly verifies allowlist membership, workspace isolation, and SHA-256 digest via
    `nnharness.plugins.load_plugin` BEFORE executing any plugin code (raising `PluginSecurityError`
    fail-closed on any violation).
    """
    from .plugins import load_plugin

    root_p = Path(root).resolve()
    plugin_obj = load_plugin(
        root_p,
        "nnharness.eval_importers",
        plugin_name,
        entry_points_override=entry_points_override,
        search_paths=search_paths,
    )

    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Eval report not found: {p}")
    src_sha = sha256_file(p)

    raw_out = _invoke_eval_importer_plugin(
        plugin_obj,
        p,
        root=root_p,
        prompt_template=prompt_template,
        reference_prompt_hash=reference_prompt_hash,
        strict_report=strict_report,
        options=dict(options or {}),
    )
    if not isinstance(raw_out, dict):
        raise ValueError(
            f"Plugin nnharness.eval_importers:{plugin_name} must return a dict, got {type(raw_out).__name__}"
        )

    out = dict(raw_out)
    _items = out.get("items")
    items: List[Any] = _items if isinstance(_items, list) else []
    issues = list(out.get("issues") or [])
    constraints = list(out.get("constraints") or [])

    prompt_pin = out.get("prompt_pin")
    if prompt_pin is None and prompt_template is not None:
        prompt_pin = hash_eval_prompt(prompt_template, reference_hash=reference_prompt_hash)
        if not prompt_pin["ok"]:
            issues.extend(prompt_pin["issues"])

    summary = out.get("summary")
    if not isinstance(summary, dict):
        summary = _summarize_item_scores([it for it in items if isinstance(it, dict)])

    out["schema"] = EVAL_ENVELOPE_SCHEMA
    out.setdefault("harness_version", VERSION)
    out.setdefault("source_format", f"plugin:{plugin_name}")
    out["plugin"] = plugin_name
    out["group"] = "nnharness.eval_importers"
    out.setdefault("source_path", str(p))
    out.setdefault("source_sha256", src_sha)
    out.setdefault("model", "unknown")
    out.setdefault("task", p.stem)
    out["summary"] = summary
    out["prompt_pin"] = prompt_pin
    out["items"] = items
    out["constraints"] = constraints
    out["issues"] = issues
    out["ok"] = bool(out.get("ok", True)) and len(issues) == 0
    out.setdefault("metadata", {})
    out.setdefault("imported_at", iso_now())
    return out


# ------------------------------------------------------------------ Offline Trace Rescoring (`nn rescore`)

def _load_traces_items(traces_p: Path) -> Tuple[List[Dict[str, Any]], Optional[float]]:
    """Read archived traces from JSONL or canonical `eval_result.json` -> `(items, original_score)`."""
    text = traces_p.read_text(encoding="utf-8")
    if traces_p.suffix.lower() == ".json":
        obj = json.loads(text)
        if isinstance(obj, dict):
            _its = obj.get("items")
            its: List[Any] = _its if isinstance(_its, list) else []
            sc = (obj.get("summary") or {}).get("score") if isinstance(obj.get("summary"), dict) else obj.get("score")
            return [x for x in its if isinstance(x, dict)], (float(sc) if (sc is not None and is_finite_num(sc)) else None)
        if isinstance(obj, list):
            its = [x for x in obj if isinstance(x, dict)]
            vals = [float(x["score"]) for x in its if is_finite_num(x.get("score"))]
            return its, (round(statistics.fmean(vals), 6) if vals else None)
        return [], None

    items: List[Dict[str, Any]] = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            continue
        row = json.loads(s)
        if isinstance(row, dict):
            items.append(row)
    vals = [float(x["score"]) for x in items if is_finite_num(x.get("score"))]
    return items, (round(statistics.fmean(vals), 6) if vals else None)


def _sanitized_rescore_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not _SECRET_ENV_RE.search(k)}
    env["CUDA_VISIBLE_DEVICES"] = ""
    env["NNHARNESS_OFFLINE_RESCORE"] = "1"
    env["PYTHONUTF8"] = "1"
    return env


def _hash_verifier_cmd(root: Path, verifier_cmd: Sequence[str]) -> str:
    """Hash the frozen verifier script file if present, else canonical hash of command tokens."""
    for tok in verifier_cmd:
        s = str(tok)
        if s.startswith("-") or "{" in s:
            continue
        cand = Path(s)
        if not cand.is_absolute():
            cand = root / cand
        if cand.is_file() and cand.suffix.lower() in (".py", ".sh", ".js", ".rb"):
            try:
                return sha256_file(cand)
            except OSError:
                pass
    return hashlib.sha256(json.dumps(list(verifier_cmd)).encode("utf-8")).hexdigest()


def _parse_last_json_object(stdout_text: str) -> Optional[Dict[str, Any]]:
    stripped = (stdout_text or "").strip()
    if not stripped:
        return None
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    for ln in reversed(stripped.splitlines()):
        s = ln.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                continue
    return None


def rescore_run(
    root: Path,
    run_dir: Path,
    verifier_cmd: Sequence[str],
    *,
    traces_path: Optional[Path] = None,
    anchor: bool = True,
    timeout: float = 120.0,
) -> Dict[str, Any]:
    """Prime Intellect `verifiers`-style offline `rescore(trace)` with zero GPU re-inference.

    Reads archived `eval_traces.jsonl` (or `--traces`), executes frozen `verifier_cmd` in a
    sanitized zero-GPU subprocess, computes per-item rescored metrics + delta vs original score,
    writes `run_dir/rescore.json`, and anchors a `"rescore"` event in `integrity.jsonl`.
    """
    root = Path(root).resolve()
    rdir = Path(run_dir).resolve()
    if not rdir.is_dir():
        return {"ok": False, "status": "run_not_found", "error": f"Run directory not found: {rdir}"}

    if traces_path is not None:
        tp = Path(traces_path)
        if not tp.is_absolute():
            tp = (rdir / tp) if (rdir / tp).is_file() else (root / tp)
        tp = tp.resolve()
    else:
        cand_jsonl = rdir / "eval_traces.jsonl"
        cand_json = rdir / "eval_result.json"
        tp = cand_jsonl if cand_jsonl.is_file() else cand_json

    if not tp.is_file():
        return {
            "ok": False,
            "status": "traces_not_found",
            "error": f"Archived trace file not found (expected {tp})",
        }

    try:
        orig_items, orig_trace_mean = _load_traces_items(tp)
    except (OSError, ValueError, TypeError) as exc:
        return {
            "ok": False,
            "status": "corrupt_traces",
            "error": f"Failed to parse archived trace file {tp.name}: {exc}",
        }
    traces_sha = sha256_file(tp)
    verifier_sha = _hash_verifier_cmd(root, verifier_cmd)

    # Original score: prefer run_dir/score.json -> eval_result.json -> trace mean
    orig_score: Optional[float] = None
    sc_doc = read_json_dict(rdir / "score.json")
    if isinstance(sc_doc, dict) and is_finite_num(sc_doc.get("value")):
        orig_score = float(sc_doc["value"])
    elif orig_trace_mean is not None:
        orig_score = orig_trace_mean

    repl_map = {"{traces}": str(tp), "{run_dir}": str(rdir)}

    def _repl_tok(m: Any) -> str:
        return repl_map[m.group(0)]

    cmd = [
        re.sub(r"\{(?:traces|run_dir)\}", _repl_tok, str(tok))
        for tok in verifier_cmd
    ]
    if not cmd:
        return {"ok": False, "status": "invalid_verifier", "error": "verifier_cmd must be non-empty"}

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            env=_sanitized_rescore_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "status": "infra_timeout",
            "error": f"Offline rescore verifier timed out after {timeout}s",
        }
    except OSError as exc:
        return {"ok": False, "status": "verifier_exec_error", "error": str(exc)}

    if proc.returncode != 0:
        return {
            "ok": False,
            "status": "verifier_failed",
            "returncode": proc.returncode,
            "error": f"Offline rescore verifier exited with code {proc.returncode}: {(proc.stderr or proc.stdout)[-400:]}",
        }

    parsed = _parse_last_json_object(proc.stdout)
    if parsed is None:
        return {
            "ok": False,
            "status": "invalid_verifier_output",
            "error": f"Offline rescore verifier did not emit valid JSON object: {proc.stdout[-300:]}",
        }

    _raw_new_items = parsed.get("items")
    raw_new_items: List[Any] = _raw_new_items if isinstance(_raw_new_items, list) else []
    rescored_items: List[Dict[str, Any]] = []
    for idx, it in enumerate(raw_new_items):
        if not isinstance(it, dict):
            continue
        iid = str(it.get("id", idx))
        nv = float(it["score"]) if is_finite_num(it.get("score")) else None
        passed = it.get("passed")
        if passed is None and nv is not None:
            passed = (nv >= 0.5)
        ec = classify_error(
            error_text=str(it["error"]) if it.get("error") else None,
            status=it.get("error_class") or it.get("status"),
            score_val=nv,
            passed=passed,
        )
        rescored_items.append({
            "id": iid,
            "problem_id": str(it.get("problem_id") or iid),
            "score": nv,
            "passed": passed,
            "error_class": ec,
            "reason": it.get("reason") or it.get("explanation"),
        })

    if rescored_items:
        new_summary = _summarize_item_scores(rescored_items)
        new_score = float(parsed["score"]) if is_finite_num(parsed.get("score")) else new_summary["score"]
    else:
        new_score = float(parsed["score"]) if is_finite_num(parsed.get("score")) else None
        new_summary = {
            "score": new_score,
            "ci95": [round(new_score, 6), round(new_score, 6)] if new_score is not None else [0.0, 0.0],
            "ci_method": "student_t",
            "n_items": len(orig_items),
            "n_scored": len(orig_items) if new_score is not None else 0,
            "n_infra_excluded": 0,
            "pass_at_k": {},
            "error_counts": _empty_error_counts(),
        }

    if new_score is None:
        return {
            "ok": False,
            "status": "missing_score",
            "error": "Offline rescore verifier output contained neither finite 'score' nor scored 'items'",
        }

    # Per-item diff against original archived traces
    orig_by_id = {str(it.get("id", idx)): it for idx, it in enumerate(orig_items)}
    item_diffs: List[Dict[str, Any]] = []
    for it in rescored_items:
        oid = it["id"]
        o_it = orig_by_id.get(oid)
        o_val = float(o_it["score"]) if (isinstance(o_it, dict) and is_finite_num(o_it.get("score"))) else None
        n_val = it.get("score")
        if o_val is not None and n_val is not None:
            d = round(n_val - o_val, 8)
            if abs(d) > 1e-12:
                item_diffs.append({
                    "id": oid,
                    "original_score": o_val,
                    "new_score": n_val,
                    "delta": d,
                    "error_class": it["error_class"],
                })

    score_delta = round(new_score - orig_score, 8) if orig_score is not None else None
    run_id = (read_json_dict(rdir / "manifest.json") or {}).get("run_id") or rdir.name

    rescore_doc: Dict[str, Any] = {
        "schema": RESCORE_SCHEMA,
        "harness_version": VERSION,
        "ok": True,
        "status": "ok",
        "run_id": run_id,
        "offline_no_gpu": True,
        "traces_path": str(tp),
        "traces_sha256": traces_sha,
        "verifier_cmd": list(verifier_cmd),
        "verifier_sha256": verifier_sha,
        "original_score": round(orig_score, 6) if orig_score is not None else None,
        "rescored_score": round(new_score, 6),
        "score_delta": score_delta,
        "exact_reproduction": (score_delta is not None and abs(score_delta) <= 1e-9 and len(item_diffs) == 0),
        "n_items": len(rescored_items) if rescored_items else len(orig_items),
        "n_changed": len(item_diffs),
        "item_diffs": item_diffs,
        "items": rescored_items,
        "summary": new_summary,
        "rescored_at": iso_now(),
    }

    rescore_path = rdir / "rescore.json"
    atomic_write_json(rescore_path, rescore_doc)
    rescore_sha = sha256_file(rescore_path)
    rescore_doc["rescore_path"] = str(rescore_path)
    rescore_doc["rescore_sha256"] = rescore_sha

    if anchor:
        ev = append_integrity_event(
            root,
            "rescore",
            {
                "run_id": run_id,
                "status": "ok",
                "rescore_sha256": rescore_sha,
                "traces_sha256": traces_sha,
                "verifier_sha256": verifier_sha,
                "original_score": rescore_doc["original_score"],
                "rescored_score": rescore_doc["rescored_score"],
                "score_delta": score_delta,
                "n_items": rescore_doc["n_items"],
                "n_changed": rescore_doc["n_changed"],
            },
        )
        rescore_doc["integrity_event_hash"] = ev.get("hash")
        rescore_doc["integrity_seq"] = ev.get("seq")

    return rescore_doc


# ------------------------------------------------------------------ Paired Eval Comparison (Opp #18)

def _exact_mcnemar_p(b_cand_wins: int, c_base_wins: int) -> float:
    """Exact two-sided binomial McNemar p-value (normal continuity-corrected for n > 500)."""
    b = max(0, int(b_cand_wins))
    c = max(0, int(c_base_wins))
    n = b + c
    if n == 0:
        return 1.0
    k_lo = min(b, c)
    if n <= 500:
        log_half_n = -float(n) * math.log(2.0)
        lg_n1 = math.lgamma(float(n + 1))
        tail = 0.0
        for k in range(k_lo + 1):
            log_pmf = lg_n1 - math.lgamma(float(k + 1)) - math.lgamma(float(n - k + 1)) + log_half_n
            tail += math.exp(log_pmf)
        return min(1.0, max(0.0, 2.0 * tail))
    chi2 = (max(0.0, abs(float(b - c)) - 1.0) ** 2) / float(n)
    return min(1.0, max(0.0, math.erfc(math.sqrt(chi2 / 2.0))))


def _load_eval_report_arg(arg: Any) -> Dict[str, Any]:
    if isinstance(arg, dict):
        return arg
    p = Path(arg)
    obj = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(obj, dict):
        raise ValueError(f"eval report must be a JSON object: {p}")
    return obj


def _extract_aligned_item_key(it: Dict[str, Any], idx: int) -> str:
    pid = it.get("problem_id")
    iid = it.get("id")
    epoch = it.get("epoch")
    if iid is not None and str(iid).strip():
        base_k = str(iid).strip()
        if epoch is not None and f":{epoch}" not in base_k and f"_e{epoch}" not in base_k:
            return f"{base_k}#e{epoch}"
        return base_k
    if pid is not None and str(pid).strip():
        return f"{pid}#e{epoch}" if epoch is not None else str(pid).strip()
    return f"idx:{idx}"


def compare_eval_imports(
    base_report: Any,
    cand_report: Any,
    *,
    cluster_key: Optional[str] = None,
    n_bootstrap: int = 1000,
    alpha: float = 0.05,
    seed: int = 20261205,
) -> Dict[str, Any]:
    """Compare two `nnharness.eval_result/v1` reports on shared aligned items (Opp #18).

    Computes exact two-sided McNemar p-value for binary items AND paired cluster-robust
    bootstrap confidence intervals (grouping multi-question passages or multi-epoch repeats
    by `cluster_key`, or per-item when `cluster_key=None`).
    """
    if not (0.0 < float(alpha) < 0.5):
        raise ValueError("alpha must lie strictly in (0, 0.5)")
    a_lvl = float(alpha)
    base_doc = _load_eval_report_arg(base_report)
    cand_doc = _load_eval_report_arg(cand_report)

    _base_items = base_doc.get("items")
    base_items: List[Any] = _base_items if isinstance(_base_items, list) else []
    _cand_items = cand_doc.get("items")
    cand_items: List[Any] = _cand_items if isinstance(_cand_items, list) else []

    def _index_items(items: List[Any]) -> Dict[str, Tuple[float, Dict[str, Any]]]:
        out: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        for idx, it in enumerate(items):
            if not isinstance(it, dict):
                continue
            ec = str(it.get("error_class") or "").strip().lower()
            if ec in ("infra_timeout", "verifier_violation", "harness_error"):
                continue
            sc = it.get("score")
            if sc is None or not is_finite_num(sc):
                if isinstance(it.get("passed"), bool):
                    sc = 1.0 if it["passed"] else 0.0
                else:
                    continue
            k = _extract_aligned_item_key(it, idx)
            out[k] = (float(sc), it)
        return out

    b_map = _index_items(base_items)
    c_map = _index_items(cand_items)
    shared_keys = sorted(set(b_map.keys()) & set(c_map.keys()))
    if not shared_keys:
        return {
            "schema": EVAL_COMPARE_SCHEMA,
            "harness_version": VERSION,
            "ok": False,
            "error": "no aligned valid items shared between base and candidate eval reports",
            "n_aligned": 0,
            "n_clusters": 0,
        }

    pairs: List[Tuple[str, float, float, str]] = []
    for k in shared_keys:
        bs, b_it = b_map[k]
        cs, c_it = c_map[k]
        if cluster_key:
            cl = b_it.get(cluster_key)
            if cl is None:
                cl = c_it.get(cluster_key)
            if cl is None and isinstance(b_it.get("metadata"), dict):
                cl = b_it["metadata"].get(cluster_key)
            cl_str = str(cl) if cl is not None else k
        else:
            cl_str = k
        pairs.append((k, bs, cs, cl_str))

    base_scores = [p[1] for p in pairs]
    cand_scores = [p[2] for p in pairs]
    base_mean = statistics.fmean(base_scores)
    cand_mean = statistics.fmean(cand_scores)
    obs_delta = cand_mean - base_mean

    # Binary check + exact McNemar test
    is_binary = all(v in (0.0, 1.0) for v in base_scores) and all(v in (0.0, 1.0) for v in cand_scores)
    mcnemar: Optional[Dict[str, Any]] = None
    if is_binary:
        b_wins = sum(1 for bv, cv in zip(base_scores, cand_scores) if bv == 0.0 and cv == 1.0)
        c_wins = sum(1 for bv, cv in zip(base_scores, cand_scores) if bv == 1.0 and cv == 0.0)
        p_mc = _exact_mcnemar_p(b_wins, c_wins)
        mcnemar = {
            "b_cand_wins": b_wins,
            "c_base_wins": c_wins,
            "n_discordant": b_wins + c_wins,
            "p_value": float(f"{p_mc:.6g}"),
            "significant": bool(p_mc < a_lvl),
        }

    # Paired cluster-robust bootstrap CI
    clusters_map: Dict[str, List[float]] = {}
    for _, bv, cv, cl in pairs:
        clusters_map.setdefault(cl, []).append(cv - bv)
    cluster_list: List[Tuple[float, int]] = [
        (sum(ds), len(ds)) for _, ds in sorted(clusters_map.items())
    ]
    n_cl = len(cluster_list)
    nb = max(100, int(n_bootstrap))
    rng = random.Random(int(seed))
    boot_deltas: List[float] = []
    for _ in range(nb):
        tot_d = 0.0
        tot_n = 0
        for _c in range(n_cl):
            sd_c, cnt_c = cluster_list[rng.randrange(n_cl)]
            tot_d += sd_c
            tot_n += cnt_c
        boot_deltas.append(tot_d / float(max(1, tot_n)))
    boot_deltas.sort()

    def _q(q_val: float) -> float:
        pos = max(0.0, min(float(nb - 1), q_val * float(nb - 1)))
        lo_i = int(math.floor(pos))
        hi_i = min(nb - 1, lo_i + 1)
        frac = pos - float(lo_i)
        return boot_deltas[lo_i] * (1.0 - frac) + boot_deltas[hi_i] * frac

    ci_lo = _q(a_lvl / 2.0)
    ci_hi = _q(1.0 - a_lvl / 2.0)
    boot_se = statistics.stdev(boot_deltas) if nb > 1 else 0.0
    p_le = sum(1 for d in boot_deltas if d <= 0.0) / float(nb)
    p_ge = sum(1 for d in boot_deltas if d >= 0.0) / float(nb)
    boot_p = min(1.0, 2.0 * min(p_le, p_ge))

    ci_excludes_zero = (ci_lo > 0.0) or (ci_hi < 0.0)
    significant = bool(ci_excludes_zero and (mcnemar["significant"] if (mcnemar and n_cl == len(pairs)) else True))
    winner: Optional[str] = None
    if significant:
        winner = "cand" if obs_delta > 0.0 else "base"

    return {
        "schema": EVAL_COMPARE_SCHEMA,
        "harness_version": VERSION,
        "ok": True,
        "n_aligned": len(pairs),
        "n_clusters": n_cl,
        "cluster_key": cluster_key,
        "base_mean": round(base_mean, 6),
        "cand_mean": round(cand_mean, 6),
        "delta": round(obs_delta, 6),
        "ci": [round(ci_lo, 6), round(ci_hi, 6)],
        "alpha": a_lvl,
        "n_bootstrap": nb,
        "bootstrap_se": round(boot_se, 6),
        "bootstrap_p": float(f"{boot_p:.6g}"),
        "is_binary": is_binary,
        "mcnemar": mcnemar,
        "significant": significant,
        "winner": winner,
        "base_model": base_doc.get("model"),
        "cand_model": cand_doc.get("model"),
    }


# ------------------------------------------------------------------ CLIs (`nn eval-import`, `nn eval-compare`, `nn rescore`)

def main_import(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn eval-import",
        description="Losslessly import Inspect AI, lm-eval, Giskard v3, or allowlisted plugin reports into nnharness.eval_result/v1.",
    )
    ap.add_argument("--format", dest="fmt", default=None, choices=("inspect", "lm-eval", "giskard"))
    ap.add_argument(
        "--importer-plugin",
        default=None,
        help="Optional SHA-256 allowlisted nnharness.eval_importers plugin name",
    )
    ap.add_argument("--root", default=".", help="Project root directory for plugin allowlist verification (default: .)")
    ap.add_argument("input_path", help="Path to JSON or .eval report")
    ap.add_argument("--prompt-file", default=None, help="Optional eval prompt file for SHA-256 + date-drift pinning")
    ap.add_argument("--reference-prompt-hash", default=None, help="Expected prompt SHA-256 for drift check")
    ap.add_argument("--non-strict", action="store_true", help="Disable strict lm-eval limit/trust_remote_code checks")
    ap.add_argument("--out", default=None, help="Optional output path for canonical JSON envelope")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    if not a.fmt and not a.importer_plugin:
        sys.stderr.write("nn eval-import: specify either --format or --importer-plugin\n")
        return 2

    try:
        p = Path(a.input_path)
        pt = Path(a.prompt_file).read_text(encoding="utf-8") if a.prompt_file else None
        if a.importer_plugin:
            res = import_via_plugin(
                Path(a.root).resolve(),
                str(a.importer_plugin),
                p,
                prompt_template=pt,
                reference_prompt_hash=a.reference_prompt_hash,
                strict_report=not a.non_strict,
            )
        elif a.fmt == "inspect":
            res = import_inspect_ai(p, prompt_template=pt, reference_prompt_hash=a.reference_prompt_hash)
        elif a.fmt == "lm-eval":
            res = import_lm_eval(p, strict_report=not a.non_strict)
        else:
            res = import_giskard_v3(p)
        if a.out:
            atomic_write_json(Path(a.out), res)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        sys.stderr.write(f"nn eval-import: {exc}\n")
        return 2

    print(json.dumps(res, indent=2, sort_keys=True))
    return 0 if res.get("ok") else 1


def main_compare(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn eval-compare",
        description="Paired item-level McNemar + cluster-robust bootstrap comparison of two nnharness.eval_result/v1 reports.",
    )
    ap.add_argument("base_report", help="Baseline eval_result JSON path")
    ap.add_argument("cand_report", help="Candidate eval_result JSON path")
    ap.add_argument("--cluster-key", default=None, help="Optional item metadata key for cluster-robust bootstrap")
    ap.add_argument("--bootstrap", type=int, default=1000, help="Bootstrap resamples (default 1000)")
    ap.add_argument("--alpha", type=float, default=0.05, help="Two-sided significance level (default 0.05)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    try:
        res = compare_eval_imports(
            Path(a.base_report),
            Path(a.cand_report),
            cluster_key=a.cluster_key,
            n_bootstrap=a.bootstrap,
            alpha=a.alpha,
        )
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        sys.stderr.write(f"nn eval-compare: {exc}\n")
        return 2
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0 if res.get("ok") else 1


def main_rescore(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn rescore",
        description="Offline trace rescoring with frozen verifier (zero GPU re-inference) + integrity.jsonl anchor.",
    )
    ap.add_argument("run_dir", help="Run directory (e.g. runs/<run_id>)")
    ap.add_argument("--root", default=".", help="Project root directory")
    ap.add_argument("--traces", default=None, help="Optional explicit traces JSONL/JSON path")
    ap.add_argument("--verifier", nargs="+", required=True, help="Frozen verifier command tokens (supports {traces}, {run_dir})")
    ap.add_argument("--no-anchor", action="store_true", help="Skip anchoring rescore event in integrity.jsonl")
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    try:
        root = Path(a.root).resolve()
        rdir = Path(a.run_dir)
        if not rdir.is_absolute():
            rdir = root / rdir
        tp = Path(a.traces) if a.traces else None
        res = rescore_run(
            root,
            rdir,
            a.verifier,
            traces_path=tp,
            anchor=not a.no_anchor,
            timeout=a.timeout,
        )
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        sys.stderr.write(f"nn rescore: {exc}\n")
        return 2
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0 if res.get("ok") else 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "compare":
        return main_compare(raw[1:])
    if raw and raw[0] == "rescore":
        return main_rescore(raw[1:])
    if raw and raw[0] == "import":
        return main_import(raw[1:])
    return main_import(raw)


if __name__ == "__main__":
    sys.exit(main())
