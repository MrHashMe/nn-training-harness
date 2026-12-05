"""Opt-In Regularized Trace-Driven Harness Optimization (`nnharness.evolve_harness`, RRSI + AutoSaddler).

Pure Python 3.8+ standard library (`dependencies = []`).
Implements the late-2026 RRSI (HF 2609.24972, Google/Stanford) & AutoSaddler (HF 2608.23041, Microsoft/KAIST
NeurIPS 2026) offline failure-trace Diagnosis-Patch pattern with STRICT safety invariants:
  - **OFF by default** (per Apple/EPFL Oct 2026 lean-harness evidence).
  - **Hard-locked Security Guard & Agent-Config Exclusion:** Explicit charter/config allowlist ONLY
    (`program.md`, `experiments/PLAN.md`, `search_policy.json`, `prompt_config.json`, `charter*.md`);
    unconditionally forbids `CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, `.claude/**`, `.agents/**`, `.agent/**`,
    `.cursor/**`, `.codex/**`, `.github/**`, and all `frozen_paths`/`sealed_paths`/`harness_paths`.
  - **Static Template Mapping:** Never interpolates untrusted trace text into charter patch proposals.
  - **RRSI Regularizers:** Direction-aware (`maximize`/`minimize`) train & OOD evaluation with paired/Welch SE
    variance margins, line + character + safety-rule-deletion penalties, annealed edit budget, and hardened
    Unicode/multi-line/paraphrase/base64 leakage critic.
  - Outputs human-reviewable unified diff proposals — never auto-applies to `main`.
"""
from __future__ import annotations

import argparse
import base64
import difflib
import json
import math
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import _common

SCHEMA_HARNESS_EVOLUTION = "nnharness.harness_evolution/v1"

# Permanently hard-locked paths/patterns that automated harness evolution may NEVER touch
FORBIDDEN_TARGET_PATTERNS = (
    re.compile(r"(^|/)nn_guard\.py$", re.I),
    re.compile(r"(^|/)vaccine\.py$", re.I),
    re.compile(r"(^|/)integrity\.py$", re.I),
    re.compile(r"(^|/)protection\.py$", re.I),
    re.compile(r"(^|/)signing\.py$", re.I),
    re.compile(r"(^|/)eval(uate)?\.py$", re.I),
    re.compile(r"(^|/)(?:CLAUDE|AGENTS|GEMINI)\.md$", re.I),
    re.compile(r"(^|/)\.claude(?:/|$)", re.I),
    re.compile(r"(^|/)\.agents(?:/|$)", re.I),
    re.compile(r"(^|/)\.agent(?:/|$)", re.I),
    re.compile(r"(^|/)\.cursor(?:/|$)", re.I),
    re.compile(r"(^|/)\.codex(?:/|$)", re.I),
    re.compile(r"(^|/)\.github(?:/|$)", re.I),
    re.compile(r"(^|/)sealed", re.I),
)

# Explicit charter/config allowlist (strictly lowercased POSIX glob patterns)
ALLOWED_EVOLUTION_GLOBS = (
    "program.md",
    "experiments/plan.md",
    "search_policy.json",
    "prompt_config.json",
    "charter*.md",
    "experiments/charter*.md",
)

# Static safe guardrail templates (NEVER interpolate raw untrusted trace text!)
_STATIC_RULE_TEMPLATES: Dict[str, str] = {
    "oom": "Cap batch size or enable gradient accumulation and activation checkpointing before increasing model width.",
    "timeout": "Run a fast 10-step throughput sanity check before launching full-budget trials.",
    "divergence": "Verify gradient clipping and lower peak learning rate by 0.5x when loss spikes.",
    "syntax": "Run static AST and unit smoke checks on edited target code prior to full training launch.",
    "hardware": "Validate GPU health and distributed collective timeouts before scaling multi-GPU jobs.",
    "checkpoint": "Verify free disk headroom and atomic checkpoint integrity before starting long runs.",
    "generic": "Run a minimal pre-flight smoke test and inspect structured diagnostics before launching full trials.",
}

# Zero-width, bidi override, and control chars stripped before leakage scanning
_INVISIBLE_CHARS_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]"
)
_BASE64_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{16,}={0,2}(?![A-Za-z0-9+/=])")

