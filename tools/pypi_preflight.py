#!/usr/bin/env python3
"""Automated PyPI release preflight validator for `nn-training-harness` (Python 3.8+, pure stdlib).

Validates local packaging, version parity across all release metadata files, wheel/sdist
structure (PEP 427 RECORD digests, METADATA, entry_points.txt, bundled `_kit_data`), GitHub
Release workflow OIDC Trusted Publishing configuration, and optional live GitHub Actions
`ENABLE_PYPI_PUBLISH` repository variable readiness.

Usage:
    python tools/pypi_preflight.py --json
    python tools/pypi_preflight.py --build --json
    python tools/pypi_preflight.py --dist-dir dist --check-github --json
"""
from __future__ import annotations

import argparse
import ast
import base64
import configparser
import csv
import email.parser
import hashlib
import importlib
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCHEMA_PYPI_PREFLIGHT = "nnharness.pypi_preflight/v1"

REQUIRED_CONSOLE_SCRIPTS: Tuple[str, ...] = (
    "nn",
    "nnharness",
    "expctl",
    "nnloop",
    "nnremote",
)

REQUIRED_KIT_DATA_FILES: Tuple[str, ...] = (
    "nnharness/_kit_data/install.py",
    "nnharness/_kit_data/.claude/nn-training.json",
    "nnharness/_kit_data/.claude/skills/nn-training/scripts/expctl.py",
    "nnharness/_kit_data/.claude/hooks/nn_guard.py",
)

_SECTION_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
_KV_RE = re.compile(r'^\s*([A-Za-z0-9_.-]+)\s*=\s*(.+?)\s*$')


def _strip_toml_comment(val: str) -> str:
    in_sq = False
    in_dq = False
    esc = False
    out: List[str] = []
    for ch in val:
        if esc:
            out.append(ch)
            esc = False
            continue
        if ch == "\\" and in_dq:
            out.append(ch)
            esc = True
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
        elif ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == "#" and not in_sq and not in_dq:
            break
        out.append(ch)
    return "".join(out).strip()


def _parse_toml_value(raw: str) -> Any:
    s = _strip_toml_comment(raw)
    if not s:
        return ""
    if s in ("true", "false"):
        return s == "true"
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        try:
            return ast.literal_eval(s)
        except (ValueError, SyntaxError):
            return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        try:
            return ast.literal_eval(s)
        except (ValueError, SyntaxError):
            inner = s[1:-1].strip()
            if not inner:
                return []
            return [x.strip().strip("\"'") for x in inner.split(",") if x.strip()]
    if s.startswith("{") and s.endswith("}"):
        # Minimal inline table parser for e.g. {text = "MIT"} or {file = "LICENSE"}
        tbl: Dict[str, Any] = {}
        for part in s[1:-1].split(","):
            if "=" in part:
                k, v = part.split("=", 1)
                tbl[k.strip().strip("\"'")] = _parse_toml_value(v)
        return tbl
    return s


def _parse_toml_fallback(text: str) -> Dict[str, Any]:
    """Pure Python 3.8+ fallback TOML parser supporting sections, strings, inline arrays & multi-line arrays."""
    root_doc: Dict[str, Any] = {}
    cur_section: Dict[str, Any] = root_doc
    lines = text.splitlines()
    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        stripped = ln.strip()
        i += 1
        if not stripped or stripped.startswith("#"):
            continue
        msec = _SECTION_RE.match(ln)
        if msec:
            parts = [p.strip().strip("\"'") for p in msec.group(1).split(".") if p.strip()]
            cur = root_doc
            for p in parts:
                nxt = cur.get(p)
                if not isinstance(nxt, dict):
                    nxt = {}
                    cur[p] = nxt
                cur = nxt
            cur_section = cur
            continue
        mkv = _KV_RE.match(ln)
        if not mkv:
            continue
        key = mkv.group(1).strip()
        val_raw = _strip_toml_comment(mkv.group(2))
        if val_raw.startswith("[") and not val_raw.endswith("]"):
            buf = [val_raw]
            while i < n:
                chunk = _strip_toml_comment(lines[i])
                i += 1
                if chunk:
                    buf.append(chunk)
                if chunk.endswith("]"):
                    break
            val_raw = " ".join(buf)
        cur_section[key] = _parse_toml_value(val_raw)
    return root_doc


