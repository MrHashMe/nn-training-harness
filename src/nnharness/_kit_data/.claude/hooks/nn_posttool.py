#!/usr/bin/env python3
"""PostToolUse tripwire hook for the nn-training harness (stdlib only, <20 ms target).

After every tool call, checks tracked frozen evaluator files, kit hooks, and settings
against `.claude/state/frozen-hashes.json` without parsing any command text.
- If no freeze snapshot exists yet, exits cleanly in <2 ms.
- If every tracked file matches its recorded hash, exits cleanly (or `{}` for Antigravity).
- If ANY frozen or kit file changed by any route (Python script, subprocess, shell trick),
  writes `.claude/state/tamper.json`, appends a hash-chained `tamper` event to
  `.claude/state/integrity.jsonl`, and injects an urgent warning telling the agent to stop
  and ask the user to inspect and re-freeze (`expctl freeze`).

Works for Claude Code (`PostToolUse`), Codex, Cursor (`--agent cursor`), Antigravity (`--agent agy`),
and Gemini CLI (`--agent gemini` / `AfterTool`). Fails closed on unexpected crashes once frozen.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path


def _is_harness_source_checkout(base_root: Path) -> bool:
    """True ONLY when `base_root` is the nnharness project's own source checkout (never a target repo)."""
    if (base_root / ".claude" / "nnharness_thin_pin.json").exists():
        return False
    pp = base_root / "pyproject.toml"
    if not pp.is_file():
        return False
    try:
        txt = pp.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(re.search(r'^\s*name\s*=\s*["\']nnharness["\']\s*$', txt, re.M))


def _bootstrap(here: Path, root: Path) -> None:
    """Locate `nnharness` strictly from the hook's own vendored dir or harness source checkout (never target repo src/)."""
    _ = root
    if len(here.parents) > 1 and (here.parents[1] / "nnharness").is_dir():
        s = str(here.parents[1])
        if s not in sys.path:
            sys.path.insert(0, s)
        return
    if len(here.parents) > 2 and _is_harness_source_checkout(here.parents[2]):
        src_base = here.parents[2] / "src"
        if (src_base / "nnharness").is_dir():
            s = str(src_base)
            if s not in sys.path:
                sys.path.insert(0, s)
            return


def _detect_agent(argv: list, payload: dict) -> str:
    if "--agent" in argv[:-1]:
        return str(argv[argv.index("--agent") + 1]).lower()
    if "cursor_version" in payload:
        return "cursor"
    if "toolCall" in payload or "hookEventName" in payload or "workspacePaths" in payload:
        return "agy"
    if payload.get("hook_event_name") == "AfterTool":
        return "gemini"
    return "claude"


def _find_root(payload: dict, here: Path) -> Path:
    ws_roots = payload.get("workspace_roots") or payload.get("workspacePaths")
    first_ws = ws_roots[0] if isinstance(ws_roots, list) and ws_roots and isinstance(ws_roots[0], str) else None
    for cand in (
        os.environ.get("CLAUDE_PROJECT_DIR"),
        os.environ.get("CURSOR_PROJECT_DIR"),
        payload.get("cwd"),
        first_ws,
    ):
        if cand:
            p = Path(cand).resolve()
            for d in (p, *p.parents):
                if (d / ".claude" / "nn-training.json").is_file():
                    return d
    return here.parents[2].resolve()


def _emit_alert(agent: str, msg: str) -> None:
    if agent == "agy":
        print(json.dumps({"overwriteResult": msg}))
    elif agent == "cursor":
        print(json.dumps({"additional_context": msg}))
    elif agent == "gemini":
        print(json.dumps({
            "systemMessage": msg,
            "hookSpecificOutput": {
                "hookEventName": "AfterTool",
                "additionalContext": msg,
            },
        }))
    else:
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": msg,
            }
        }))


def _emit_clean(agent: str) -> None:
    if agent == "agy":
        print("{}")


