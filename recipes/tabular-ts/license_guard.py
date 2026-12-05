#!/usr/bin/env python3
"""Tabular & Time-Series OSPO License & Split-Hygiene Guard (`recipes/tabular-ts`).

Prevents accidental production/commercial deployment of non-commercial model weights
(e.g., TabPFN-2.5/3/3.5, autogluon-noncommercial) and commercial-cliff AGPL/BSL dependencies
(`albumentationsx`, `deepchecks`, `lakefs>=1.87.0`). Delegates cleanly to `nnharness.audit_stack`
when available, with a full deterministic pure-stdlib fallback.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

NC_ONLY_MODELS = ("tabpfn-2.5", "tabpfn-3", "tabpfn-3.5", "tabpfn_v2.5", "tabpfn_v3", "autogluon-noncommercial")
AGPL_PACKAGES = {
    "albumentationsx": "AGPL-3.0 (recommend kornia>=0.9.1 or nvidia-dali for commercial deployments)",
    "deepchecks": "AGPL-3.0 (recommend pandera or evidently for commercial deployments)",
}
BSL_MIN_VERSIONS = {
    "lakefs": ((1, 87, 0), "BSL/BUSL >= 1.87.0 (recommend dvc, oxen, or hf-xet for commercial deployments)"),
}


def _split_pkg_ver(spec: str) -> Tuple[str, Tuple[int, ...]]:
    # Strip PEP-508 environment markers (`; ...`), direct URLs (` @ ...`), and optional `[extras]`
    raw = str(spec or "").strip().lower()
    raw = raw.split(";", 1)[0].split(" @ ", 1)[0].strip()
    m = re.match(
        r"^([a-z0-9_.-]+?)(?:\s*\[[^\]]*\])?(?:\s*(?:==|>=|<=|>|<|~=|!=)\s*([0-9][0-9a-zA-Z._!+-]*)(?:\s*,.*)?)?$",
        raw,
    )
    if not m:
        return raw, ()
    name = m.group(1).replace("_", "-")
    ver_s = m.group(2)
    if not ver_s:
        # Handle inline dash-version form like `lakefs-1.87.0`
        m2 = re.match(r"^([a-z][a-z0-9_-]*?)-(\d+(?:\.\d+)+)$", name)
        if m2:
            name = m2.group(1)
            ver_s = m2.group(2)
    ver_t = tuple(int(x) for x in re.findall(r"\d+", ver_s)[:3]) if ver_s else ()
    return name, ver_t


def _check_builtin_item(item: str) -> Optional[str]:
    low = str(item or "").lower().strip()
    if not low:
        return None
    if any(nc in low for nc in NC_ONLY_MODELS):
        return (
            f"{item!r}: weights carry a NON-COMMERCIAL license "
            "(commercial contract required for production/hosted use)"
        )
    pkg_name, ver_t = _split_pkg_ver(low)
    if pkg_name in AGPL_PACKAGES:
        return f"{item!r}: package carries {AGPL_PACKAGES[pkg_name]}"
    if pkg_name in BSL_MIN_VERSIONS:
        min_v, desc = BSL_MIN_VERSIONS[pkg_name]
        if not ver_t or ver_t >= min_v:
            return f"{item!r}: package carries {desc}"
    return None


def _try_audit_stack(
    models_used: List[str],
    packages_used: List[str],
    *,
    commercial: bool,
    root: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Optionally delegate to `nnharness.audit_stack.audit_stack()` when available."""
    try:
        from nnharness import audit_stack as _as  # type: ignore
    except ImportError:
        return None
    if not hasattr(_as, "audit_stack"):
        return None
    import tempfile
    pkg_map: Dict[str, str] = {}
    for spec in packages_used:
        name, ver_t = _split_pkg_ver(spec)
        if name:
            pkg_map[name] = ".".join(str(x) for x in ver_t) if ver_t else "999.0.0"
    try:
        if root is not None:
            res = _as.audit_stack(
                Path(root),
                policy="commercial" if commercial else "research",
                tier="dev-fast",
                packages=pkg_map,
                models=list(models_used),
                write_state=False,
            )
            return res if isinstance(res, dict) else None
        # Isolate from unrelated repo lockfiles when checking an explicit --models/--packages list
        with tempfile.TemporaryDirectory(prefix="nn-lic-guard-") as td:
            res = _as.audit_stack(
                Path(td),
                policy="commercial" if commercial else "research",
                tier="dev-fast",
                packages=pkg_map,
                models=list(models_used),
                write_state=False,
            )
            return res if isinstance(res, dict) else None
    except Exception:  # noqa: BLE001
        return None