def load_pyproject(path: Path) -> Dict[str, Any]:
    """Parse `pyproject.toml` using stdlib `tomllib` (3.11+) or the pure-Python 3.8 fallback."""
    raw_bytes = path.read_bytes()
    try:
        tomllib_mod = importlib.import_module("tomllib")
        parsed = tomllib_mod.loads(raw_bytes.decode("utf-8"))
        if isinstance(parsed, dict):
            return parsed
    except ImportError:
        pass
    return _parse_toml_fallback(raw_bytes.decode("utf-8", errors="replace"))


def _extract_version_py(path: Path) -> Optional[str]:
    if not path.is_file():
        return None
    m = re.search(r'(?m)^VERSION\s*=\s*["\']([^"\']+)["\']', path.read_text(encoding="utf-8", errors="replace"))
    return m.group(1).strip() if m else None


def _extract_expctl_version(path: Path) -> Optional[str]:
    if not path.is_file():
        return None
    m = re.search(
        r'(?m)^\s*HARNESS_VERSION\s*=\s*["\']([^"\']+)["\']',
        path.read_text(encoding="utf-8", errors="replace"),
    )
    return m.group(1).strip() if m else None


def _extract_export_lineage_version(path: Path) -> Optional[str]:
    if not path.is_file():
        return None
    m = re.search(
        r'(?m)^\s*_VERSION\s*=\s*["\']([^"\']+)["\']',
        path.read_text(encoding="utf-8", errors="replace"),
    )
    return m.group(1).strip() if m else None


def check_version_parity(root: Path, pyproject: Dict[str, Any]) -> Dict[str, Any]:
    """Verify exact version parity across all 6 canonical harness metadata/fallback files."""
    version_py = _extract_version_py(root / "src" / "nnharness" / "version.py")
    _proj_raw = pyproject.get("project")
    proj: Dict[str, Any] = _proj_raw if isinstance(_proj_raw, dict) else {}
    pyproj_ver = str(proj.get("version") or "").strip() or None

    plugin_ver: Optional[str] = None
    plugin_p = root / ".claude-plugin" / "plugin.json"
    if plugin_p.is_file():
        try:
            pj = json.loads(plugin_p.read_text(encoding="utf-8"))
            if isinstance(pj, dict) and pj.get("version"):
                plugin_ver = str(pj["version"]).strip()
        except (OSError, ValueError):
            plugin_ver = None

    market_meta_ver: Optional[str] = None
    market_plugin_vers: List[Optional[str]] = []
    market_p = root / ".claude-plugin" / "marketplace.json"
    if market_p.is_file():
        try:
            mj = json.loads(market_p.read_text(encoding="utf-8"))
            if isinstance(mj, dict):
                meta = mj.get("metadata")
                if isinstance(meta, dict) and meta.get("version"):
                    market_meta_ver = str(meta["version"]).strip()
                plugs = mj.get("plugins")
                if isinstance(plugs, list):
                    for item in plugs:
                        if isinstance(item, dict):
                            market_plugin_vers.append(str(item.get("version") or "").strip() or None)
        except (OSError, ValueError):
            market_meta_ver = None

    expctl_ver = _extract_expctl_version(root / ".claude" / "skills" / "nn-training" / "scripts" / "expctl.py")
    lineage_ver = _extract_export_lineage_version(root / "tools" / "export_lineage.py")

    versions: Dict[str, Any] = {
        "src/nnharness/version.py": version_py,
        "pyproject.toml": pyproj_ver,
        ".claude-plugin/plugin.json": plugin_ver,
        ".claude-plugin/marketplace.json#metadata.version": market_meta_ver,
        ".claude-plugin/marketplace.json#plugins[*].version": market_plugin_vers,
        ".claude/skills/nn-training/scripts/expctl.py": expctl_ver,
        "tools/export_lineage.py": lineage_ver,
    }

    errors: List[str] = []
    if not version_py:
        errors.append("Missing or unparseable VERSION in src/nnharness/version.py")
    else:
        for label, found in (
            ("pyproject.toml", pyproj_ver),
            (".claude-plugin/plugin.json", plugin_ver),
            (".claude-plugin/marketplace.json#metadata.version", market_meta_ver),
            (".claude/skills/nn-training/scripts/expctl.py", expctl_ver),
            ("tools/export_lineage.py", lineage_ver),
        ):
            if found != version_py:
                errors.append(f"Version mismatch in {label}: found {found!r}, expected {version_py!r}")
        if not market_plugin_vers:
            errors.append("No plugin entries found in .claude-plugin/marketplace.json")
        else:
            for idx, pv in enumerate(market_plugin_vers):
                if pv != version_py:
                    errors.append(
                        f"Version mismatch in .claude-plugin/marketplace.json#plugins[{idx}].version: "
                        f"found {pv!r}, expected {version_py!r}"
                    )

    return {
        "ok": len(errors) == 0,
        "version": version_py,
        "versions": versions,
        "errors": errors,
    }