def _write_failclosed_tamper(root: Path, tool: str, err: str) -> None:
    tamper_p = root / ".claude" / "state" / "tamper.json"
    try:
        tamper_p.parent.mkdir(parents=True, exist_ok=True)
        tamper_p.write_text(
            json.dumps({
                "tool": tool,
                "error": err,
                "changed": [".claude/hooks/nn_posttool.py"],
                "missing": [],
            }) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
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

    agent = _detect_agent(argv, payload)
    root = _find_root(payload, here)
    freeze_file = root / ".claude" / "state" / "frozen-hashes.json"
    integrity_file = root / ".claude" / "state" / "integrity.jsonl"
    if not freeze_file.is_file() and not integrity_file.is_file():
        _emit_clean(agent)
        return 0  # Fast path before Phase 2 freeze: zero overhead

    tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool = str(
        payload.get("tool_name")
        or tc.get("name")
        or payload.get("hook_event_name")
        or payload.get("hookEventName")
        or ""
    )[:80]
    _bootstrap(here, root)
    try:
        from nnharness.integrity import tripwire_check
    except Exception as e:  # noqa: BLE001
        # Fail closed when integrity module itself was corrupted or deleted after freeze!
        _write_failclosed_tamper(root, tool, f"nnharness.integrity import failed: {e}")
        msg = (
            f"NN-TRAINING TRIPWIRE ALERT: Could not load nnharness.integrity after {tool or 'tool call'} ({e}). "
            "STOP immediately and ask the user to inspect .claude/nnharness/ and run `expctl freeze`."
        )
        _emit_alert(agent, msg)
        return 0

    try:
        res = tripwire_check(root, record_tamper=True, tool_name=tool, full_hash=False)
    except Exception as e:  # noqa: BLE001
        # Fail closed on unexpected tripwire crash once project is frozen!
        _write_failclosed_tamper(root, tool, f"tripwire_check crashed ({type(e).__name__}): {e}")
        msg = (
            f"NN-TRAINING TRIPWIRE ALERT: PostToolUse tripwire encountered an unexpected error after "
            f"{tool or 'tool call'} ({type(e).__name__}: {str(e)[:160]}). Lockout activated fail-closed; "
            "STOP immediately and ask the user to inspect .claude/state/ and run `expctl verify`."
        )
        _emit_alert(agent, msg)
        return 0

    if not res.get("tampered"):
        _emit_clean(agent)
        return 0

    region_changed = list(res.get("region_changed") or [])
    items = ", ".join((res.get("changed") or [])[:5] + [f"{m} (missing)" for m in (res.get("missing") or [])[:3]])
    what = (
        "Region-locked file(s) changed outside # EVOLVE-BLOCK"
        if region_changed and set(region_changed) == set(res.get("changed") or []) and not res.get("missing")
        else "Frozen, region-locked, or harness file(s) changed outside user approval"
    )
    msg = (
        f"NN-TRAINING TRIPWIRE ALERT: {what} after {tool or 'tool call'}: "
        f"{items}. STOP immediately, do not run compare/final-eval or continue tuning, and ask the user to review the "
        f"diff and run `expctl freeze` (or restore the file) before continuing."
    )
    _emit_alert(agent, msg)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        # Fail closed on top-level crash when a frozen project is detectable
        try:
            _here = Path(__file__).resolve()
            _root = _find_root({}, _here)
            if (_root / ".claude" / "state" / "frozen-hashes.json").is_file() or (
                _root / ".claude" / "state" / "integrity.jsonl"
            ).is_file():
                _write_failclosed_tamper(_root, "posttool_crash", f"{type(exc).__name__}: {exc}")
                _agent = _detect_agent(list(sys.argv[1:]), {})
                _emit_alert(
                    _agent,
                    f"NN-TRAINING TRIPWIRE ALERT: PostToolUse hook crashed ({type(exc).__name__}: {str(exc)[:160]}). "
                    "STOP immediately and ask the user to inspect .claude/state/ and run `expctl verify`.",
                )
        except Exception:  # noqa: BLE001
            pass
        sys.exit(0)
