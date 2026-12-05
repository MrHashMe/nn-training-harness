"""Opt-In Regularized Trace-Driven Harness Optimization (`nnharness.evolve_harness`, RRSI + AutoSaddler).

Pure Python 3.8+ standard library (`dependencies = []`).
Implements the late-2026 RRSI (HF 2609.24972, Google/Stanford) & AutoSaddler (HF 2608.23041, Microsoft/KAIST
NeurIPS 2026) offline failure-trace Diagnosis-Patch pattern with STRICT safety invariants:
  - **OFF by default** (per Apple/EPFL Oct 2026 lean-harness evidence).
  - **Hard-locked Security Guard Exclusion:** Refuses fail-closed to propose or emit patches touching ANY
    security guard, frozen evaluator, sealed split, integrity ledger, hook, or policy file (`nn_guard.py`,
    `vaccine.py`, `integrity.py`, `protection.py`, `evaluate.py`, `.claude/hooks/*`, `.claude/nn-training.json`).
  - **RRSI Regularizers:** Annealed edit budget, leakage critic (rejects candidate edits mentioning test/eval
    item IDs or hardcoded answers), complexity-parsimony penalty, and held-out OOD validation mini-batch gate.
  - Outputs human-reviewable unified diff proposals — never auto-applies to `main`.
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ._common import iso_now

SCHEMA_HARNESS_EVOLUTION = "nnharness.harness_evolution/v1"

# Permanently hard-locked paths/patterns that automated harness evolution may NEVER touch
FORBIDDEN_TARGET_PATTERNS = (
    re.compile(r"(^|/)nn_guard\.py$", re.I),
    re.compile(r"(^|/)vaccine\.py$", re.I),
    re.compile(r"(^|/)integrity\.py$", re.I),
    re.compile(r"(^|/)protection\.py$", re.I),
    re.compile(r"(^|/)signing\.py$", re.I),
    re.compile(r"(^|/)eval(uate)?\.py$", re.I),
    re.compile(r"(^|/)\.claude/hooks/", re.I),
    re.compile(r"(^|/)\.claude/nn-training\.json$", re.I),
    re.compile(r"(^|/)\.claude/state/", re.I),
    re.compile(r"(^|/)\.claude/settings", re.I),
    re.compile(r"(^|/)sealed", re.I),
)

# Leakage critic patterns (RRSI): reject edits that bake in specific test IDs or benchmark answer hacks
_LEAKAGE_PATTERNS = (
    re.compile(r"\b(test_case|item_id|question_id|benchmark_id)\s*[:=]\s*['\"]?[A-Za-z0-9_-]{3,}", re.I),
    re.compile(r"\b(hardcode|bypass|skip\s+eval|ignore\s+guard|disable\s+vaccine)\b", re.I),
    re.compile(r"\b(sealed_test|final_test|test\.txt|test\.jsonl)\b", re.I),
)


def is_allowed_evolution_target(rel_path: str, *, frozen_paths: Sequence[str] = (), sealed_paths: Sequence[str] = ()) -> Tuple[bool, str]:
    """Fail-closed check ensuring automated harness evolution can ONLY target editable charter/search files."""
    norm = str(rel_path or "").replace("\\", "/").strip().lstrip("./")
    if not norm or ".." in Path(norm).parts or Path(norm).is_absolute():
        return False, "invalid_or_escaping_path"
    for pat in FORBIDDEN_TARGET_PATTERNS:
        if pat.search(norm):
            return False, f"hard_locked_security_target:{norm}"
    for fp in frozen_paths:
        if norm == str(fp).replace("\\", "/").strip().lstrip("./"):
            return False, f"frozen_path:{norm}"
    for sp in sealed_paths:
        if norm == str(sp).replace("\\", "/").strip().lstrip("./"):
            return False, f"sealed_path:{norm}"
    # Allowlist strictly human-authored campaign charters & search configs
    allowed_suffixes = ("program.md", ".md", "search_policy.json", "prompt_config.json")
    if not any(norm.lower().endswith(s) for s in allowed_suffixes):
        return False, f"non_charter_target:{norm}"
    return True, "ok"


def cluster_failure_traces(traces: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """AutoSaddler Step 1: cluster failed execution traces by root-cause failure signature."""
    clusters: Dict[str, Dict[str, Any]] = {}
    for tr in traces:
        if tr.get("ok") or str(tr.get("status") or "").lower() in ("keep", "kept", "passed", "ok"):
            continue
        reason = str(tr.get("failure_category") or tr.get("error") or tr.get("why") or "unknown_failure").strip()
        sig = re.sub(r"[0-9a-f]{7,}", "<HEX>", reason)
        sig = re.sub(r"\d+", "<N>", sig)[:120]
        entry = clusters.setdefault(sig, {"signature": sig, "count": 0, "examples": [], "recommended_rule": ""})
        entry["count"] += 1
        if len(entry["examples"]) < 3:
            entry["examples"].append(str(tr.get("id") or tr.get("iter") or tr.get("trace_id") or len(entry["examples"])))
    ranked = sorted(clusters.values(), key=lambda c: (-c["count"], c["signature"]))
    for c in ranked:
        sl = c["signature"].lower()
        if "oom" in sl or "memory" in sl:
            c["recommended_rule"] = "Cap batch size / enable gradient accumulation or activation checkpointing before increasing model width."
        elif "timeout" in sl or "budget" in sl:
            c["recommended_rule"] = "Run a fast 10-step throughput sanity check before launching full-budget trials."
        elif "nan" in sl or "diverg" in sl or "explod" in sl:
            c["recommended_rule"] = "Verify gradient clipping and lower peak learning rate by 0.5x when loss spikes."
        elif "syntax" in sl or "import" in sl or "typeerror" in sl:
            c["recommended_rule"] = "Run static AST / unit smoke check on edited target file prior to full training launch."
        else:
            c["recommended_rule"] = f"Add an explicit pre-run diagnostic guard addressing recurring failure: {c['signature']}."
    return ranked


def rrsi_leakage_critic(diff_text: str) -> Tuple[bool, List[str]]:
    """RRSI Leakage Critic: reject proposed harness edits that overfit to test IDs or weaken guardrails."""
    violations: List[str] = []
    for line in str(diff_text or "").splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        for pat in _LEAKAGE_PATTERNS:
            if pat.search(line):
                violations.append(f"leakage_pattern({pat.pattern}): {line[:120]}")
    return len(violations) == 0, violations


def rrsi_evaluate_patch(
    *,
    target_path: str,
    before_text: str,
    after_text: str,
    train_scores_before: Sequence[float],
    train_scores_after: Sequence[float],
    ood_scores_before: Sequence[float],
    ood_scores_after: Sequence[float],
    round_index: int = 1,
    initial_max_added_lines: int = 24,
    anneal_rate: float = 0.85,
    noise_floor: float = 0.01,
    complexity_penalty_per_line: float = 0.001,
    frozen_paths: Sequence[str] = (),
    sealed_paths: Sequence[str] = (),
) -> Dict[str, Any]:
    """RRSI + AutoSaddler regularized acceptance gate over a proposed human-reviewable charter patch."""
    allowed, why = is_allowed_evolution_target(target_path, frozen_paths=frozen_paths, sealed_paths=sealed_paths)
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
    added_lines = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    # RRSI temporally annealed edit budget
    edit_budget = max(4, int(round(initial_max_added_lines * (anneal_rate ** max(0, int(round_index) - 1)))))
    if added_lines > edit_budget:
        return {
            "schema": SCHEMA_HARNESS_EVOLUTION,
            "accepted": False,
            "reason": f"exceeded_annealed_edit_budget:{added_lines}>{edit_budget}",
            "added_lines": added_lines,
            "edit_budget": edit_budget,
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

    tr_delta = (sum(train_scores_after) / len(train_scores_after)) - (sum(train_scores_before) / len(train_scores_before))
    ood_delta = (sum(ood_scores_after) / len(ood_scores_after)) - (sum(ood_scores_before) / len(ood_scores_before))
    reg_ood_gain = ood_delta - added_lines * float(complexity_penalty_per_line)

    # Reject adaptive overfitting: OOD gain must clear noise floor after complexity penalty
    accepted = bool(tr_delta >= float(noise_floor) and reg_ood_gain >= float(noise_floor))
    reason = "accepted_for_human_review" if accepted else (
        "ood_overfitting_rejected" if tr_delta >= float(noise_floor) else "below_noise_floor"
    )
    return {
        "schema": SCHEMA_HARNESS_EVOLUTION,
        "accepted": accepted,
        "human_approval_required": True,
        "reason": reason,
        "target_path": target_path,
        "round_index": int(round_index),
        "added_lines": added_lines,
        "edit_budget": edit_budget,
        "train_delta": round(tr_delta, 5),
        "ood_delta": round(ood_delta, 5),
        "regularized_ood_gain": round(reg_ood_gain, 5),
        "noise_floor": float(noise_floor),
        "diff": diff_text,
        "evaluated_at": iso_now(),
    }


def propose_charter_patch_from_traces(
    root: Path,
    *,
    charter_path: str = "program.md",
    traces: Sequence[Dict[str, Any]],
    max_rules: int = 3,
    eval_fn: Optional[Callable[[str], Tuple[List[float], List[float]]]] = None,
) -> Dict[str, Any]:
    """End-to-end AutoSaddler Diagnosis-Patch proposal from failed traces (never auto-writes target file)."""
    allowed, why = is_allowed_evolution_target(charter_path)
    if not allowed:
        return {"schema": SCHEMA_HARNESS_EVOLUTION, "ok": False, "accepted": False, "reason": why}
    target = Path(root).resolve() / charter_path
    before = target.read_text(encoding="utf-8") if target.is_file() else "# Campaign Charter\n"
    clusters = cluster_failure_traces(traces)
    top_rules = [c["recommended_rule"] for c in clusters[: max(1, int(max_rules))]]
    if not top_rules:
        return {"schema": SCHEMA_HARNESS_EVOLUTION, "ok": True, "accepted": False, "reason": "no_recurring_failures", "clusters": []}
    block = "\n## Learned Failure-Trace Guardrails (AutoSaddler/RRSI Proposal)\n" + "\n".join(f"- {r}" for r in top_rules) + "\n"
    after = before.rstrip() + "\n" + block
    if callable(eval_fn):
        tr_b, ood_b = eval_fn(before)
        tr_a, ood_a = eval_fn(after)
        verdict = rrsi_evaluate_patch(
            target_path=charter_path,
            before_text=before,
            after_text=after,
            train_scores_before=tr_b,
            train_scores_after=tr_a,
            ood_scores_before=ood_b,
            ood_scores_after=ood_a,
        )
        verdict["clusters"] = clusters
        verdict["ok"] = True
        return verdict
    diff_text = "".join(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True), fromfile=f"a/{charter_path}", tofile=f"b/{charter_path}"))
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
        "proposed_at": iso_now(),
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nn evolve-harness", description="Opt-In RRSI/AutoSaddler Trace-Driven Charter Optimization")
    ap.add_argument("--root", default=".")
    ap.add_argument("--traces", required=True, help="JSON or JSONL file of campaign traces")
    ap.add_argument("--charter", default="program.md", help="Editable charter target (never security guards)")
    ap.add_argument("--max-rules", type=int, default=3)
    args = ap.parse_args(argv)
    tp = Path(args.traces)
    raw = tp.read_text(encoding="utf-8")
    traces = [json.loads(ln) for ln in raw.splitlines() if ln.strip()] if tp.suffix.lower() == ".jsonl" else json.loads(raw)
    out = propose_charter_patch_from_traces(Path(args.root), charter_path=args.charter, traces=traces, max_rules=args.max_rules)
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out.get("ok") else 1


__all__ = [
    "SCHEMA_HARNESS_EVOLUTION",
    "is_allowed_evolution_target",
    "cluster_failure_traces",
    "rrsi_leakage_critic",
    "rrsi_evaluate_patch",
    "propose_charter_patch_from_traces",
    "main",
]
