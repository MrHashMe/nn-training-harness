"""Security-allowlisted Plugin & Extension Registry (`nnharness.plugins`, Python 3.8+ pure stdlib).

Supports 7 extension groups via `importlib.metadata.entry_points` (with a Python 3.8-3.12 shim):
  - `nnharness.drivers`
  - `nnharness.mirrors`
  - `nnharness.eval_importers`
  - `nnharness.alert_rules`
  - `nnharness.search_scorers`
  - `nnharness.lineage_exporters`
  - `nnharness.sandbox_providers`

Fail-Closed Security Invariant:
  1. NEVER auto-imports or executes files from the project workspace (`root`).
  2. Loads an entry point ONLY when explicitly allowlisted in protected
     `.claude/nn-training.json["allowed_plugins"]` with a matching 64-hex SHA-256 digest
     verified against the resolved module file BEFORE importing any code.
"""
from __future__ import annotations

import hashlib
import hmac
import importlib
import importlib.machinery
import importlib.metadata
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ._common import is_reparse_or_symlink, load_config, sha256_file
from .version import VERSION

SCHEMA_PLUGINS = "nnharness.plugin/v1"

CORE_PLUGIN_GROUPS: Tuple[str, ...] = (
    "nnharness.drivers",
    "nnharness.mirrors",
    "nnharness.eval_importers",
    "nnharness.alert_rules",
    "nnharness.search_scorers",
    "nnharness.lineage_exporters",
)

PLUGIN_GROUPS: Tuple[str, ...] = CORE_PLUGIN_GROUPS + (
    "nnharness.sandbox_providers",
)

CORE_EXTENSION_GROUPS: Tuple[str, ...] = CORE_PLUGIN_GROUPS
EXTENSION_GROUPS: Tuple[str, ...] = PLUGIN_GROUPS

_PLUGIN_GROUP_SET = frozenset(PLUGIN_GROUPS)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_DOTTED_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_NAME_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class PluginSecurityError(ValueError):
    """Raised fail-closed when a plugin violates allowlist, workspace isolation, or SHA-256 checks."""


def _iter_entry_points(
    group: str,
    *,
    entry_points_override: Optional[Dict[str, Sequence[Any]]] = None,
) -> List[Any]:
    """Return installed `EntryPoint` objects for `group` (Python 3.8-3.12 compatible)."""
    if entry_points_override is not None:
        return list(entry_points_override.get(group) or ())
    try:
        eps = importlib.metadata.entry_points()
    except Exception:  # noqa: BLE001
        return []
    # Python 3.10+ SelectableGroups / EntryPoints API
    if hasattr(eps, "select"):
        try:
            return list(eps.select(group=group))
        except TypeError:
            pass
    # Python 3.8-3.9 dict-like API
    if isinstance(eps, dict):
        return list(eps.get(group) or ())
    try:
        return [ep for ep in eps if getattr(ep, "group", None) == group]
    except TypeError:
        return []


def _parse_ep_value(value: str) -> Tuple[Optional[str], Optional[str]]:
    """Split an entry-point `module[:attr]` string and validate identifiers."""
    raw = str(value or "").strip()
    if not raw:
        return None, None
    if ":" in raw:
        mod_s, attr_s = raw.split(":", 1)
    else:
        mod_s, attr_s = raw, None
    mod_s = mod_s.strip()
    attr_s = attr_s.strip() if attr_s is not None else None
    if not mod_s or not _DOTTED_IDENT_RE.match(mod_s):
        return None, None
    if attr_s is not None and (not attr_s or not _DOTTED_IDENT_RE.match(attr_s)):
        return None, None
    return mod_s, attr_s


