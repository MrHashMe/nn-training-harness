"""Live AST Repo Self-Model for `nnharness.radar` (Python 3.8+, pure stdlib).

Scans `src/nnharness/**/*.py` (excluding `_kit_data`), `.claude/skills/nn-training/scripts/*.py`,
`.claude/hooks/nn_guard.py`, `recipes/**`, root & recipe `pyproject.toml` files (via `_deps`),
advisory databases (`advisories*.json`), and `version.VERIFIED_AGENTS` in < 2s to emit a fresh
`capabilities_manifest.json` powering Pharmacovigilance "Known-Label (SmPC) Suppression" and
verified local module mapping.
"""
from __future__ import annotations

import ast
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .._common import iso_now
from .._deps import normalize_pkg_name, parse_pyproject_file
from ..version import VERIFIED_AGENTS, VERSION

CAPABILITIES_SCHEMA = "nnharness.capabilities_manifest/v1"

_STOP_WORDS: Set[str] = {
    "the", "and", "for", "with", "from", "into", "that", "this", "use", "using",
    "add", "added", "set", "make", "change", "update", "try", "over", "under",
    "more", "less", "only", "when", "then", "than", "have", "has", "are", "was",
    "were", "been", "not", "all", "new", "run", "runs", "step", "code", "file",
    "files", "path", "paths", "data", "json", "dict", "list", "true", "false",
    "none", "return", "returns", "value", "values", "default", "check", "checks",
    "build", "load", "save", "read", "write", "parse", "main", "helper", "helpers",
    "pure", "stdlib", "python", "self", "args", "kwargs", "item", "items", "name",
    "names", "type", "types", "str", "int", "float", "bool", "any", "optional",
    "test", "tests", "root", "dir", "line", "lines", "text", "string", "object",
    "error", "errors", "result", "results", "output", "input", "state", "config",
}

_TOKEN_RE = re.compile(r"[a-z][a-z0-9_-]{2,}")
_CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")
_REACH_PRIORITY = {"core": 3, "recipe": 2, "dev": 1}


def _extract_keywords(text: str) -> Set[str]:
    """Extract normalized capability tokens from docstrings, identifiers, and READMEs."""
    if not text:
        return set()
    spaced = _CAMEL_SPLIT_RE.sub(r"\1 \2", str(text))
    raw_toks = _TOKEN_RE.findall(spaced.lower())
    out: Set[str] = set()
    for tok in raw_toks:
        clean = tok.strip("_-")
        if len(clean) < 3 or clean in _STOP_WORDS:
            continue
        out.add(clean)
        # Also split underscore/hyphen compounds so `e_value` / `safe_halving` match both forms
        if "_" in clean or "-" in clean:
            parts = [p for p in re.split(r"[_-]+", clean) if len(p) >= 3 and p not in _STOP_WORDS]
            out.update(parts)
            joined = "".join(re.split(r"[_-]+", clean))
            if len(joined) >= 4 and joined not in _STOP_WORDS:
                out.add(joined)
    return out


def _extract_phrases(text: str) -> Set[str]:
    """Extract domain-meaningful normalized 2-word phrases from docstrings/titles."""
    if not text:
        return set()
    spaced = _CAMEL_SPLIT_RE.sub(r"\1 \2", str(text)).lower()
    words = [w for w in re.findall(r"[a-z0-9]{2,}", spaced) if w not in _STOP_WORDS]
    phrases: Set[str] = set()
    for i in range(len(words) - 1):
        a, b = words[i], words[i + 1]
        if len(a) >= 3 and len(b) >= 3:
            phrases.add(f"{a} {b}")
    return phrases