def check_pyproject_invariants(root: Path, pyproject: Dict[str, Any]) -> Dict[str, Any]:
    """Validate zero-dep, Python >=3.8, MIT license, non-empty README.md, and required console scripts."""
    _proj_raw = pyproject.get("project")
    proj: Dict[str, Any] = _proj_raw if isinstance(_proj_raw, dict) else {}
    errors: List[str] = []

    name = str(proj.get("name") or "").strip()
    if not name:
        errors.append("pyproject.toml missing [project].name")

    deps = proj.get("dependencies")
    if deps != []:
        errors.append(f"pyproject.toml [project].dependencies must be empty ([]), got {deps!r}")

    req_py = str(proj.get("requires-python") or "").strip()
    if req_py != ">=3.8":
        errors.append(f"pyproject.toml [project].requires-python must be '>=3.8', got {req_py!r}")

    lic = proj.get("license")
    lic_ok = (
        (isinstance(lic, str) and lic.strip().upper() == "MIT")
        or (isinstance(lic, dict) and str(lic.get("text") or "").strip().upper() == "MIT")
    )
    if not lic_ok:
        errors.append(f"pyproject.toml [project].license must be 'MIT', got {lic!r}")

    readme_rel = proj.get("readme")
    if isinstance(readme_rel, dict):
        readme_rel = readme_rel.get("file")
    readme_p = root / str(readme_rel or "README.md")
    readme_bytes = readme_p.stat().st_size if readme_p.is_file() else 0
    if not readme_p.is_file() or readme_bytes == 0:
        errors.append(f"README file missing or empty: {readme_p}")

    license_p = root / "LICENSE"
    if not license_p.is_file() or license_p.stat().st_size == 0:
        errors.append(f"LICENSE file missing or empty: {license_p}")

    _scripts_raw = proj.get("scripts")
    scripts: Dict[str, Any] = _scripts_raw if isinstance(_scripts_raw, dict) else {}
    missing_scripts = [s for s in REQUIRED_CONSOLE_SCRIPTS if not str(scripts.get(s) or "").strip()]
    if missing_scripts:
        errors.append(f"Missing required [project.scripts] console entry points: {', '.join(missing_scripts)}")

    return {
        "ok": len(errors) == 0,
        "name": name,
        "dependencies": deps if isinstance(deps, list) else [],
        "requires_python": req_py,
        "license": lic,
        "readme_bytes": readme_bytes,
        "console_scripts": sorted(str(k) for k in scripts.keys()),
        "missing_scripts": missing_scripts,
        "errors": errors,
    }


def check_release_workflow(root: Path) -> Dict[str, Any]:
    """Verify `.github/workflows/release.yml` Trusted Publishing OIDC + gate invariants."""
    wf_p = root / ".github" / "workflows" / "release.yml"
    errors: List[str] = []
    checks: Dict[str, bool] = {
        "file_exists": wf_p.is_file(),
        "has_pypi_publish_action": False,
        "has_id_token_write": False,
        "has_enable_pypi_publish_guard": False,
        "has_pep740_attestations": False,
    }
    if not wf_p.is_file():
        errors.append(f"Missing release workflow: {wf_p}")
    else:
        txt = wf_p.read_text(encoding="utf-8", errors="replace")
        checks["has_pypi_publish_action"] = "pypa/gh-action-pypi-publish" in txt
        checks["has_id_token_write"] = bool(re.search(r"(?m)^\s*id-token\s*:\s*write\b", txt))
        checks["has_enable_pypi_publish_guard"] = "ENABLE_PYPI_PUBLISH" in txt
        checks["has_pep740_attestations"] = bool(re.search(r"(?m)^\s*attestations\s*:\s*true\b", txt))
        if not checks["has_pypi_publish_action"]:
            errors.append(".github/workflows/release.yml missing pypa/gh-action-pypi-publish action")
        if not checks["has_id_token_write"]:
            errors.append(".github/workflows/release.yml missing 'id-token: write' OIDC permission")
        if not checks["has_enable_pypi_publish_guard"]:
            errors.append(".github/workflows/release.yml missing ENABLE_PYPI_PUBLISH gate")

    return {
        "ok": len(errors) == 0,
        "path": str(wf_p),
        "checks": checks,
        "errors": errors,
    }


