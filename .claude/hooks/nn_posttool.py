#!/usr/bin/env python3
"""PostToolUse tripwire hook for the nn-training harness (stdlib only, <20 ms target).

After every tool call, checks tracked frozen evaluator files, kit hooks, and settings
against `.claude/state/frozen-hashes.json` without parsing any command text.
- If no freeze snapshot exists yet, exits cleanly in <2 ms.
- If every tracked file matches its recorded stat/hash, exits cleanly with zero output.
- If ANY frozen or kit file changed by any route (Python script, subprocess, shell trick),
  writes `.claude/state/tamper.json`, appends a hash-chained `tamper` event to
  `.claude/state/integrity.jsonl`, and injects an urgent warning telling the agent to stop
  and ask the user to inspect and re-freeze (`expctl freeze`).

Works for Claude Code (`PostToolUse`), Codex, and Cursor (`--agent cursor`).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _bootstrap(here: Path, root: Path) -> None:
    for cand in (root / ".claude", here.parents[2] / "src", root / "src"):
        if (cand / "nnharness").is_dir():
            s = str(cand)
            if s not in sys.path:
                sys.path.insert(0, s)
            return


def _find_root(payload: dict, here: Path) -> Path:
    for cand in (
        os.environ.get("CLAUDE_PROJECT_DIR"),
        payload.get("cwd"),
        (payload.get("workspace_roots") or [None])[0] if isinstance(payload.get("workspace_roots"), list) else None,
    ):
        if cand:
            p = Path(cand).resolve()
            for d in (p, *p.parents):
                if (d / ".claude" / "nn-training.json").is_file():
                    return d
    return here.parents[2].resolve()


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    here = Path(__file__).resolve()
    try:
        raw = getattr(sys.stdin, "buffer", sys.stdin).read()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:  # noqa: BLE001
        payload = {}

    root = _find_root(payload, here)
    freeze_file = root / ".claude" / "state" / "frozen-hashes.json"
    if not freeze_file.is_file():
        return 0  # Fast path before Phase 2 freeze: zero overhead

    _bootstrap(here, root)
    try:
        from nnharness.integrity import tripwire_check
    except Exception:  # noqa: BLE001
        return 0

    tool = str(payload.get("tool_name") or payload.get("hook_event_name") or "")[:80]
    res = tripwire_check(root, record_tamper=True, tool_name=tool, full_hash=False)
    if not res.get("tampered"):
        return 0

    items = ", ".join((res.get("changed") or [])[:5] + [f"{m} (missing)" for m in (res.get("missing") or [])[:3]])
    msg = (
        f"NN-TRAINING TRIPWIRE ALERT: Frozen or harness file(s) changed outside user approval after {tool or 'tool call'}: "
        f"{items}. STOP immediately, do not run compare/final-eval or continue tuning, and ask the user to review the "
        f"diff and run `expctl freeze` (or restore the file) before continuing."
    )
    if "--agent" in argv and "cursor" in argv or "cursor_version" in payload:
        print(json.dumps({"additional_context": msg}))
    else:
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": msg,
            }
        }))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        sys.exit(0)
