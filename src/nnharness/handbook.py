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

    nnharness_mod_count = sum(1 for m in modules if str(m.get("path") or "").startswith("src/nnharness/"))
    return {
        "schema": SCHEMA_HARNESS_HANDBOOK,
        "version": VERSION,
        "schema_version": SCHEMA_VERSION,
        "generated_at": iso_now(),
        "counts": {
            "modules": len(modules),
            "nnharness_modules": nnharness_mod_count,
            "cli_commands": len(cli_map),
            "mcp_tools": len(mcp_tools),
            "recipes": len(recipes),
        },
        "recipes": recipes,
        "mcp_tools": mcp_tools,
        "cli_commands": cli_map,
        "modules": modules,
    }


_DOC_AUDIT_FILES = (
    "README.md",
    "docs/SECURITY.md",
    "docs/ARCHITECTURE.md",
    "docs/GUIDE.md",
    "docs/REFERENCE.md",
    "docs/RECIPES.md",
    "docs/MODEL_PROFILES.md",
    ".claude/skills/nn-training/SKILL.md",
)

_MCP_TOOL_PATTERNS = (
    re.compile(r"\b(\d+)\s+(?:strictly\s+)?(?:read-only\s+)?(?:typed\s+)?MCP\s+tools?\b", re.I),
    re.compile(r"\b(\d+)-tool\s+MCP\b", re.I),
    re.compile(r"mcp_server\.py\s*\((\d+)\s+tools?\)", re.I),
    re.compile(r"\bMCP(?:\s+[\d.-]+|\s+server)\s*\((\d+)\s+(?:strictly\s+)?(?:read-only\s+)?tools?\)", re.I),
    re.compile(r"\bexpctl\s+mcp\s*\((\d+)\s+(?:strictly\s+)?(?:read-only\s+)?tools?\b", re.I),
)
_MCP_DOCSTRING_EXTRA_RE = re.compile(
    r"\bExposes\s+(\d+)\s+(?:strictly\s+)?(?:read-only\s+)?(?:typed\s+)?(?:MCP\s+)?tools?\b",
    re.I,
)
_RECIPE_COUNT_RE = re.compile(
    r"\b(\d+)\s+(?:isolated,?\s+)?opt-in\s+[^\n]{0,120}?(?:recipe|SOTA)\s+packs?\b",
    re.I,
)
_MODULE_COUNT_RE = re.compile(r"\b(\d+)\s+pure-stdlib\s+modules\b", re.I)
_HEADER_VERSION_RE = re.compile(r"\bv([5-9]\.\d+\.\d+)\b")
_MD_HEADING_RE = re.compile(r"^(#{2,6})\s+(.*)$")
_HIST_SECTION_VER_RE = re.compile(r"what['’]?s\s+new\s+in\s+`?v?(\d+\.\d+\.\d+)`?", re.I)


def _strip_historical_release_sections(text: str, current_version: str) -> str:
    """Exclude historical `## What's New in vX.Y.Z` changelog sections for older versions from live drift checks."""
    out: List[str] = []
    skip_level: Optional[int] = None
    for line in text.splitlines():
        hm = _MD_HEADING_RE.match(line)
        if hm:
            lvl = len(hm.group(1))
            if skip_level is not None and lvl <= skip_level:
                skip_level = None
            vm = _HIST_SECTION_VER_RE.search(hm.group(2))
            if vm and vm.group(1) != current_version:
                skip_level = lvl
                continue
        if skip_level is None:
            out.append(line)
    return "\n".join(out)


def _extract_mcp_claims(text: str, *, include_docstring_pattern: bool = False) -> List[int]:
    found: List[int] = []
    patterns = list(_MCP_TOOL_PATTERNS) + ([_MCP_DOCSTRING_EXTRA_RE] if include_docstring_pattern else [])
    for pat in patterns:
        for m in pat.finditer(text):
            found.append(int(m.group(1)))
    return sorted(set(found))


