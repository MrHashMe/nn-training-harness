#!/usr/bin/env python3
"""Session-start hook for the nn-training harness (stdlib only).

Puts a compact, current experiment status into the agent's context at session start, resume, /clear and after
compaction, so the agent never acts on stale memory of which runs are alive. Output is bounded (~2.4 KB) with
static guidance ordered BEFORE volatile live-state fields for prompt-prefix KV-cache stability. Never fails the
session: on any error it prints a one-line note instead.

Supports Claude Code, Codex, Cursor (`--agent cursor`), Antigravity (`--agent agy` -> `injectSteps`),
and Gemini CLI (`--agent gemini` -> `SessionStart`).
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional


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


def _bootstrap_nnharness(here: Path) -> None:
    """Locate `nnharness` strictly from the hook's own vendored dir or harness source checkout (never target repo src/)."""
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
    if "cursor" in argv or "cursor_version" in payload:
        return "cursor"
    if "workspacePaths" in payload or "hookEventName" in payload or "conversationId" in payload:
        return "agy"
    if payload.get("hook_event_name") == "SessionStart" and "gemini" in argv:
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


def _read_json_small(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def _briefing_summary_lines(root: Path, *, is_compact: bool) -> List[str]:
    """Build compact <=4-line summary of PLAN.json, grader-vaccine, audit-stack, and HANDOFF.md."""
    out: List[str] = []

    # 1. experiments/PLAN.json (metric, budget, constraints)
    plan = _read_json_small(root / "experiments" / "PLAN.json")
    if plan:
        m_obj = plan.get("metric") if isinstance(plan.get("metric"), dict) else {}
        m_name = m_obj.get("name") or plan.get("metric_name") or plan.get("primary_metric") or "?"
        m_dir = m_obj.get("direction") or plan.get("direction") or ""
        m_str = f"{m_name}({m_dir})" if m_dir else str(m_name)
        budget = plan.get("budget") or plan.get("budget_usd") or plan.get("max_runs") or plan.get("time_budget")
        cons = plan.get("constraints")
        cons_s = ""
        if isinstance(cons, dict) and cons:
            cons_s = ",".join(f"{k}={v}" for k, v in list(cons.items())[:3])
        elif isinstance(cons, list) and cons:
            cons_s = ",".join(str(x) for x in cons[:3])
        parts = [f"metric={m_str}"]
        if budget is not None:
            parts.append(f"budget={budget}")
        if cons_s:
            parts.append(f"constraints={cons_s}")
        out.append("Plan (experiments/PLAN.json): " + "; ".join(parts))

    # 2. .claude/state/grader-vaccine.json (pass/fail)
    vac = _read_json_small(root / ".claude" / "state" / "grader-vaccine.json")
    if vac:
        v_ok = vac.get("ok")
        status = "PASS" if v_ok is True else ("FAIL" if v_ok is False else "UNKNOWN")
        passed = vac.get("passed")
        total = vac.get("total")
        if passed is None and isinstance(vac.get("probes"), list):
            probes = vac["probes"]
            total = len(probes)
            passed = sum(1 for pr in probes if isinstance(pr, dict) and pr.get("passed"))
        detail = f" ({passed}/{total} probes)" if (passed is not None and total is not None) else ""
        out.append(f"Vaccine (.claude/state/grader-vaccine.json): {status}{detail}")

    # 3. .claude/state/audit-stack.json (blockers/tier)
    ast = _read_json_small(root / ".claude" / "state" / "audit-stack.json")
    if ast:
        a_ok = ast.get("ok")
        status = "PASS" if a_ok is True else ("BLOCKED" if a_ok is False else "UNKNOWN")
        tier = str(ast.get("verification_tier") or "unknown")
        sm = ast.get("summary") if isinstance(ast.get("summary"), dict) else {}
        blocking = sm.get("blocking_count")
        exp_w = sm.get("expired_waivers_count")
        if blocking is None:
            blocking = sum(
                1 for f in (ast.get("findings") or [])
                if isinstance(f, dict) and not f.get("waived")
                and str(f.get("severity") or "").lower() in ("critical", "high")
            )
        extra = f", expired_waivers={exp_w}" if exp_w else ""
        out.append(f"Audit-stack (.claude/state/audit-stack.json): {status} (tier={tier}, blocking={blocking}{extra})")

    # 4. HANDOFF.md pointer (or inline <=15 lines on post-compaction)
    handoff_p: Optional[Path] = None
    for cand in (root / "HANDOFF.md", root / "experiments" / "HANDOFF.md"):
        if cand.is_file():
            handoff_p = cand
            break
    if handoff_p is not None:
        try:
            rel_h = handoff_p.relative_to(root).as_posix()
            raw_lines = [ln.rstrip() for ln in handoff_p.read_text(encoding="utf-8", errors="replace").splitlines()]
            non_empty = [ln for ln in raw_lines if ln.strip()]
            if is_compact and non_empty:
                snippet = [ln[:140] for ln in non_empty[:15]]
                out.append(f"Handoff ({rel_h}, top {len(snippet)}/{len(non_empty)} lines):")
                out.extend("  " + ln for ln in snippet)
            else:
                out.append(f"Handoff: {rel_h} ({len(non_empty)} lines; read before resuming)")
        except OSError:
            pass

    return out


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    agent = _detect_agent(argv, payload)
    source = payload.get("source") or payload.get("matcher") or "startup"
    is_compact = str(source).strip().lower() == "compact"
    # the hook is installed at <project>/.claude/hooks/, which also holds inside a worktree of the project
    here = Path(__file__).resolve()
    root = _find_root(payload, here)
    scripts = root / ".claude" / "skills" / "nn-training" / "scripts"
    thin_pin = root / ".claude" / "nnharness_thin_pin.json"
    use_vendored_expctl = (scripts / "expctl.py").is_file() and not thin_pin.is_file()
    static_lines: List[str] = []
    volatile_lines: List[str] = []
    try:
        if use_vendored_expctl:
            sys.path.insert(0, str(scripts))
            import expctl  # type: ignore

            cfg = expctl.load_config(root)
            st = expctl.build_status(root, cfg, with_gpu=True)

            # Static guidance FIRST (KV-cache prefix stability across turns/resumes)
            static_lines.append("nn-training harness - live experiment status (authoritative; do not rely on memory of runs):")
            prot = []
            if cfg.get("sealed_paths"):
                prot.append("sealed=" + ",".join(cfg["sealed_paths"][:4]))
            if cfg.get("frozen_paths"):
                prot.append("frozen=" + ",".join(cfg["frozen_paths"][:4]))
            if prot:
                static_lines.append("Protocol guards: " + "; ".join(prot))
            else:
                static_lines.append("Protocol guards not configured yet: set sealed_paths/frozen_paths/metric in .claude/nn-training.json (Phase 2).")
            rel = os.path.relpath(scripts / "expctl.py", root).replace("\\", "/")
            static_lines.append(f"Refresh with: {expctl.py_cmd(cfg)} {rel} status --brief  (JSON: drop --brief). Use the nn-training skill.")
            if is_compact:
                static_lines.append("Context was just compacted: re-read the latest entry of the experiment journal before acting on runs.")

            # Volatile live state strictly AFTER static guidance
            try:
                _bootstrap_nnharness(here)
                from nnharness.protection import detect_protection_level, protection_banner
                volatile_lines.append(protection_banner(detect_protection_level(root, cfg)))
            except Exception:  # noqa: BLE001
                pass
            volatile_lines.extend(_briefing_summary_lines(root, is_compact=is_compact))
            volatile_lines.append(expctl.brief_text(st))
            lines = static_lines + volatile_lines
        else:
            # Thin-mode / wheel-backed fallback (zero dependency on vendored expctl.py)
            _bootstrap_nnharness(here)
            from nnharness._common import load_config_fast, scan_active_runs_fast
            from nnharness.integrity import read_tamper, tripwire_check
            from nnharness.protection import detect_protection_level, protection_banner

            cfg = load_config_fast(root)

            # Static guidance FIRST (KV-cache prefix stability)
            static_lines.append("nn-training harness (thin mode) - live experiment status (authoritative; do not rely on memory of runs):")
            prot = []
            if cfg.get("sealed_paths"):
                prot.append("sealed=" + ",".join(str(x) for x in cfg["sealed_paths"][:4]))
            if cfg.get("frozen_paths"):
                prot.append("frozen=" + ",".join(str(x) for x in cfg["frozen_paths"][:4]))
            if prot:
                static_lines.append("Protocol guards: " + "; ".join(prot))
            else:
                static_lines.append("Protocol guards not configured yet: set sealed_paths/frozen_paths/metric in .claude/nn-training.json (Phase 2).")
            static_lines.append("Refresh with: nn status --brief  (JSON: drop --brief). Use `nn doctor` / `nn verify`.")
            if is_compact:
                static_lines.append("Context was just compacted: re-read the latest entry of the experiment journal before acting on runs.")

            # Volatile live state strictly AFTER static guidance
            volatile_lines.append(protection_banner(detect_protection_level(root, cfg)))
            volatile_lines.extend(_briefing_summary_lines(root, is_compact=is_compact))
            tamper = read_tamper(root)
            tw = tripwire_check(root, cfg, record_tamper=False, full_hash=False)
            if tamper is not None or tw.get("tampered"):
                volatile_lines.append("Integrity: TAMPERED — inspect diffs and run `nn freeze` after review.")
            elif tw.get("frozen"):
                volatile_lines.append(f"Integrity: frozen baseline intact ({tw.get('checked', 0)} tracked files).")
            else:
                volatile_lines.append("Integrity: not frozen yet (run `nn freeze` after configuring protocol).")
            active = scan_active_runs_fast(root, cfg)
            if active:
                desc = ", ".join(f"{r['run_id']}({r['state']},pid={r.get('pid')})" for r in active[:5])
                volatile_lines.append(f"Active runs ({len(active)}): {desc}")
            else:
                volatile_lines.append("Active runs: 0")
            lines = static_lines + volatile_lines
    except Exception as e:  # noqa: BLE001
        cmd_hint = "nn status" if thin_pin.is_file() else "expctl status"
        lines = [f"nn-training harness: status unavailable ({type(e).__name__}: {str(e)[:160]}). "
                 f"Run `{cmd_hint}` manually."]
    text = "\n".join(lines)
    if len(text) > 2400:
        text = text[:2350] + "\n... (truncated; run expctl status for the full view)"
    if agent == "agy":
        print(json.dumps({
            "injectSteps": [
                {"systemMessage": {"systemMessage": text}}
            ]
        }))
    elif agent == "cursor":
        print(json.dumps({"additional_context": text}))
    else:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
