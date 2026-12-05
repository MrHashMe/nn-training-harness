"""Canonical pure-stdlib PEP-508 & Python dependency-file parser (Python 3.8+, zero external deps).

Shared by `audit_stack.py`, `recipes/tabular-ts/license_guard.py`, and `radar/` so:
- PEP-508 extras (`torch[cuda]==2.5.0`) and `; markers` are stripped cleanly,
- `pyproject.toml` dependencies NEVER terminate prematurely on `[extras]` brackets
  (uses stdlib `tomllib` on Python 3.11+ and a quote-aware bracket-depth parser on Python 3.8-3.10),
- `requirements*.txt` strips tight `#comment` without requiring whitespace and recursively resolves
  `-r` / `-c` includes safely inside `root` (with cycle guard and symlink/reparse-point refusal),
- `uv.lock` / PEP 751 `pylock.toml` handle inline comments and sub-tables accurately.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ._common import safe_resolve_under

try:
    import tomllib as _tomllib  # type: ignore[import-not-found]
except ImportError:
    _tomllib = None  # Python 3.8-3.10 fallback

_NORM_PKG_RE = re.compile(r"[-_.]+")
_PEP508_HEAD_RE = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\s*\[\s*([^\]]*)\s*\])?\s*(.*)$"
)
_SPEC_CLAUSE_RE = re.compile(r"^\s*(===|==|~=|!=|<=|>=|<|>)\s*([^\s,;]+)\s*$")
_INC_FLAG_RE = re.compile(r"^(?:-r|--requirement|-c|--constraint)(?:=|\s+)(.+)$")


def normalize_pkg_name(name: str) -> str:
    """PEP 503 package name normalization (lowercase, collapse `[-_.]+` to `-`)."""
    return _NORM_PKG_RE.sub("-", str(name or "").strip().lower()).strip("-")


def _strip_comment_req_line(line: str) -> str:
    """Strip `#` comments from a requirements/PEP-508 line without breaking direct `@ URL#egg=...`."""
    s = str(line or "").strip()
    if not s or s.startswith("#"):
        return ""
    # Preserve URL fragments (`pkg @ git+https://...#subdirectory=foo`) while stripping tight `#comment`
    # on versioned specs (`datasets==4.0.0#pinned`) and standalone ` # comment`.
    at_idx = s.find(" @ ")
    if at_idx != -1:
        before_at = s[:at_idx]
        after_at = s[at_idx:]
        # Only strip space-preceded comments after URL
        after_at = re.split(r"\s+#", after_at, maxsplit=1)[0]
        return (before_at + after_at).strip()
    if "#" in s:
        s = s.split("#", 1)[0]
    return s.strip()


def _pick_representative_version(specifiers: List[Tuple[str, str]]) -> Optional[str]:
    """Select the tightest pinned version from parsed `(op, ver)` specifiers (prefer `==`/`===`, then `<=`/`>=`/`~=`)."""
    for op, ver in specifiers:
        if op in ("==", "==="):
            return ver
    for op, ver in specifiers:
        if op in ("<=", ">=", "~="):
            return ver
    return None


def parse_pep508_spec(spec: str) -> Optional[Dict[str, Any]]:
    """Parse a PEP-508 requirement string into normalized name, extras, all `(op, ver)` specifiers, and version.

    Handles `[extras]`, `; environment markers`, tight `#comments`, direct `@ URL` specs, and all
    PEP-440 operators (`===`, `==`, `!=`, `<=`, `>=`, `<`, `>`, `~=`).
    """
    s = _strip_comment_req_line(spec)
    if not s or s.startswith("-"):
        return None
    # Strip environment marker `; ...`
    s = s.split(";", 1)[0].strip()
    if not s:
        return None

    direct_url: Optional[str] = None
    if "@" in s:
        left, right = s.split("@", 1)
        if "==" not in left:
            s = left.strip()
            direct_url = right.strip() or None

    m = _PEP508_HEAD_RE.match(s)
    if not m:
        return None
    raw_name = m.group(1)
    norm_name = normalize_pkg_name(raw_name)
    if not norm_name:
        return None

    raw_extras = m.group(2) or ""
    extras = [normalize_pkg_name(e) for e in raw_extras.split(",") if normalize_pkg_name(e)]

    rest = (m.group(3) or "").strip()
    # Strip optional wrapping parentheses around version specifiers: `pkg (>=1.0, <2.0)`
    if rest.startswith("(") and rest.endswith(")"):
        rest = rest[1:-1].strip()

    specifiers: List[Tuple[str, str]] = []
    if rest:
        for part in rest.split(","):
            clause = part.strip()
            if not clause:
                continue
            sm = _SPEC_CLAUSE_RE.match(clause)
            if sm:
                specifiers.append((sm.group(1), sm.group(2).strip()))

    return {
        "name": norm_name,
        "raw_name": raw_name,
        "extras": extras,
        "specifiers": specifiers,
        "version": _pick_representative_version(specifiers),
        "direct_url": direct_url,
    }


def _merge_dep_entry(
    dest: Dict[str, Dict[str, Any]],
    parsed: Dict[str, Any],
    *,
    source: Optional[str] = None,
) -> None:
    name = parsed["name"]
    entry = dict(parsed)
    if source:
        entry["source"] = source
    if name not in dest:
        dest[name] = entry
        return
    cur = dest[name]
    merged_specs: List[Tuple[str, str]] = list(cur.get("specifiers") or [])
    for sp in entry.get("specifiers") or []:
        if sp not in merged_specs:
            merged_specs.append(sp)
    cur["specifiers"] = merged_specs
    merged_extras = list(dict.fromkeys(list(cur.get("extras") or []) + list(entry.get("extras") or [])))
    cur["extras"] = merged_extras
    # Prefer tighter exact pin when merging requirement + constraint
    new_ver = _pick_representative_version(merged_specs)
    if new_ver is not None:
        cur["version"] = new_ver
    elif cur.get("version") is None and entry.get("version") is not None:
        cur["version"] = entry["version"]


def _strip_toml_comment_outside_strings(line: str) -> str:
    """Strip TOML `#` comment strictly outside single/double quotes (handles `\\\"` escapes)."""
    in_quote: Optional[str] = None
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_quote = None
        elif in_quote == "'":
            if ch == "'":
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "#":
                return line[:i]
        i += 1
    return line


def _extract_toml_strings_and_bracket_delta(text: str) -> Tuple[List[str], int]:
    """Scan a TOML array snippet quote-aware, returning `(quoted_strings, net_bracket_delta)`.

    Ignores `[` and `]` appearing inside quoted strings (e.g. `"torch[cuda]==2.5.0"` has delta 0!).
    """
    strings: List[str] = []
    delta = 0
    in_quote: Optional[str] = None
    buf: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_quote == '"':
            if ch == "\\" and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                strings.append("".join(buf))
                buf = []
                in_quote = None
            else:
                buf.append(ch)
        elif in_quote == "'":
            if ch == "'":
                strings.append("".join(buf))
                buf = []
                in_quote = None
            else:
                buf.append(ch)
        else:
            if ch == "#":
                break
            if ch in ('"', "'"):
                in_quote = ch
                buf = []
            elif ch == "[":
                delta += 1
            elif ch == "]":
                delta -= 1
        i += 1
    return strings, delta


def _parse_pyproject_dependencies_fallback(text: str) -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
    """Pure-stdlib Python 3.8-3.10 quote-aware bracket-depth TOML dependency & license extractor."""
    deps: Dict[str, Dict[str, Any]] = {}
    proj_license: Optional[str] = None
    section = ""
    in_array = False
    bracket_depth = 0
    array_source = "pyproject.toml"

    for raw_ln in str(text or "").splitlines():
        clean = _strip_toml_comment_outside_strings(raw_ln).strip()
        if not clean:
            continue

        if not in_array and clean.startswith("[") and clean.endswith("]"):
            if clean.startswith("[[") and clean.endswith("]]"):
                section = clean[2:-2].strip()
            else:
                section = clean[1:-1].strip()
            continue

        if not in_array and section == "project":
            m_lic_str = re.match(r'^license\s*=\s*["\']([^"\']+)["\']\s*$', clean)
            if m_lic_str:
                proj_license = m_lic_str.group(1).strip()
            else:
                m_lic_tbl = re.match(r'^license\s*=\s*\{[^}]*\btext\s*=\s*["\']([^"\']+)["\']', clean)
                if m_lic_tbl:
                    proj_license = m_lic_tbl.group(1).strip()

        if not in_array and section in ("project", "project.optional-dependencies", "dependency-groups"):
            m_arr = re.match(r'^([A-Za-z0-9_.-]+|"[^"]+"|\'[^\']+\')\s*=\s*(\[.*)$', clean)
            if m_arr:
                key = m_arr.group(1).strip("\"'")
                rhs = m_arr.group(2)
                if section != "project" or key == "dependencies":
                    array_source = f"pyproject.toml:{section}.{key}"
                    qstrs, delta = _extract_toml_strings_and_bracket_delta(rhs)
                    for q in qstrs:
                        parsed = parse_pep508_spec(q)
                        if parsed:
                            _merge_dep_entry(deps, parsed, source=array_source)
                    bracket_depth = delta
                    in_array = bracket_depth > 0
                    continue

        if in_array:
            qstrs, delta = _extract_toml_strings_and_bracket_delta(clean)
            for q in qstrs:
                parsed = parse_pep508_spec(q)
                if parsed:
                    _merge_dep_entry(deps, parsed, source=array_source)
            bracket_depth += delta
            if bracket_depth <= 0:
                in_array = False
                bracket_depth = 0

    return deps, proj_license


def parse_pyproject_dependencies(text: str) -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
    """Parse `[project].dependencies`, `optional-dependencies`, `dependency-groups`, and `license` from `pyproject.toml`.

    Uses stdlib `tomllib` on Python 3.11+ and falls back to the quote-aware bracket-depth parser on
    Python 3.8-3.10 (or if malformed TOML prevents full parsing).
    """
    raw = str(text or "")
    if _tomllib is not None:
        try:
            doc = _tomllib.loads(raw)
            if isinstance(doc, dict):
                deps: Dict[str, Dict[str, Any]] = {}
                proj_raw = doc.get("project")
                proj: Dict[str, Any] = proj_raw if isinstance(proj_raw, dict) else {}
                proj_license: Optional[str] = None
                lic = proj.get("license")
                if isinstance(lic, str) and lic.strip():
                    proj_license = lic.strip()
                elif isinstance(lic, dict) and isinstance(lic.get("text"), str) and lic["text"].strip():
                    proj_license = lic["text"].strip()

                raw_deps = proj.get("dependencies")
                if isinstance(raw_deps, list):
                    for item in raw_deps:
                        if isinstance(item, str):
                            parsed = parse_pep508_spec(item)
                            if parsed:
                                _merge_dep_entry(deps, parsed, source="pyproject.toml:project.dependencies")

                opt_deps = proj.get("optional-dependencies")
                if isinstance(opt_deps, dict):
                    for grp, items in opt_deps.items():
                        if isinstance(items, list):
                            for item in items:
                                if isinstance(item, str):
                                    parsed = parse_pep508_spec(item)
                                    if parsed:
                                        _merge_dep_entry(
                                            deps,
                                            parsed,
                                            source=f"pyproject.toml:project.optional-dependencies.{grp}",
                                        )

                dep_groups = doc.get("dependency-groups")
                if isinstance(dep_groups, dict):
                    for grp, items in dep_groups.items():
                        if isinstance(items, list):
                            for item in items:
                                if isinstance(item, str):
                                    parsed = parse_pep508_spec(item)
                                    if parsed:
                                        _merge_dep_entry(
                                            deps,
                                            parsed,
                                            source=f"pyproject.toml:dependency-groups.{grp}",
                                        )
                return deps, proj_license
        except ValueError:
            pass
    return _parse_pyproject_dependencies_fallback(raw)


def parse_pyproject_file(path: Path) -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
    """Read and parse `pyproject.toml` dependencies and project license."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}, None
    return parse_pyproject_dependencies(text)


