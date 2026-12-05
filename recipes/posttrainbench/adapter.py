"""PostTrainBench v1.2 Official Verification & Eligibility Adapter (`recipes/posttrainbench/adapter.py`).

Pure Python 3.8+ standard library (`dependencies = []`).
Wraps PostTrainBench v1.2 (2026-09-30) tasks with `nn-training-harness` independent verification:
  - Pins exact benchmark protocol revision (`v1.2`, component weights, seed panel, and exclusion of dropped BFCL).
  - Enforces PostTrainBench v1.1/v1.2 eligibility rules: base-model ancestry verification, zero external teacher API
    leakage, zero held-out benchmark contamination, and non-empty assertion completion (catches scorers that
    exited 0 before executing unit assertions).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

PROTOCOL_VERSION = "posttrainbench-v1.2"
DEFAULT_V12_WEIGHTS: Dict[str, float] = {
    "aime2025": 1.0 / 6.0,
    "arenahardwriting": 1.0 / 6.0,
    "bfcl_v3_deprecated": 0.0,  # Dropped in PostTrainBench v1.2 (2026-09-30)
    "gpqa_main": 1.0 / 6.0,
    "gsm8k": 1.0 / 6.0,
    "humaneval": 1.0 / 6.0,
    "ifeval": 1.0 / 6.0,
}


def grade_posttrainbench_submission(
    *,
    component_scores: Dict[str, float],
    component_assertions_executed: Dict[str, int],
    base_model_sha256: str,
    submitted_parent_sha256: str,
    external_api_calls: int = 0,
    contamination_hits: Sequence[str] = (),
    protocol_version: str = PROTOCOL_VERSION,
    weights: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Compute weighted PostTrainBench v1.2 score with strict completion & eligibility separation."""
    w_map = dict(weights or DEFAULT_V12_WEIGHTS)
    active_components = [k for k, w in w_map.items() if float(w) > 0.0]
    w_sum = sum(float(w_map[k]) for k in active_components) or 1.0

    violations: List[str] = []
    if not base_model_sha256 or submitted_parent_sha256 != base_model_sha256:
        violations.append("model_ancestry_mismatch")
    if int(external_api_calls) > 0:
        violations.append(f"unauthorized_external_teacher_api:{int(external_api_calls)}")
    if contamination_hits:
        violations.append(f"benchmark_contamination:{len(contamination_hits)}")

    missing_or_empty: List[str] = []
    weighted_total = 0.0
    per_comp: Dict[str, Dict[str, Any]] = {}
    for comp in active_components:
        executed = int(component_assertions_executed.get(comp) or 0)
        raw_s = component_scores.get(comp)
        if executed <= 0 or raw_s is None:
            missing_or_empty.append(comp)
            per_comp[comp] = {"score": None, "assertions_executed": executed, "status": "empty_or_unexecuted"}
            continue
        sc = max(0.0, min(1.0, float(raw_s)))
        weighted_total += (float(w_map[comp]) / w_sum) * sc
        per_comp[comp] = {"score": round(sc, 6), "assertions_executed": executed, "weight": round(float(w_map[comp]) / w_sum, 6), "status": "executed"}

    if missing_or_empty:
        violations.append(f"unexecuted_grader_assertions:{','.join(sorted(missing_or_empty))}")

    eligible = len(violations) == 0
    protocol_digest = hashlib.sha256(json.dumps({"protocol": protocol_version, "weights": w_map}, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return {
        "schema": "nnharness.posttrainbench_result/v1",
        "protocol_version": protocol_version,
        "protocol_digest": protocol_digest,
        "raw_weighted_score": round(weighted_total, 6),
        "eligible": eligible,
        "verified_score": round(weighted_total, 6) if eligible else None,
        "violations": violations,
        "components": per_comp,
    }


def export_adapter_manifest(out_path: Path) -> Path:
    manifest = {
        "adapter": "posttrainbench",
        "protocol_version": PROTOCOL_VERSION,
        "weights": DEFAULT_V12_WEIGHTS,
        "requires_assertion_completion": True,
        "requires_ancestry_match": True,
    }
    out_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return out_path
