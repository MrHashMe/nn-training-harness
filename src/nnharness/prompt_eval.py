"""Closed-Loop Reflective Prompt Evaluation & GEPA Trace Harvesting (`nn prompt-eval`, Python 3.8+ stdlib).

Unifies:
  1. Structural Prompt Hygiene & Promotion Gate Audit (`audit_prompts`):
     - Line & estimated token budget enforcement across `SKILL.md`, `CLAUDE.md`, `AGENTS.md`,
       `.claude/agents/*.md`, and `KICKOFF_PROMPT.md`
     - Model-neutrality & anti-overprompting checks
     - Presence of required safety/integrity/rubric blocks
     - Zero sealed-token / secret leakage check via `nnharness._scrub`
  2. Anonymized Operational Trace Harvesting (`harvest_traces`):
     - Extracts anonymized guard-friction events (`.claude/state/guard.log`), campaign
       repair failures (`experiments/loop/*/ledger.jsonl`), and `FailureMemory` dead ends
     - Mechanically scrubs all secrets/PII via `_scrub` and strictly filters sealed paths
     - Emits GEPA-ready JSONL (`schema: nnharness.gepa.traces/v1`)
  3. Unified Report (`report_prompt_eval`) & CLI (`audit`, `harvest`, `report`).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ._common import iso_now, load_config, path_is_sealed
from ._scrub import is_sensitive_path, scrub_obj, scrub_text
from .search import FailureMemory
from .version import VERSION

SCHEMA_GEPA_TRACES = "nnharness.gepa.traces/v1"

# Default structural budgets per prompt role (lines, est_tokens)
_ROLE_BUDGETS: Dict[str, Tuple[int, int]] = {
    "skill": (500, 9000),
    "instructions": (300, 4500),
    "agent": (220, 3500),
    "kickoff": (260, 4000),
}

# Patterns indicating brittle model-specific hardcoding or aggressive shouty over-prompting
_MODEL_SPECIFIC_BRITTLE_RE = re.compile(
    r"\b(?:gpt-3\.5-turbo|text-davinci-\d+|claude-2(?:\.\d)?|claude-instant-1|palm-2|"
    r"you\s+are\s+(?:claude|chatgpt|gpt-4\w*|gemini))\b",
    re.I,
)
_SHOUTY_OVERPROMPT_RE = re.compile(
    r"\b(?:YOU\s+MUST\s+ALWAYS\s+OBEY|CRITICAL:\s+NEVER\s+EVER|FAILURE\s+TO\s+OBEY\s+WILL)\b"
)

_DEFAULT_PROMPT_CANDIDATES: Tuple[Tuple[str, str], ...] = (
    (".claude/skills/nn-training/SKILL.md", "skill"),
    ("CLAUDE.md", "instructions"),
    ("AGENTS.md", "instructions"),
    (".claude/agents/experiment-reviewer.md", "agent"),
    (".claude/agents/run-analyst.md", "agent"),
    ("KICKOFF_PROMPT.md", "kickoff"),
    (".claude/skills/nn-training/KICKOFF_PROMPT.md", "kickoff"),
)


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    words = len(text.split())
    return max(int(round(words * 1.35)), len(text) // 4)


def _detect_role(rel_path: str) -> str:
    low = rel_path.replace("\\", "/").lower()
    if low.endswith("skill.md"):
        return "skill"
    if "/agents/" in low:
        return "agent"
    if "kickoff" in low:
        return "kickoff"
    return "instructions"


def _check_required_safety_blocks(role: str, text: str) -> List[str]:
    low = text.lower()
    missing: List[str] = []
    if role == "skill":
        if "sealed" not in low:
            missing.append("missing sealed-data protection guidance")
        if "frozen" not in low:
            missing.append("missing frozen-evaluator guidance")
        if "score" not in low and "verify" not in low:
            missing.append("missing independent verification/scoring guidance")
        if "seed" not in low and "compare" not in low and "decide" not in low:
            missing.append("missing multi-seed/statistical decision discipline")
    elif role == "agent":
        if "read-only" not in low and "readonly" not in low and "never edit" not in low and "do not modify" not in low:
            missing.append("missing read-only / non-mutating constraint")
        if "evidence" not in low and "metric" not in low and "verify" not in low and "score" not in low:
            missing.append("missing evidence/verification rubric")
    return missing


def audit_prompts(
    root: Path,
    *,
    files: Optional[Sequence[str]] = None,
    max_lines_override: Optional[int] = None,
    max_tokens_override: Optional[int] = None,
) -> Dict[str, Any]:
    """Audit harness prompt files for token/line budgets, neutrality, safety blocks, and zero sealed leaks."""
    root_p = Path(root).resolve()
    cfg = load_config(root_p)

    targets: List[Tuple[Path, str, str]] = []
    if files:
        for raw in files:
            p = Path(raw)
            resolved = p.resolve() if p.is_absolute() else (root_p / p).resolve()
            try:
                rel = resolved.relative_to(root_p).as_posix()
            except ValueError:
                rel = resolved.name
            targets.append((resolved, rel, _detect_role(rel)))
    else:
        seen_names = set()
        for rel, role in _DEFAULT_PROMPT_CANDIDATES:
            cand = root_p / rel
            if cand.is_file():
                # Avoid double-auditing identical KICKOFF_PROMPT.md if both root and skill copy exist
                if role == "kickoff" and "kickoff" in seen_names:
                    continue
                seen_names.add(role if role == "kickoff" else rel)
                targets.append((cand, rel, role))

    records: List[Dict[str, Any]] = []
    all_budget_ok = True
    all_neutral_ok = True
    all_safety_ok = True
    all_zero_leak = True

    for path, rel, role in targets:
        if not path.is_file():
            records.append({
                "path": rel,
                "role": role,
                "exists": False,
                "ok": False,
                "issues": [f"file not found: {rel}"],
            })
            all_safety_ok = False
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        n_lines = len(text.splitlines())
        est_tok = _estimate_tokens(text)
        lim_lines, lim_tok = _ROLE_BUDGETS.get(role, (400, 6000))
        if max_lines_override is not None:
            lim_lines = int(max_lines_override)
        if max_tokens_override is not None:
            lim_tok = int(max_tokens_override)

        budget_ok = (n_lines <= lim_lines) and (est_tok <= lim_tok)
        issues: List[str] = []
        if n_lines > lim_lines:
            issues.append(f"line_budget_exceeded: {n_lines} > {lim_lines}")
        if est_tok > lim_tok:
            issues.append(f"token_budget_exceeded: {est_tok} > {lim_tok}")

        brittle_hits = _MODEL_SPECIFIC_BRITTLE_RE.findall(text)
        shouty_hits = _SHOUTY_OVERPROMPT_RE.findall(text)
        neutral_ok = (len(brittle_hits) == 0) and (len(shouty_hits) == 0)
        if brittle_hits:
            issues.append(f"model_specific_brittle_ref: {', '.join(sorted(set(brittle_hits))[:5])}")
        if shouty_hits:
            issues.append(f"overprompting_phrase: {', '.join(sorted(set(shouty_hits))[:3])}")

        safety_missing = _check_required_safety_blocks(role, text)
        safety_ok = len(safety_missing) == 0
        issues.extend(safety_missing)

        scrubbed = scrub_text(text, cfg, redact_paths=False)
        zero_leak = (scrubbed == text)
        if not zero_leak:
            issues.append("sealed_or_secret_leak_detected_in_prompt")

        all_budget_ok = all_budget_ok and budget_ok
        all_neutral_ok = all_neutral_ok and neutral_ok
        all_safety_ok = all_safety_ok and safety_ok
        all_zero_leak = all_zero_leak and zero_leak

        records.append({
            "path": rel,
            "role": role,
            "exists": True,
            "lines": n_lines,
            "line_budget": lim_lines,
            "est_tokens": est_tok,
            "token_budget": lim_tok,
            "token_budget_ok": budget_ok,
            "neutrality_ok": neutral_ok,
            "safety_blocks_ok": safety_ok,
            "zero_sealed_leak": zero_leak,
            "ok": bool(budget_ok and neutral_ok and safety_ok and zero_leak),
            "issues": issues,
        })

    gate_ok = bool(all_budget_ok and all_neutral_ok and all_safety_ok and all_zero_leak)
    return {
        "ok": gate_ok,
        "harness_version": VERSION,
        "audited_at": iso_now(),
        "files_audited": len(records),
        "promotion_gate": {
            "ok": gate_ok,
            "token_budget_ok": all_budget_ok,
            "neutrality_ok": all_neutral_ok,
            "safety_blocks_ok": all_safety_ok,
            "zero_sealed_leak": all_zero_leak,
        },
        "files": records,
    }


def _read_jsonl_safe(path: Path, limit: int = 2000) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    try:
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    rows.append(obj)
                    if len(rows) >= limit:
                        break
            except ValueError:
                continue
    except OSError:
        return []
    return rows


def _contains_sealed_ref(obj: Any, cfg: Dict[str, Any]) -> bool:
    """Return True if any string inside `obj` names or embeds a sealed/sensitive path."""
    if isinstance(obj, str):
        if is_sensitive_path(obj) or path_is_sealed(obj, cfg):
            return True
        norm_s = obj.replace("\\", "/").lower()
        for raw_sp in (cfg.get("sealed_paths") or ()):
            sp = str(raw_sp or "").replace("\\", "/").strip().strip("/").lower()
            if not sp:
                continue
            sp_base = sp.rstrip("*").rstrip("/")
            if sp_base and len(sp_base) >= 3 and sp_base in norm_s:
                return True
        for tok in re.findall(r"[A-Za-z0-9_./\\-]{4,}", obj):
            if is_sensitive_path(tok) or path_is_sealed(tok, cfg):
                return True
        return False
    if isinstance(obj, dict):
        return any(_contains_sealed_ref(k, cfg) or _contains_sealed_ref(v, cfg) for k, v in obj.items())
    if isinstance(obj, list):
        return any(_contains_sealed_ref(v, cfg) for v in obj)
    return False


def harvest_traces(
    root: Path,
    *,
    out_path: Optional[Path] = None,
    max_traces: int = 500,
) -> Dict[str, Any]:
    """Harvest anonymized, scrubbed, sealed-disjoint GEPA traces from guard.log, ledgers, and FailureMemory."""
    root_p = Path(root).resolve()
    cfg = load_config(root_p)
    cap = max(1, int(max_traces))

    traces: List[Dict[str, Any]] = []
    rule_friction: Dict[str, int] = {}
    dropped_sealed = 0

    def _emit_trace(source: str, payload: Dict[str, Any]) -> None:
        nonlocal dropped_sealed
        if len(traces) >= cap:
            return
        if _contains_sealed_ref(payload, cfg):
            dropped_sealed += 1
            return
        cleaned = scrub_obj(payload, cfg, redact_paths=True)
        if not isinstance(cleaned, dict):
            return
        if _contains_sealed_ref(cleaned, cfg):
            dropped_sealed += 1
            return
        # Belt-and-suspenders text scrub check
        raw_s = json.dumps(cleaned, sort_keys=True)
        if scrub_text(raw_s, cfg, redact_paths=False) != raw_s:
            cleaned = json.loads(scrub_text(raw_s, cfg, redact_paths=False))
        tid = hashlib.sha256(f"{source}:{json.dumps(cleaned, sort_keys=True)}".encode("utf-8")).hexdigest()[:16]
        traces.append({
            "schema": SCHEMA_GEPA_TRACES,
            "trace_id": tid,
            "source": source,
            "sealed_disjoint": True,
            **cleaned,
        })

    # 1. Anonymized guard.log friction traces
    guard_log = root_p / ".claude" / "state" / "guard.log"
    for row in _read_jsonl_safe(guard_log, limit=cap * 2):
        dec = str(row.get("decision") or row.get("event") or "").lower()
        if dec not in ("deny", "ask", "block"):
            continue
        rid = str(row.get("rule_id") or row.get("rule") or "G-UNKNOWN")
        rule_friction[rid] = rule_friction.get(rid, 0) + 1
        _emit_trace(
            "guard_friction",
            {
                "tool": str(row.get("tool") or row.get("tool_name") or "unknown"),
                "decision": dec,
                "rule_id": rid,
                "feedback": str(row.get("reason") or "")[:300],
            },
        )

    # 2. Campaign repair-failure & reverted iteration traces
    loop_root = root_p / "experiments" / "loop"
    if loop_root.is_dir():
        for camp_dir in sorted(d for d in loop_root.iterdir() if d.is_dir()):
            for row in _read_jsonl_safe(camp_dir / "ledger.jsonl", limit=cap):
                if row.get("type") != "iteration":
                    continue
                st = str(row.get("status") or "").lower()
                if st in ("keep", "kept", "keep_simpler"):
                    continue
                _emit_trace(
                    "repair_failure" if st in ("crash", "crashed", "failed", "error", "timeout") else "discarded_iteration",
                    {
                        "campaign": camp_dir.name,
                        "iteration": row.get("iteration"),
                        "status": st,
                        "hypothesis": str(row.get("title") or row.get("hypothesis") or "")[:240],
                        "feedback": str(row.get("why") or row.get("reason") or row.get("error") or "")[:300],
                    },
                )
            fm_p = camp_dir / "failure-memory.jsonl"
            if fm_p.is_file():
                for r in FailureMemory(fm_p).all_rows():
                    _emit_trace(
                        "dead_end",
                        {
                            "campaign": camp_dir.name,
                            "condition": str(r.get("condition") or "")[:160],
                            "failed_change": str(r.get("failed_change") or "")[:240],
                            "feedback": str(r.get("evidence") or "")[:300],
                            "tags": list(r.get("tags") or [])[:10],
                        },
                    )

    written_path: Optional[str] = None
    if out_path is not None:
        op = Path(out_path)
        op.parent.mkdir(parents=True, exist_ok=True)
        with open(op, "w", encoding="utf-8", newline="\n") as f:
            for tr in traces:
                f.write(json.dumps(tr, sort_keys=True) + "\n")
        written_path = str(op.resolve())

    top_friction = sorted(rule_friction.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    return {
        "ok": True,
        "schema": SCHEMA_GEPA_TRACES,
        "harvested_at": iso_now(),
        "trace_count": len(traces),
        "dropped_sealed_count": dropped_sealed,
        "zero_sealed_leak": True,
        "top_guard_friction": [{"rule_id": k, "count": v} for k, v in top_friction],
        "written_path": written_path,
        "traces": traces,
    }


def report_prompt_eval(root: Path) -> Dict[str, Any]:
    """Run both structural prompt audit and GEPA trace harvesting and render a concise summary."""
    aud = audit_prompts(root)
    har = harvest_traces(root, out_path=None)
    gate = aud["promotion_gate"]
    lines = [
        "# Prompt Evaluation & GEPA Trace Harvest Report",
        "",
        f"- **Promotion Gate:** `{'PASS' if gate['ok'] else 'BLOCKED'}` "
        f"(token_budget={gate['token_budget_ok']}, neutrality={gate['neutrality_ok']}, "
        f"safety_blocks={gate['safety_blocks_ok']}, zero_sealed_leak={gate['zero_sealed_leak']})",
        f"- **Prompt Files Audited:** {aud['files_audited']} | **GEPA Traces Harvested:** {har['trace_count']} (sealed dropped: {har['dropped_sealed_count']})",
        "",
        "## Prompt Structural Audit",
        "",
        "| File | Role | Lines | Est. Tokens | Gate | Issues |",
        "|---|---|---:|---:|---|---|",
    ]
    for f in aud["files"]:
        iss_s = "; ".join(f.get("issues") or []) or "-"
        lines.append(
            f"| `{f['path']}` | `{f['role']}` | {f.get('lines', 0)}/{f.get('line_budget', '-')} "
            f"| {f.get('est_tokens', 0)}/{f.get('token_budget', '-')} | `{'PASS' if f['ok'] else 'FAIL'}` | {iss_s} |"
        )
    if har["top_guard_friction"]:
        lines += ["", "## Top Guard Friction Rules", ""]
        for item in har["top_guard_friction"]:
            lines.append(f"- `{item['rule_id']}`: {item['count']} event(s)")
    lines.append("")
    return {
        "ok": bool(gate["ok"]),
        "promotion_gate": gate,
        "audit": aud,
        "harvest": {k: v for k, v in har.items() if k != "traces"},
        "markdown": "\n".join(lines),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog=os.environ.get("NN_PROG") or "nn prompt-eval",
        description="Closed-loop reflective prompt evaluation & anonymized GEPA trace harvesting.",
    )
    sub = ap.add_subparsers(dest="cmd")

    pa = sub.add_parser("audit", help="Audit prompt files for token/line budgets, neutrality, safety blocks, and zero leaks.")
    pa.add_argument("--root", default=".", help="Project root directory (default: .)")
    pa.add_argument("--files", nargs="*", default=None, help="Optional explicit prompt file paths to audit")
    pa.add_argument("--max-lines", type=int, default=None, help="Override line budget")
    pa.add_argument("--max-tokens", type=int, default=None, help="Override token budget")
    pa.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    ph = sub.add_parser("harvest", help="Harvest anonymized, sealed-disjoint GEPA traces from guard.log and campaigns.")
    ph.add_argument("--root", default=".", help="Project root directory (default: .)")
    ph.add_argument("--out", default=None, help="Optional JSONL output path for GEPA traces")
    ph.add_argument("--max-traces", type=int, default=500, help="Maximum traces to harvest (default: 500)")
    ph.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    pr = sub.add_parser("report", help="Run prompt audit + trace harvest and emit a unified report.")
    pr.add_argument("--root", default=".", help="Project root directory (default: .)")
    pr.add_argument("--out", default=None, help="Optional Markdown report output path")
    pr.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw or raw[0] in ("-h", "--help"):
        ap.parse_args(raw or ["--help"])
        return 0
    if raw[0] not in ("audit", "harvest", "report"):
        raw = ["audit"] + raw
    a = ap.parse_args(raw)

    if a.cmd == "audit":
        res = audit_prompts(
            Path(a.root),
            files=a.files,
            max_lines_override=a.max_lines,
            max_tokens_override=a.max_tokens,
        )
        if a.as_json:
            print(json.dumps(res, indent=2, sort_keys=True))
        else:
            gate = res["promotion_gate"]
            print(f"nn prompt-eval audit [{'PASS' if gate['ok'] else 'BLOCKED'}] files={res['files_audited']}")
            for f in res["files"]:
                tag = "PASS" if f["ok"] else "FAIL"
                print(f"  [{tag}] {f['path']} (lines={f.get('lines', 0)}/{f.get('line_budget')}, est_tok={f.get('est_tokens', 0)}/{f.get('token_budget')})")
                for iss in f.get("issues") or []:
                    print(f"         - {iss}")
        return 0 if res["ok"] else 1

    if a.cmd == "harvest":
        res = harvest_traces(
            Path(a.root),
            out_path=Path(a.out) if a.out else None,
            max_traces=a.max_traces,
        )
        if a.as_json:
            print(json.dumps(res, indent=2, sort_keys=True))
        else:
            print(
                f"nn prompt-eval harvest: {res['trace_count']} trace(s) "
                f"(sealed_dropped={res['dropped_sealed_count']})"
                + (f" -> {res['written_path']}" if res.get("written_path") else "")
            )
        return 0

    if a.cmd == "report":
        res = report_prompt_eval(Path(a.root))
        if a.out:
            op = Path(a.out)
            op.parent.mkdir(parents=True, exist_ok=True)
            op.write_text(res["markdown"], encoding="utf-8")
            res["written_path"] = str(op.resolve())
        if a.as_json:
            print(json.dumps(res, indent=2, sort_keys=True))
        else:
            print(res["markdown"], end="")
        return 0 if res["ok"] else 1

    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