def _safe_zip_member(name: str) -> bool:
    if not name or name.startswith(("/", "\\")) or "\x00" in name:
        return False
    if len(name) >= 2 and name[1] == ":" and name[0].isalpha():
        return False
    parts = name.replace("\\", "/").split("/")
    return ".." not in parts


def inspect_wheel(
    wheel_path: Path,
    *,
    expected_name: str,
    expected_version: Optional[str],
) -> Dict[str, Any]:
    """Inspect a built `.whl` archive purely with stdlib zipfile/email/configparser/csv/hashlib."""
    errors: List[str] = []
    info: Dict[str, Any] = {
        "path": str(wheel_path),
        "ok": False,
        "metadata": {},
        "runtime_requires_dist": [],
        "optional_requires_dist": [],
        "console_scripts": [],
        "record_entries": 0,
        "record_verified": 0,
        "kit_data_files": 0,
        "missing_kit_data": [],
        "errors": errors,
    }

    if not wheel_path.is_file():
        errors.append(f"Wheel file not found: {wheel_path}")
        return info

    try:
        with zipfile.ZipFile(wheel_path, "r") as zf:
            names = zf.namelist()
            unsafe = [n for n in names if not _safe_zip_member(n)]
            if unsafe:
                errors.append(f"Unsafe zip member paths in wheel: {unsafe[:5]}")
                return info

            name_set = set(names)
            meta_files = [n for n in names if re.match(r"^[^/]+\.dist-info/METADATA$", n)]
            ep_files = [n for n in names if re.match(r"^[^/]+\.dist-info/entry_points\.txt$", n)]
            rec_files = [n for n in names if re.match(r"^[^/]+\.dist-info/RECORD$", n)]

            if len(meta_files) != 1:
                errors.append(f"Expected 1 *.dist-info/METADATA in wheel, found {meta_files}")
            else:
                meta_txt = zf.read(meta_files[0]).decode("utf-8", errors="replace")
                msg = email.parser.Parser().parsestr(meta_txt)
                meta_ver = (msg.get("Metadata-Version") or "").strip()
                pkg_name = (msg.get("Name") or "").strip()
                pkg_ver = (msg.get("Version") or "").strip()
                req_py = (msg.get("Requires-Python") or "").strip()
                body = (msg.get_payload() or "")
                body_str = body if isinstance(body, str) else ""
                req_dists = [str(v).strip() for v in (msg.get_all("Requires-Dist") or [])]
                runtime_reqs = [r for r in req_dists if not re.search(r";\s*extra\s*==", r)]
                opt_reqs = [r for r in req_dists if re.search(r";\s*extra\s*==", r)]

                info["metadata"] = {
                    "metadata_version": meta_ver,
                    "name": pkg_name,
                    "version": pkg_ver,
                    "requires_python": req_py,
                    "description_chars": len(body_str.strip()),
                }
                info["runtime_requires_dist"] = runtime_reqs
                info["optional_requires_dist"] = opt_reqs

                if not meta_ver:
                    errors.append("Wheel METADATA missing Metadata-Version")
                if expected_name and pkg_name.lower() != expected_name.lower():
                    errors.append(f"Wheel METADATA Name {pkg_name!r} != {expected_name!r}")
                if expected_version and pkg_ver != expected_version:
                    errors.append(f"Wheel METADATA Version {pkg_ver!r} != {expected_version!r}")
                if req_py != ">=3.8":
                    errors.append(f"Wheel METADATA Requires-Python {req_py!r} != '>=3.8'")
                if runtime_reqs:
                    errors.append(f"Wheel METADATA must have zero runtime Requires-Dist, found: {runtime_reqs}")
                if not body_str.strip():
                    errors.append("Wheel METADATA has an empty description body (README not embedded)")

            if len(ep_files) != 1:
                errors.append(f"Expected 1 *.dist-info/entry_points.txt in wheel, found {ep_files}")
            else:
                ep_txt = zf.read(ep_files[0]).decode("utf-8", errors="replace")
                cp = configparser.ConfigParser()
                cp.read_string(ep_txt)
                cs = sorted(cp.options("console_scripts")) if cp.has_section("console_scripts") else []
                info["console_scripts"] = cs
                missing_ep = [s for s in REQUIRED_CONSOLE_SCRIPTS if s not in cs]
                if missing_ep:
                    errors.append(f"Wheel entry_points.txt missing console_scripts: {', '.join(missing_ep)}")

            if len(rec_files) != 1:
                errors.append(f"Expected 1 *.dist-info/RECORD in wheel, found {rec_files}")
            else:
                rec_file = rec_files[0]
                rec_txt = zf.read(rec_file).decode("utf-8", errors="replace")
                reader = csv.reader(io.StringIO(rec_txt))
                entries = 0
                verified = 0
                for row in reader:
                    if not row or not row[0].strip():
                        continue
                    entries += 1
                    member = row[0]
                    digest_col = row[1] if len(row) > 1 else ""
                    size_col = row[2] if len(row) > 2 else ""
                    if member not in name_set:
                        errors.append(f"RECORD references missing wheel member: {member}")
                        continue
                    if member == rec_file:
                        verified += 1
                        continue
                    raw_member = zf.read(member)
                    if size_col:
                        try:
                            if int(size_col) != len(raw_member):
                                errors.append(
                                    f"RECORD size mismatch for {member}: expected {size_col}, got {len(raw_member)}"
                                )
                                continue
                        except ValueError:
                            errors.append(f"RECORD invalid size for {member}: {size_col!r}")
                            continue
                    if digest_col.startswith("sha256="):
                        expected_b64 = digest_col[len("sha256="):]
                        actual_b64 = base64.urlsafe_b64encode(hashlib.sha256(raw_member).digest()).decode("ascii").rstrip("=")
                        if actual_b64 != expected_b64:
                            errors.append(f"RECORD sha256 mismatch for {member}")
                            continue
                    verified += 1
                info["record_entries"] = entries
                info["record_verified"] = verified
                if entries == 0:
                    errors.append("Wheel RECORD file is empty")

            kit_files = [n for n in names if n.startswith("nnharness/_kit_data/") and not n.endswith("/")]
            info["kit_data_files"] = len(kit_files)
            missing_kit = [req for req in REQUIRED_KIT_DATA_FILES if req not in name_set]
            info["missing_kit_data"] = missing_kit
            if not kit_files:
                errors.append("Wheel contains zero nnharness/_kit_data/ files")
            elif missing_kit:
                errors.append(f"Wheel missing required _kit_data files: {', '.join(missing_kit)}")
    except (OSError, zipfile.BadZipFile, configparser.Error) as exc:
        errors.append(f"Could not inspect wheel {wheel_path}: {exc}")

    info["ok"] = len(errors) == 0
    return info


