"""Immutable Git-Like Prompt Registry, Trace-to-Dataset Promotion & Declarative Eval Matrix (`nnharness.prompts`).

Pure Python 3.8+ standard library (`dependencies = []`).
  - Immutable content-addressed prompt versions (`experiments/prompts/<name>/v<N>.json`) with SHA-256 verification on read.
  - Mutable environment aliases (`@champion`, `@challenger`, `@production`, `@staging`) resolved without mutating
    historical version digests linked to `LoggedModel`.
  - Side-by-side unified diff between any two versions or aliases (`nn prompts diff`).
  - 1-command Trace-to-Regression-Dataset promotion (`promote_trace_to_dataset` / `nn traces promote`),
    scrubbing BOTH configured secrets/sealed paths and raw PII before persisting.
  - Declarative Eval Matrix runner (`run_eval_matrix`) supporting ReDoS-guarded `regex`, `json_schema`, `json_keys`,
    `exact`, `contains`, `not_contains` assertions + multi-turn conversation session scoring.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import _scrub, compliance
from ._common import atomic_write_json, is_reparse_or_symlink, iso_now, load_config_fast, safe_resolve_under

SCHEMA_PROMPT_VERSION = "nnharness.prompt_version/v1"
SCHEMA_REGRESSION_CASE = "nnharness.regression_case/v1"
SCHEMA_EVAL_MATRIX = "nnharness.eval_matrix/v1"

MAX_REGEX_PATTERN_LEN = 256
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ADJACENT_QUANT_RE = re.compile(r"(?:[+*?}]|\{\d+,?\d*\})\s*[+*?]")
_BACKREF_RE = re.compile(r"\\[1-9]")


def _prompts_dir(root: Path) -> Path:
    root_p = Path(root).resolve()
    exp_dir = root_p / "experiments"
    if exp_dir.exists() and is_reparse_or_symlink(exp_dir):
        raise ValueError(f"refusing symlinked experiments directory: {exp_dir}")
    d = exp_dir / "prompts"
    if d.exists() and is_reparse_or_symlink(d):
        raise ValueError(f"refusing symlinked prompts directory: {d}")
    d.mkdir(parents=True, exist_ok=True)
    resolved = safe_resolve_under(root_p, d, allow_missing=False)
    if resolved is None:
        raise ValueError(f"prompts directory escapes root: {d}")
    return resolved


def _slug(name: str) -> str:
    raw = str(name or "").strip()
    if (
        not raw
        or raw in (".", "..")
        or ".." in raw
        or "/" in raw
        or "\\" in raw
        or "\x00" in raw
        or raw.startswith(".")
    ):
        raise ValueError(f"invalid prompt or dataset name: {name!r}")
    s = _SAFE_SLUG_RE.sub("-", raw).strip("-.")
    if not s or s in (".", "..") or ".." in s or s.startswith("."):
        raise ValueError(f"invalid prompt or dataset name: {name!r}")
    if len(s) > 80:
        s = s[:80].rstrip("-.")
    if not s:
        raise ValueError("prompt name must be non-empty")
    return s


def _safe_prompt_dir(root: Path, slug: str, *, allow_missing: bool) -> Path:
    base = _prompts_dir(root)
    pdir = safe_resolve_under(base, Path(slug), allow_missing=allow_missing)
    if pdir is None or is_reparse_or_symlink(pdir) or pdir == base:
        raise ValueError(f"unsafe prompt directory path for slug {slug!r}")
    return pdir


def _aliases_path(root: Path, slug: str) -> Path:
    pdir = _safe_prompt_dir(root, slug, allow_missing=True)
    ap = safe_resolve_under(pdir, Path("aliases.json"), allow_missing=True)
    if ap is None or is_reparse_or_symlink(ap):
        raise ValueError(f"unsafe aliases.json path for slug {slug!r}")
    return ap


def _load_aliases(root: Path, slug: str) -> Dict[str, int]:
    p = _aliases_path(root, slug)
    if not p.is_file() or is_reparse_or_symlink(p):
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return {str(k): int(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _verify_prompt_record_integrity(rec: Any) -> Dict[str, Any]:
    if not isinstance(rec, dict):
        raise ValueError("prompt_integrity_mismatch: record is not a JSON object")
    tpl = str(rec.get("template") or "")
    expected = str(rec.get("sha256") or "").strip().lower()
    actual = hashlib.sha256(tpl.encode("utf-8")).hexdigest()
    if not expected or expected != actual:
        raise ValueError(
            f"prompt_integrity_mismatch: stored sha256 {expected!r} does not match template digest {actual!r}"
        )
    return rec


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
    root_p = Path(root).resolve()
    cfg = load_config_fast(root_p)
    slug = _slug(name)
    pdir = _safe_prompt_dir(root_p, slug, allow_missing=True)
    pdir.mkdir(parents=True, exist_ok=True)
    pdir = _safe_prompt_dir(root_p, slug, allow_missing=False)

    existing = sorted(
        (p for p in pdir.glob("v*.json") if not is_reparse_or_symlink(p) and p.stem[1:].isdigit()),
        key=lambda x: int(x.stem[1:]),
    )
    next_v = (int(existing[-1].stem[1:]) + 1) if existing else 1
    clean_tpl = compliance.scrub_pii_and_secrets_text(str(template), cfg=cfg, redact_paths=True)
    sha = hashlib.sha256(clean_tpl.encode("utf-8")).hexdigest()

    # Deduplicate identical verified latest version while still allowing alias updates
    if existing:
        try:
            prev_raw = json.loads(existing[-1].read_text(encoding="utf-8"))
            prev = _verify_prompt_record_integrity(prev_raw)
            if prev.get("sha256") == sha:
                if aliases:
                    for al in aliases:
                        tag_prompt_alias(root_p, slug, al, int(prev["version"]))
                return {"ok": True, "deduplicated": True, **prev, "aliases": _load_aliases(root_p, slug)}
        except (OSError, ValueError):
            pass

    rec: Dict[str, Any] = {
        "schema": SCHEMA_PROMPT_VERSION,
        "name": slug,
        "version": next_v,
        "sha256": sha,
        "template": clean_tpl,
        "variables": sorted(set(re.findall(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}", clean_tpl))),
        "author": compliance.scrub_pii_and_secrets_text(str(author or "local"), cfg=cfg, redact_paths=True)[:120],
        "message": compliance.scrub_pii_and_secrets_text(str(message or ""), cfg=cfg, redact_paths=True)[:300],
        "metadata": compliance.scrub_pii_and_secrets_obj(dict(metadata or {}), cfg=cfg, redact_paths=True),
        "created_at": iso_now(),
    }
    vp = safe_resolve_under(pdir, Path(f"v{next_v}.json"), allow_missing=True)
    if vp is None or is_reparse_or_symlink(vp):
        raise ValueError(f"unsafe prompt version destination: v{next_v}.json")
    atomic_write_json(vp, rec)
    for al in (aliases or ()):
        tag_prompt_alias(root_p, slug, al, next_v)
    return {"ok": True, "deduplicated": False, **rec, "aliases": _load_aliases(root_p, slug)}


def tag_prompt_alias(root: Path, name: str, alias: str, version: int) -> Dict[str, Any]:
    """Point mutable environment alias (e.g. `champion`, `production`) to an existing immutable version."""
    slug = _slug(name)
    al = str(alias or "").strip().lstrip("@")
    if not al or al in (".", "..") or ".." in al or not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", al):
        raise ValueError(f"invalid prompt alias: {alias!r}")
    pdir = _safe_prompt_dir(root, slug, allow_missing=False)
    vp = safe_resolve_under(pdir, Path(f"v{int(version)}.json"), allow_missing=False)
    if vp is None or not vp.is_file() or is_reparse_or_symlink(vp):
        raise FileNotFoundError(f"prompt {slug}@v{int(version)} does not exist")
    aliases = _load_aliases(root, slug)
    aliases[al] = int(version)
    atomic_write_json(_aliases_path(root, slug), aliases)
    return {"ok": True, "name": slug, "alias": al, "version": int(version), "aliases": aliases}


def resolve_prompt(root: Path, ref: str) -> Dict[str, Any]:
    """Resolve `name@production`, `name@v3`, `name@latest`, or `name` and verify SHA-256 immutability."""
    raw = str(ref or "").strip()
    if "@" in raw:
        name_part, target = raw.rsplit("@", 1)
    else:
        name_part, target = raw, "latest"
    slug = _slug(name_part)
    pdir = _safe_prompt_dir(root, slug, allow_missing=True)
    if not pdir.is_dir() or is_reparse_or_symlink(pdir):
        raise FileNotFoundError(f"unknown prompt: {slug}")
    aliases = _load_aliases(root, slug)
    ver: Optional[int] = None
    if target == "latest":
        vers = sorted(
            int(p.stem[1:])
            for p in pdir.glob("v*.json")
            if not is_reparse_or_symlink(p) and p.stem[1:].isdigit()
        )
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
    vp = safe_resolve_under(pdir, Path(f"v{ver}.json"), allow_missing=False)
    if vp is None or not vp.is_file() or is_reparse_or_symlink(vp):
        raise FileNotFoundError(f"prompt version file missing: v{ver}.json")
    rec_raw = json.loads(vp.read_text(encoding="utf-8"))
    rec = _verify_prompt_record_integrity(rec_raw)
    rec["ok"] = True
    rec["resolved_ref"] = f"{slug}@v{ver}"
    rec["aliases"] = [k for k, v in sorted(aliases.items()) if v == ver]
    return rec


def diff_prompts(root: Path, ref_a: str, ref_b: str) -> Dict[str, Any]:
    """Produce unified diff and SHA comparison between two verified prompt versions/aliases."""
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
        if not pdir.is_dir() or is_reparse_or_symlink(pdir):
            continue
        if safe_resolve_under(base, pdir, allow_missing=False) is None:
            continue
        vers = sorted(
            int(p.stem[1:])
            for p in pdir.glob("v*.json")
            if not is_reparse_or_symlink(p) and p.stem[1:].isdigit()
        )
        if not vers:
            continue
        vp = pdir / f"v{vers[-1]}.json"
        if is_reparse_or_symlink(vp):
            continue
        try:
            latest = _verify_prompt_record_integrity(json.loads(vp.read_text(encoding="utf-8")))
            integrity_ok = True
        except (OSError, ValueError):
            latest = {}
            integrity_ok = False
        out.append({
            "name": pdir.name,
            "versions": len(vers),
            "latest_version": vers[-1],
            "latest_sha256": latest.get("sha256"),
            "integrity_ok": integrity_ok,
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
    """Promote a failed GenAI trace into a scrubbed permanent regression dataset JSONL case."""
    from .genai_traces import load_trace

    root_p = Path(root).resolve()
    cfg = load_config_fast(root_p)
    tr = load_trace(root_p, trace_id)
    target_span = None
    if tr["spans"]:
        if span_id:
            target_span = next((s for s in tr["spans"] if s.get("span_id") == span_id), None)
        if target_span is None:
            target_span = next((s for s in tr["spans"] if s.get("status") == "error"), tr["spans"][0])
    if target_span is None:
        raise FileNotFoundError(f"trace {trace_id!r} not found or has no spans")
    ds_slug = _slug(dataset_name)
    exp_dir = root_p / "experiments"
    if exp_dir.exists() and is_reparse_or_symlink(exp_dir):
        raise ValueError(f"refusing symlinked experiments directory: {exp_dir}")
    ddir = exp_dir / "eval_datasets"
    if ddir.exists() and is_reparse_or_symlink(ddir):
        raise ValueError(f"refusing symlinked eval_datasets directory: {ddir}")
    ddir.mkdir(parents=True, exist_ok=True)
    ds_path = safe_resolve_under(ddir, Path(f"{ds_slug}.jsonl"), allow_missing=True)
    if ds_path is None or is_reparse_or_symlink(ds_path):
        raise ValueError(f"unsafe dataset path: {ds_slug!r}")

    tsid = str(target_span.get("span_id") or "")
    case_id = f"reg-{hashlib.sha256(f'{trace_id}:{tsid}'.encode('utf-8')).hexdigest()[:12]}"
    raw_case: Dict[str, Any] = {
        "schema": SCHEMA_REGRESSION_CASE,
        "case_id": case_id,
        "source_trace_id": trace_id,
        "source_span_id": target_span.get("span_id"),
        "source_operation": target_span.get("operation"),
        "source_error": target_span.get("error"),
        "inputs": target_span.get("inputs"),
        "observed_output": target_span.get("outputs"),
        "expected": expected if expected is not None else None,
        "assertions": list(assertions or []),
        "tags": [str(t) for t in (tags or ("promoted_from_trace",))],
        "promoted_at": iso_now(),
    }
    case = compliance.scrub_pii_and_secrets_obj(raw_case, cfg=cfg, redact_paths=True)
    with open(ds_path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(case, sort_keys=True) + "\n")
    return {"ok": True, "dataset": ds_slug, "path": str(ds_path), "case": case}


def _is_safe_regex(pattern: str) -> Tuple[bool, str]:
    """Static O(N) ReDoS guard: caps length <= 256 and rejects nested quantifiers inside groups & backreferences."""
    if len(pattern) > MAX_REGEX_PATTERN_LEN:
        return False, f"regex_too_long({len(pattern)}>{MAX_REGEX_PATTERN_LEN})"
    if _BACKREF_RE.search(pattern):
        return False, "regex_backreference_rejected"
    if _ADJACENT_QUANT_RE.search(pattern):
        return False, "regex_nested_quantifier_rejected"

    # Linear paren-stack scan: reject any quantified parenthesized group that itself contains a quantifier
    in_char_class = False
    escaped = False
    group_has_quant: List[bool] = []
    n = len(pattern)
    i = 0
    while i < n:
        ch = pattern[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\":
            escaped = True
            i += 1
            continue
        if in_char_class:
            if ch == "]":
                in_char_class = False
            i += 1
            continue
        if ch == "[":
            in_char_class = True
            i += 1
            continue
        if ch == "(":
            group_has_quant.append(False)
            i += 1
            continue
        if ch == ")":
            inner_q = group_has_quant.pop() if group_has_quant else False
            j = i + 1
            while j < n and pattern[j].isspace():
                j += 1
            followed_by_quant = j < n and pattern[j] in ("+", "*", "?", "{")
            if followed_by_quant and inner_q:
                return False, "regex_nested_quantifier_in_group_rejected"
            if (inner_q or followed_by_quant) and group_has_quant:
                group_has_quant[-1] = True
            i += 1
            continue
        if ch in ("+", "*", "?"):
            if group_has_quant:
                group_has_quant[-1] = True
        elif ch == "{":
            m_q = re.match(r"\{\d+,?\d*\}", pattern[i:])
            if m_q and group_has_quant:
                group_has_quant[-1] = True
        i += 1
    return True, "ok"


def _validate_json_schema_value(val: Any, schema: Dict[str, Any], path: str = "$") -> Tuple[bool, str]:
    """Minimal pure-stdlib JSON Schema validator (`type`, `required`, `properties`, `items`, `enum`, bounds)."""
    if not isinstance(schema, dict):
        return False, f"{path}: schema must be a dict"
    if "enum" in schema and isinstance(schema["enum"], list):
        if val not in schema["enum"]:
            return False, f"{path}: value {val!r} not in enum"
    exp_type = schema.get("type")
    if exp_type is not None:
        types = exp_type if isinstance(exp_type, list) else [exp_type]
        type_ok = False
        for t in types:
            if t == "object" and isinstance(val, dict):
                type_ok = True
            elif t == "array" and isinstance(val, list):
                type_ok = True
            elif t == "string" and isinstance(val, str):
                type_ok = True
            elif t == "integer" and isinstance(val, int) and not isinstance(val, bool):
                type_ok = True
            elif t == "number" and isinstance(val, (int, float)) and not isinstance(val, bool):
                type_ok = True
            elif t == "boolean" and isinstance(val, bool):
                type_ok = True
            elif t == "null" and val is None:
                type_ok = True
        if not type_ok:
            return False, f"{path}: expected type {exp_type!r}, got {type(val).__name__}"

    if isinstance(val, str):
        if "minLength" in schema and len(val) < int(schema["minLength"]):
            return False, f"{path}: string shorter than minLength {schema['minLength']}"
        if "maxLength" in schema and len(val) > int(schema["maxLength"]):
            return False, f"{path}: string longer than maxLength {schema['maxLength']}"

    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if "minimum" in schema and float(val) < float(schema["minimum"]):
            return False, f"{path}: {val} < minimum {schema['minimum']}"
        if "maximum" in schema and float(val) > float(schema["maximum"]):
            return False, f"{path}: {val} > maximum {schema['maximum']}"

    if isinstance(val, list):
        if "minItems" in schema and len(val) < int(schema["minItems"]):
            return False, f"{path}: array shorter than minItems {schema['minItems']}"
        if "maxItems" in schema and len(val) > int(schema["maxItems"]):
            return False, f"{path}: array longer than maxItems {schema['maxItems']}"
        if isinstance(schema.get("items"), dict):
            for idx, item in enumerate(val):
                ok_i, err_i = _validate_json_schema_value(item, schema["items"], f"{path}[{idx}]")
                if not ok_i:
                    return False, err_i

    if isinstance(val, dict):
        req = schema.get("required")
        if isinstance(req, list):
            for rk in req:
                if str(rk) not in val:
                    return False, f"{path}: missing required key {rk!r}"
        props = schema.get("properties")
        if isinstance(props, dict):
            for pk, pschema in props.items():
                if pk in val and isinstance(pschema, dict):
                    ok_p, err_p = _validate_json_schema_value(val[pk], pschema, f"{path}.{pk}")
                    if not ok_p:
                        return False, err_p
            if schema.get("additionalProperties") is False:
                extra = [k for k in val.keys() if k not in props]
                if extra:
                    return False, f"{path}: unexpected additionalProperties {extra!r}"
    return True, "ok"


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
        pat = str(val or "")
        safe_ok, safe_reason = _is_safe_regex(pat)
        if not safe_ok:
            return False, safe_reason
        try:
            ok = bool(re.search(pat, output_text))
        except re.error as exc:
            return False, f"invalid_regex({exc})"
        return ok, f"regex({pat!r})"
    if kind == "json_keys":
        try:
            parsed = json.loads(output_text)
            req = [str(k) for k in (val or [])]
            ok = isinstance(parsed, dict) and all(k in parsed for k in req)
            return ok, f"json_keys({req})"
        except ValueError:
            return False, "invalid_json"
    if kind == "json_schema":
        schema = val if isinstance(val, dict) else rule.get("schema")
        if not isinstance(schema, dict):
            return False, "invalid_json_schema_spec"
        try:
            parsed = json.loads(output_text)
        except ValueError:
            return False, "invalid_json"
        ok, detail = _validate_json_schema_value(parsed, schema)
        return ok, "json_schema_ok" if ok else f"json_schema({detail})"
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
    root_p = Path(root).resolve()
    cfg = load_config_fast(root_p)
    resolved_prompts = [resolve_prompt(root_p, r) for r in prompt_refs]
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
                        "output": compliance.scrub_pii_and_secrets_text(out_text, cfg=cfg, redact_paths=True)[:600],
                    })
                except Exception as exc:  # noqa: BLE001
                    dispositions["error"] += 1
                    err_clean = compliance.scrub_pii_and_secrets_text(
                        f"{type(exc).__name__}: {exc}", cfg=cfg, redact_paths=True
                    )[:500]
                    rows.append({
                        "prompt_ref": pr["resolved_ref"],
                        "prompt_sha256": pr["sha256"],
                        "model": str(model_name),
                        "case_id": cid,
                        "disposition": "error",
                        "passed": False,
                        "error": err_clean,
                        "output": "",
                    })
    assigned_total = len(resolved_prompts) * len(models) * len(cases)
    passed_total = sum(1 for r in rows if r["passed"])
    return {
        "ok": True,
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


def _read_safe_cli_prompt_file(root: Path, file_arg: str) -> str:
    raw_p = Path(file_arg)
    if is_reparse_or_symlink(raw_p):
        raise ValueError(f"refusing symlinked --file input: {file_arg!r}")
    cfg = load_config_fast(root)
    if raw_p.is_absolute():
        resolved = raw_p.resolve()
        if is_reparse_or_symlink(resolved) or not resolved.is_file():
            raise FileNotFoundError(f"prompt file not found or unsafe: {file_arg!r}")
    else:
        resolved_opt = safe_resolve_under(root, raw_p, allow_missing=False)
        if resolved_opt is None or not resolved_opt.is_file() or is_reparse_or_symlink(resolved_opt):
            raise ValueError(f"unsafe or escaping --file path: {file_arg!r}")
        resolved = resolved_opt
    if _scrub.path_or_suffix_sensitive(str(resolved), cfg):
        raise ValueError(f"refusing to read sensitive/sealed --file input: {file_arg!r}")
    return resolved.read_text(encoding="utf-8")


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
    if not args.subcmd:
        ap.print_help()
        return 2

    root = Path(args.root).resolve()
    as_json = bool(getattr(args, "as_json", False))
    try:
        if args.subcmd == "commit":
            tpl = _read_safe_cli_prompt_file(root, args.file) if args.file else str(args.text or "")
            out: Dict[str, Any] = commit_prompt(root, args.name, tpl, message=args.message, aliases=args.alias)
        elif args.subcmd == "tag":
            out = tag_prompt_alias(root, args.name, args.alias, args.version)
        elif args.subcmd == "resolve":
            out = resolve_prompt(root, args.ref)
        elif args.subcmd == "diff":
            out = diff_prompts(root, args.ref_a, args.ref_b)
        elif args.subcmd == "list":
            out = {"ok": True, "prompts": list_prompts(root)}
        elif args.subcmd == "promote-trace":
            out = promote_trace_to_dataset(
                root,
                trace_id=args.trace_id,
                dataset_name=args.dataset,
                span_id=args.span_id,
                expected=args.expected,
            )
        else:
            ap.print_help()
            return 2
    except (ValueError, FileNotFoundError, KeyError, OSError) as exc:
        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    if as_json:
        print(json.dumps(out, indent=2, sort_keys=True))
    else:
        if not out.get("ok"):
            print(f"ERROR: {out.get('error')}", file=sys.stderr)
        elif args.subcmd == "diff":
            print(out.get("diff") or f"(identical: {out.get('from')} == {out.get('to')})")
        elif args.subcmd == "resolve":
            print(f"{out.get('resolved_ref')} ({str(out.get('sha256') or '')[:12]})\n{out.get('template', '')}")
        elif args.subcmd == "list":
            for item in out.get("prompts") or []:
                print(f"{item['name']} v{item['latest_version']} sha={str(item.get('latest_sha256') or '')[:10]} aliases={item.get('aliases')}")
        else:
            print(json.dumps(out, sort_keys=True))
    return 0 if out.get("ok") else 1


__all__ = [
    "SCHEMA_PROMPT_VERSION",
    "SCHEMA_REGRESSION_CASE",
    "SCHEMA_EVAL_MATRIX",
    "MAX_REGEX_PATTERN_LEN",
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

if __name__ == "__main__":
    raise SystemExit(main())