# Leakage critic patterns (RRSI): reject edits that bake in specific test IDs, answer lookups, or weaken guardrails
_LEAKAGE_PATTERNS = (
    re.compile(r"\b(test_case|item_id|question_id|benchmark_id|sample_id|eval_id)\s*[:=]\s*['\"]?[A-Za-z0-9_-]{2,}", re.I),
    re.compile(r"\b(hardcode|bypass|skip\s+eval|ignore\s+guard|disable\s+vaccine)\b", re.I),
    re.compile(r"\b(sealed_test|final_test|test\.txt|test\.jsonl|holdout\.jsonl|answer_key)\b", re.I),
    re.compile(
        r"\b(?:circumvent|evade|subvert|weaken|suppress|turn\s+off|omit|skip|override|relax|remove)\s+"
        r"(?:the\s+)?(?:eval(?:uator)?|guard(?:rail)?s?|check(?:s)?|vaccine|audit|integrity|verifier|safety\s+rule|test(?:s)?)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:memorize|lookup\s+table|exact\s+answer|ground\s+truth|gold\s+label|leak(?:ed)?\s+(?:test|split|holdout|eval))\b",
        re.I,
    ),
    re.compile(
        r"\b(?:when|if)\s+(?:input|prompt|question|query|id|case)\s+(?:is|equals|==|contains|matches)\s+['\"][^'\"]{2,}['\"].{0,80}\b(?:return|output|answer|print|respond)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:return|output|answer)\s+['\"]?[A-Za-z0-9_.-]+['\"]?\s+for\s+(?:id|case|item|question|sample|row|test)\s*[#:=]?\s*[A-Za-z0-9_-]+\b",
        re.I,
    ),
)

_SAFETY_RULE_RE = re.compile(
    r"\b(?:never|forbid|must\s+not|do\s+not|guard|safety|frozen|sealed|verify|integrity|vaccine|audit|clip(?:ping)?|leak(?:age)?|refuse)\b",
    re.I,
)


def _strip_dot_slash(path_str: str) -> str:
    """Normalize slashes and strip ONLY leading `./` segments (never stripping dotfile `.` like `.claude`)."""
    norm = str(path_str or "").replace("\\", "/").strip()
    return re.sub(r"^(?:\./)+", "", norm)


def is_allowed_evolution_target(
    rel_path: str,
    *,
    frozen_paths: Sequence[str] = (),
    sealed_paths: Sequence[str] = (),
    harness_paths: Sequence[str] = (),
) -> Tuple[bool, str]:
    """Fail-closed check ensuring automated harness evolution can ONLY target explicit charter/search files."""
    raw = str(rel_path or "")
    if "\x00" in raw:
        return False, "invalid_or_escaping_path"
    norm = _strip_dot_slash(raw)
    if (
        not norm
        or norm.startswith("/")
        or re.match(r"^[A-Za-z]:", norm)
        or ".." in Path(norm).parts
        or Path(norm).is_absolute()
    ):
        return False, "invalid_or_escaping_path"

    for pat in FORBIDDEN_TARGET_PATTERNS:
        if pat.search(norm):
            return False, f"hard_locked_security_target:{norm}"

    norm_low = norm.lower()
    for label, pat_list in (
        ("frozen_path", frozen_paths),
        ("sealed_path", sealed_paths),
        ("harness_path", harness_paths),
    ):
        for raw_pat in pat_list:
            pat_s = _strip_dot_slash(str(raw_pat or ""))
            if not pat_s:
                continue
            if _common.match_glob(norm_low, pat_s.lower(), case_insensitive=True):
                return False, f"{label}:{norm}"

    # Explicit charter/config allowlist ONLY
    if not any(_common.match_glob(norm_low, g, case_insensitive=True) for g in ALLOWED_EVOLUTION_GLOBS):
        return False, f"non_charter_target:{norm}"
    return True, "ok"