def inspect_sdist(sdist_path: Path) -> Dict[str, Any]:
    """Inspect a built `.tar.gz` sdist archive using stdlib tarfile."""
    errors: List[str] = []
    has_pkg_info = False
    has_pyproject = False
    has_readme = False
    member_count = 0
    try:
        with tarfile.open(sdist_path, "r:gz") as tf:
            for m in tf.getmembers():
                member_count += 1
                parts = m.name.replace("\\", "/").split("/")
                if len(parts) == 2:
                    if parts[1] == "PKG-INFO":
                        has_pkg_info = True
                    elif parts[1] == "pyproject.toml":
                        has_pyproject = True
                    elif parts[1] == "README.md":
                        has_readme = True
    except (OSError, tarfile.TarError) as exc:
        errors.append(f"Could not inspect sdist {sdist_path}: {exc}")
    else:
        if not has_pkg_info:
            errors.append("sdist missing top-level PKG-INFO")
        if not has_pyproject:
            errors.append("sdist missing top-level pyproject.toml")
        if not has_readme:
            errors.append("sdist missing top-level README.md")
    return {
        "path": str(sdist_path),
        "ok": len(errors) == 0,
        "members": member_count,
        "has_pkg_info": has_pkg_info,
        "has_pyproject": has_pyproject,
        "has_readme": has_readme,
        "errors": errors,
    }


