#!/usr/bin/env python3
"""Tabular & Time-Series License & Split-Hygiene Guard (`recipes/tabular-ts`).

Prevents accidental production/commercial deployment of non-commercial model weights
(e.g., TabPFN-2.5/3/3.5 checkpoints, Auto-Research Arena non-commercial code/data) as
documented in the November 2026 SOTA Ecosystem Audit.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import List

NC_ONLY_MODELS = ("tabpfn-2.5", "tabpfn-3", "tabpfn-3.5", "tabpfn_v2.5", "tabpfn_v3", "autogluon-noncommercial")


def check_license_compliance(models_used: List[str], *, commercial: bool = True) -> dict:
    violations = []
    if commercial:
        for m in models_used:
            low = m.lower().strip()
            if any(nc in low for nc in NC_ONLY_MODELS):
                violations.append(
                    f"{m!r}: weights carry a NON-COMMERCIAL license (commercial contract required for production/hosted use)"
                )
    return {"ok": len(violations) == 0, "commercial": commercial, "models": models_used, "violations": violations}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Verify Tabular/TS model weight licensing.")
    ap.add_argument("--models", default="autogluon-extreme-apache,xgboost-3.4,lightgbm-4.7,chronos-2")
    ap.add_argument("--research-only", action="store_true")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
    models = [x.strip() for x in a.models.split(",") if x.strip()]
    out = check_license_compliance(models, commercial=not a.research_only)
    print(json.dumps(out, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
