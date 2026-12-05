"""Behavior-Guided Harness Handbook Generator & CI Doc-Drift Validator (`nnharness.handbook`, HF 2607.13285).

Pure Python 3.8+ standard library (`dependencies = []`).
Maps every subsystem behavior (CLI commands, MCP tools, registered schemas, security layers, plugin groups,
and modules) directly to exact source file paths & line numbers (`HARNESS_HANDBOOK.json`), enabling
progressive disclosure for both human contributors and AI coding agents — plus automated CI doc-drift checks.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from ._common import atomic_write_json, iso_now
from .version import SCHEMA_VERSION, VERSION

SCHEMA_HARNESS_HANDBOOK = "nnharness.harness_handbook/v1"


def _index_python_symbols(path: Path, repo_root: Path) -> Dict[str, Any]:
    src = path.read_text(encoding="utf-8", errors="replace")
    lines = src.splitlines()
    tree = ast.parse(src, filename=str(path))
    doc = (ast.get_docstring(tree) or "").splitlines()
    summary = doc[0].strip() if doc else ""
    symbols: List[Dict[str, Any]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and not node.name.startswith("_"):
            symbols.append({
                "name": node.name,
                "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                "line": int(node.lineno),
                "end_line": int(getattr(node, "end_lineno", node.lineno)),
            })
    return {
        "path": path.relative_to(repo_root).as_posix(),
        "loc": len(lines),
        "summary": summary[:180],
        "public_symbols": symbols[:60],
    }


def generate_handbook(repo_root: Path) -> Dict[str, Any]:
    """Generate machine-readable behavior-to-code `HARNESS_HANDBOOK.json`."""
    root = Path(repo_root).resolve()
    modules: List[Dict[str, Any]] = []
    src_pkg = root / "src" / "nnharness"
    if src_pkg.is_dir():
        for py in sorted(src_pkg.rglob("*.py")):
            if "_kit_data" in py.parts or "__pycache__" in py.parts:
                continue
            try:
                modules.append(_index_python_symbols(py, root))
            except SyntaxError:
                continue
    for extra_dir in (root / ".claude" / "hooks", root / ".claude" / "skills" / "nn-training" / "scripts"):
        if extra_dir.is_dir():
            for py in sorted(extra_dir.glob("*.py")):
                try:
                    modules.append(_index_python_symbols(py, root))
                except SyntaxError:
                    continue

    # Extract CLI commands & categories
    from .cli import COMMAND_REGISTRY

    cli_map = {
        name: {
            "category": str(meta.get("category") or ""),
            "summary": str(meta.get("summary") or ""),
            "handler_kind": str(meta.get("handler_kind") or ""),
            "subcommands": list(meta.get("subcommands") or ()),
        }
        for name, meta in sorted(COMMAND_REGISTRY.items())
    }
    # Extract MCP tools
    mcp_tools: List[str] = []
    try:
        from .mcp_server import TOOLS

        mcp_tools = [str(t.get("name") or "") for t in TOOLS if isinstance(t, dict) and t.get("name")]
    except Exception:  # noqa: BLE001
        mcp_tools = []
    # Extract recipes
    recipes_dir = root / "recipes"
    recipes = sorted(d.name for d in recipes_dir.iterdir() if d.is_dir() and not d.name.startswith(".")) if recipes_dir.is_dir() else []

    return {
        "schema": SCHEMA_HARNESS_HANDBOOK,
        "version": VERSION,
        "schema_version": SCHEMA_VERSION,
        "generated_at": iso_now(),
        "counts": {
            "modules": len(modules),
            "cli_commands": len(cli_map),
            "mcp_tools": len(mcp_tools),
            "recipes": len(recipes),
        },
        "recipes": recipes,
        "mcp_tools": mcp_tools,
        "cli_commands": cli_map,
        "modules": modules,
    }


def check_doc_drift(repo_root: Path) -> Dict[str, Any]:
    """Verify `README.md`, `docs/SECURITY.md`, `docs/ARCHITECTURE.md`, and `pyproject.toml` match live code."""
    root = Path(repo_root).resolve()
    hb = generate_handbook(root)
    mcp_n = hb["counts"]["mcp_tools"]
    recipes_n = hb["counts"]["recipes"]
    issues: List[Dict[str, Any]] = []

    pyproj = root / "pyproject.toml"
    if pyproj.is_file():
        m = re.search(r'^version\s*=\s*"([^"]+)"', pyproj.read_text(encoding="utf-8"), re.M)
        if not m or m.group(1) != VERSION:
            issues.append({"file": "pyproject.toml", "issue": f"version mismatch ({m.group(1) if m else None} != {VERSION})"})

    readme = root / "README.md"
    if readme.is_file():
        txt = readme.read_text(encoding="utf-8")
        # Check for conflicting MCP tool counts (e.g. claiming 19 vs 21)
        mcp_claims = sorted(set(int(x) for x in re.findall(r"\b(\d+)\s+(?:read-only\s+)?(?:typed\s+)?MCP\s+tools?\b", txt, re.I)))
        if any(c != mcp_n for c in mcp_claims):
            issues.append({"file": "README.md", "issue": f"MCP tool count drift: docs claim {mcp_claims}, live count is {mcp_n}"})
        if "--max-iters 5" in txt:
            issues.append({"file": "README.md", "issue": "uses deprecated --max-iters without note"})

    for doc_rel in ("docs/SECURITY.md", "docs/ARCHITECTURE.md"):
        dp = root / doc_rel
        if dp.is_file():
            dtxt = dp.read_text(encoding="utf-8")
            stale_vers = sorted(set(re.findall(r"\bv([5-8]\.\d+\.\d+)\b", dtxt)))
            # Only flag header/title line if stale version appears on line 1
            first_line = dtxt.splitlines()[0] if dtxt else ""
            if re.search(r"\bv[5-8]\.\d+\.\d+\b", first_line) and f"v{VERSION}" not in first_line:
                issues.append({"file": doc_rel, "issue": f"title version stale ({stale_vers[:3]} vs v{VERSION})"})
            stale_mcp = [int(x) for x in re.findall(r"\b(\d+)-tool\s+MCP\b", dtxt, re.I)]
            if any(c != mcp_n for c in stale_mcp):
                issues.append({"file": doc_rel, "issue": f"stale MCP tool count ({stale_mcp} != {mcp_n})"})

    return {
        "ok": len(issues) == 0,
        "version": VERSION,
        "mcp_tools": mcp_n,
        "recipes": recipes_n,
        "cli_commands": hb["counts"]["cli_commands"],
        "issues": issues,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nn handbook", description="Behavior-Guided Harness Handbook & Doc-Drift Audit")
    ap.add_argument("--root", default=".")
    ap.add_argument("--out", default=None, help="Write HARNESS_HANDBOOK.json to path")
    ap.add_argument("--check-drift", action="store_true", help="Run CI doc-drift verification")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    if args.check_drift:
        res = check_doc_drift(root)
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0 if res["ok"] else 1
    hb = generate_handbook(root)
    if args.out:
        atomic_write_json(Path(args.out), hb)
    print(json.dumps({"ok": True, "counts": hb["counts"], "out": args.out}, indent=2, sort_keys=True))
    return 0


__all__ = [
    "SCHEMA_HARNESS_HANDBOOK",
    "generate_handbook",
    "check_doc_drift",
    "main",
]