def _path_is_under(candidate: Path, ancestor: Path) -> bool:
    try:
        cand_r = candidate.resolve()
        anc_r = ancestor.resolve()
        cand_r.relative_to(anc_r)
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _non_workspace_search_paths(root: Path, extra_paths: Optional[Sequence[str]] = None) -> List[str]:
    """Filter `sys.path` to exclude empty/cwd entries and anything inside the workspace `root`."""
    root_real = Path(root).resolve()
    cwd_real: Optional[Path] = None
    try:
        cwd_real = Path.cwd().resolve()
    except OSError:
        cwd_real = None

    raw_paths = list(extra_paths) if extra_paths is not None else list(sys.path)
    safe: List[str] = []
    for entry in raw_paths:
        s = str(entry or "").strip()
        if not s or s == ".":
            continue
        p = Path(s)
        if not p.is_absolute():
            if cwd_real is None:
                continue
            p = cwd_real / p
        try:
            p_real = p.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if _path_is_under(p_real, root_real):
            continue
        if str(p_real) not in safe:
            safe.append(str(p_real))
    return safe


def _locate_module_origin_no_exec(
    mod_name: str,
    root: Path,
    *,
    search_paths: Optional[Sequence[str]] = None,
) -> Tuple[Optional[Path], Optional[str]]:
    """Resolve `mod_name` to its on-disk `.py` file strictly outside `root` WITHOUT executing any module code."""
    if not _DOTTED_IDENT_RE.match(mod_name):
        return None, f"invalid module name {mod_name!r}"

    root_real = Path(root).resolve()
    locs = _non_workspace_search_paths(root_real, extra_paths=search_paths)
    if not locs:
        return None, "no non-workspace Python search paths available"

    parts = mod_name.split(".")
    cur_locs: Sequence[str] = locs
    spec: Any = None
    for idx, part in enumerate(parts):
        spec = importlib.machinery.PathFinder.find_spec(part, list(cur_locs))
        if spec is None or not spec.origin or spec.origin in ("built-in", "frozen"):
            return None, f"module {mod_name!r} not found in non-workspace search paths (stopped at {part!r})"
        orig_raw = Path(spec.origin)
        if is_reparse_or_symlink(orig_raw):
            return None, f"refusing symlink/reparse-point plugin file {orig_raw}"
        try:
            orig_real = orig_raw.resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            return None, f"unreadable plugin file {orig_raw}: {exc}"
        if _path_is_under(orig_real, root_real):
            return None, f"refusing workspace-resident plugin file {orig_real}"
        if idx < len(parts) - 1:
            sub_locs = list(spec.submodule_search_locations or [])
            if not sub_locs:
                return None, f"{'.'.join(parts[:idx + 1])!r} is not a package"
            safe_sub: List[str] = []
            for sl in sub_locs:
                sl_p = Path(sl)
                if is_reparse_or_symlink(sl_p):
                    return None, f"refusing symlink/reparse-point plugin package dir {sl_p}"
                try:
                    sl_r = sl_p.resolve(strict=True)
                except (OSError, RuntimeError, ValueError):
                    continue
                if _path_is_under(sl_r, root_real):
                    return None, f"refusing workspace-resident plugin package dir {sl_r}"
                safe_sub.append(str(sl_r))
            if not safe_sub:
                return None, f"no safe submodule search locations for {mod_name!r}"
            cur_locs = safe_sub

    assert spec is not None and spec.origin is not None
    final_p = Path(spec.origin).resolve(strict=True)
    if not final_p.is_file():
        return None, f"resolved plugin origin is not a regular file: {final_p}"
    return final_p, None


