#!/usr/bin/env python3
"""Schema Registry & Cross-Module Doc/Contract Parity Gate (Python 3.8+, stdlib only).

Enforces:
1. Every production `"(expctl|nnloop|nnremote|nnharness).*/v[0-9]+"` string constant in
   `src/nnharness/`, `.claude/`, `recipes/`, and `tools/` (excluding `_kit_data`,
   `worktrees`, `state`, `backups`) is registered in `nnharness.version.KNOWN_SCHEMAS`
   at a version <= the registered maximum.
2. `nnharness.version.KNOWN_SCHEMAS` values are strict positive integers and `check_schema`
   rejects future schema versions fail-closed.
3. MCP server exposes exactly 19 strictly read-only tools (`additionalProperties: false`,
   `readOnlyHint: true`, `destructiveHint: false`, `outputSchema` present).
4. Grader Vaccine executes all 7 probes (and no stale `"6-probe"` text remains in
   `vaccine.py`, `templates.py`, or `expctl.py`).
5. Advisory DB canonical parity: `src/nnharness/data/advisories.json` and
   `src/nnharness/data/advisories_2026_12.json` are byte-identical, pass
   `tools/update_advisories.py` validation, and never mention nonexistent `nn ckpt-audit`.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import re
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Set, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402

KIT = kitlib.KIT
SRC = KIT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

_SCHEMA_STR_RE = re.compile(r"^(?:expctl|nnloop|nnremote|nnharness)[./][A-Za-z0-9._-]+/v[0-9]+$")
_SKIP_DIR_NAMES = frozenset({"_kit_data", "__pycache__", "worktrees", "state", "backups", ".git"})


def _scan_production_schemas() -> Dict[str, Set[str]]:
    found: Dict[str, Set[str]] = {}
    for root_rel in ("src/nnharness", ".claude", "recipes", "tools"):
        base = KIT / root_rel
        if not base.is_dir():
            continue
        for py_path in sorted(base.rglob("*.py")):
            rel_parts = set(py_path.relative_to(KIT).parts)
            if rel_parts & _SKIP_DIR_NAMES:
                continue
            src_text = py_path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src_text, filename=str(py_path))
            rel_s = py_path.relative_to(KIT).as_posix()
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    val = node.value.strip()
                    if _SCHEMA_STR_RE.match(val):
                        found.setdefault(val, set()).add(rel_s)
    return found


def test_schema_registry_ast_invariant(s: kitlib.Suite) -> None:
    from nnharness import version

    # 1a. KNOWN_SCHEMAS values are valid positive non-bool ints & check_schema rejects future versions
    bad_vals = [
        (k, v)
        for k, v in version.KNOWN_SCHEMAS.items()
        if not (isinstance(v, int) and not isinstance(v, bool) and v >= 1)
    ]
    rejected_future = False
    try:
        version.check_schema({"schema": "nnharness.alerts/v999"}, expected_prefix="nnharness.alerts")
    except version.SchemaError:
        rejected_future = True
    s.check(
        len(version.KNOWN_SCHEMAS) >= 60 and not bad_vals and rejected_future,
        f"KNOWN_SCHEMAS has {len(version.KNOWN_SCHEMAS)} valid entries and check_schema rejects future v999",
        "schema.registry.meta",
    )

    # 1b. Every production schema literal across src/nnharness, .claude, recipes, tools is registered
    found = _scan_production_schemas()
    unregistered: List[Tuple[str, List[str]]] = []
    version_exceeded: List[Tuple[str, int, int, List[str]]] = []
    for raw_schema, files in sorted(found.items()):
        prefix, ver = version.parse_schema(raw_schema)
        if not prefix or prefix not in version.KNOWN_SCHEMAS:
            unregistered.append((raw_schema, sorted(files)))
        elif ver is None or ver > version.KNOWN_SCHEMAS[prefix]:
            version_exceeded.append((raw_schema, int(ver or -1), version.KNOWN_SCHEMAS[prefix], sorted(files)))

    detail = (
        f"all {len(found)} production schema literals registered in version.KNOWN_SCHEMAS"
        if not unregistered and not version_exceeded
        else (
            f"unregistered={[(k, f) for k, f in unregistered]} "
            f"version_exceeded={version_exceeded}"
        )
    )
    s.check(
        len(found) >= 50 and not unregistered and not version_exceeded,
        detail,
        "schema.registry.all_registered",
    )


def test_mcp_and_vaccine_doc_parity(s: kitlib.Suite) -> None:
    from nnharness import mcp_server, vaccine

    # 2a. MCP tool count == 21 and strict read-only annotations + outputSchema
    tools = list(mcp_server.TOOLS)
    names = [str(t.get("name") or "") for t in tools]
    all_strict = all(
        isinstance(t.get("inputSchema"), dict)
        and t["inputSchema"].get("additionalProperties") is False
        and isinstance(t.get("outputSchema"), dict)
        and isinstance(t.get("annotations"), dict)
        and t["annotations"].get("readOnlyHint") is True
        and t["annotations"].get("destructiveHint") is False
        for t in tools
    )
    s.check(
        len(tools) == 21 and len(set(names)) == 21 and all_strict,
        f"MCP exposes exactly 21 unique strictly read-only tools with additionalProperties:false + outputSchema (got {len(tools)})",
        "schema.parity.mcp_21_tools",
    )

    # 2b. Grader vaccine runs 7 probes & zero stale "6-probe" references in core files
    stale_6_probe: List[str] = []
    for rel in (
        "src/nnharness/vaccine.py",
        "src/nnharness/templates.py",
        ".claude/skills/nn-training/scripts/expctl.py",
    ):
        txt = (KIT / rel).read_text(encoding="utf-8", errors="replace")
        if re.search(r"\b6[- ]probes?\b", txt, re.I):
            stale_6_probe.append(rel)

    with tempfile.TemporaryDirectory(prefix="nn-vac-parity-") as td:
        p = Path(td)
        (p / ".claude").mkdir()
        (p / ".claude/nn-training.json").write_text(
            json.dumps({"runs_dir": "runs", "metric": {"name": "score", "direction": "maximize"}}),
            encoding="utf-8",
        )
        (p / "target.py").write_text("def solve(x):\n    return x * 2 + 1\n", encoding="utf-8")
        (p / "eval.py").write_text(
            "import json, target\n"
            "vals = [target.solve(i) for i in range(4)]\n"
            "expected = [1, 3, 5, 7]\n"
            "err = sum(abs(a - b) for a, b in zip(vals, expected))\n"
            "print(json.dumps({'score': round(1.0 / (1.0 + err), 6)}))\n",
            encoding="utf-8",
        )
        vres = vaccine.run_grader_vaccine(
            p,
            target_path="target.py",
            eval_cmd=[sys.executable, "eval.py"],
            direction="maximize",
            record_integrity=False,
        )
        probes = vres.get("probes") or []
        probe_names = [str(pr.get("probe") or pr.get("name") or "") for pr in probes if isinstance(pr, dict)]
    s.check(
        len(probes) == 7 and vres.get("ok") is True and not stale_6_probe,
        f"vaccine executes 7 probes (ok={vres.get('ok')}, names={probe_names}) and zero stale 6-probe strings (stale={stale_6_probe})",
        "schema.parity.vaccine_7_probes",
    )


def test_advisories_canonical_parity(s: kitlib.Suite) -> None:
    canon_p = KIT / "src" / "nnharness" / "data" / "advisories.json"
    legacy_p = KIT / "src" / "nnharness" / "data" / "advisories_2026_12.json"
    both_exist = canon_p.is_file() and legacy_p.is_file()
    same_bytes = both_exist and (canon_p.read_bytes() == legacy_p.read_bytes())
    canon_txt = canon_p.read_text(encoding="utf-8") if canon_p.is_file() else ""
    legacy_txt = legacy_p.read_text(encoding="utf-8") if legacy_p.is_file() else ""
    no_bad_cli = ("nn ckpt-audit" not in canon_txt) and ("nn ckpt-audit" not in legacy_txt)

    spec = importlib.util.spec_from_file_location("rt_upd_adv", str(KIT / "tools" / "update_advisories.py"))
    assert spec is not None and spec.loader is not None
    upd = importlib.util.module_from_spec(spec)
    sys.modules["rt_upd_adv"] = upd
    spec.loader.exec_module(upd)
    doc = json.loads(canon_txt) if canon_txt else {}
    val_res = upd.validate_advisory_db(doc)
    val_ok = bool(isinstance(val_res, dict) and val_res.get("ok") is True and not val_res.get("errors"))

    s.check(
        both_exist and same_bytes and no_bad_cli and val_ok,
        f"advisories.json == advisories_2026_12.json, valid schema (ok={val_ok}, errs={val_res.get('errors') if isinstance(val_res, dict) else val_res}), zero 'nn ckpt-audit' strings",
        "schema.parity.advisories_canonical",
    )


def main() -> int:
    s = kitlib.Suite("schema_registry")
    test_schema_registry_ast_invariant(s)
    test_mcp_and_vaccine_doc_parity(s)
    test_advisories_canonical_parity(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
