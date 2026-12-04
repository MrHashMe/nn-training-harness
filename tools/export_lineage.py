#!/usr/bin/env python3
"""Opt-in OpenLineage (v1.0 spec) & MLflow-compatible metadata exporter (Codex Rank 12).

Exports verified run manifests, independent `score.json` receipts, and `export_check.json`
artifacts on demand without requiring any running server or third-party client library.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List

_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
try:
    from nnharness.version import VERSION as _VERSION
except ImportError:
    _VERSION = "5.0.0"

PRODUCER_URI = f"https://github.com/MrHashMe/nn-training-harness/v{_VERSION}"
PROVENANCE_FACET_SCHEMA = "https://github.com/MrHashMe/nn-training-harness/schemas/openlineage/provenance-v1.json"
SCORE_FACET_SCHEMA = "https://github.com/MrHashMe/nn-training-harness/schemas/openlineage/score-v1.json"


def _read(p: Path) -> Dict[str, Any]:
    if not p.is_file():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def to_openlineage_event(root: Path, run_dir: Path) -> Dict[str, Any]:
    man = _read(run_dir / "manifest.json")
    res = _read(run_dir / "result.json")
    sc = _read(run_dir / "score.json")
    rid = man.get("run_id") or run_dir.name
    run_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"nnharness://{root.name}/{rid}"))
    state = res.get("state") or "unknown"
    etype = "COMPLETE" if state == "completed" else ("FAIL" if state in ("failed", "lost") else "ABORT")
    return {
        "eventType": etype,
        "eventTime": res.get("ended_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "producer": PRODUCER_URI,
        "schemaURL": "https://openlineage.io/spec/1-0-5/OpenLineage.json#/definitions/RunEvent",
        "job": {"namespace": f"nnharness:{root.name}", "name": man.get("name") or rid},
        "run": {
            "runId": run_uuid,
            "facets": {
                "nnharness_provenance": {
                    "_producer": PRODUCER_URI,
                    "_schemaURL": PROVENANCE_FACET_SCHEMA,
                    "run_id": rid,
                    "source_hash": ((man.get("snapshot") or {}).get("source_hash") or man.get("source_hash")),
                    "git_commit": ((man.get("snapshot") or {}).get("git") or {}).get("commit"),
                    "frozen_hash": man.get("frozen_hash"),
                    "seed": man.get("seed"),
                },
                "nnharness_score": {
                    "_producer": PRODUCER_URI,
                    "_schemaURL": SCORE_FACET_SCHEMA,
                    "independently_scored": sc.get("status") == "ok",
                    "metric": sc.get("metric"),
                    "value": sc.get("value"),
                    "checkpoint_sha256": sc.get("checkpoint_sha256"),
                    "constraints_ok": sc.get("constraints_ok"),
                },
            },
        },
        "inputs": [],
        "outputs": [{"namespace": f"nnharness:{root.name}", "name": f"runs/{rid}"}],
    }


def to_mlflow_record(root: Path, run_dir: Path) -> Dict[str, Any]:
    man = _read(run_dir / "manifest.json")
    cfg = _read(run_dir / "config.json")
    res = _read(run_dir / "result.json")
    sc = _read(run_dir / "score.json")
    metrics = dict(res.get("metrics") or {})
    if sc.get("status") == "ok" and sc.get("metric") and isinstance(sc.get("value"), (int, float)):
        metrics[f"verified/{sc['metric']}"] = float(sc["value"])
    return {
        "run_name": man.get("name") or run_dir.name,
        "status": "FINISHED" if res.get("state") == "completed" else "FAILED",
        "params": {k: str(v)[:250] for k, v in cfg.items()},
        "metrics": metrics,
        "tags": {
            "nnharness.run_id": man.get("run_id") or run_dir.name,
            "nnharness.source_hash": str(((man.get("snapshot") or {}).get("source_hash") or man.get("source_hash") or "")),
            "nnharness.independently_scored": str(sc.get("status") == "ok").lower(),
            "nnharness.checkpoint_sha256": str(sc.get("checkpoint_sha256") or ""),
        },
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Export verified runs to OpenLineage or MLflow JSON.")
    ap.add_argument("--root", default=".")
    ap.add_argument("--format", choices=("openlineage", "mlflow"), default="openlineage")
    ap.add_argument("--out", help="output JSON path (default stdout)")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    cfg_p = root / ".claude" / "nn-training.json"
    cfg_root = _read(cfg_p)
    runs_rel = cfg_root.get("runs_dir") or "runs"
    runs_dir = Path(runs_rel) if Path(runs_rel).is_absolute() else (root / runs_rel)
    dirs = sorted(d for d in runs_dir.iterdir() if d.is_dir() and not d.name.startswith((".", "_"))) if runs_dir.is_dir() else []
    fn = to_openlineage_event if a.format == "openlineage" else to_mlflow_record
    payload: List[Dict[str, Any]] = [fn(root, d) for d in dirs]
    text = json.dumps({"format": a.format, "count": len(payload), "records": payload}, indent=2) + "\n"
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