def inspect_dist_dir(
    dist_dir: Path,
    *,
    expected_name: str,
    expected_version: Optional[str],
) -> Dict[str, Any]:
    """Inspect built wheels and optional sdists inside `dist_dir`."""
    d = Path(dist_dir)
    if not d.is_dir():
        return {
            "ok": False,
            "dist_dir": str(d),
            "wheels": [],
            "sdists": [],
            "errors": [f"dist_dir not found: {d}"],
        }
    wheels = sorted(d.glob("*.whl"))
    sdists = sorted(d.glob("*.tar.gz"))
    errors: List[str] = []
    wheel_reports: List[Dict[str, Any]] = []
    sdist_reports: List[Dict[str, Any]] = []
    if not wheels:
        errors.append(f"No .whl files found in {d}")
    for wp in wheels:
        wr = inspect_wheel(wp, expected_name=expected_name, expected_version=expected_version)
        wheel_reports.append(wr)
        if not wr["ok"]:
            errors.extend(wr["errors"])
    for sp in sdists:
        sr = inspect_sdist(sp)
        sdist_reports.append(sr)
        if not sr["ok"]:
            errors.extend(sr["errors"])
    return {
        "ok": len(errors) == 0,
        "dist_dir": str(d),
        "wheels": wheel_reports,
        "sdists": sdist_reports,
        "errors": errors,
    }