def _logical_requirements_lines(text: str) -> List[str]:
    """Join backslash line continuations in `requirements.txt`."""
    out: List[str] = []
    buf = ""
    for raw_ln in str(text or "").splitlines():
        s = raw_ln.rstrip()
        if s.endswith("\\"):
            buf += s[:-1] + " "
        else:
            out.append((buf + s).strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


def parse_requirements_file(
    path: Path,
    root: Path,
    *,
    max_depth: int = 8,
) -> Dict[str, Dict[str, Any]]:
    """Parse `requirements*.txt`, stripping tight `#comments` and safely following `-r`/`-c` includes inside `root`.

    Uses `safe_resolve_under(root, ...)` on both the entrypoint and every `-r`/`-c` include so
    symlink/reparse-point or `..` escapes outside `root` are refused fail-closed, with a visited-set cycle guard.
    """
    root_p = Path(root).resolve()
    deps: Dict[str, Dict[str, Any]] = {}
    visited: Set[Path] = set()

    def _read_one(cur_target: Path, depth: int) -> None:
        if depth > max(1, int(max_depth)):
            return
        safe_p = safe_resolve_under(root_p, cur_target, allow_missing=False)
        if safe_p is None or not safe_p.is_file() or safe_p in visited:
            return
        visited.add(safe_p)
        try:
            text = safe_p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        try:
            rel_src = safe_p.relative_to(root_p).as_posix()
        except ValueError:
            rel_src = safe_p.name

        for ln in _logical_requirements_lines(text):
            cleaned = _strip_comment_req_line(ln)
            if not cleaned:
                continue
            m_inc = _INC_FLAG_RE.match(cleaned)
            if m_inc:
                inc_raw = m_inc.group(1).strip().strip("\"'")
                if inc_raw and not inc_raw.startswith(("http://", "https://")):
                    inc_cand = Path(inc_raw)
                    if not inc_cand.is_absolute():
                        inc_cand = safe_p.parent / inc_cand
                    _read_one(inc_cand, depth + 1)
                continue
            if cleaned.startswith("-"):
                continue
            parsed = parse_pep508_spec(cleaned)
            if parsed:
                _merge_dep_entry(deps, parsed, source=rel_src)

    _read_one(Path(path), 0)
    return deps


def _parse_uv_lock_fallback(text: str, filename: str) -> Tuple[Dict[str, Optional[str]], Dict[str, Any]]:
    pkgs: Dict[str, Optional[str]] = {}
    has_pep740 = False
    has_hashes = False
    pkg_count = 0

    cur_name: Optional[str] = None
    cur_ver: Optional[str] = None
    in_pkg_root = False
    in_pkg_sub = False

    def _flush() -> None:
        nonlocal cur_name, cur_ver, pkg_count
        if cur_name:
            norm = normalize_pkg_name(cur_name)
            if norm:
                pkgs[norm] = cur_ver
                pkg_count += 1
        cur_name = None
        cur_ver = None

    for raw_ln in str(text or "").splitlines():
        ln = _strip_toml_comment_outside_strings(raw_ln).strip()
        if not ln:
            continue
        if ln.startswith("[[") and ln.endswith("]]"):
            hdr = ln[2:-2].strip()
            if hdr in ("package", "packages"):
                _flush()
                in_pkg_root = True
                in_pkg_sub = False
            elif (in_pkg_root or in_pkg_sub) and hdr.startswith(("package.", "packages.")):
                in_pkg_root = False
                in_pkg_sub = True
                if "attestation" in hdr.lower() or "provenance" in hdr.lower():
                    has_pep740 = True
            else:
                _flush()
                in_pkg_root = False
                in_pkg_sub = False
            continue
        if ln.startswith("[") and ln.endswith("]"):
            hdr = ln[1:-1].strip()
            if (in_pkg_root or in_pkg_sub) and hdr.startswith(("package.", "packages.")):
                in_pkg_root = False
                in_pkg_sub = True
                if "attestation" in hdr.lower() or "provenance" in hdr.lower():
                    has_pep740 = True
            else:
                _flush()
                in_pkg_root = False
                in_pkg_sub = False
            continue

        low = ln.lower()
        if "attestation" in low or "provenance" in low:
            has_pep740 = True
        if "sha256" in low:
            has_hashes = True

        # Only read top-level `name`/`version` inside `[[package]]`/`[[packages]]`, never sub-tables
        if not in_pkg_root:
            continue
        m_name = re.match(r'^name\s*=\s*["\']([^"\']+)["\']\s*$', ln)
        if m_name and cur_name is None:
            cur_name = m_name.group(1)
            continue
        m_ver = re.match(r'^version\s*=\s*["\']([^"\']+)["\']\s*$', ln)
        if m_ver and cur_ver is None:
            cur_ver = m_ver.group(1)
            continue

    _flush()
    return pkgs, {
        "file": filename,
        "packages": pkg_count,
        "has_pep740_attestations": has_pep740,
        "has_hashes": has_hashes,
    }


def parse_uv_lock_packages(
    text: str,
    *,
    filename: str = "uv.lock",
) -> Tuple[Dict[str, Optional[str]], Dict[str, Any]]:
    """Parse `uv.lock` (`[[package]]`) or PEP 751 `pylock.toml` (`[[packages]]`) into `(pkg_versions, meta)`."""
    raw = str(text or "")
    if _tomllib is not None:
        try:
            doc = _tomllib.loads(raw)
            if isinstance(doc, dict):
                entries = doc.get("package")
                if not isinstance(entries, list):
                    entries = doc.get("packages")
                if isinstance(entries, list):
                    pkgs: Dict[str, Optional[str]] = {}
                    pkg_count = 0
                    for item in entries:
                        if not isinstance(item, dict):
                            continue
                        nm = item.get("name")
                        if isinstance(nm, str) and nm.strip():
                            norm = normalize_pkg_name(nm)
                            ver = item.get("version")
                            if norm:
                                pkgs[norm] = str(ver).strip() if isinstance(ver, str) and ver.strip() else None
                                pkg_count += 1
                    low = raw.lower()
                    return pkgs, {
                        "file": filename,
                        "packages": pkg_count,
                        "has_pep740_attestations": ("attestation" in low or "provenance" in low),
                        "has_hashes": ("sha256" in low),
                    }
        except ValueError:
            pass
    return _parse_uv_lock_fallback(raw, filename)