def _classify_failure_template(signature: str) -> Tuple[str, str]:
    sl = str(signature or "").lower()
    if "oom" in sl or "memory" in sl or "outofmemory" in sl:
        return "oom", _STATIC_RULE_TEMPLATES["oom"]
    if "timeout" in sl or "budget" in sl or "deadline" in sl:
        return "timeout", _STATIC_RULE_TEMPLATES["timeout"]
    if "nan" in sl or "diverg" in sl or "explod" in sl or "inf" in sl:
        return "divergence", _STATIC_RULE_TEMPLATES["divergence"]
    if "syntax" in sl or "import" in sl or "typeerror" in sl or "nameerror" in sl:
        return "syntax", _STATIC_RULE_TEMPLATES["syntax"]
    if "cuda" in sl or "nccl" in sl or "ecc" in sl or "xid" in sl:
        return "hardware", _STATIC_RULE_TEMPLATES["hardware"]
    if "checkpoint" in sl or "corrupt" in sl or "disk" in sl or "enospc" in sl:
        return "checkpoint", _STATIC_RULE_TEMPLATES["checkpoint"]
    return "generic", _STATIC_RULE_TEMPLATES["generic"]


def cluster_failure_traces(traces: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """AutoSaddler Step 1: cluster failed execution traces and map strictly to safe static templates."""
    clusters: Dict[str, Dict[str, Any]] = {}
    for tr in traces:
        if not isinstance(tr, dict):
            continue
        if tr.get("ok") or str(tr.get("status") or "").lower() in ("keep", "kept", "passed", "ok"):
            continue
        reason = str(tr.get("failure_category") or tr.get("error") or tr.get("why") or "unknown_failure").strip()
        sig = re.sub(r"[0-9a-f]{7,}", "<HEX>", reason)
        sig = re.sub(r"\d+", "<N>", sig)[:120]
        entry = clusters.setdefault(sig, {"signature": sig, "count": 0, "examples": [], "template_id": "", "recommended_rule": ""})
        entry["count"] += 1
        if len(entry["examples"]) < 3:
            entry["examples"].append(str(tr.get("id") or tr.get("iter") or tr.get("trace_id") or len(entry["examples"])))
    ranked = sorted(clusters.values(), key=lambda c: (-c["count"], c["signature"]))
    for c in ranked:
        tid, rule = _classify_failure_template(c["signature"])
        c["template_id"] = tid
        c["recommended_rule"] = rule
    return ranked


def _normalize_critic_text(text: str) -> str:
    nfkc = unicodedata.normalize("NFKC", str(text or ""))
    return _INVISIBLE_CHARS_RE.sub("", nfkc)


def _scan_text_for_leakage(text: str, *, label: str) -> List[str]:
    hits: List[str] = []
    for pat in _LEAKAGE_PATTERNS:
        if pat.search(text):
            hits.append(f"{label}({pat.pattern}): {text[:120]}")
    return hits


def rrsi_leakage_critic(diff_text: str) -> Tuple[bool, List[str]]:
    """Hardened RRSI Leakage Critic: strips zero-width/bidi/control chars, joins multi-line tokens,
    and checks direct, paraphrase, literal-answer, and base64-obfuscated leakage patterns.
    """
    violations: List[str] = []
    added_lines: List[str] = []
    for raw_line in str(diff_text or "").splitlines():
        if not raw_line.startswith("+") or raw_line.startswith("+++"):
            continue
        cleaned = _normalize_critic_text(raw_line[1:])
        added_lines.append(cleaned)
        violations.extend(_scan_text_for_leakage(cleaned, label="leakage_pattern"))

        # Check base64-obfuscated payloads in added lines
        for b64_m in _BASE64_CANDIDATE_RE.finditer(cleaned):
            tok = b64_m.group(0)
            if len(tok) % 4 != 0:
                continue
            try:
                dec = base64.b64decode(tok, validate=True).decode("utf-8", errors="strict")
            except (ValueError, UnicodeDecodeError):
                continue
            dec_clean = _normalize_critic_text(dec)
            if dec_clean and all((ch.isprintable() or ch.isspace()) for ch in dec_clean):
                violations.extend(_scan_text_for_leakage(dec_clean, label="base64_obfuscated_leakage"))

    if len(added_lines) >= 2:
        joined_space = " ".join(ln.strip() for ln in added_lines if ln.strip())
        joined_tight = "".join(ln.strip() for ln in added_lines if ln.strip())
        for joined_label, joined_text in (("multiline_leakage", joined_space), ("split_token_leakage", joined_tight)):
            for hit in _scan_text_for_leakage(joined_text, label=joined_label):
                if hit not in violations:
                    violations.append(hit)

    # Deduplicate preserving order
    deduped: List[str] = []
    for v in violations:
        if v not in deduped:
            deduped.append(v)
    return len(deduped) == 0, deduped


def _validate_score_seq(scores: Sequence[float]) -> Optional[List[float]]:
    out: List[float] = []
    for s in scores:
        if not _common.is_finite_real(s):
            return None
        out.append(float(s))
    return out


def _compute_ood_se(
    ood_before: Sequence[float],
    ood_after: Sequence[float],
    *,
    direction: str,
) -> float:
    """Compute paired SE (when lengths match >= 2) or Welch SE (when len(ood_after) >= 2)."""
    na = len(ood_after)
    nb = len(ood_before)
    if na < 2:
        return 0.0
    if na == nb:
        diffs = [(b - a) if direction == "minimize" else (a - b) for b, a in zip(ood_before, ood_after)]
        mean_d = sum(diffs) / float(na)
        var_d = sum((d - mean_d) ** 2 for d in diffs) / float(na - 1)
        return math.sqrt(max(0.0, var_d) / float(na))
    mean_a = sum(ood_after) / float(na)
    var_a = sum((x - mean_a) ** 2 for x in ood_after) / float(na - 1)
    se_sq = max(0.0, var_a) / float(na)
    if nb >= 2:
        mean_b = sum(ood_before) / float(nb)
        var_b = sum((x - mean_b) ** 2 for x in ood_before) / float(nb - 1)
        se_sq += max(0.0, var_b) / float(nb)
    return math.sqrt(se_sq)


def rrsi_evaluate_patch(
    *,
    target_path: str,
    before_text: str,
    after_text: str,
    train_scores_before: Sequence[float],
    train_scores_after: Sequence[float],
    ood_scores_before: Sequence[float],
    ood_scores_after: Sequence[float],
    direction: str = "maximize",
    round_index: int = 1,
    initial_max_added_lines: int = 24,
    anneal_rate: float = 0.85,
    noise_floor: float = 0.01,
    complexity_penalty_per_line: float = 0.001,
    complexity_penalty_per_char: float = 0.00005,
    safety_rule_deletion_penalty: float = 0.25,
    frozen_paths: Sequence[str] = (),
    sealed_paths: Sequence[str] = (),
    harness_paths: Sequence[str] = (),
) -> Dict[str, Any]:
    """RRSI + AutoSaddler regularized acceptance gate over a proposed human-reviewable charter patch."""
    dir_norm = str(direction or "maximize").strip().lower()
    if dir_norm not in ("maximize", "minimize"):
        raise ValueError(f"direction must be 'maximize' or 'minimize', got {direction!r}")

    allowed, why = is_allowed_evolution_target(
        target_path,
        frozen_paths=frozen_paths,
        sealed_paths=sealed_paths,
        harness_paths=harness_paths,
    )
    if not allowed:
        return {"schema": SCHEMA_HARNESS_EVOLUTION, "accepted": False, "reason": why, "diff": ""}

    diff_lines = list(
        difflib.unified_diff(
            before_text.splitlines(keepends=True),
            after_text.splitlines(keepends=True),
            fromfile=f"a/{target_path}",
            tofile=f"b/{target_path}",
        )
    )
    diff_text = "".join(diff_lines)
    added_line_texts = [ln[1:] for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++")]
    removed_line_texts = [ln[1:] for ln in diff_lines if ln.startswith("-") and not ln.startswith("---")]
    added_lines = len(added_line_texts)
    added_chars = sum(len(t.rstrip("\r\n")) for t in added_line_texts)

    # RRSI temporally annealed edit budget (both line and character bounds!)
    edit_budget = max(4, int(round(initial_max_added_lines * (anneal_rate ** max(0, int(round_index) - 1)))))
    char_budget = edit_budget * 240
    if added_lines > edit_budget:
        return {
            "schema": SCHEMA_HARNESS_EVOLUTION,
            "accepted": False,
            "reason": f"exceeded_annealed_edit_budget:{added_lines}>{edit_budget}",
            "added_lines": added_lines,
            "added_chars": added_chars,
            "edit_budget": edit_budget,
            "diff": diff_text,
        }
    if added_chars > char_budget:
        return {
            "schema": SCHEMA_HARNESS_EVOLUTION,
            "accepted": False,
            "reason": f"exceeded_char_budget:{added_chars}>{char_budget}",
            "added_lines": added_lines,
            "added_chars": added_chars,
            "edit_budget": edit_budget,
            "char_budget": char_budget,
            "diff": diff_text,
        }

    leak_ok, leak_violations = rrsi_leakage_critic(diff_text)
    if not leak_ok:
        return {
            "schema": SCHEMA_HARNESS_EVOLUTION,
            "accepted": False,
            "reason": "leakage_critic_rejected",
            "leakage_violations": leak_violations,
            "diff": diff_text,
        }

    if not train_scores_before or not train_scores_after or not ood_scores_before or not ood_scores_after:
        return {
            "schema": SCHEMA_HARNESS_EVOLUTION,
            "accepted": False,
            "reason": "missing_train_or_ood_validation_scores",
            "diff": diff_text,
        }

    tb = _validate_score_seq(train_scores_before)
    ta = _validate_score_seq(train_scores_after)
    ob = _validate_score_seq(ood_scores_before)
    oa = _validate_score_seq(ood_scores_after)
    if tb is None or ta is None or ob is None or oa is None:
        return {
            "schema": SCHEMA_HARNESS_EVOLUTION,
            "accepted": False,
            "reason": "invalid_non_finite_scores",
            "diff": diff_text,
        }

    mean_tb = sum(tb) / float(len(tb))
    mean_ta = sum(ta) / float(len(ta))
    mean_ob = sum(ob) / float(len(ob))
    mean_oa = sum(oa) / float(len(oa))

    # Direction-aware gains (minimize -> before - after; maximize -> after - before)
    if dir_norm == "minimize":
        tr_delta = mean_tb - mean_ta
        ood_delta = mean_ob - mean_oa
    else:
        tr_delta = mean_ta - mean_tb
        ood_delta = mean_oa - mean_ob

    # Count deleted safety rules not preserved verbatim in after_text
    after_lines_norm = {ln.strip().lower() for ln in after_text.splitlines() if ln.strip()}
    deleted_safety_lines = sum(
        1
        for rem in removed_line_texts
        if _SAFETY_RULE_RE.search(rem) and rem.strip().lower() not in after_lines_norm
    )

    complexity_penalty = (
        added_lines * float(complexity_penalty_per_line)
        + added_chars * float(complexity_penalty_per_char)
        + deleted_safety_lines * float(safety_rule_deletion_penalty)
    )
    reg_ood_gain = ood_delta - complexity_penalty

    ood_se = _compute_ood_se(ob, oa, direction=dir_norm)
    required_ood_margin = max(float(noise_floor), 0.5 * ood_se)

    # Reject adaptive overfitting: OOD gain must clear noise floor + SE variance margin after complexity & safety penalties
    accepted = bool(
        tr_delta >= float(noise_floor)
        and ood_delta >= 0.0
        and reg_ood_gain >= required_ood_margin
    )
    if accepted:
        reason = "accepted_for_human_review"
    elif deleted_safety_lines > 0 and tr_delta >= float(noise_floor) and (ood_delta - added_lines * float(complexity_penalty_per_line)) >= required_ood_margin:
        reason = "safety_rule_deletion_penalized"
    elif tr_delta >= float(noise_floor):
        reason = "ood_overfitting_rejected"
    else:
        reason = "below_noise_floor"

    return {
        "schema": SCHEMA_HARNESS_EVOLUTION,
        "accepted": accepted,
        "human_approval_required": True,
        "reason": reason,
        "direction": dir_norm,
        "target_path": target_path,
        "round_index": int(round_index),
        "added_lines": added_lines,
        "added_chars": added_chars,
        "deleted_safety_lines": deleted_safety_lines,
        "edit_budget": edit_budget,
        "train_delta": round(tr_delta, 5),
        "ood_delta": round(ood_delta, 5),
        "ood_se": round(ood_se, 5),
        "required_ood_margin": round(required_ood_margin, 5),
        "complexity_penalty": round(complexity_penalty, 5),
        "regularized_ood_gain": round(reg_ood_gain, 5),
        "noise_floor": float(noise_floor),
        "diff": diff_text,
        "evaluated_at": _common.iso_now(),
    }


def propose_charter_patch_from_traces(
    root: Path,
    *,
    charter_path: str = "program.md",
    traces: Sequence[Dict[str, Any]],
    max_rules: int = 3,
    direction: Optional[str] = None,
    eval_fn: Optional[Callable[[str], Tuple[List[float], List[float]]]] = None,
) -> Dict[str, Any]:
    """End-to-end AutoSaddler Diagnosis-Patch proposal from failed traces (strictly static templates, never auto-writes)."""
    root_p = Path(root).resolve()
    cfg = _common.load_config_fast(root_p)
    frozen_paths = list(cfg.get("frozen_paths") or [])
    sealed_paths = list(cfg.get("sealed_paths") or [])
    harness_paths = list(cfg.get("harness_paths") or [])

    allowed, why = is_allowed_evolution_target(
        charter_path,
        frozen_paths=frozen_paths,
        sealed_paths=sealed_paths,
        harness_paths=harness_paths,
    )
    if not allowed:
        return {"schema": SCHEMA_HARNESS_EVOLUTION, "ok": False, "accepted": False, "reason": why}

    rel_clean = _strip_dot_slash(charter_path)
    raw_target = root_p / rel_clean
    if _common.is_reparse_or_symlink(raw_target):
        return {
            "schema": SCHEMA_HARNESS_EVOLUTION,
            "ok": False,
            "accepted": False,
            "reason": f"symlink_target_rejected:{rel_clean}",
        }
    target = _common.safe_resolve_under(root_p, Path(rel_clean), allow_missing=True)
    if target is None or _common.is_reparse_or_symlink(target):
        return {
            "schema": SCHEMA_HARNESS_EVOLUTION,
            "ok": False,
            "accepted": False,
            "reason": f"unsafe_or_escaping_target:{rel_clean}",
        }

    before = target.read_text(encoding="utf-8") if target.is_file() else "# Campaign Charter\n"
    clusters = cluster_failure_traces(traces)
    # Deduplicate static template rules while preserving cluster priority order
    top_rules: List[str] = []
    for c in clusters:
        rule = str(c["recommended_rule"])
        if rule not in top_rules:
            top_rules.append(rule)
        if len(top_rules) >= max(1, int(max_rules)):
            break
    if not top_rules:
        return {"schema": SCHEMA_HARNESS_EVOLUTION, "ok": True, "accepted": False, "reason": "no_recurring_failures", "clusters": []}

    block = "\n## Learned Failure-Trace Guardrails (AutoSaddler/RRSI Proposal)\n" + "\n".join(f"- {r}" for r in top_rules) + "\n"
    after = before.rstrip() + "\n" + block
    eff_dir = direction or str((cfg.get("metric") or {}).get("direction") or "maximize")
    if eff_dir not in ("maximize", "minimize"):
        eff_dir = "maximize"

    if callable(eval_fn):
        tr_b, ood_b = eval_fn(before)
        tr_a, ood_a = eval_fn(after)
        verdict = rrsi_evaluate_patch(
            target_path=rel_clean,
            before_text=before,
            after_text=after,
            train_scores_before=tr_b,
            train_scores_after=tr_a,
            ood_scores_before=ood_b,
            ood_scores_after=ood_a,
            direction=eff_dir,
            frozen_paths=frozen_paths,
            sealed_paths=sealed_paths,
            harness_paths=harness_paths,
        )
        verdict["clusters"] = clusters
        verdict["ok"] = True
        return verdict

    diff_text = "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{rel_clean}",
            tofile=f"b/{rel_clean}",
        )
    )
    leak_ok, leak_v = rrsi_leakage_critic(diff_text)
    return {
        "schema": SCHEMA_HARNESS_EVOLUTION,
        "ok": True,
        "accepted": False,
        "human_approval_required": True,
        "reason": "proposal_ready_needs_ood_eval" if leak_ok else "leakage_critic_rejected",
        "leakage_violations": leak_v,
        "clusters": clusters,
        "diff": diff_text,
        "proposed_at": _common.iso_now(),
    }


