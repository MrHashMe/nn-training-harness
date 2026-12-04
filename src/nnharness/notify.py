"""Configurable event notifier for run completion, alerts, and campaign stops (NEXT.md 3.10)."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
from typing import Any, Dict, Optional


def send_notification(cfg: Dict[str, Any], event: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Run user-configured `notify.command` with event metadata on env + stdin (never raises)."""
    ncfg = cfg.get("notify") if isinstance(cfg.get("notify"), dict) else {}
    cmd_raw = ncfg.get("command")
    events = ncfg.get("events") or ["completed", "failed", "alert", "campaign_stop"]
    if not cmd_raw or (events and event not in events and "*" not in events):
        return {"sent": False, "reason": "not configured for event"}
    if isinstance(cmd_raw, str):
        parts = shlex.split(cmd_raw, posix=(os.name != "nt"))
        cmd = [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"') else p for p in parts]
    else:
        cmd = [str(x) for x in cmd_raw]
    env = dict(os.environ, NN_EVENT=str(event), NN_PAYLOAD=json.dumps(payload, default=str)[:4000])
    try:
        r = subprocess.run(cmd, input=json.dumps({"event": event, **payload}, default=str),
                           capture_output=True, text=True, timeout=float(ncfg.get("timeout_s") or 15), env=env)
        return {"sent": r.returncode == 0, "returncode": r.returncode, "stderr": r.stderr[:200]}
    except (OSError, subprocess.SubprocessError) as e:
        return {"sent": False, "error": f"{type(e).__name__}: {e}"}
