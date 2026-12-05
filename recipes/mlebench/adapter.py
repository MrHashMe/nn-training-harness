"""MLE-bench Official Competition Grading & Multi-Seed Adapter (`recipes/mlebench/adapter.py`).

Pure Python 3.8+ standard library (`dependencies = []`).
Preserves MLE-bench's strict contract:
  - Distinguishes submission validity (`valid_submission`, row count, empty/non-numeric/NaN/Inf cell rejection,
    column schema) from numeric score.
  - Pins `competition_id`, `split`, `metric_direction`, and official `bronze`/`silver`/`gold` medal thresholds.
  - Requires ALL assigned seeds to have valid finite submissions before awarding medals (never awards medals
    on cherry-picked subsets of surviving seeds).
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
    allow_string_predictions: bool = False,
) -> Dict[str, Any]:
    """Validate an MLE-bench competition CSV submission before scoring (strictly rejects empty & non-numeric cells)."""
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
            if not str(row[0]).strip():
                return {"valid": False, "reason": f"empty_id_cell_line_{idx}", "rows": nrows}
            for cell in row[1:]:
                cell_s = str(cell).strip()
                if not cell_s:
                    return {"valid": False, "reason": f"empty_prediction_line_{idx}", "rows": nrows}
                try:
                    v = float(cell_s)
                except ValueError:
                    if not allow_string_predictions:
                        return {"valid": False, "reason": f"non_numeric_prediction_line_{idx}", "rows": nrows}
                    continue
                if not math.isfinite(v):
                    return {"valid": False, "reason": f"non_finite_prediction_line_{idx}", "rows": nrows}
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
    """Aggregate multi-seed MLE-bench runs with strict all-seeds-valid medal gating."""
    if direction not in ("minimize", "maximize"):
        raise ValueError(f"invalid direction: {direction!r}")
    valid_scores: List[float] = []
    per_seed: List[Dict[str, Any]] = []

    def _medal(val: Optional[float]) -> str:
        if val is None or not math.isfinite(val):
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
        ok_flag = bool(sr.get("valid_submission"))
        raw_sc = sr.get("score")
        sc: Optional[float] = None
        if ok_flag and raw_sc is not None and not isinstance(raw_sc, bool):
            try:
                fsc = float(raw_sc)
                if math.isfinite(fsc):
                    sc = fsc
            except (TypeError, ValueError):
                sc = None
        is_valid = sc is not None
        if sc is not None:
            valid_scores.append(sc)
        per_seed.append({
            "seed": sr.get("seed"),
            "valid_submission": is_valid,
            "score": round(sc, 6) if sc is not None else None,
            "medal": _medal(sc),
        })

    assigned_seeds = len(seed_results)
    all_seeds_valid = assigned_seeds > 0 and len(valid_scores) == assigned_seeds
    mean_s = (sum(valid_scores) / len(valid_scores)) if valid_scores else None
    sd_s = (
        math.sqrt(sum((x - mean_s) ** 2 for x in valid_scores) / max(1, len(valid_scores) - 1))
        if (mean_s is not None and len(valid_scores) >= 2)
        else None
    )
    overall_medal = _medal(mean_s) if all_seeds_valid else "none"
    return {
        "ok": all_seeds_valid,
        "schema": "nnharness.mlebench_result/v1",
        "competition_id": str(competition_id),
        "split": str(split),
        "direction": direction,
        "assigned_seeds": assigned_seeds,
        "valid_submissions": len(valid_scores),
        "all_seeds_valid": all_seeds_valid,
        "mean_score": round(mean_s, 6) if mean_s is not None else None,
        "seed_sd": round(sd_s, 6) if sd_s is not None else None,
        "medal": overall_medal,
        "per_seed": per_seed,
    }
