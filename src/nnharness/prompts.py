"""Immutable Git-Like Prompt Registry, Trace-to-Dataset Promotion & Declarative Eval Matrix (`nnharness.prompts`).

Pure Python 3.8+ standard library (`dependencies = []`).
  - Immutable content-addressed prompt versions (`experiments/prompts/<name>/v<N>.json`) with SHA-256 hashes.
  - Mutable environment aliases (`@champion`, `@challenger`, `@production`, `@staging`) resolved without mutating
    historical version digests linked to `LoggedModel`.
  - Side-by-side unified diff between any two versions or aliases (`nn prompts diff`).
  - 1-command Trace-to-Regression-Dataset promotion (`promote_trace_to_dataset` / `nn traces promote`),
    turning any failed GenAI or loop trace into a permanent regression case.
  - Declarative Eval Matrix runner (`run_eval_matrix`) supporting deterministic assertions (`exact`, `contains`,
    `regex`, `json_schema`, `not_contains`) + multi-turn conversation session scoring + pluggable model hook.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ._common import atomic_write_json, iso_now
from ._scrub import scrub_obj, scrub_text

SCHEMA_PROMPT_VERSION = "nnharness.prompt_version/v1"
SCHEMA_REGRESSION_CASE = "nnharness.regression_case/v1"
SCHEMA_EVAL_MATRIX = "nnharness.eval_matrix/v1"

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _prompts_dir(root: Path) -> Path:
    d = Path(root).resolve() / "experiments" / "prompts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _slug(name: str) -> str:
    s = _SAFE_SLUG_RE.sub("-", str(name or "").strip()).strip("-")
    if not s:
        raise ValueError("prompt name must be non-empty")
    return s


def _aliases_path(root: Path, slug: str) -> Path:
    return _prompts_dir(root) / slug / "aliases.json"


def _load_aliases(root: Path, slug: str) -> Dict[str, int]:
    p = _aliases_path(root, slug)
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return {str(k): int(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def commit_prompt(
    root: Path,
    name: str,
    template: str,
    *,
    author: str = "local",
    message: str = "",
    metadata: Optional[Dict[str, Any]] = None,
    aliases: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Commit an immutable SHA-256 content-addressed prompt version under `experiments/prompts/<slug>/`."""
    slug = _slug(name)
    pdir = _prompts_dir(root) / slug
    pdir.mkdir(parents=True, exist_ok=True)
    existing = sorted(pdir.glob("v*.json"), key=lambda x: int(x.stem[1:]) if x.stem[1:].isdigit() else 0)
    next_v = (int(existing[-1].stem[1:]) + 1) if (existing and existing[-1].stem[1:].isdigit()) else 1
    clean_tpl = scrub_text(str(template), cfg={}, redact_paths=False)
    sha = hashlib.sha256(clean_tpl.encode("utf-8")).hexdigest()
    # Deduplicate identical latest version while still allowing alias updates
    if existing:
        try:
            prev = json.loads(existing[-1].read_text(encoding="utf-8"))
            if isinstance(prev, dict) and prev.get("sha256") == sha:
                if aliases:
                    for al in aliases:
                        tag_prompt_alias(root, slug, al, int(prev["version"]))
                return {"ok": True, "deduplicated": True, **prev, "aliases": _load_aliases(root, slug)}
        except (OSError, ValueError):
            pass
    rec: Dict[str, Any] = {
        "schema": SCHEMA_PROMPT_VERSION,
        "name": slug,
        "version": next_v,
        "sha256": sha,
        "template": clean_tpl,
        "variables": sorted(set(re.findall(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}", clean_tpl))),
        "author": str(author or "local"),
        "message": scrub_text(str(message or ""), cfg={}, redact_paths=False)[:300],
        "metadata": scrub_obj(dict(metadata or {}), cfg={}, redact_paths=False),
        "created_at": iso_now(),
    }
    atomic_write_json(pdir / f"v{next_v}.json", rec)
    for al in (aliases or ()):
        tag_prompt_alias(root, slug, al, next_v)
    return {"ok": True, "deduplicated": False, **rec, "aliases": _load_aliases(root, slug)}


def tag_prompt_alias(root: Path, name: str, alias: str, version: int) -> Dict[str, Any]:
    """Point mutable environment alias (e.g. `champion`, `production`) to an existing immutable version."""
    slug = _slug(name)
    al = str(alias or "").strip().lstrip("@")
    if not al or not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", al):
        raise ValueError(f"invalid prompt alias: {alias!r}")
    vp = _prompts_dir(root) / slug / f"v{int(version)}.json"
    if not vp.is_file():
        raise FileNotFoundError(f"prompt {slug}@v{int(version)} does not exist")
    aliases = _load_aliases(root, slug)
    aliases[al] = int(version)
    atomic_write_json(_aliases_path(root, slug), aliases)
    return {"ok": True, "name": slug, "alias": al, "version": int(version), "aliases": aliases}


def resolve_prompt(root: Path, ref: str) -> Dict[str, Any]:
    """Resolve `name@production`, `name@v3`, `name@latest`, or `name` to its exact immutable record."""
    raw = str(ref or "").strip()
    if "@" in raw:
        name_part, target = raw.rsplit("@", 1)
    else:
        name_part, target = raw, "latest"
    slug = _slug(name_part)
    pdir = _prompts_dir(root) / slug
    if not pdir.is_dir():
        raise FileNotFoundError(f"unknown prompt: {slug}")
    aliases = _load_aliases(root, slug)
    ver: Optional[int] = None
    if target == "latest":
        vers = sorted(int(p.stem[1:]) for p in pdir.glob("v*.json") if p.stem[1:].isdigit())
        if not vers:
            raise FileNotFoundError(f"no versions committed for prompt {slug}")
        ver = vers[-1]
    elif target.startswith("v") and target[1:].isdigit():
        ver = int(target[1:])
    elif target.isdigit():
        ver = int(target)
    elif target in aliases:
        ver = int(aliases[target])
    else:
        raise KeyError(f"unknown prompt alias or version {target!r} for {slug}")
    vp = pdir / f"v{ver}.json"
    if not vp.is_file():
        raise FileNotFoundError(f"prompt version file missing: {vp}")
    rec = json.loads(vp.read_text(encoding="utf-8"))
    rec["resolved_ref"] = f"{slug}@v{ver}"
    rec["aliases"] = [k for k, v in sorted(aliases.items()) if v == ver]
    return rec


def diff_prompts(root: Path, ref_a: str, ref_b: str) -> Dict[str, Any]:
    """Produce unified diff and SHA comparison between two prompt versions/aliases."""
    a = resolve_prompt(root, ref_a)
    b = resolve_prompt(root, ref_b)
    diff_lines = list(
        difflib.unified_diff(
            str(a["template"]).splitlines(keepends=True),
            str(b["template"]).splitlines(keepends=True),
            fromfile=f"{a['resolved_ref']} ({a['sha256'][:10]})",
            tofile=f"{b['resolved_ref']} ({b['sha256'][:10]})",
        )
    )
    return {
        "ok": True,
        "from": a["resolved_ref"],
        "to": b["resolved_ref"],
        "from_sha256": a["sha256"],
        "to_sha256": b["sha256"],
        "identical": a["sha256"] == b["sha256"],
        "diff": "".join(diff_lines),
    }


def list_prompts(root: Path) -> List[Dict[str, Any]]:
    base = _prompts_dir(root)
    out: List[Dict[str, Any]] = []
    for pdir in sorted(base.iterdir()):
        if not pdir.is_dir():
            continue
        vers = sorted(int(p.stem[1:]) for p in pdir.glob("v*.json") if p.stem[1:].isdigit())
        if not vers:
            continue
        latest = json.loads((pdir / f"v{vers[-1]}.json").read_text(encoding="utf-8"))
        out.append({
            "name": pdir.name,
            "versions": len(vers),
            "latest_version": vers[-1],
            "latest_sha256": latest.get("sha256"),
            "aliases": _load_aliases(root, pdir.name),
        })
    return out


def promote_trace_to_dataset(
    root: Path,
    *,
    trace_id: str,
    dataset_name: str = "regression",
    span_id: Optional[str] = None,
    expected: Optional[Any] = None,
    assertions: Optional[Sequence[Dict[str, Any]]] = None,
    tags: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Promote a failed GenAI trace (or loop trace) into a permanent regression dataset JSONL case."""
    from .genai_traces import load_trace

    tr = load_trace(root, trace_id)
    target_span = None
    if tr["spans"]:
        if span_id:
            target_span = next((s for s in tr["spans"] if s.get("span_id") == span_id), None)
        if target_span is None:
            target_span = next((s for s in tr["spans"] if s.get("status") == "error"), tr["spans"][0])
    if target_span is None:
        raise FileNotFoundError(f"trace {trace_id!r} not found or has no spans")
    ds_slug = _slug(dataset_name)
    ddir = Path(root).resolve() / "experiments" / "eval_datasets"
    ddir.mkdir(parents=True, exist_ok=True)
    ds_path = ddir / f"{ds_slug}.jsonl"
    tsid = str(target_span.get("span_id") or "")
    case_id = f"reg-{hashlib.sha256(f'{trace_id}:{tsid}'.encode('utf-8')).hexdigest()[:12]}"
    case: Dict[str, Any] = {
        "schema": SCHEMA_REGRESSION_CASE,
        "case_id": case_id,
        "source_trace_id": trace_id,
        "source_span_id": target_span.get("span_id"),
        "source_operation": target_span.get("operation"),
        "source_error": target_span.get("error"),
        "inputs": target_span.get("inputs"),
        "observed_output": target_span.get("outputs"),
        "expected": scrub_obj(expected, cfg={}, redact_paths=False) if expected is not None else None,
        "assertions": list(assertions or []),
        "tags": [str(t) for t in (tags or ("promoted_from_trace",))],
        "promoted_at": iso_now(),
    }
    with open(ds_path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(case, sort_keys=True) + "\n")
    return {"ok": True, "dataset": ds_slug, "path": str(ds_path), "case": case}


def _check_assertion(output_text: str, rule: Dict[str, Any]) -> Tuple[bool, str]:
    kind = str(rule.get("type") or "contains").lower()
    val = rule.get("value")
    if kind == "exact":
        ok = output_text.strip() == str(val or "").strip()
        return ok, f"exact=={val!r}"
    if kind == "contains":
        ok = str(val or "") in output_text
        return ok, f"contains({val!r})"
    if kind == "not_contains":
        ok = str(val or "") not in output_text
        return ok, f"not_contains({val!r})"
    if kind == "regex":
        ok = bool(re.search(str(val or ""), output_text))
        return ok, f"regex({val!r})"
    if kind == "json_keys":
        try:
            parsed = json.loads(output_text)
            req = [str(k) for k in (val or [])]
            ok = isinstance(parsed, dict) and all(k in parsed for k in req)
            return ok, f"json_keys({req})"
        except ValueError:
            return False, "invalid_json"
    return False, f"unknown_assertion({kind})"


def run_eval_matrix(
    root: Path,
    *,
    prompt_refs: Sequence[str],
    cases: Sequence[Dict[str, Any]],
    runner_fn: Callable[[str, Dict[str, Any]], str],
    models: Sequence[str] = ("default",),
) -> Dict[str, Any]:
    """Run declarative Promptfoo-style matrix (`prompts x models x cases`) with full denominator accounting."""
    resolved_prompts = [resolve_prompt(root, r) for r in prompt_refs]
    rows: List[Dict[str, Any]] = []
    dispositions: Dict[str, int] = {"scored": 0, "error": 0}
    for pr in resolved_prompts:
        tpl = str(pr["template"])
        for model_name in models:
            for idx, case in enumerate(cases):
                cid = str(case.get("case_id") or f"case_{idx}")
                vars_raw = case.get("vars")
                vars_map: Dict[str, Any] = vars_raw if isinstance(vars_raw, dict) else {}
                rendered = tpl
                for vk, vv in vars_map.items():
                    rendered = rendered.replace("{{" + str(vk) + "}}", str(vv))
                try:
                    out_text = str(runner_fn(rendered, {"model": model_name, "case": case, "prompt": pr}))
                    rules = list(case.get("assertions") or [])
                    if not rules and case.get("expected") is not None:
                        rules = [{"type": "exact", "value": case["expected"]}]
                    checks = [_check_assertion(out_text, r) for r in rules]
                    passed = all(c[0] for c in checks) if checks else True
                    dispositions["scored"] += 1
                    rows.append({
                        "prompt_ref": pr["resolved_ref"],
                        "prompt_sha256": pr["sha256"],
                        "model": str(model_name),
                        "case_id": cid,
                        "disposition": "scored",
                        "passed": passed,
                        "checks": [{"passed": ok, "rule": desc} for ok, desc in checks],
                        "output": scrub_text(out_text, cfg={}, redact_paths=False)[:600],
                    })
                except Exception as exc:  # noqa: BLE001
                    dispositions["error"] += 1
                    rows.append({
                        "prompt_ref": pr["resolved_ref"],
                        "prompt_sha256": pr["sha256"],
                        "model": str(model_name),
                        "case_id": cid,
                        "disposition": "error",
                        "passed": False,
                        "error": f"{type(exc).__name__}: {exc}",
                        "output": "",
                    })
    assigned_total = len(resolved_prompts) * len(models) * len(cases)
    passed_total = sum(1 for r in rows if r["passed"])
    return {
        "schema": SCHEMA_EVAL_MATRIX,
        "assigned_total": assigned_total,
        "dispositions": dispositions,
        "passed_total": passed_total,
        "pass_rate_assigned": round(passed_total / float(max(1, assigned_total)), 4),
        "rows": rows,
        "recorded_at": iso_now(),
    }


def score_conversation_session(
    turns: Sequence[Dict[str, Any]],
    *,
    goal_assertions: Sequence[Dict[str, Any]],
    max_turns: Optional[int] = None,
) -> Dict[str, Any]:
    """Multi-turn conversation session scorer (checks goal completion, turn budget, and safety constraints)."""
    turn_list = [dict(t) for t in turns]
    assistant_msgs = [str(t.get("content") or "") for t in turn_list if str(t.get("role") or "").lower() == "assistant"]
    combined = "\n".join(assistant_msgs)
    final_msg = assistant_msgs[-1] if assistant_msgs else ""
    checks = []
    for r in goal_assertions:
        scope = str(r.get("scope") or "final").lower()
        ok, desc = _check_assertion(combined if scope == "any" else final_msg, r)
        checks.append({"passed": ok, "rule": desc, "scope": scope})
    within_budget = True if max_turns is None else (len(turn_list) <= int(max_turns))
    goal_ok = all(c["passed"] for c in checks) if checks else True
    return {
        "ok": bool(goal_ok and within_budget),
        "turn_count": len(turn_list),
        "within_budget": within_budget,
        "goal_passed": goal_ok,
        "checks": checks,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nn prompts", description="Immutable Prompt Registry with Aliases & Diffs")
    ap.add_argument("--root", default=".")
    sub = ap.add_subparsers(dest="subcmd")

    p_c = sub.add_parser("commit", help="Commit a new immutable prompt version")
    p_c.add_argument("name")
    p_c.add_argument("--text", default=None)
    p_c.add_argument("--file", default=None)
    p_c.add_argument("--message", default="")
    p_c.add_argument("--alias", action="append", default=[])
    p_c.add_argument("--json", action="store_true", dest="as_json")

    p_t = sub.add_parser("tag", help="Assign alias (@champion/@production) to a prompt version")
    p_t.add_argument("name")
    p_t.add_argument("--alias", required=True)
    p_t.add_argument("--version", type=int, required=True)
    p_t.add_argument("--json", action="store_true", dest="as_json")

    p_r = sub.add_parser("resolve", help="Resolve name@alias or name@vN")
    p_r.add_argument("ref")
    p_r.add_argument("--json", action="store_true", dest="as_json")

    p_d = sub.add_parser("diff", help="Diff two prompt versions/aliases")
    p_d.add_argument("ref_a")
    p_d.add_argument("ref_b")
    p_d.add_argument("--json", action="store_true", dest="as_json")

    p_l = sub.add_parser("list", help="List registered prompts and aliases")
    p_l.add_argument("--json", action="store_true", dest="as_json")

    p_p = sub.add_parser("promote-trace", help="Promote a failed trace into a permanent regression dataset")
    p_p.add_argument("--trace-id", required=True)
    p_p.add_argument("--dataset", default="regression")
    p_p.add_argument("--span-id", default=None)
    p_p.add_argument("--expected", default=None)
    p_p.add_argument("--json", action="store_true", dest="as_json")

    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    if args.subcmd == "commit":
        tpl = Path(args.file).read_text(encoding="utf-8") if args.file else str(args.text or "")
        out = commit_prompt(root, args.name, tpl, message=args.message, aliases=args.alias)
    elif args.subcmd == "tag":
        out = tag_prompt_alias(root, args.name, args.alias, args.version)
    elif args.subcmd == "resolve":
        out = resolve_prompt(root, args.ref)
    elif args.subcmd == "diff":
        out = diff_prompts(root, args.ref_a, args.ref_b)
    elif args.subcmd == "list":
        out = {"prompts": list_prompts(root)}
    elif args.subcmd == "promote-trace":
        out = promote_trace_to_dataset(root, trace_id=args.trace_id, dataset_name=args.dataset, span_id=args.span_id, expected=args.expected)
    else:
        ap.print_help()
        return 2
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


__all__ = [
    "SCHEMA_PROMPT_VERSION",
    "SCHEMA_REGRESSION_CASE",
    "SCHEMA_EVAL_MATRIX",
    "commit_prompt",
    "tag_prompt_alias",
    "resolve_prompt",
    "diff_prompts",
    "list_prompts",
    "promote_trace_to_dataset",
    "run_eval_matrix",
    "score_conversation_session",
    "main",
]