def _scan_python_file(path: Path, rel_path: str) -> Dict[str, Any]:
    """Parse one Python file via `ast.parse` and extract docstring, public symbols, and keywords."""
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {
            "path": rel_path,
            "ok": False,
            "error": str(exc),
            "docstring": "",
            "classes": [],
            "functions": [],
            "keywords": [],
            "phrases": [],
            "loc": 0,
        }
    loc = sum(1 for ln in src.splitlines() if ln.strip() and not ln.strip().startswith("#"))
    try:
        tree = ast.parse(src, filename=rel_path)
    except SyntaxError as exc:
        return {
            "path": rel_path,
            "ok": False,
            "error": f"SyntaxError: {exc.msg}",
            "docstring": "",
            "classes": [],
            "functions": [],
            "keywords": sorted(_extract_keywords(path.stem)),
            "phrases": [],
            "loc": loc,
        }

    mod_doc = (ast.get_docstring(tree) or "").strip()
    classes: List[str] = []
    functions: List[str] = []
    doc_fragments: List[str] = [path.stem, mod_doc]

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            if not node.name.startswith("_"):
                classes.append(node.name)
                doc_fragments.append(node.name)
                cdoc = ast.get_docstring(node) or ""
                if cdoc:
                    doc_fragments.append(cdoc[:400])
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and not sub.name.startswith("_"):
                    doc_fragments.append(sub.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                functions.append(node.name)
                doc_fragments.append(node.name)
                fdoc = ast.get_docstring(node) or ""
                if fdoc:
                    doc_fragments.append(fdoc[:300])

    combined = "\n".join(frag for frag in doc_fragments if frag)
    kw = _extract_keywords(combined)
    phr = _extract_phrases(mod_doc + "\n" + " ".join(classes) + " " + " ".join(functions))
    return {
        "path": rel_path,
        "ok": True,
        "docstring": mod_doc.splitlines()[0][:240] if mod_doc else "",
        "classes": sorted(classes),
        "functions": sorted(functions),
        "keywords": sorted(kw),
        "phrases": sorted(phr)[:80],
        "loc": loc,
    }


def _classify_pyproject_reachability(dep_source: str, *, is_recipe: bool) -> str:
    """Classify dependency reachability scope as `core`, `recipe`, or `dev`."""
    low = str(dep_source or "").lower()
    if is_recipe:
        if "dev" in low or "test" in low or "lint" in low:
            return "dev"
        return "recipe"
    if "optional-dependencies.dev" in low or "dependency-groups.dev" in low or ".test" in low or ".lint" in low:
        return "dev"
    if "optional-dependencies." in low:
        return "recipe"
    return "core"


def _merge_dep_reachability(
    dest: Dict[str, Dict[str, Any]],
    pkg_name: str,
    info: Dict[str, Any],
    reachability: str,
    file_rel: str,
) -> None:
    norm = normalize_pkg_name(pkg_name)
    if not norm:
        return
    rec = dest.get(norm)
    if rec is None:
        dest[norm] = {
            "name": norm,
            "reachability": reachability,
            "sources": [file_rel],
            "specifiers": [list(sp) for sp in (info.get("specifiers") or [])],
            "version": info.get("version"),
            "extras": list(info.get("extras") or []),
        }
        return
    if _REACH_PRIORITY.get(reachability, 0) > _REACH_PRIORITY.get(rec["reachability"], 0):
        rec["reachability"] = reachability
    if file_rel not in rec["sources"]:
        rec["sources"].append(file_rel)
    for sp in info.get("specifiers") or []:
        sp_l = list(sp)
        if sp_l not in rec["specifiers"]:
            rec["specifiers"].append(sp_l)
    if rec.get("version") is None and info.get("version") is not None:
        rec["version"] = info.get("version")
    for ex in info.get("extras") or []:
        if ex not in rec["extras"]:
            rec["extras"].append(ex)


def _load_known_advisories(root: Path) -> Tuple[List[str], Dict[str, List[str]]]:
    """Read `src/nnharness/data/advisories.json` (and `advisories_2026_12.json`) for known IDs."""
    data_dir = root / "src" / "nnharness" / "data"
    candidates = [data_dir / "advisories.json", data_dir / "advisories_2026_12.json"]
    ids: Set[str] = set()
    by_pkg: Dict[str, Set[str]] = {}
    for p in candidates:
        if not p.is_file():
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        for section in ("cves", "retired"):
            for row in doc.get(section) or []:
                if not isinstance(row, dict):
                    continue
                rid = str(row.get("id") or "").strip()
                pkg = normalize_pkg_name(str(row.get("package") or ""))
                if rid:
                    ids.add(rid)
                    if pkg:
                        by_pkg.setdefault(pkg, set()).add(rid)
        for row in doc.get("license_rules") or []:
            if not isinstance(row, dict):
                continue
            rid = str(row.get("id") or "").strip()
            subj = normalize_pkg_name(str(row.get("subject") or ""))
            if rid:
                ids.add(rid)
                if subj:
                    by_pkg.setdefault(subj, set()).add(rid)
    return sorted(ids), {k: sorted(v) for k, v in sorted(by_pkg.items())}


def build_capabilities_manifest(
    root: Path,
    *,
    include_radar_self: bool = True,
) -> Dict[str, Any]:
    """Build live AST capability self-model for `nn-training-harness` in < 2s (pure stdlib).

    Scans:
    - `src/nnharness/**/*.py` (excluding `_kit_data`)
    - `.claude/skills/nn-training/scripts/*.py` (all orchestration scripts: expctl/nnloop/nnremote/runlog)
    - `.claude/hooks/nn_guard.py` (and other hook scripts under `.claude/hooks/`)
    - `recipes/**` (Python scripts, READMEs, task manifests, and `pyproject.toml` deps)
    - root `pyproject.toml` (via `_deps.parse_pyproject_file`)
    - `src/nnharness/data/advisories*.json` and `version.VERIFIED_AGENTS`
    """
    t0 = time.perf_counter()
    root_p = Path(root).resolve()

    modules: List[Dict[str, Any]] = []
    py_targets: List[Tuple[Path, str]] = []

    # 1. Core package: src/nnharness/**/*.py (excluding _kit_data)
    pkg_dir = root_p / "src" / "nnharness"
    if pkg_dir.is_dir():
        for p in sorted(pkg_dir.rglob("*.py")):
            if "_kit_data" in p.parts or "__pycache__" in p.parts:
                continue
            if not include_radar_self and "radar" in p.parts:
                continue
            rel = p.relative_to(root_p).as_posix()
            py_targets.append((p, rel))

    # 2. Orchestration scripts: .claude/skills/nn-training/scripts/*.py (13k+ LOC!)
    scripts_dir = root_p / ".claude" / "skills" / "nn-training" / "scripts"
    if scripts_dir.is_dir():
        for p in sorted(scripts_dir.glob("*.py")):
            rel = p.relative_to(root_p).as_posix()
            py_targets.append((p, rel))

    # 3. Security hooks: .claude/hooks/*.py (including nn_guard.py)
    hooks_dir = root_p / ".claude" / "hooks"
    if hooks_dir.is_dir():
        for p in sorted(hooks_dir.glob("*.py")):
            rel = p.relative_to(root_p).as_posix()
            py_targets.append((p, rel))

    # Scan all core/script/hook Python files
    all_keywords: Set[str] = set()
    all_phrases: Set[str] = set()
    module_index: Dict[str, List[str]] = {}
    total_symbols = 0

    for p, rel in py_targets:
        info = _scan_python_file(p, rel)
        modules.append(info)
        total_symbols += len(info["classes"]) + len(info["functions"])
        for kw in info["keywords"]:
            all_keywords.add(kw)
            lst = module_index.setdefault(kw, [])
            if rel not in lst and len(lst) < 12:
                lst.append(rel)
        all_phrases.update(info["phrases"])

    # 4. Root pyproject.toml dependencies
    dependencies: Dict[str, Dict[str, Any]] = {}
    root_pyproj = root_p / "pyproject.toml"
    project_license: Optional[str] = None
    if root_pyproj.is_file():
        deps_map, project_license = parse_pyproject_file(root_pyproj)
        for pkg_nm, dep_info in deps_map.items():
            reach = _classify_pyproject_reachability(str(dep_info.get("source") or ""), is_recipe=False)
            _merge_dep_reachability(dependencies, pkg_nm, dep_info, reach, "pyproject.toml")

    # 5. Recipes: recipes/* (Python scripts, READMEs, task.json, pyproject.toml)
    recipes: Dict[str, Dict[str, Any]] = {}
    recipes_dir = root_p / "recipes"
    if recipes_dir.is_dir():
        for rdir in sorted(recipes_dir.iterdir()):
            if not rdir.is_dir() or rdir.name.startswith((".", "_")):
                continue
            rname = rdir.name
            r_rel = rdir.relative_to(root_p).as_posix()
            r_kw: Set[str] = _extract_keywords(rname)
            r_phrases: Set[str] = set()
            r_files: List[str] = []
            r_deps: List[str] = []

            for sub in sorted(rdir.rglob("*")):
                if not sub.is_file() or "__pycache__" in sub.parts:
                    continue
                srel = sub.relative_to(root_p).as_posix()
                r_files.append(srel)
                if sub.suffix == ".py":
                    minfo = _scan_python_file(sub, srel)
                    modules.append(minfo)
                    total_symbols += len(minfo["classes"]) + len(minfo["functions"])
                    r_kw.update(minfo["keywords"])
                    r_phrases.update(minfo["phrases"])
                    for kw in minfo["keywords"]:
                        lst = module_index.setdefault(kw, [])
                        if srel not in lst and len(lst) < 12:
                            lst.append(srel)
                elif sub.name.lower() == "readme.md":
                    try:
                        rtxt = sub.read_text(encoding="utf-8", errors="replace")[:4000]
                        r_kw.update(_extract_keywords(rtxt))
                        r_phrases.update(_extract_phrases(rtxt))
                    except OSError:
                        pass
                elif sub.name == "pyproject.toml":
                    rdeps_map, _ = parse_pyproject_file(sub)
                    for pkg_nm, dep_info in rdeps_map.items():
                        norm = normalize_pkg_name(pkg_nm)
                        if norm and norm not in r_deps:
                            r_deps.append(norm)
                        reach = _classify_pyproject_reachability(str(dep_info.get("source") or ""), is_recipe=True)
                        _merge_dep_reachability(dependencies, pkg_nm, dep_info, reach, srel)

            all_keywords.update(r_kw)
            all_phrases.update(r_phrases)
            for kw in r_kw:
                lst = module_index.setdefault(kw, [])
                if r_rel not in lst and len(lst) < 12:
                    lst.append(r_rel)
            recipes[rname] = {
                "path": r_rel,
                "files": sorted(r_files),
                "dependencies": sorted(r_deps),
                "keywords": sorted(r_kw)[:120],
            }

    # 6. Advisories & VERIFIED_AGENTS
    known_advisories, advisories_by_pkg = _load_known_advisories(root_p)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return {
        "schema": CAPABILITIES_SCHEMA,
        "generated_at": iso_now(),
        "harness_version": VERSION,
        "project_license": project_license or "MIT",
        "root": root_p.name,
        "verified_agents": dict(VERIFIED_AGENTS),
        "modules": modules,
        "recipes": recipes,
        "dependencies": {k: dependencies[k] for k in sorted(dependencies.keys())},
        "known_advisories": known_advisories,
        "advisories_by_package": advisories_by_pkg,
        "capability_keywords": sorted(all_keywords),
        "capability_phrases": sorted(all_phrases),
        "module_index": {k: module_index[k] for k in sorted(module_index.keys())},
        "stats": {
            "files_scanned": len(modules),
            "symbols_extracted": total_symbols,
            "recipes_count": len(recipes),
            "dependencies_count": len(dependencies),
            "known_advisories_count": len(known_advisories),
            "keywords_count": len(all_keywords),
            "elapsed_ms": elapsed_ms,
        },
    }


def map_text_to_local_modules(
    text: str,
    manifest: Dict[str, Any],
    *,
    limit: int = 5,
) -> List[str]:
    """Map an upstream item's text onto verified local module/recipe paths from `manifest`."""
    idx = manifest.get("module_index") if isinstance(manifest, dict) else None
    if not isinstance(idx, dict):
        return []
    toks = _extract_keywords(text)
    if not toks:
        return []
    scores: Dict[str, float] = {}
    for tok in toks:
        paths = idx.get(tok)
        if not isinstance(paths, list) or not paths:
            continue
        # Inverse document frequency weighting so specific capability terms outrank generic ones
        weight = 1.0 / float(len(paths))
        for p in paths:
            scores[p] = scores.get(p, 0.0) + weight
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    return [p for p, _ in ranked[: max(1, int(limit))]]


def dependency_reachability(
    package: str,
    manifest: Dict[str, Any],
    *,
    watchlist_packages: Optional[Sequence[str]] = None,
) -> str:
    """Return dependency reachability (`core`, `recipe`, `dev`, `watchlist`, or `untracked`)."""
    norm = normalize_pkg_name(package)
    if not norm:
        return "untracked"
    deps = manifest.get("dependencies") if isinstance(manifest, dict) else None
    if isinstance(deps, dict) and norm in deps:
        return str(deps[norm].get("reachability") or "core")
    if watchlist_packages:
        wl_norm = {normalize_pkg_name(p) for p in watchlist_packages}
        if norm in wl_norm:
            return "watchlist"
    return "untracked"