def _normalize_allowlist(raw: Any) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Normalize `.claude/nn-training.json['allowed_plugins']` into canonical allowlist records."""
    entries: List[Dict[str, Any]] = []
    errors: List[str] = []
    if raw is None:
        return entries, errors

    def _add(group: Any, name: Any, spec_obj: Any) -> None:
        g = str(group or "").strip()
        n = str(name or "").strip()
        if not isinstance(spec_obj, dict):
            errors.append(f"allowlist entry {g}:{n} must be an object with 'sha256'")
            return
        sha_s = str(spec_obj.get("sha256") or "").strip().lower()
        mod_s = str(spec_obj.get("module") or "").strip() or None
        attr_s = str(spec_obj.get("attr") or "").strip() or None
        valid = True
        if g not in _PLUGIN_GROUP_SET:
            errors.append(f"unsupported plugin group {g!r} for {n!r}")
            valid = False
        if not n or not _NAME_SAFE_RE.match(n):
            errors.append(f"invalid plugin name {n!r} in group {g!r}")
            valid = False
        if not _SHA256_HEX_RE.match(sha_s):
            errors.append(f"plugin {g}:{n} missing valid 64-hex sha256 digest")
            valid = False
        if mod_s is not None and not _DOTTED_IDENT_RE.match(mod_s):
            errors.append(f"plugin {g}:{n} has invalid module {mod_s!r}")
            valid = False
        entries.append({
            "group": g,
            "name": n,
            "sha256": sha_s,
            "module": mod_s,
            "attr": attr_s,
            "valid": valid,
        })

    if isinstance(raw, list):
        for idx, item in enumerate(raw):
            if not isinstance(item, dict):
                errors.append(f"allowed_plugins[{idx}] must be an object")
                continue
            _add(item.get("group"), item.get("name"), item)
    elif isinstance(raw, dict):
        for k, v in raw.items():
            ks = str(k or "").strip()
            if ":" in ks and isinstance(v, dict):
                g, n = ks.split(":", 1)
                _add(g, n, v)
            elif ks in _PLUGIN_GROUP_SET and isinstance(v, dict):
                for name_k, spec_v in v.items():
                    _add(ks, name_k, spec_v)
            else:
                errors.append(f"unrecognized allowed_plugins mapping key {ks!r}")
    else:
        errors.append(f"allowed_plugins must be a list or object, got {type(raw).__name__}")

    return entries, errors


def list_allowed_plugins(root: Path) -> List[Dict[str, Any]]:
    """Return normalized allowlisted plugin descriptors from `.claude/nn-training.json` (zero imports)."""
    root_p = Path(root).resolve()
    cfg = load_config(root_p)
    entries, _ = _normalize_allowlist(cfg.get("allowed_plugins"))
    return [dict(e) for e in entries]


def list_allowed_plugins_for_group(root: Path, group: str) -> List[Dict[str, Any]]:
    """Return valid allowlisted plugin descriptors in `group` from `.claude/nn-training.json` (zero imports)."""
    g = str(group or "").strip()
    if g not in _PLUGIN_GROUP_SET:
        raise PluginSecurityError(f"Unsupported plugin group {g!r}; allowed: {', '.join(PLUGIN_GROUPS)}")
    return [e for e in list_allowed_plugins(root) if e.get("group") == g and e.get("valid")]


def _verify_plugin_entry(
    root_p: Path,
    entry: Dict[str, Any],
    *,
    entry_points_override: Optional[Dict[str, Sequence[Any]]] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Verify a single allowlisted plugin entry without importing or executing any plugin code."""
    group = entry["group"]
    name = entry["name"]
    expected_sha = entry["sha256"]
    result: Dict[str, Any] = {
        "group": group,
        "name": name,
        "expected_sha256": expected_sha,
        "actual_sha256": None,
        "module": entry.get("module"),
        "attr": entry.get("attr"),
        "origin": None,
        "verified": False,
        "error": None,
    }
    if not entry.get("valid"):
        result["error"] = f"malformed allowlist entry for {group}:{name}"
        return result

    eps = [ep for ep in _iter_entry_points(group, entry_points_override=entry_points_override) if getattr(ep, "name", None) == name]
    if not eps:
        result["error"] = f"entry point {group}:{name} is not installed"
        return result
    if len(eps) > 1:
        result["error"] = f"ambiguous duplicate entry points for {group}:{name}"
        return result

    ep = eps[0]
    ep_val = getattr(ep, "value", "")
    mod_name, attr_name = _parse_ep_value(str(ep_val))
    if not mod_name:
        result["error"] = f"invalid entry point value {ep_val!r} for {group}:{name}"
        return result
    if entry.get("module") and entry["module"] != mod_name:
        result["error"] = f"entry point module mismatch for {group}:{name}: expected {entry['module']!r}, got {mod_name!r}"
        return result
    if entry.get("attr") and attr_name and entry["attr"] != attr_name:
        result["error"] = f"entry point attr mismatch for {group}:{name}: expected {entry['attr']!r}, got {attr_name!r}"
        return result

    result["module"] = mod_name
    result["attr"] = attr_name or entry.get("attr")

    origin_p, loc_err = _locate_module_origin_no_exec(mod_name, root_p, search_paths=search_paths)
    if loc_err or origin_p is None:
        result["error"] = loc_err or f"could not locate safe origin for {mod_name!r}"
        return result

    try:
        actual_sha = sha256_file(origin_p).lower()
    except OSError as exc:
        result["error"] = f"could not hash plugin file {origin_p}: {exc}"
        return result

    result["origin"] = str(origin_p)
    result["actual_sha256"] = actual_sha

    if not hmac.compare_digest(actual_sha, expected_sha):
        result["error"] = (
            f"SHA-256 mismatch for {group}:{name} ({mod_name}): "
            f"expected {expected_sha[:16]}..., got {actual_sha[:16]}..."
        )
        return result

    result["verified"] = True
    return result