def check_doc_drift(repo_root: Path) -> Dict[str, Any]:
    """Audit version manifests, core docs, SKILL.md, and `mcp_server.py` docstring against live code."""
    root = Path(repo_root).resolve()
    hb = generate_handbook(root)
    mcp_n = int(hb["counts"]["mcp_tools"])
    recipes_n = int(hb["counts"]["recipes"])
    nnharness_mod_n = int(hb["counts"].get("nnharness_modules") or hb["counts"]["modules"])
    issues: List[Dict[str, Any]] = []

    # 1. Version manifest consistency (`pyproject.toml`, `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`)
    pyproj = root / "pyproject.toml"
    if pyproj.is_file():
        m = re.search(r'^version\s*=\s*"([^"]+)"', pyproj.read_text(encoding="utf-8", errors="replace"), re.M)
        if not m or m.group(1) != VERSION:
            issues.append({
                "file": "pyproject.toml",
                "issue": f"version mismatch ({m.group(1) if m else None} != {VERSION})",
            })

    plugin_json = root / ".claude-plugin" / "plugin.json"
    if plugin_json.is_file():
        try:
            pdoc = json.loads(plugin_json.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            issues.append({"file": ".claude-plugin/plugin.json", "issue": f"unreadable JSON ({exc})"})
        else:
            pver = pdoc.get("version") if isinstance(pdoc, dict) else None
            if pver != VERSION:
                issues.append({
                    "file": ".claude-plugin/plugin.json",
                    "issue": f"version mismatch ({pver!r} != {VERSION!r})",
                })

    mkt_json = root / ".claude-plugin" / "marketplace.json"
    if mkt_json.is_file():
        try:
            mdoc = json.loads(mkt_json.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            issues.append({"file": ".claude-plugin/marketplace.json", "issue": f"unreadable JSON ({exc})"})
        else:
            if isinstance(mdoc, dict):
                raw_meta = mdoc.get("metadata")
                meta: Dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
                mver = meta.get("version")
                if mver is not None and mver != VERSION:
                    issues.append({
                        "file": ".claude-plugin/marketplace.json",
                        "issue": f"metadata.version mismatch ({mver!r} != {VERSION!r})",
                    })
                for idx, plug in enumerate(mdoc.get("plugins") or []):
                    if isinstance(plug, dict) and plug.get("version") != VERSION:
                        issues.append({
                            "file": ".claude-plugin/marketplace.json",
                            "issue": f"plugins[{idx}].version mismatch ({plug.get('version')!r} != {VERSION!r})",
                        })

    # 2. Markdown docs & SKILL.md (surgical checks: line-1 header version, MCP tool count, recipe count, module count)
    for doc_rel in _DOC_AUDIT_FILES:
        dp = root / doc_rel
        if not dp.is_file():
            continue
        txt = dp.read_text(encoding="utf-8", errors="replace")
        first_line = txt.splitlines()[0] if txt else ""
        hdr_vers = _HEADER_VERSION_RE.findall(first_line)
        stale_hdr = [v for v in hdr_vers if v != VERSION]
        if stale_hdr:
            issues.append({
                "file": doc_rel,
                "issue": f"title version stale (line 1 has {stale_hdr} vs v{VERSION})",
            })

        active_txt = _strip_historical_release_sections(txt, VERSION)
        mcp_claims = _extract_mcp_claims(active_txt)
        bad_mcp = [c for c in mcp_claims if c != mcp_n]
        if bad_mcp:
            issues.append({
                "file": doc_rel,
                "issue": f"MCP tool count drift: claims {bad_mcp}, live count is {mcp_n}",
            })

        recipe_claims = sorted(set(int(x) for x in _RECIPE_COUNT_RE.findall(active_txt)))
        bad_recipes = [c for c in recipe_claims if c != recipes_n]
        if bad_recipes:
            issues.append({
                "file": doc_rel,
                "issue": f"recipe pack count drift: claims {bad_recipes}, live count is {recipes_n}",
            })

        mod_claims = sorted(set(int(x) for x in _MODULE_COUNT_RE.findall(active_txt)))
        bad_mods = [c for c in mod_claims if c != nnharness_mod_n]
        if bad_mods:
            issues.append({
                "file": doc_rel,
                "issue": f"module count drift: claims {bad_mods}, live src/nnharness count is {nnharness_mod_n}",
            })

        if doc_rel == "README.md" and "--max-iters 5" in active_txt:
            issues.append({"file": "README.md", "issue": "uses deprecated --max-iters without note"})

    # 3. `src/nnharness/mcp_server.py` module docstring MCP tool count
    mcp_src = root / "src" / "nnharness" / "mcp_server.py"
    if mcp_src.is_file():
        msrc_txt = mcp_src.read_text(encoding="utf-8", errors="replace")
        doc_str = ""
        try:
            doc_str = ast.get_docstring(ast.parse(msrc_txt, filename=str(mcp_src))) or ""
        except SyntaxError:
            doc_str = "\n".join(msrc_txt.splitlines()[:30])
        doc_mcp_claims = _extract_mcp_claims(doc_str, include_docstring_pattern=True)
        bad_doc_mcp = [c for c in doc_mcp_claims if c != mcp_n]
        if bad_doc_mcp:
            issues.append({
                "file": "src/nnharness/mcp_server.py",
                "issue": f"module docstring MCP tool count drift: claims {bad_doc_mcp}, live count is {mcp_n}",
            })

    return {
        "ok": len(issues) == 0,
        "version": VERSION,
        "mcp_tools": mcp_n,
        "recipes": recipes_n,
        "nnharness_modules": nnharness_mod_n,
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