def build_temp_dist(root: Path, out_dir: Path) -> Dict[str, Any]:
    """Build a temporary wheel (via `pip wheel --no-deps --no-build-isolation`) and best-effort sdist."""
    errors: List[str] = []
    wheel_cmd = [
        sys.executable,
        "-m",
        "pip",
        "wheel",
        "--no-deps",
        "--no-build-isolation",
        "--wheel-dir",
        str(out_dir),
        str(root),
    ]
    try:
        proc = subprocess.run(
            wheel_cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if proc.returncode != 0:
            errors.append(
                f"pip wheel failed (rc={proc.returncode}): "
                f"{(proc.stderr or proc.stdout or '').strip()[-600:]}"
            )
    except (OSError, subprocess.SubprocessError) as exc:
        errors.append(f"pip wheel invocation failed: {exc}")

    sdist_built = False
    sdist_note = "python -m build not installed (wheel-only build)"
    if not errors:
        try:
            importlib.import_module("build")
            sdist_proc = subprocess.run(
                [sys.executable, "-m", "build", "--sdist", "--no-isolation", "--outdir", str(out_dir), str(root)],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            if sdist_proc.returncode == 0:
                sdist_built = True
                sdist_note = "sdist built via python -m build --sdist --no-isolation"
            else:
                sdist_note = f"sdist build skipped/failed (rc={sdist_proc.returncode})"
        except ImportError:
            pass
        except (OSError, subprocess.SubprocessError) as exc:
            sdist_note = f"sdist build error: {exc}"

    return {
        "ok": len(errors) == 0,
        "sdist_built": sdist_built,
        "sdist_note": sdist_note,
        "errors": errors,
    }


def check_github_publish_variable(root: Path) -> Dict[str, Any]:
    """Best-effort check via `gh variable list` for `ENABLE_PYPI_PUBLISH=true`."""
    try:
        proc = subprocess.run(
            ["gh", "variable", "list", "--json", "name,value"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            rows = json.loads(proc.stdout)
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and str(row.get("name") or "") == "ENABLE_PYPI_PUBLISH":
                        val = str(row.get("value") or "").strip()
                        enabled = val.lower() == "true"
                        return {
                            "checked": True,
                            "gh_available": True,
                            "variable_present": True,
                            "value": val,
                            "publish_enabled": enabled,
                            "advisory": None if enabled else (
                                f"GitHub variable ENABLE_PYPI_PUBLISH is {val!r} (must be 'true' to publish to PyPI)"
                            ),
                        }
                return {
                    "checked": True,
                    "gh_available": True,
                    "variable_present": False,
                    "value": None,
                    "publish_enabled": False,
                    "advisory": "GitHub variable ENABLE_PYPI_PUBLISH is not configured yet",
                }
        # Fallback for older gh CLI without --json support on `variable list`
        proc2 = subprocess.run(
            ["gh", "variable", "list"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc2.returncode == 0:
            for ln in (proc2.stdout or "").splitlines():
                parts = ln.split()
                if len(parts) >= 2 and parts[0] == "ENABLE_PYPI_PUBLISH":
                    val = parts[1].strip()
                    enabled = val.lower() == "true"
                    return {
                        "checked": True,
                        "gh_available": True,
                        "variable_present": True,
                        "value": val,
                        "publish_enabled": enabled,
                        "advisory": None if enabled else (
                            f"GitHub variable ENABLE_PYPI_PUBLISH is {val!r} (must be 'true' to publish to PyPI)"
                        ),
                    }
            return {
                "checked": True,
                "gh_available": True,
                "variable_present": False,
                "value": None,
                "publish_enabled": False,
                "advisory": "GitHub variable ENABLE_PYPI_PUBLISH is not configured yet",
            }
        err_out = (proc.stderr or proc2.stderr or "gh variable list returned non-zero").strip()
        return {
            "checked": False,
            "gh_available": True,
            "variable_present": False,
            "value": None,
            "publish_enabled": False,
            "advisory": f"Could not query GitHub variables via gh CLI: {err_out}",
        }
    except FileNotFoundError:
        return {
            "checked": False,
            "gh_available": False,
            "variable_present": False,
            "value": None,
            "publish_enabled": False,
            "advisory": "gh CLI not installed; cannot inspect ENABLE_PYPI_PUBLISH remotely",
        }
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {
            "checked": False,
            "gh_available": False,
            "variable_present": False,
            "value": None,
            "publish_enabled": False,
            "advisory": f"GitHub variable check skipped: {exc}",
        }


def trusted_publisher_checklist(version: Optional[str]) -> List[str]:
    ver_tag = f"v{version}" if version else "vX.Y.Z"
    return [
        (
            "Step 1 (PyPI Trusted Publisher): On https://pypi.org -> Account Settings -> Publishing -> "
            "Add a new pending publisher (or Project Settings -> Publishing for 'nnharness') with "
            "Owner='MrHashMe', Repository='nn-training-harness', Workflow='release.yml', Environment='pypi'."
        ),
        (
            "Step 2 (Enable GitHub Actions Publish Gate): Set repository variable ENABLE_PYPI_PUBLISH=true "
            "(Settings -> Secrets and variables -> Actions -> Variables, or "
            "`gh variable set ENABLE_PYPI_PUBLISH --body true`), then push release tag "
            f"`git tag {ver_tag} && git push origin {ver_tag}`."
        ),
    ]


def run_preflight(
    root: Path,
    *,
    dist_dir: Optional[Path] = None,
    build: bool = False,
    check_github: bool = False,
    require_publish_enabled: bool = False,
) -> Dict[str, Any]:
    """Execute all local PyPI release preflight checks and optional dist/GitHub checks."""
    root_p = Path(root).resolve()
    pyproj_p = root_p / "pyproject.toml"
    local_errors: List[str] = []

    if not pyproj_p.is_file():
        return {
            "schema": SCHEMA_PYPI_PREFLIGHT,
            "ok": False,
            "local_ok": False,
            "publish_ready": False,
            "root": str(root_p),
            "errors": [f"pyproject.toml not found at {pyproj_p}"],
            "trusted_publisher_checklist": trusted_publisher_checklist(None),
        }

    pyproject = load_pyproject(pyproj_p)
    ver_res = check_version_parity(root_p, pyproject)
    proj_res = check_pyproject_invariants(root_p, pyproject)
    wf_res = check_release_workflow(root_p)

    for sub in (ver_res, proj_res, wf_res):
        if not sub["ok"]:
            local_errors.extend(sub["errors"])

    dist_res: Optional[Dict[str, Any]] = None
    build_res: Optional[Dict[str, Any]] = None
    if dist_dir is not None:
        dist_p = Path(dist_dir)
        if not dist_p.is_absolute():
            dist_p = (root_p / dist_p).resolve()
        dist_res = inspect_dist_dir(
            dist_p,
            expected_name=str(proj_res.get("name") or "nnharness"),
            expected_version=ver_res.get("version"),
        )
        if not dist_res["ok"]:
            local_errors.extend(dist_res["errors"])
    elif build:
        with tempfile.TemporaryDirectory(prefix="nn-pypi-preflight-") as td:
            tmp_dist = Path(td)
            build_res = build_temp_dist(root_p, tmp_dist)
            if not build_res["ok"]:
                local_errors.extend(build_res["errors"])
            else:
                dist_res = inspect_dist_dir(
                    tmp_dist,
                    expected_name=str(proj_res.get("name") or "nnharness"),
                    expected_version=ver_res.get("version"),
                )
                if not dist_res["ok"]:
                    local_errors.extend(dist_res["errors"])

    local_ok = len(local_errors) == 0

    gh_res: Optional[Dict[str, Any]] = None
    publish_ready = False
    if check_github or require_publish_enabled:
        gh_res = check_github_publish_variable(root_p)
        publish_ready = bool(local_ok and gh_res.get("publish_enabled"))

    errors = list(local_errors)
    if require_publish_enabled and not publish_ready:
        adv = (gh_res or {}).get("advisory") or "ENABLE_PYPI_PUBLISH is not enabled"
        errors.append(f"PyPI publish gate not ready (--require-publish-enabled): {adv}")

    ok = local_ok and (publish_ready if require_publish_enabled else True)

    return {
        "schema": SCHEMA_PYPI_PREFLIGHT,
        "ok": ok,
        "local_ok": local_ok,
        "publish_ready": publish_ready,
        "root": str(root_p),
        "version": ver_res.get("version"),
        "version_parity": ver_res,
        "pyproject_invariants": proj_res,
        "release_workflow": wf_res,
        "build": build_res,
        "dist": dist_res,
        "github": gh_res,
        "errors": errors,
        "trusted_publisher_checklist": trusted_publisher_checklist(ver_res.get("version")),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="pypi_preflight.py",
        description="Validate PyPI packaging invariants, version parity, built wheels, and Trusted Publishing setup.",
    )
    ap.add_argument("--root", default=".", help="Repository root directory (default: .)")
    ap.add_argument("--dist-dir", default=None, help="Existing dist/ directory containing built .whl/.tar.gz files")
    ap.add_argument("--build", action="store_true", help="Build a temporary wheel (+ best-effort sdist) and inspect it")
    ap.add_argument("--check-github", action="store_true", help="Check GitHub Actions variable ENABLE_PYPI_PUBLISH via gh CLI")
    ap.add_argument(
        "--require-publish-enabled",
        action="store_true",
        help="Fail (exit 1) unless ENABLE_PYPI_PUBLISH=true is confirmed on GitHub",
    )
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    a = ap.parse_args(list(argv) if argv is not None else None)

    res = run_preflight(
        Path(a.root),
        dist_dir=Path(a.dist_dir) if a.dist_dir else None,
        build=bool(a.build),
        check_github=bool(a.check_github),
        require_publish_enabled=bool(a.require_publish_enabled),
    )

    if a.json:
        print(json.dumps(res, indent=2))
    else:
        status_str = "PASS" if res["ok"] else "FAIL"
        print(
            f"pypi_preflight [{status_str}]: version={res.get('version')} "
            f"local_ok={res['local_ok']} publish_ready={res['publish_ready']}"
        )
        if res.get("dist"):
            d = res["dist"]
            print(
                f"  dist: {len(d.get('wheels') or [])} wheel(s), {len(d.get('sdists') or [])} sdist(s), "
                f"ok={d.get('ok')}"
            )
        if res.get("github"):
            g = res["github"]
            if g.get("advisory"):
                print(f"  advisory: {g['advisory']}")
        for err in res.get("errors") or []:
            sys.stderr.write(f"  ERROR: {err}\n")
        if not res["publish_ready"]:
            print("  Trusted Publisher activation checklist:")
            for step in res.get("trusted_publisher_checklist") or []:
                print(f"    - {step}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
