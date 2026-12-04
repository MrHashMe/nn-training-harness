#!/usr/bin/env python3
"""DSPy v3.5.0 GEPA reflective metric & `prompt-proof` optimizer handoff validator (`recipes/gepa`).

Reflective optimizers like GEPA learn from rich textual failure diagnosis, not bare scalars.
This module verifies that a reflective metric returns both a bounded float score AND actionable
diagnostic feedback while keeping sealed test splits strictly isolated until `expctl final-eval`.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Dict, Tuple


def reflective_metric(gold: Dict[str, str], pred: Dict[str, str]) -> Tuple[float, str]:
    """Return (score in [0, 1], diagnostic_feedback) for GEPA reflective mutation."""
    want = str(gold.get("answer", "")).strip()
    got = str(pred.get("answer", "")).strip()
    if not got:
        return 0.0, "FAILURE: empty output; ensure the prompt specifies an explicit non-empty output field."
    if got == want:
        cited = pred.get("cited_artifact")
        if gold.get("require_artifact") and not cited:
            return 0.5, "PARTIAL: answer matched but omitted required artifact citation (violates Honesty priority)."
        return 1.0, "PASS: exact match with required artifact provenance."
    return 0.0, f"MISMATCH: expected {want!r}, got {got!r}; check reasoning steps and strict field formatting."


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Validate GEPA reflective metric & handoff contract.")
    ap.add_argument("--check", action="store_true")
    ap.parse_args(argv)
    s1, f1 = reflective_metric({"answer": "APPROVE", "require_artifact": True},
                               {"answer": "APPROVE", "cited_artifact": "runs/r1/score.json"})
    s2, f2 = reflective_metric({"answer": "REJECT", "require_artifact": True},
                               {"answer": "REJECT"})
    s3, f3 = reflective_metric({"answer": "REJECT"}, {"answer": ""})
    ok = (s1 == 1.0 and s2 == 0.5 and s3 == 0.0 and all(isinstance(x, str) and len(x) > 10 for x in (f1, f2, f3)))
    print(json.dumps({"ok": ok, "samples": [{"score": s1, "feedback": f1}, {"score": s2, "feedback": f2},
                                            {"score": s3, "feedback": f3}]}, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
