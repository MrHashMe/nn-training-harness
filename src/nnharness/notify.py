"""Configurable event notifier & two-way HITL webhook payload builders (`nnharness.notify`).

Supports:
- User-configured `notify.command` execution on run/alert/campaign lifecycle events.
- Interactive Human-in-the-Loop (HITL) payload builders for `generic`, `slack` (Block Kit),
  `discord` (Embeds + Components), and `telegram` (Inline Keyboard Markup).
- Append-only fsynced HITL decision audit log (`hitl-decisions.jsonl`).

Python 3.8+, pure standard library only.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ._scrub import scrub_obj as _scrub_obj

SCHEMA_HITL_PAYLOAD = "nnharness.hitl/v1"
SCHEMA_HITL_DECISION = "nnharness.hitl_decision/v1"

HITL_PROVIDERS = ("generic", "slack", "discord", "telegram")

_ACTION_LABELS = {
    "approve_finalize": "Approve & Finalize",
    "pause": "Pause Campaign",
    "resume": "Resume Campaign",
    "stop": "Stop Campaign",
    "reject": "Reject Candidate",
    "inject_hint": "Inject Hint",
    "pin_candidate": "Pin Candidate",
}


def _iso(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() if ts is None else ts))


def _action_label(action: str) -> str:
    key = str(action).strip().lower()
    if key in _ACTION_LABELS:
        return _ACTION_LABELS[key]
    return key.replace("_", " ").replace("-", " ").title() or "Action"


def _escape_telegram_md(text: Any) -> str:
    """Escape Telegram legacy Markdown special characters (`\\`, `_`, `*`, `` ` ``, `[`)."""
    s = str(text if text is not None else "")
    for ch in ("\\", "_", "*", "`", "["):
        s = s.replace(ch, "\\" + ch)
    return s


def _escape_telegram_code(text: Any) -> str:
    """Sanitize text embedded inside a Telegram Markdown backtick code span."""
    return str(text if text is not None else "").replace("\\", "\\\\").replace("`", "'")


def send_notification(cfg: Dict[str, Any], event: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Run user-configured `notify.command` with scrubbed event metadata on env + stdin (never raises)."""
    ncfg_raw = cfg.get("notify")
    ncfg: Dict[str, Any] = ncfg_raw if isinstance(ncfg_raw, dict) else {}
    cmd_raw = ncfg.get("command")
    events = ncfg.get("events") or ["completed", "failed", "alert", "campaign_stop"]
    if cmd_raw is None or cmd_raw == "" or (events and event not in events and "*" not in events):
        return {"sent": False, "reason": "not configured for event"}
    if isinstance(cmd_raw, str):
        try:
            parts = shlex.split(cmd_raw, posix=(os.name != "nt"))
        except ValueError as e:
            return {"sent": False, "reason": "invalid command", "error": f"{type(e).__name__}: {e}"}
        cmd = [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"') else p for p in parts]
    elif isinstance(cmd_raw, (list, tuple)):
        cmd = [str(x) for x in cmd_raw]
    else:
        return {"sent": False, "reason": "invalid command"}
    if not cmd or not str(cmd[0]).strip():
        return {"sent": False, "reason": "empty command"}

    raw_payload = payload if isinstance(payload, dict) else {"value": payload}
    safe_payload = _scrub_obj(raw_payload, cfg, redact_paths=True)
    if not isinstance(safe_payload, dict):
        safe_payload = {"value": safe_payload}
    env = dict(os.environ, NN_EVENT=str(event), NN_PAYLOAD=json.dumps(safe_payload, default=str)[:4000])
    try:
        timeout_s = float(ncfg.get("timeout_s") or 15)
        if not (timeout_s > 0):
            timeout_s = 15.0
    except (TypeError, ValueError):
        timeout_s = 15.0
    try:
        r = subprocess.run(
            cmd,
            input=json.dumps({"event": event, **safe_payload}, default=str),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
        )
        return {"sent": r.returncode == 0, "returncode": r.returncode, "stderr": r.stderr[:200]}
    except (OSError, subprocess.SubprocessError) as e:
        return {"sent": False, "error": f"{type(e).__name__}: {e}"}


def build_hitl_payload(
    event: str,
    *,
    campaign: str,
    summary: str,
    metrics: Optional[Dict[str, Any]] = None,
    actions: Sequence[str] = ("approve_finalize", "pause", "stop"),
    provider: str = "generic",
) -> Dict[str, Any]:
    """Build a structured two-way HITL webhook payload for `generic`, `slack`, `discord`, or `telegram`."""
    prov = str(provider or "generic").strip().lower()
    if prov not in HITL_PROVIDERS:
        raise ValueError(f"Unsupported HITL provider {provider!r}; expected one of {', '.join(HITL_PROVIDERS)}")

    ev = str(event or "update").strip()
    camp = str(campaign or "default").strip()
    summ = str(summary or "").strip()
    met = dict(metrics) if isinstance(metrics, dict) else {}
    act_list = [str(a).strip() for a in (actions or ()) if str(a).strip()]
    ts_iso = _iso()

    if prov == "generic":
        return {
            "schema": SCHEMA_HITL_PAYLOAD,
            "provider": "generic",
            "event": ev,
            "campaign": camp,
            "summary": summ,
            "metrics": met,
            "actions": [
                {
                    "id": a,
                    "label": _action_label(a),
                    "value": f"{camp}:{a}",
                }
                for a in act_list
            ],
            "created_at": ts_iso,
        }

    if prov == "slack":
        blocks: List[Dict[str, Any]] = [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": f"nn-training: {ev} ({camp})"[:150]},
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": summ or f"Event `{ev}` on campaign `{camp}`."},
            },
        ]
        if met:
            fields = [
                {"type": "mrkdwn", "text": f"*{k}*\n`{v}`"}
                for k, v in list(met.items())[:10]
            ]
            blocks.append({"type": "section", "fields": fields})
        if act_list:
            elements: List[Dict[str, Any]] = []
            for a in act_list[:5]:
                btn: Dict[str, Any] = {
                    "type": "button",
                    "action_id": f"nn_{a}"[:255],
                    "text": {"type": "plain_text", "text": _action_label(a)[:75]},
                    "value": json.dumps({"campaign": camp, "action": a}, separators=(",", ":")),
                }
                if a in ("approve_finalize", "resume"):
                    btn["style"] = "primary"
                elif a in ("stop", "reject"):
                    btn["style"] = "danger"
                elements.append(btn)
            blocks.append({"type": "actions", "elements": elements})
        return {
            "text": f"[nn-training] {ev} — {camp}: {summ}",
            "blocks": blocks,
        }

    if prov == "discord":
        color = 0xEF4444 if any(w in ev.lower() for w in ("tamper", "fail", "crit", "exhaust", "stop")) else (
            0xF59E0B if any(w in ev.lower() for w in ("warn", "alert", "pause", "high")) else 0x22C55E
        )
        embed: Dict[str, Any] = {
            "title": f"{camp} — {ev}"[:256],
            "description": summ[:4096],
            "color": color,
            "fields": [
                {"name": str(k)[:256], "value": f"`{v}`"[:1024], "inline": True}
                for k, v in list(met.items())[:25]
            ],
            "footer": {"text": f"nn-training-harness HITL | {ts_iso}"},
        }
        payload_out: Dict[str, Any] = {
            "content": f"[nn-training] `{ev}` on `{camp}`",
            "embeds": [embed],
        }
        if act_list:
            buttons: List[Dict[str, Any]] = []
            for a in act_list[:5]:
                style = 3 if a in ("approve_finalize", "resume") else (4 if a in ("stop", "reject") else 2)
                buttons.append({
                    "type": 2,
                    "style": style,
                    "label": _action_label(a)[:80],
                    "custom_id": f"nn:{camp}:{a}"[:100],
                })
            payload_out["components"] = [{"type": 1, "components": buttons}]
        return payload_out

    # Telegram Bot API (`sendMessage` with inline_keyboard; escape Markdown metacharacters)
    metric_lines = [
        f"- {_escape_telegram_md(k)}: `{_escape_telegram_code(v)}`"
        for k, v in list(met.items())[:12]
    ]
    text_lines = [
        f"*nn-training* {_escape_telegram_md(ev)} — {_escape_telegram_md(camp)}",
        "",
        _escape_telegram_md(summ),
    ]
    if metric_lines:
        text_lines += ["", *metric_lines]
    keyboard_row = [
        {
            "text": _action_label(a),
            "callback_data": f"nn:{camp}:{a}"[:64],
        }
        for a in act_list[:6]
    ]
    return {
        "text": "\n".join(text_lines)[:4096],
        "parse_mode": "Markdown",
        "reply_markup": {
            "inline_keyboard": [keyboard_row] if keyboard_row else [],
        },
    }


def record_hitl_decision(
    campaign_dir: Path,
    decision: str,
    *,
    actor: str = "human",
    note: str = "",
) -> Dict[str, Any]:
    """Append an audited human-in-the-loop decision to `<campaign_dir>/hitl-decisions.jsonl`."""
    cdir = Path(campaign_dir).resolve()
    dec = str(decision or "").strip()
    if not dec:
        raise ValueError("decision must be a non-empty string")
    cdir.mkdir(parents=True, exist_ok=True)
    log_path = cdir / "hitl-decisions.jsonl"
    row: Dict[str, Any] = {
        "schema": SCHEMA_HITL_DECISION,
        "ts": round(time.time(), 3),
        "at": _iso(),
        "campaign": cdir.name,
        "decision": dec,
        "actor": str(actor or "human").strip()[:120],
        "note": str(note or "").strip()[:1000],
    }
    line = (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")
    with open(log_path, "ab") as f:
        f.write(line)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    return {"ok": True, "path": str(log_path), "record": row}