def check_license_compliance(
    models_used: List[str],
    *,
    commercial: bool = True,
    packages: Optional[List[str]] = None,
    root: Optional[Path] = None,
) -> dict:
    """Check model weight & package licenses for commercial compliance (delegates to `nnharness.audit_stack` when available)."""
    pkgs = list(packages or [])
    delegated = False
    violations_by_key: Dict[str, str] = {}
    requested_norms = {
        _split_pkg_ver(x)[0] or x.lower().strip()
        for x in (list(models_used) + pkgs)
        if str(x).strip()
    }
    requested_raws = {str(x).lower().strip() for x in (list(models_used) + pkgs) if str(x).strip()}

    if commercial:
        # 1. Delegate to nnharness.audit_stack when available (filtering to requested models/packages)
        as_res = _try_audit_stack(models_used, pkgs, commercial=commercial, root=root)
        if isinstance(as_res, dict):
            delegated = True
            for finding in list(as_res.get("findings") or []) + list(as_res.get("violations") or []):
                if not isinstance(finding, dict):
                    continue
                sev = str(finding.get("severity") or finding.get("level") or "").lower()
                waived = bool(finding.get("waived"))
                if waived or sev in ("info", "low", "ok"):
                    continue
                target = str(finding.get("package") or finding.get("model") or finding.get("target") or "").lower().strip()
                rule_id = str(finding.get("rule_id") or "").lower()
                if not target or "unknown" in rule_id:
                    continue
                t_norm = _split_pkg_ver(target)[0] or target
                if (
                    target in requested_raws
                    or t_norm in requested_norms
                    or any(t_norm in r or r in t_norm for r in requested_norms)
                ):
                    msg = str(finding.get("message") or finding.get("reason") or finding.get("rule_id") or "")
                    if msg:
                        violations_by_key.setdefault(t_norm, f"{target!r}: {msg}")

        # 2. Deterministic built-in rules (ensures consistent coverage even without audit_stack or unversioned names)
        for item in list(models_used) + pkgs:
            msg = _check_builtin_item(item)
            if msg:
                norm_k = _split_pkg_ver(item)[0] or item.lower().strip()
                if not any(norm_k in k or k in norm_k for k in violations_by_key):
                    violations_by_key[norm_k] = msg

    violations = list(violations_by_key.values())
    return {
        "ok": len(violations) == 0,
        "commercial": commercial,
        "delegated_to_audit_stack": delegated,
        "models": list(models_used),
        "packages": pkgs,
        "violations": violations,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Verify Tabular/TS model weight & OSPO package licensing.")
    ap.add_argument("--models", default="autogluon-extreme-apache,xgboost-3.4,lightgbm-4.7,chronos-2")
    ap.add_argument("--packages", default="", help="Optional comma-separated package specs to audit (e.g. albumentationsx,lakefs>=1.87.0)")
    ap.add_argument("--research-only", action="store_true")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
    models = [x.strip() for x in a.models.split(",") if x.strip()]
    pkgs = [x.strip() for x in a.packages.split(",") if x.strip()]
    out = check_license_compliance(models, commercial=not a.research_only, packages=pkgs)
    print(json.dumps(out, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