def load_plugin(
    root: Path,
    group: str,
    name: str,
    *,
    entry_points_override: Optional[Dict[str, Sequence[Any]]] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> Any:
    """Load an allowlisted, SHA-256-verified non-workspace plugin from `group` by `name`.

    Raises `PluginSecurityError` fail-closed if the plugin is not allowlisted, resides in
    the workspace, is a symlink/reparse point, or fails SHA-256 digest verification.
    """
    g = str(group or "").strip()
    n = str(name or "").strip()
    if g not in _PLUGIN_GROUP_SET:
        raise PluginSecurityError(f"Unsupported plugin group {g!r}; allowed: {', '.join(PLUGIN_GROUPS)}")
    if not n or not _NAME_SAFE_RE.match(n):
        raise PluginSecurityError(f"Invalid plugin name {n!r}")

    root_p = Path(root).resolve()
    cfg = load_config(root_p)
    entries, parse_errs = _normalize_allowlist(cfg.get("allowed_plugins"))
    matches = [e for e in entries if e["group"] == g and e["name"] == n]
    if not matches:
        detail = f" (allowlist errors: {'; '.join(parse_errs[:3])})" if parse_errs else ""
        raise PluginSecurityError(
            f"Plugin {g}:{n} is not allowlisted in .claude/nn-training.json['allowed_plugins']{detail}"
        )
    if len(matches) > 1:
        raise PluginSecurityError(f"Ambiguous duplicate allowlist entries for {g}:{n}")

    ver = _verify_plugin_entry(
        root_p,
        matches[0],
        entry_points_override=entry_points_override,
        search_paths=search_paths,
    )
    if not ver["verified"]:
        raise PluginSecurityError(str(ver.get("error") or f"Plugin {g}:{n} failed security verification"))

    mod_name = str(ver["module"])
    attr_name = ver.get("attr")
    expected_origin = Path(str(ver["origin"])).resolve()

    # Ensure workspace root cannot shadow the verified module during import
    safe_paths = _non_workspace_search_paths(root_p, extra_paths=search_paths)
    prev_sys_path = list(sys.path)
    try:
        # Remove workspace-resident entries during import and ensure verified search paths are active
        filtered = [p for p in prev_sys_path if p in safe_paths]
        for sp in safe_paths:
            if sp not in filtered:
                filtered.append(sp)
        sys.path[:] = filtered

        existing = sys.modules.get(mod_name)
        if existing is not None:
            ex_file = getattr(existing, "__file__", None)
            if not ex_file or Path(ex_file).resolve() != expected_origin:
                raise PluginSecurityError(
                    f"Pre-loaded module {mod_name!r} origin ({ex_file}) does not match verified {expected_origin}"
                )
            mod = existing
        else:
            mod = importlib.import_module(mod_name)
            loaded_file = getattr(mod, "__file__", None)
            if not loaded_file or Path(loaded_file).resolve() != expected_origin:
                raise PluginSecurityError(
                    f"Imported module {mod_name!r} origin ({loaded_file}) diverged from verified {expected_origin}"
                )
    finally:
        sys.path[:] = prev_sys_path

    if not attr_name:
        return mod
    obj: Any = mod
    for part in str(attr_name).split("."):
        if not hasattr(obj, part):
            raise PluginSecurityError(f"Verified plugin {g}:{n} missing attribute {attr_name!r} on {mod_name!r}")
        obj = getattr(obj, part)
    return obj


def audit_plugins(
    root: Path,
    *,
    entry_points_override: Optional[Dict[str, Sequence[Any]]] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Audit all allowlisted and installed plugin entry points across all 7 groups (zero execution)."""
    root_p = Path(root).resolve()
    cfg = load_config(root_p)
    entries, parse_errs = _normalize_allowlist(cfg.get("allowed_plugins"))

    verified: List[Dict[str, Any]] = []
    unverified: List[Dict[str, Any]] = []
    issues: List[str] = list(parse_errs)

    allow_keys = set()
    for e in entries:
        allow_keys.add((e["group"], e["name"]))
        ver = _verify_plugin_entry(
            root_p,
            e,
            entry_points_override=entry_points_override,
            search_paths=search_paths,
        )
        if ver["verified"]:
            verified.append(ver)
        else:
            unverified.append(ver)
            if ver.get("error"):
                issues.append(str(ver["error"]))

    unlisted_installed: List[Dict[str, Any]] = []
    for grp in PLUGIN_GROUPS:
        for ep in _iter_entry_points(grp, entry_points_override=entry_points_override):
            ep_name = str(getattr(ep, "name", "") or "")
            if (grp, ep_name) not in allow_keys:
                unlisted_installed.append({
                    "group": grp,
                    "name": ep_name,
                    "value": str(getattr(ep, "value", "") or ""),
                    "status": "blocked_not_allowlisted",
                })

    ok = len(unverified) == 0 and len(parse_errs) == 0
    return {
        "schema": SCHEMA_PLUGINS,
        "ok": ok,
        "groups": list(PLUGIN_GROUPS),
        "allowed_count": len(entries),
        "verified_count": len(verified),
        "unverified_count": len(unverified),
        "unlisted_installed_count": len(unlisted_installed),
        "verified": verified,
        "unverified": unverified,
        "unlisted_installed": unlisted_installed,
        "issues": issues,
    }


def plugin_closure_manifest(
    root: Path,
    *,
    entry_points_override: Optional[Dict[str, Sequence[Any]]] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Return a canonical, hash-committed plugin manifest for `closure.json` / `attestation.json`."""
    aud = audit_plugins(
        root,
        entry_points_override=entry_points_override,
        search_paths=search_paths,
    )
    rows: List[Dict[str, Any]] = []
    for item in sorted(aud["verified"] + aud["unverified"], key=lambda r: (r["group"], r["name"])):
        rows.append({
            "group": item["group"],
            "name": item["name"],
            "module": item.get("module"),
            "attr": item.get("attr"),
            "expected_sha256": item.get("expected_sha256"),
            "actual_sha256": item.get("actual_sha256"),
            "verified": bool(item.get("verified")),
        })
    canon = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "schema": SCHEMA_PLUGINS,
        "harness_version": VERSION,
        "ok": aud["ok"],
        "plugin_count": len(rows),
        "verified_count": aud["verified_count"],
        "plugins": rows,
        "manifest_sha256": hashlib.sha256(canon).hexdigest(),
    }
