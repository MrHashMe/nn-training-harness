#!/usr/bin/env python3
"""Pure-stdlib WAL SQLite run/metric warehouse & crash-isolated Trackio/MLflow mirror (Python 3.8+).

Backward-compatible CLI & Python shim delegating to `nnharness.mirrors`.

Usage:
    python tools/sync_trackio.py --root . --db runs/metrics.sqlite [--json]
    python tools/sync_trackio.py --root . --db runs/metrics.sqlite --push-trackio --project my-exp [--json]
    python tools/sync_trackio.py --root . --db runs/metrics.sqlite --mirror mlflow --tracking-uri URL [--json]
    python tools/sync_trackio.py --root . --db runs/metrics.sqlite --audit-drift --remote-snapshot snap.json [--json]
"""
from __future__ import annotations

import sys
from pathlib import Path


def _ensure_nnharness_importable() -> None:
    try:
        import nnharness.mirrors  # noqa: F401
        return
    except ImportError:
        pass
    here = Path(__file__).resolve()
    candidates = []
    for idx in (1, 2, 3):
        if len(here.parents) > idx:
            parent = here.parents[idx]
            candidates.append(parent / "src")
            candidates.append(parent / ".claude")
            candidates.append(parent)
    for cand in candidates:
        if (cand / "nnharness" / "mirrors.py").is_file():
            s = str(cand)
            if s not in sys.path:
                sys.path.insert(0, s)
            return


_ensure_nnharness_importable()

from nnharness.mirrors import (  # noqa: E402, F401
    MIRROR_DRIFT_REL,
    SCHEMA_VERSION,
    BoundedMirrorQueue,
    audit_mirror_drift,
    check_mlflow_security,
    connect_db,
    init_db,
    main,
    push_to_mlflow,
    push_to_trackio,
    query_leaderboard,
    sync_project,
    validate_metric_schema,
    validate_remote_uri_ssrf,
)

__all__ = [
    "MIRROR_DRIFT_REL",
    "SCHEMA_VERSION",
    "BoundedMirrorQueue",
    "audit_mirror_drift",
    "check_mlflow_security",
    "connect_db",
    "init_db",
    "main",
    "push_to_mlflow",
    "push_to_trackio",
    "query_leaderboard",
    "sync_project",
    "validate_metric_schema",
    "validate_remote_uri_ssrf",
]


if __name__ == "__main__":
    sys.exit(main())