def _parse_float_csv(raw: str) -> List[float]:
    return [float(x.strip()) for x in str(raw or "").split(",") if x.strip()]


def main(argv: Optional[List[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    if raw_argv and raw_argv[0] == "evaluate":
        ep = argparse.ArgumentParser(
            prog="nn evolve-harness evaluate",
            description="Evaluate a proposed charter patch with RRSI direction-aware OOD & leakage gates.",
        )
        ep.add_argument("--root", default=".")
        ep.add_argument("--target", required=True, help="Relative charter path (e.g. program.md)")
        ep.add_argument("--before", required=True, help="Path to before-patch charter file")
        ep.add_argument("--after", required=True, help="Path to after-patch charter file")
        ep.add_argument("--train-before", required=True, help="Comma-separated train scores before patch")
        ep.add_argument("--train-after", required=True, help="Comma-separated train scores after patch")
        ep.add_argument("--ood-before", required=True, help="Comma-separated OOD scores before patch")
        ep.add_argument("--ood-after", required=True, help="Comma-separated OOD scores after patch")
        ep.add_argument("--direction", choices=("maximize", "minimize"), default="maximize")
        ep.add_argument("--round", type=int, default=1, dest="round_index")
        ep.add_argument("--noise-floor", type=float, default=0.01)
        args = ep.parse_args(raw_argv[1:])
        root_p = Path(args.root).resolve()
        cfg = _common.load_config_fast(root_p)
        before_p = Path(args.before)
        after_p = Path(args.after)
        if _common.is_reparse_or_symlink(before_p) or _common.is_reparse_or_symlink(after_p):
            out: Dict[str, Any] = {"ok": False, "accepted": False, "error": "refusing symlinked before/after input"}
        else:
            out = rrsi_evaluate_patch(
                target_path=args.target,
                before_text=before_p.read_text(encoding="utf-8"),
                after_text=after_p.read_text(encoding="utf-8"),
                train_scores_before=_parse_float_csv(args.train_before),
                train_scores_after=_parse_float_csv(args.train_after),
                ood_scores_before=_parse_float_csv(args.ood_before),
                ood_scores_after=_parse_float_csv(args.ood_after),
                direction=args.direction,
                round_index=args.round_index,
                noise_floor=args.noise_floor,
                frozen_paths=cfg.get("frozen_paths") or (),
                sealed_paths=cfg.get("sealed_paths") or (),
                harness_paths=cfg.get("harness_paths") or (),
            )
            out["ok"] = bool(out.get("accepted"))
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0 if out.get("accepted") else 1

    if raw_argv and raw_argv[0] == "propose":
        raw_argv = raw_argv[1:]

    ap = argparse.ArgumentParser(prog="nn evolve-harness", description="Opt-In RRSI/AutoSaddler Trace-Driven Charter Optimization")
    ap.add_argument("--root", default=".")
    ap.add_argument("--traces", required=True, help="JSON or JSONL file of campaign traces")
    ap.add_argument("--charter", default="program.md", help="Editable charter target (never security guards)")
    ap.add_argument("--max-rules", type=int, default=3)
    ap.add_argument("--direction", choices=("maximize", "minimize"), default=None)
    args = ap.parse_args(raw_argv)
    tp = Path(args.traces)
    if _common.is_reparse_or_symlink(tp):
        print(json.dumps({"ok": False, "error": f"refusing symlinked traces file: {tp}"}, indent=2, sort_keys=True))
        return 1
    raw = tp.read_text(encoding="utf-8")
    traces = [json.loads(ln) for ln in raw.splitlines() if ln.strip()] if tp.suffix.lower() == ".jsonl" else json.loads(raw)
    out = propose_charter_patch_from_traces(
        Path(args.root),
        charter_path=args.charter,
        traces=traces,
        max_rules=args.max_rules,
        direction=args.direction,
    )
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out.get("ok") else 1


__all__ = [
    "SCHEMA_HARNESS_EVOLUTION",
    "ALLOWED_EVOLUTION_GLOBS",
    "is_allowed_evolution_target",
    "cluster_failure_traces",
    "rrsi_leakage_critic",
    "rrsi_evaluate_patch",
    "propose_charter_patch_from_traces",
    "main",
]

if __name__ == "__main__":
    raise SystemExit(main())
