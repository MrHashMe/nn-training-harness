"""MLE-bench Official Competition Grading & Multi-Seed Adapter (`recipes/mlebench/adapter.py`).

Pure Python 3.8+ standard library (`dependencies = []`).
Preserves MLE-bench's strict contract:
  - Distinguishes submission validity (`valid_submission`, row count, NaN/Inf check, column schema) from numeric score.
  - Pins `competition_id`, `split`, `metric_direction`, and official `bronze`/`silver`/`gold` medal thresholds.
  - Aggregates across repeated independent seeds without pooling rows across seeds.
"""
from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence


def validate_submission_csv(
    submission_path: Path,
    *,
    expected_columns: Sequence[str],
    expected_rows: Optional[int] = None,
) -> Dict[str, Any]:
    """Validate an MLE-bench competition CSV submission before scoring."""
    p = Path(submission_path)
    if not p.is_file():
        return {"valid": False, "reason": "missing_submission_file", "rows": 0}
    with open(p, encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        try:
            header = next(reader)
        except StopIteration:
            return {"valid": False, "reason": "empty_csv", "rows": 0}
        if list(header) != list(expected_columns):
            return {"valid": False, "reason": f"column_mismatch:{header}!={list(expected_columns)}", "rows": 0}
        nrows = 0
        for idx, row in enumerate(reader, 1):
            if len(row) != len(expected_columns):
                return {"valid": False, "reason": f"row_width_mismatch_line_{idx}", "rows": nrows}
            for cell in row[1:]:
                try:
                    v = float(cell)
                    if not math.isfinite(v):
                        return {"valid": False, "reason": f"non_finite_prediction_line_{idx}", "rows": nrows}
                except ValueError:
                    pass
            nrows += 1
    if expected_rows is not None and nrows != int(expected_rows):
        return {"valid": False, "reason": f"row_count_mismatch:{nrows}!={int(expected_rows)}", "rows": nrows}
    return {"valid": True, "reason": "ok", "rows": nrows}


def score_mlebench_competition(
    *,
    competition_id: str,
    split: str,
    direction: str,
    seed_results: Sequence[Dict[str, Any]],
    bronze_threshold: float,
    silver_threshold: float,
    gold_threshold: float,
) -> Dict[str, Any]:
    """Aggregate multi-seed MLE-bench runs with strict validity/score separation & medal classification."""
    if direction not in ("minimize", "maximize"):
        raise ValueError(f"invalid direction: {direction!r}")
    valid_scores: List[float] = []
    per_seed: List[Dict[str, Any]] = []

    def _medal(val: Optional[float]) -> str:
        if val is None:
            return "none"
        if direction == "maximize":
            if val >= gold_threshold:
                return "gold"
            if val >= silver_threshold:
                return "silver"
            if val >= bronze_threshold:
                return "bronze"
            return "none"
        if val <= gold_threshold:
            return "gold"
        if val <= silver_threshold:
            return "silver"
        if val <= bronze_threshold:
            return "bronze"
        return "none"

    for sr in seed_results:
        ok = bool(sr.get("valid_submission"))
        sc = float(sr["score"]) if (ok and sr.get("score") is not None and math.isfinite(float(sr["score"]))) else None
        if sc is not None:
            valid_scores.append(sc)
        per_seed.append({
            "seed": sr.get("seed"),
            "valid_submission": ok,
            "score": round(sc, 6) if sc is not None else None,
            "medal": _medal(sc),
        })
    mean_s = (sum(valid_scores) / len(valid_scores)) if valid_scores else None
    sd_s = (
        math.sqrt(sum((x - mean_s) ** 2 for x in valid_scores) / max(1, len(valid_scores) - 1))
        if (mean_s is not None and len(valid_scores) >= 2)
        else None
    )
    return {
        "schema": "nnharness.mlebench_result/v1",
        "competition_id": str(competition_id),
        "split": str(split),
        "direction": direction,
        "assigned_seeds": len(seed_results),
        "valid_submissions": len(valid_scores),
        "mean_score": round(mean_s, 6) if mean_s is not None else None,
        "seed_sd": round(sd_s, 6) if sd_s is not None else None,
        "medal": _medal(mean_s),
        "per_seed": per_seed,
    }
