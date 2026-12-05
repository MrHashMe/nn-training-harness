"""Offline-first Enterprise OSPO License Firewall, ML Stack CVE Auditor & Signed Waivers.

Pure Python 3.8+ standard library only (zero external deps, zero network calls).
Supports:
  - Offline CVE / bug / EOL scanning against bundled `data/advisories.json` (with legacy `data/advisories_2026_12.json` fallback)
  - Lockfile & manifest discovery (`uv.lock`, PEP 751 `pylock.toml` + PEP 740 provenance,
    `pixi.lock`, `pyproject.toml`, `requirements*.txt`, `experiments/data_manifest.json`)
  - 4-rule OSPO license firewall (AGPL/BSL cliffs, dual-license boundaries, separate
    code-vs-weight & code-vs-dataset checks, fail-closed on UNKNOWN under `commercial`)
  - Strict SSRF remote-URI validation & MLflow tracking-server CVE/SSRF gating
  - Expiring, auditable, OpenSSH Ed25519-signed operator waivers (`nnharness.waiver/v1`)
  - Dual-tier verification (`--tier dev-fast` cached `<2s` vs `--tier prod-verified` full)
"""
from __future__ import annotations

import argparse
import copy
import datetime
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from nnharness import integrity, signing
from nnharness._common import (
    atomic_write_json,
    is_reparse_or_symlink,
    iso_now,
    read_json_dict,
    safe_json_loads,
    sha256_file,
)
from nnharness._deps import (
    normalize_pkg_name,
    parse_pep508_spec,
    parse_pyproject_dependencies,
    parse_pyproject_file,
    parse_requirements_file,
    parse_uv_lock_packages,
)
from nnharness._net import validate_remote_uri_ssrf as _net_validate_remote_uri_ssrf

WAIVER_NAMESPACE = "nnharness.waiver/v1"
ADVISORY_SCHEMA = "nnharness.advisories/v1"
ADVISORY_OVERLAY_NAMESPACE = ADVISORY_SCHEMA
WAIVERS_SCHEMA = "nnharness.waivers/v1"
AUDIT_SCHEMA = "nnharness.audit_stack/v1"
WAIVERS_REL = ".claude/state/waivers.json"
AUDIT_STATE_REL = ".claude/state/audit-stack.json"
ALLOWED_SIGNERS_REL = ".claude/state/allowed_signers"

DEFAULT_ADVISORY_MAX_AGE_DAYS = 120
DEFAULT_ADVISORY_WARN_AGE_DAYS = 60

_BUNDLED_ADVISORIES_CANONICAL = Path(__file__).resolve().parent / "data" / "advisories.json"
_BUNDLED_ADVISORIES_LEGACY = Path(__file__).resolve().parent / "data" / "advisories_2026_12.json"
_BUNDLED_ADVISORIES = (
    _BUNDLED_ADVISORIES_CANONICAL
    if _BUNDLED_ADVISORIES_CANONICAL.is_file()
    else _BUNDLED_ADVISORIES_LEGACY
)

_VALID_POLICIES = ("commercial", "research", "internal")
_VALID_TIERS = ("dev-fast", "prod-verified")
_BLOCKING_SEVERITIES = frozenset({"critical", "high"})

_PEP440_RE = re.compile(
    r"^\s*(?:(?P<epoch>\d+)!)?"
    r"(?P<release>\d+(?:\.\d+)*)"
    r"(?:[-_.]?(?P<pre_l>a|alpha|b|beta|c|rc)[-_.]?(?P<pre_n>\d*))?"
    r"(?:[-_.]?(?:post|rev|r)[-_.]?(?P<post_n>\d*))?"
    r"(?:[-_.]?dev[-_.]?(?P<dev_n>\d*))?"
    r"(?:\+[A-Za-z0-9._-]+)?\s*$",
    re.I,
)
_SPEC_RE = re.compile(r"^\s*(===|==|~=|!=|<=|>=|<|>)\s*([^\s,;]+)\s*$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_UNKNOWN_LICENSE_TOKENS = frozenset({
    "",
    "unknown",
    "none",
    "unspecified",
    "unlicensed",
    "tbd",
    "n/a",
})

_DEV_FAST_CACHE: Dict[str, Tuple[str, Dict[str, Any]]] = {}


def _today_utc() -> datetime.date:
    return datetime.datetime.now(datetime.timezone.utc).date()


def parse_iso_date(raw: str) -> Optional[datetime.date]:
    """Strictly parse `YYYY-MM-DD` date string (Python 3.8+ compatible)."""
    s = str(raw or "").strip()
    if not _DATE_RE.match(s):
        return None
    try:
        return datetime.date(int(s[0:4]), int(s[5:7]), int(s[8:10]))
    except ValueError:
        return None


def parse_version(ver: str) -> Optional[Tuple[Any, ...]]:
    """Parse a PEP 440 version string into a totally-ordered comparison tuple (local suffix ignored)."""
    s = str(ver or "").strip()
    if not s:
        return None
    m = _PEP440_RE.match(s)
    if not m:
        return None
    epoch = int(m.group("epoch") or 0)
    rel_list = [int(part) for part in m.group("release").split(".")]
    while len(rel_list) > 1 and rel_list[-1] == 0:
        rel_list.pop()
    release = tuple(rel_list)

    pre_l = (m.group("pre_l") or "").lower()
    pre_n = int(m.group("pre_n") or 0) if m.group("pre_l") is not None else 0
    post_present = m.group("post_n") is not None
    post_n = int(m.group("post_n") or 0) if post_present else 0
    dev_present = m.group("dev_n") is not None
    dev_n = int(m.group("dev_n") or 0) if dev_present else 0

    pre_map = {"a": -3, "alpha": -3, "b": -2, "beta": -2, "c": -1, "rc": -1}
    if pre_l:
        stage_rank = pre_map[pre_l]
        stage_num = pre_n
        if dev_present:
            # e.g. 1.4.0a1.dev0 < 1.4.0a1
            sub_rank, sub_num = -1, dev_n
        elif post_present:
            sub_rank, sub_num = 1, post_n
        else:
            sub_rank, sub_num = 0, 0
    elif dev_present and not post_present:
        # e.g. 1.4.0.dev0 < 1.4.0a1 < 1.4.0
        stage_rank, stage_num = -4, dev_n
        sub_rank, sub_num = 0, 0
    elif post_present:
        # e.g. 1.4.0 < 1.4.0.post1.dev0 < 1.4.0.post1
        stage_rank, stage_num = 1, post_n
        sub_rank, sub_num = (-1, dev_n) if dev_present else (0, 0)
    else:
        stage_rank, stage_num = 0, 0
        sub_rank, sub_num = 0, 0

    return (epoch, release, stage_rank, stage_num, sub_rank, sub_num)


def validate_specifier(spec: str) -> Tuple[bool, str]:
    """Validate a single PEP 440 comparator string (e.g. `<3.18.0`, `==1.107.0`, `>=1.4.0.dev0`)."""
    m = _SPEC_RE.match(str(spec or ""))
    if not m:
        return False, f"invalid specifier syntax: {spec!r}"
    op, ver_s = m.group(1), m.group(2)
    if op != "===" and parse_version(ver_s) is None:
        return False, f"invalid version in specifier {spec!r}"
    return True, "ok"


def version_matches_spec(version_str: str, spec: str) -> bool:
    """Return True if `version_str` satisfies single comparator `spec`."""
    m = _SPEC_RE.match(str(spec or ""))
    if not m:
        return False
    op, target_s = m.group(1), m.group(2)
    if op == "===":
        return str(version_str).strip() == target_s.strip()
    va = parse_version(version_str)
    vb = parse_version(target_s)
    if va is None or vb is None:
        return False
    if op == "==":
        return va == vb
    if op == "!=":
        return va != vb
    if op == "<":
        return va < vb
    if op == "<=":
        return va <= vb
    if op == ">":
        return va > vb
    if op == ">=":
        return va >= vb
    if op == "~=":
        # Compatible release: >= target and same prefix except last component
        if va < vb:
            return False
        t_parts = target_s.split("+", 1)[0].split(".")
        if len(t_parts) < 2:
            return va >= vb
        prefix = [int(p) for p in t_parts[:-1] if p.isdigit()]
        if not prefix:
            return va >= vb
        upper_parts = prefix[:-1] + [prefix[-1] + 1]
        upper = parse_version(".".join(str(x) for x in upper_parts))
        return upper is not None and va < upper
    return False


def version_in_ranges(version_str: Optional[str], affected_ranges: Optional[Sequence[Sequence[str]]]) -> bool:
    """Return True if `version_str` matches ANY conjunct range in `affected_ranges` (OR of ANDs).

    If `affected_ranges` is empty/None, all versions match (returns True).
    If `affected_ranges` is non-empty and `version_str` is None/empty, returns False (cannot prove match).
    """
    if not affected_ranges:
        return True
    if not version_str:
        return False
    for conj in affected_ranges:
        if conj and all(version_matches_spec(version_str, sp) for sp in conj):
            return True
    return False


def _compatible_upper_bound(target_s: str) -> Optional[Tuple[Any, ...]]:
    t_parts = target_s.split("+", 1)[0].split(".")
    if len(t_parts) < 2:
        return None
    prefix = [int(p) for p in t_parts[:-1] if p.isdigit()]
    if not prefix:
        return None
    upper_parts = prefix[:-1] + [prefix[-1] + 1]
    return parse_version(".".join(str(x) for x in upper_parts))


def _specifiers_interval_overlap(
    decl_specs: Sequence[Tuple[str, str]],
    conj_specs: Sequence[str],
) -> bool:
    """Return True if PEP-440 interval intersection of `decl_specs` and `conj_specs` is non-empty."""
    low: Optional[Tuple[Any, ...]] = None
    low_inc = False
    high: Optional[Tuple[Any, ...]] = None
    high_inc = False
    excluded: Set[Tuple[Any, ...]] = set()
    exact_strs: Set[str] = set()

    def _apply(op: str, target_s: str) -> bool:
        nonlocal low, low_inc, high, high_inc
        if op == "===":
            exact_strs.add(target_s.strip())
            v_eq = parse_version(target_s)
            if v_eq is not None:
                op = "=="
            else:
                return True
        v = parse_version(target_s)
        if v is None:
            return False
        if op == "==":
            if low is None or v > low or (v == low and not low_inc):
                low, low_inc = v, True
            if high is None or v < high or (v == high and not high_inc):
                high, high_inc = v, True
        elif op == "!=":
            excluded.add(v)
        elif op == ">":
            if low is None or v > low or (v == low and low_inc):
                low, low_inc = v, False
        elif op == ">=":
            if low is None or v > low:
                low, low_inc = v, True
        elif op == "<":
            if high is None or v < high or (v == high and high_inc):
                high, high_inc = v, False
        elif op == "<=":
            if high is None or v < high:
                high, high_inc = v, True
        elif op == "~=":
            if low is None or v > low:
                low, low_inc = v, True
            ub = _compatible_upper_bound(target_s)
            if ub is not None and (high is None or ub < high or (ub == high and high_inc)):
                high, high_inc = ub, False
        return True

    for op, vs in decl_specs:
        if not _apply(op, vs):
            return False
    for raw_sp in conj_specs:
        m = _SPEC_RE.match(str(raw_sp or ""))
        if not m or not _apply(m.group(1), m.group(2)):
            return False
    if len(exact_strs) > 1:
        return False
    if low is not None and high is not None:
        if low > high:
            return False
        if low == high:
            return low_inc and high_inc and (low not in excluded)
    return True


def _package_matches_ranges(
    version_str: Optional[str],
    specifiers: Optional[Sequence[Tuple[str, str]]],
    affected_ranges: Optional[Sequence[Sequence[str]]],
) -> bool:
    """Match a package version OR `<` upper-bounded PEP-440 specifier range against `affected_ranges`."""
    if not affected_ranges:
        return True
    if version_str and version_in_ranges(version_str, affected_ranges):
        return True
    if specifiers and any(op == "<" for op, _ in specifiers):
        for conj in affected_ranges:
            if conj and _specifiers_interval_overlap(specifiers, conj):
                return True
    return False


def _format_pkg_subject(
    pkg: str,
    ver: Optional[str],
    specifiers: Optional[Sequence[Tuple[str, str]]] = None,
) -> str:
    if ver:
        return f"{pkg}=={ver}"
    if specifiers:
        return pkg + ",".join(f"{op}{vs}" for op, vs in specifiers)
    return pkg


def load_advisory_db(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load the offline advisory JSON database (defaults to bundled `data/advisories.json`, fallback `advisories_2026_12.json`)."""
    if path is not None:
        db_path = Path(path)
    elif _BUNDLED_ADVISORIES_CANONICAL.is_file():
        db_path = _BUNDLED_ADVISORIES_CANONICAL
    else:
        db_path = _BUNDLED_ADVISORIES_LEGACY
    if not db_path.is_file():
        raise FileNotFoundError(f"Advisory DB not found: {db_path}")
    data = safe_json_loads(db_path.read_bytes())
    if not isinstance(data, dict) or data.get("schema") != ADVISORY_SCHEMA:
        raise ValueError(
            f"Invalid advisory DB schema in {db_path}: expected {ADVISORY_SCHEMA!r}, got {data.get('schema') if isinstance(data, dict) else type(data).__name__!r}"
        )
    return data


def _coerce_date(raw: Optional[Any]) -> datetime.date:
    if raw is None:
        return _today_utc()
    if isinstance(raw, datetime.datetime):
        return raw.date()
    if isinstance(raw, datetime.date):
        return raw
    if isinstance(raw, str):
        parsed = parse_iso_date(raw)
        if parsed is not None:
            return parsed
    raise ValueError(f"Invalid ISO date {raw!r}; expected YYYY-MM-DD or datetime.date")


def check_advisory_freshness(
    advisories_doc: Optional[Dict[str, Any]],
    *,
    max_age_days: int = DEFAULT_ADVISORY_MAX_AGE_DAYS,
    warn_age_days: int = DEFAULT_ADVISORY_WARN_AGE_DAYS,
    allow_stale: bool = False,
    now_date: Optional[Any] = None,
) -> Dict[str, Any]:
    """Evaluate offline advisory DB staleness from `snapshot_date`.

    - Computes exact age in days from `snapshot_date` to `now_date` (UTC today by default).
    - Sets `stale_warning=True` when `age_days > warn_age_days`.
    - Sets `stale_exceeded=True` and `ok=False` when `age_days > max_age_days` unless
      `allow_stale=True` (explicit air-gap acknowledgement).
    """
    if isinstance(max_age_days, bool) or int(max_age_days) < 0:
        raise ValueError(f"max_age_days must be a non-negative integer, got {max_age_days!r}")
    if isinstance(warn_age_days, bool) or int(warn_age_days) < 0:
        raise ValueError(f"warn_age_days must be a non-negative integer, got {warn_age_days!r}")
    max_d = int(max_age_days)
    warn_d = int(warn_age_days)
    today = _coerce_date(now_date)

    doc = advisories_doc if isinstance(advisories_doc, dict) else {}
    snap_s = str(doc.get("snapshot_date") or "").strip()
    snap_d = parse_iso_date(snap_s)
    if snap_d is None:
        return {
            "ok": bool(allow_stale),
            "status": "stale_acknowledged" if allow_stale else "missing_snapshot_date",
            "snapshot_date": snap_s or None,
            "now_date": today.isoformat(),
            "age_days": None,
            "warn_age_days": warn_d,
            "max_age_days": max_d,
            "stale_warning": True,
            "stale_exceeded": True,
            "allow_stale": bool(allow_stale),
            "airgap_acknowledged": bool(allow_stale),
            "message": (
                f"Advisory DB has missing or invalid snapshot_date {snap_s!r}; "
                "provide a signed --advisory-overlay or pass --allow-stale-advisories for air-gapped environments."
            ),
        }

    age_days = (today - snap_d).days
    if snap_d > (today + datetime.timedelta(days=2)):
        return {
            "ok": False,
            "status": "future_snapshot_date_rejected",
            "snapshot_date": snap_s,
            "now_date": today.isoformat(),
            "age_days": age_days,
            "warn_age_days": warn_d,
            "max_age_days": max_d,
            "stale_warning": False,
            "stale_exceeded": False,
            "future_date_rejected": True,
            "allow_stale": bool(allow_stale),
            "airgap_acknowledged": False,
            "message": (
                f"Advisory DB snapshot_date {snap_s} is more than 2 days in the future relative to "
                f"{today.isoformat()} (future_snapshot_date_rejected)."
            ),
        }

    stale_warning = age_days > warn_d
    stale_exceeded = age_days > max_d
    ok = (not stale_exceeded) or bool(allow_stale)
    if stale_exceeded and not allow_stale:
        status = "stale_blocked"
        msg = (
            f"Advisory DB snapshot {snap_s} is {age_days} days old (exceeds max_age_days={max_d}); "
            "refresh via --advisory-overlay <signed.json> or acknowledge air-gap staleness with --allow-stale-advisories."
        )
    elif stale_exceeded and allow_stale:
        status = "stale_acknowledged"
        msg = (
            f"Advisory DB snapshot {snap_s} is {age_days} days old (exceeds max_age_days={max_d}), "
            "explicitly acknowledged via allow_stale (--allow-stale-advisories)."
        )
    elif stale_warning:
        status = "stale_warning"
        msg = (
            f"Advisory DB snapshot {snap_s} is {age_days} days old (exceeds warn_age_days={warn_d}, max_age_days={max_d}); "
            "consider refreshing bundled advisories or applying a signed --advisory-overlay."
        )
    else:
        status = "fresh"
        msg = f"Advisory DB snapshot {snap_s} is fresh ({age_days} days old <= warn_age_days={warn_d})."

    return {
        "ok": ok,
        "status": status,
        "snapshot_date": snap_s,
        "now_date": today.isoformat(),
        "age_days": age_days,
        "warn_age_days": warn_d,
        "max_age_days": max_d,
        "stale_warning": stale_warning,
        "stale_exceeded": stale_exceeded,
        "future_date_rejected": False,
        "allow_stale": bool(allow_stale),
        "airgap_acknowledged": bool(allow_stale and stale_exceeded),
        "message": msg,
    }


def _parse_allowed_signers_principals(signers_path: Path) -> List[str]:
    """Extract concrete (non-wildcard) authorized signer principals from an OpenSSH `allowed_signers` file."""
    principals: List[str] = []
    try:
        for raw_ln in signers_path.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = raw_ln.strip()
            if not ln or ln.startswith("#"):
                continue
            first_tok = ln.split()[0]
            for part in first_tok.split(","):
                p = part.strip()
                if p and not any(ch in p for ch in ("*", "?", "!")) and signing._valid_identity(p):
                    if p not in principals:
                        principals.append(p)
    except OSError:
        return []
    return principals


def _resolve_authorized_identity(
    signers_path: Path,
    *,
    expected_identity: Optional[str],
    claimed_identity: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve signer identity fail-closed: NEVER trust `claimed_identity` from untrusted JSON alone."""
    authorized = _parse_allowed_signers_principals(signers_path)
    if not authorized:
        return None, f"no concrete authorized principals found in {signers_path.name}"

    exp = str(expected_identity).strip() if isinstance(expected_identity, str) and expected_identity.strip() else None
    claimed = str(claimed_identity).strip() if isinstance(claimed_identity, str) and claimed_identity.strip() else None

    if exp is not None:
        if not signing._valid_identity(exp):
            return None, f"invalid signing identity {exp!r}"
        if claimed is not None and claimed != exp:
            return None, f"untrusted signing_identity {claimed!r} does not match expected_identity {exp!r}"
        if exp not in authorized:
            return None, f"expected_identity {exp!r} is not an authorized principal in {signers_path.name}"
        return exp, None

    if claimed is not None:
        if not signing._valid_identity(claimed):
            return None, f"invalid signing identity {claimed!r}"
        if claimed not in authorized:
            return None, f"untrusted signing_identity {claimed!r} is not authorized in {signers_path.name}"
        return claimed, None

    if signing.DEFAULT_IDENTITY in authorized:
        return signing.DEFAULT_IDENTITY, None
    if len(authorized) == 1:
        return authorized[0], None
    return None, f"ambiguous signer identity across {len(authorized)} principals in {signers_path.name}; specify --identity"


def _verify_overlay_signature(
    overlay_path: Path,
    sig_path: Path,
    allowed_signers: Path,
    *,
    identity: str = signing.DEFAULT_IDENTITY,
    namespace: str = ADVISORY_OVERLAY_NAMESPACE,
) -> Dict[str, Any]:
    """Verify an Ed25519 advisory overlay signature via `signing.verify_file` / `signing.verify_signature`."""
    verify_fn = getattr(signing, "verify_file", None)
    if callable(verify_fn):
        return verify_fn(
            overlay_path,
            sig_path,
            allowed_signers,
            identity=identity,
            namespace=namespace,
        )
    return signing.verify_signature(
        overlay_path,
        sig_path,
        allowed_signers,
        identity=identity,
        namespace=namespace,
    )


def _verify_bytes_signature(
    raw_bytes: bytes,
    sig_bytes: bytes,
    allowed_signers: Path,
    *,
    identity: str,
    namespace: str,
    filename: str = "payload.json",
) -> Dict[str, Any]:
    """Verify Ed25519 signature over exact in-memory `raw_bytes` + `sig_bytes` (eliminating read-vs-verify TOCTOU)."""
    expected_sha = hashlib.sha256(raw_bytes).hexdigest()
    with tempfile.TemporaryDirectory(prefix="nn-sig-verify-") as td:
        tmp_p = Path(td) / filename
        tmp_sig = Path(td) / (filename + ".sig")
        tmp_p.write_bytes(raw_bytes)
        tmp_sig.write_bytes(sig_bytes)
        ver = _verify_overlay_signature(
            tmp_p,
            tmp_sig,
            allowed_signers,
            identity=identity,
            namespace=namespace,
        )
    if ver.get("file_sha256") and str(ver["file_sha256"]).lower() != expected_sha:
        return {
            "ok": False,
            "verified": False,
            "error": "signature_payload_sha256_mismatch",
        }
    return ver


def merge_advisory_overlay(base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministically merge a local advisory overlay dict onto `base` (upserting rules by `id`; blocking rollbacks)."""
    if not isinstance(base, dict):
        raise ValueError("base advisory DB must be a JSON object")
    if not isinstance(overlay, dict):
        raise ValueError("advisory overlay must be a JSON object")
    ov_schema = overlay.get("schema")
    if ov_schema is not None and ov_schema != ADVISORY_SCHEMA:
        raise ValueError(f"invalid overlay schema {ov_schema!r} (expected {ADVISORY_SCHEMA!r})")

    merged = copy.deepcopy(base)
    ov_snap = overlay.get("snapshot_date")
    if isinstance(ov_snap, str) and ov_snap.strip():
        ov_d = parse_iso_date(ov_snap)
        if ov_d is None:
            raise ValueError(f"invalid overlay snapshot_date {ov_snap!r} (expected YYYY-MM-DD)")
        base_d = parse_iso_date(str(merged.get("snapshot_date") or ""))
        if base_d is not None and ov_d < base_d:
            raise ValueError(
                f"overlay_rollback_rejected: overlay snapshot_date {ov_snap.strip()} is older than "
                f"base advisory DB snapshot_date {merged.get('snapshot_date')}"
            )
        if base_d is None or ov_d > base_d:
            merged["snapshot_date"] = ov_snap.strip()

    for section in ("cves", "license_rules", "retired"):
        if section not in overlay or overlay.get(section) is None:
            continue
        ov_items = overlay.get(section)
        if not isinstance(ov_items, list):
            raise ValueError(f"advisory overlay section {section!r} must be a list")
        base_items = list(merged.get(section) or [])
        by_id = {str(item.get("id")): idx for idx, item in enumerate(base_items) if isinstance(item, dict) and item.get("id")}
        for idx, item in enumerate(ov_items):
            if not isinstance(item, dict):
                raise ValueError(f"advisory overlay {section}[{idx}] must be an object")
            rid = str(item.get("id") or "").strip()
            if not rid:
                raise ValueError(f"advisory overlay {section}[{idx}] missing non-empty 'id'")
            ranges = item.get("affected_ranges")
            if ranges is not None:
                if not isinstance(ranges, list):
                    raise ValueError(f"advisory overlay {rid}: affected_ranges must be a list")
                for conj in ranges:
                    if not isinstance(conj, list) or not conj:
                        raise ValueError(f"advisory overlay {rid}: empty or non-list conjunct in affected_ranges")
                    for sp in conj:
                        ok_sp, err_sp = validate_specifier(str(sp))
                        if not ok_sp:
                            raise ValueError(f"advisory overlay {rid}: {err_sp}")
            if rid in by_id:
                base_items[by_id[rid]] = copy.deepcopy(item)
            else:
                by_id[rid] = len(base_items)
                base_items.append(copy.deepcopy(item))
        merged[section] = base_items

    return merged


def load_advisory_overlay(
    overlay_path: Path,
    *,
    allowed_signers: Optional[Path] = None,
    identity: Optional[str] = None,
    expected_identity: Optional[str] = None,
    allow_unsigned: bool = False,
    now_date: Optional[Any] = None,
    base_snapshot_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Load and verify a local advisory overlay JSON under namespace `nnharness.advisories/v1`.

    - Reads overlay bytes ONCE into memory and both verifies the Ed25519 signature and parses JSON
      from those exact bytes (eliminating read-vs-verify TOCTOU races).
    - NEVER trusts `signing_identity` from untrusted overlay JSON alone; requires it to match
      `expected_identity` (`identity`) or an authorized concrete principal in `allowed_signers`.
    - Rejects future `snapshot_date > now_date + 2 days` (`future_snapshot_date_rejected`) and
      overlays older than `base_snapshot_date` (`overlay_rollback_rejected`).
    """
    raw_ov_p = Path(overlay_path)
    ov_p = raw_ov_p.resolve()
    sig_p = ov_p.with_name(ov_p.name + ".sig")
    signers_raw = Path(allowed_signers) if allowed_signers is not None else None
    signers_p = signers_raw.resolve() if signers_raw is not None else None
    exp_id = expected_identity if expected_identity is not None else identity

    def _fail(err: str, *, sig_checked: bool = False) -> Dict[str, Any]:
        return {
            "ok": False,
            "path": str(ov_p),
            "signature_path": str(sig_p) if sig_p.is_file() else None,
            "signature_checked": sig_checked,
            "verified": False,
            "namespace": ADVISORY_OVERLAY_NAMESPACE,
            "identity": exp_id,
            "unsigned_warning": None,
            "overlay": None,
            "error": err,
        }

    if is_reparse_or_symlink(raw_ov_p):
        return _fail(f"refusing symlinked advisory overlay: {raw_ov_p}")
    if not ov_p.is_file():
        return _fail(f"advisory overlay file not found: {ov_p}")
    if sig_p.exists() and is_reparse_or_symlink(sig_p):
        return _fail(f"refusing symlinked advisory overlay signature: {sig_p}")
    if signers_raw is not None and signers_raw.exists() and is_reparse_or_symlink(signers_raw):
        return _fail(f"refusing symlinked allowed_signers file: {signers_raw}")

    # Single atomic read into memory — both JSON parsing AND Ed25519 verification operate on `raw_bytes`!
    try:
        raw_bytes = ov_p.read_bytes()
        data = safe_json_loads(raw_bytes)
    except (OSError, ValueError) as exc:
        return _fail(f"failed to parse advisory overlay JSON {ov_p}: {exc}")

    if not isinstance(data, dict):
        return _fail(f"advisory overlay {ov_p} must be a JSON object")
    if data.get("schema") is not None and data.get("schema") != ADVISORY_SCHEMA:
        return _fail(f"invalid advisory overlay schema {data.get('schema')!r} (expected {ADVISORY_SCHEMA!r})")

    # Reject future-dated freeze bypass & rollback replay before accepting overlay
    ov_snap_raw = data.get("snapshot_date")
    if ov_snap_raw is not None and str(ov_snap_raw).strip() != "":
        ov_snap_s = str(ov_snap_raw).strip()
        ov_d = parse_iso_date(ov_snap_s)
        if ov_d is None:
            return _fail(f"invalid overlay snapshot_date {ov_snap_s!r} (expected YYYY-MM-DD)")
        today = _coerce_date(now_date)
        if ov_d > (today + datetime.timedelta(days=2)):
            return _fail(
                f"future_snapshot_date_rejected: overlay snapshot_date {ov_snap_s} is more than 2 days "
                f"in the future relative to {today.isoformat()}"
            )
        if base_snapshot_date:
            base_d = parse_iso_date(str(base_snapshot_date))
            if base_d is not None and ov_d < base_d:
                return _fail(
                    f"overlay_rollback_rejected: overlay snapshot_date {ov_snap_s} is older than "
                    f"base advisory DB snapshot_date {base_snapshot_date}"
                )

    has_sig = sig_p.is_file()
    has_signers = signers_p is not None and signers_p.is_file()

    if has_sig and has_signers:
        assert signers_p is not None
        claimed_id = (
            str(data.get("signing_identity")).strip()
            if isinstance(data.get("signing_identity"), str) and str(data.get("signing_identity")).strip()
            else None
        )
        eff_id, id_err = _resolve_authorized_identity(
            signers_p,
            expected_identity=exp_id,
            claimed_identity=claimed_id,
        )
        if id_err is not None or eff_id is None:
            return _fail(id_err or "untrusted signing identity", sig_checked=True)
        try:
            sig_bytes = sig_p.read_bytes()
        except OSError as exc:
            return _fail(f"failed to read advisory overlay signature {sig_p}: {exc}", sig_checked=True)
        ver = _verify_bytes_signature(
            raw_bytes,
            sig_bytes,
            signers_p,
            identity=eff_id,
            namespace=ADVISORY_OVERLAY_NAMESPACE,
            filename=ov_p.name,
        )
        if not ver.get("ok") or not ver.get("verified"):
            return _fail(
                str(ver.get("error") or f"Ed25519 advisory overlay signature verification failed ({ADVISORY_OVERLAY_NAMESPACE})"),
                sig_checked=True,
            )
        return {
            "ok": True,
            "path": str(ov_p),
            "signature_path": str(sig_p),
            "signature_checked": True,
            "verified": True,
            "namespace": ADVISORY_OVERLAY_NAMESPACE,
            "identity": eff_id,
            "unsigned_warning": None,
            "overlay": data,
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "error": None,
        }

    # Unsigned or missing allowed_signers: fail closed unless explicitly allowed for local dev
    if not allow_unsigned:
        if has_signers and not has_sig:
            return _fail(
                f"advisory overlay signature missing ({sig_p.name}); sign under namespace {ADVISORY_OVERLAY_NAMESPACE} "
                "or pass --allow-unsigned-overlay for local dev"
            )
        if has_sig and not has_signers:
            return _fail(
                f"allowed_signers file required to verify {sig_p.name} ({ADVISORY_OVERLAY_NAMESPACE}); "
                "provide --allowed-signers or pass --allow-unsigned-overlay for local dev"
            )
        return _fail(
            f"advisory overlay {ov_p.name} is unsigned; provide {sig_p.name} + allowed_signers "
            f"(namespace {ADVISORY_OVERLAY_NAMESPACE}) or pass --allow-unsigned-overlay for local dev"
        )

    warn_msg = (
        f"UNSIGNED ADVISORY OVERLAY (dev mode): loaded {ov_p.name} without Ed25519 signature verification "
        f"(--allow-unsigned-overlay). Sign overlays under namespace {ADVISORY_OVERLAY_NAMESPACE} for production."
    )
    return {
        "ok": True,
        "path": str(ov_p),
        "signature_path": str(sig_p) if has_sig else None,
        "signature_checked": False,
        "verified": False,
        "namespace": ADVISORY_OVERLAY_NAMESPACE,
        "identity": None,
        "unsigned_warning": warn_msg,
        "overlay": data,
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "error": None,
    }


def validate_remote_uri_ssrf(uri: str, *, allow_loopback: bool = False) -> Tuple[bool, str]:
    """Validate a remote tracking/API URI against SSRF targets via canonical `nnharness._net.validate_remote_uri_ssrf`."""
    return _net_validate_remote_uri_ssrf(uri, allow_loopback=allow_loopback, allow_http=True)


def audit_mlflow_target(
    tracking_uri: str,
    *,
    server_version: Optional[str] = None,
    ai_gateway_enabled: Optional[bool] = None,
    webhooks_enabled: bool = False,
    allow_loopback: bool = False,
    advisory_db: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Audit an MLflow tracking server target for SSRF, path traversal, auth bypass, and AI Gateway/webhook CVEs."""
    db = advisory_db if advisory_db is not None else load_advisory_db()
    findings: List[Dict[str, Any]] = []

    ssrf_ok, ssrf_reason = validate_remote_uri_ssrf(tracking_uri, allow_loopback=allow_loopback)
    if not ssrf_ok:
        findings.append({
            "rule_id": "SSRF-REMOTE-URI",
            "category": "ssrf",
            "severity": "critical",
            "subject": tracking_uri,
            "summary": f"Tracking URI rejected by SSRF guard: {ssrf_reason}",
            "remediation": "Use a public HTTPS tracking endpoint (or explicitly enable allow_loopback for local dev).",
            "waived": False,
        })

    features = {
        "ai_gateway_enabled": bool(ai_gateway_enabled),
        "webhooks_enabled": bool(webhooks_enabled),
    }

    for cve in db.get("cves") or []:
        if normalize_pkg_name(cve.get("package", "")) != "mlflow":
            continue
        req_feat = cve.get("requires_feature")
        if req_feat and not features.get(req_feat, False):
            continue
        matched = False
        if server_version:
            matched = version_in_ranges(server_version, cve.get("affected_ranges"))
        elif req_feat and features.get(req_feat, False):
            # Fail closed when a risky feature (AI Gateway / webhooks) is enabled and version is unknown
            matched = True
        if matched:
            findings.append({
                "rule_id": str(cve["id"]),
                "category": "cve",
                "severity": str(cve.get("severity", "high")),
                "subject": f"mlflow=={server_version}" if server_version else "mlflow (unknown version)",
                "title": str(cve.get("title", "")),
                "summary": str(cve.get("summary", "")),
                "fixed_in": str(cve.get("fixed_in", "")),
                "remediation": str(cve.get("remediation", "")),
                "waived": False,
            })

    ok = ssrf_ok and not any(f["severity"] in _BLOCKING_SEVERITIES for f in findings)
    return {
        "ok": ok,
        "tracking_uri": tracking_uri,
        "ssrf_ok": ssrf_ok,
        "ssrf_reason": ssrf_reason,
        "server_version": server_version,
        "ai_gateway_enabled": bool(ai_gateway_enabled) if ai_gateway_enabled is not None else False,
        "webhooks_enabled": bool(webhooks_enabled),
        "findings": findings,
    }


# ---------------------------------------------------------------------------
# Pure-stdlib offline lockfile & manifest parsers (Python 3.8+ compatible)
# ---------------------------------------------------------------------------

def _parse_req_spec_str(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """Extract `(normalized_name, version_or_none)` from a PEP 508 requirement string via `_deps`."""
    parsed = parse_pep508_spec(raw)
    if not parsed:
        return None, None
    return parsed["name"], parsed["version"]


def _parse_uv_or_pylock_toml(path: Path) -> Tuple[Dict[str, Optional[str]], Dict[str, Any]]:
    """Parse `uv.lock` (`[[package]]`) or PEP 751 `pylock.toml` (`[[packages]]`) via `nnharness._deps`."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}, {"file": path.name, "packages": 0, "has_pep740_attestations": False, "has_hashes": False}
    return parse_uv_lock_packages(text, filename=path.name)


def _parse_pixi_lock(path: Path) -> Dict[str, Optional[str]]:
    """Parse `pixi.lock` YAML-subset entries (`- pypi:` / `- conda:` / `name:` + `version:`) in pure stdlib."""
    pkgs: Dict[str, Optional[str]] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return pkgs
    cur_name: Optional[str] = None
    cur_ver: Optional[str] = None
    wheel_re = re.compile(r"/([A-Za-z0-9][A-Za-z0-9._-]*)-(\d+[A-Za-z0-9.+_-]*)(?:-[^/]+)?\.(?:whl|tar\.gz|conda|tar\.bz2)")
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith("#"):
            continue
        if ln.startswith("- "):
            if cur_name:
                pkgs[normalize_pkg_name(cur_name)] = cur_ver
                cur_name = None
                cur_ver = None
            wm = wheel_re.search(ln)
            if wm:
                pkgs[normalize_pkg_name(wm.group(1))] = wm.group(2)
        m_n = re.match(r'^(?:-\s+)?name\s*:\s*["\']?([^"\'\s#]+)["\']?', ln)
        if m_n:
            if cur_name:
                pkgs[normalize_pkg_name(cur_name)] = cur_ver
            cur_name = m_n.group(1)
            cur_ver = None
            continue
        m_v = re.match(r'^version\s*:\s*["\']?([^"\'\s#]+)["\']?', ln)
        if m_v and cur_name:
            cur_ver = m_v.group(1)
            continue
    if cur_name:
        pkgs[normalize_pkg_name(cur_name)] = cur_ver
    return pkgs


def _parse_pyproject_toml(path: Path) -> Tuple[Dict[str, Optional[str]], Optional[str]]:
    """Extract dependencies & declared project license from `pyproject.toml` via `nnharness._deps`."""
    deps_map, proj_license = parse_pyproject_file(path)
    return {k: v.get("version") for k, v in deps_map.items()}, proj_license


def _parse_requirements_txt(path: Path, root: Optional[Path] = None) -> Dict[str, Optional[str]]:
    """Extract dependencies from `requirements*.txt` (including safe `-r`/`-c` includes) via `nnharness._deps`."""
    base_root = Path(root) if root is not None else Path(path).resolve().parent
    deps_map = parse_requirements_file(path, base_root)
    return {k: v.get("version") for k, v in deps_map.items()}


def _parse_data_manifest(path: Path) -> Dict[str, Any]:
    """Parse `experiments/data_manifest.json` (compatible with `compliance.py` and custom manifests)."""
    obj = read_json_dict(path)
    if not obj:
        return {}
    return obj


def _discover_installed_env_packages() -> Dict[str, Optional[str]]:
    """Read current Python environment packages via stdlib `importlib.metadata` (no network)."""
    out: Dict[str, Optional[str]] = {}
    try:
        import importlib.metadata as importlib_metadata  # type: ignore[attr-defined]
    except ImportError:
        return out
    try:
        for dist in importlib_metadata.distributions():
            name = dist.metadata.get("Name") if dist.metadata else None
            if name:
                out[normalize_pkg_name(name)] = dist.version
    except Exception:  # noqa: BLE001
        pass
    return out


def _collect_input_stat_fingerprint(
    root: Path,
    *,
    policy: str,
    extra_key_obj: Dict[str, Any],
    allowed_signers: Optional[Path] = None,
    advisory_overlay: Optional[Path] = None,
) -> Tuple[str, List[Path]]:
    """Compute a fast deterministic stat fingerprint over all audit inputs for `--tier dev-fast` caching."""
    cand_paths: List[Path] = [
        root / "uv.lock",
        root / "pylock.toml",
        root / "pixi.lock",
        root / "pyproject.toml",
        root / "experiments" / "data_manifest.json",
        root / WAIVERS_REL,
        root / (WAIVERS_REL + ".sig"),
        Path(allowed_signers) if allowed_signers is not None else (root / ALLOWED_SIGNERS_REL),
    ]
    if advisory_overlay is not None:
        ov_p = Path(advisory_overlay)
        cand_paths.append(ov_p)
        cand_paths.append(ov_p.with_name(ov_p.name + ".sig"))
    for req in sorted(root.glob("requirements*.txt")):
        cand_paths.append(req)
    for txt in sorted(root.glob("*.txt")):
        if txt not in cand_paths:
            cand_paths.append(txt)

    stat_rows: List[Tuple[str, int, int]] = []
    existing: List[Path] = []
    for p in cand_paths:
        try:
            st = os.stat(p)
            stat_rows.append((str(p), int(st.st_size), int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))))
            existing.append(p)
        except OSError:
            stat_rows.append((str(p), -1, -1))

    blob = json.dumps(
        {"policy": policy, "stats": stat_rows, "extra": extra_key_obj},
        sort_keys=True,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest(), existing


# ---------------------------------------------------------------------------
# Signed & Expiring Operator Waivers
# ---------------------------------------------------------------------------

def add_waiver(
    root: Path,
    *,
    rule_id: str,
    reason: str,
    expires: str,
    operator: str,
    sign_key: Optional[Path] = None,
    identity: str = signing.DEFAULT_IDENTITY,
) -> Dict[str, Any]:
    """Add an expiring, auditable (and optionally Ed25519-signed) waiver to `.claude/state/waivers.json`.

    Rejects empty `rule_id`/`reason`/`operator` and invalid or already-expired `expires` (`YYYY-MM-DD`).
    Optionally signs via `signing.sign_file(..., namespace=WAIVER_NAMESPACE)` and anchors `"waiver_added"`
    in `.claude/state/integrity.jsonl`.
    """
    root_p = Path(root).resolve()
    rid = str(rule_id or "").strip()
    rsn = str(reason or "").strip()
    op = str(operator or "").strip()
    exp_s = str(expires or "").strip()

    if not rid:
        return {"ok": False, "error": "rule_id must be non-empty"}
    if not rsn:
        return {"ok": False, "error": "reason must be non-empty"}
    if not op:
        return {"ok": False, "error": "operator must be non-empty"}
    exp_date = parse_iso_date(exp_s)
    if exp_date is None:
        return {"ok": False, "error": f"expires must be ISO date YYYY-MM-DD, got {expires!r}"}
    today = _today_utc()
    if exp_date < today:
        return {
            "ok": False,
            "error": f"waiver expiry {exp_s} is in the past (UTC today is {today.isoformat()})",
        }

    waivers_p = root_p / WAIVERS_REL
    existing = read_json_dict(waivers_p) or {}
    waivers_list = list(existing.get("waivers") or []) if isinstance(existing.get("waivers"), list) else []

    entry: Dict[str, Any] = {
        "rule_id": rid,
        "reason": rsn,
        "expires": exp_s,
        "operator": op,
        "created_at": iso_now(),
    }
    if sign_key is not None:
        if not signing._valid_identity(identity):
            return {"ok": False, "error": f"invalid signing identity {identity!r}"}
        entry["identity"] = identity
    # Replace any previous waiver for the same rule_id so the file stays canonical and unambiguous
    waivers_list = [w for w in waivers_list if not (isinstance(w, dict) and str(w.get("rule_id", "")).upper() == rid.upper())]
    waivers_list.append(entry)

    doc: Dict[str, Any] = {
        "schema": WAIVERS_SCHEMA,
        "updated_at": iso_now(),
        "waivers": waivers_list,
    }
    if sign_key is not None:
        doc["signing_identity"] = identity
    atomic_write_json(waivers_p, doc)
    waivers_sha = sha256_file(waivers_p)

    sig_path_str: Optional[str] = None
    if sign_key is not None:
        sig_res = signing.sign_file(
            waivers_p,
            Path(sign_key),
            identity=identity,
            namespace=WAIVER_NAMESPACE,
        )
        if not sig_res.get("ok"):
            return {
                "ok": False,
                "error": f"waiver signing failed: {sig_res.get('error')}",
                "waivers_path": str(waivers_p),
            }
        sig_path_str = str(sig_res["signature"])

    # Never write raw email PII into the immutable hash-chained integrity.jsonl
    # (export_capsule must never mutate integrity.jsonl rows post-hoc).
    op_sha = hashlib.sha256(op.encode("utf-8")).hexdigest()
    safe_op = "[REDACTED:EMAIL]" if "@" in op else op
    reason_sha = hashlib.sha256(rsn.encode("utf-8")).hexdigest()
    seq: Optional[int] = None
    try:
        ev = integrity.append_integrity_event(
            root_p,
            "waiver_added",
            {
                "rule_id": rid,
                "expires": exp_s,
                "operator": safe_op,
                "operator_sha256": op_sha,
                "reason_sha256": reason_sha,
                "waivers_sha256": waivers_sha,
                "signed": sig_path_str is not None,
                "namespace": WAIVER_NAMESPACE if sig_path_str is not None else None,
            },
        )
        seq = ev.get("seq")
    except Exception:  # noqa: BLE001
        seq = None

    return {
        "ok": True,
        "waiver": entry,
        "waivers_path": str(waivers_p),
        "waivers_sha256": waivers_sha,
        "signature_path": sig_path_str,
        "identity": identity if sig_path_str is not None else None,
        "namespace": WAIVER_NAMESPACE if sig_path_str is not None else None,
        "integrity_seq": seq,
    }


def _load_and_validate_waivers(
    root: Path,
    *,
    allowed_signers: Optional[Path] = None,
    identity: Optional[str] = None,
) -> Dict[str, Any]:
    """Load `.claude/state/waivers.json`, verify Ed25519 signature if `allowed_signers` exists, and partition active vs expired."""
    waivers_p = root / WAIVERS_REL
    if not waivers_p.is_file():
        return {
            "exists": False,
            "signature_checked": False,
            "signature_ok": True,
            "signature_error": None,
            "active": {},
            "expired": [],
        }

    doc = read_json_dict(waivers_p)
    if doc is None or not isinstance(doc.get("waivers"), list):
        return {
            "exists": True,
            "signature_checked": False,
            "signature_ok": False,
            "signature_error": "waivers.json is unreadable or malformed",
            "active": {},
            "expired": [],
        }

    signers_p = Path(allowed_signers) if allowed_signers is not None else (root / ALLOWED_SIGNERS_REL)
    sig_checked = False
    sig_ok = True
    sig_err: Optional[str] = None
    if signers_p.is_file():
        sig_checked = True
        sig_p = waivers_p.with_name(waivers_p.name + ".sig")
        if not sig_p.is_file():
            sig_ok = False
            sig_err = f"allowed_signers is configured ({signers_p.name}) but {sig_p.name} is missing"
        else:
            eff_id: Optional[str] = None
            if identity is not None:
                eff_id = str(identity).strip()
            else:
                doc_id = doc.get("signing_identity")
                if isinstance(doc_id, str) and doc_id.strip():
                    eff_id = doc_id.strip()
                else:
                    for item in reversed(doc["waivers"]):
                        if isinstance(item, dict) and isinstance(item.get("identity"), str) and item["identity"].strip():
                            eff_id = item["identity"].strip()
                            break
                if not eff_id:
                    eff_id = signing.DEFAULT_IDENTITY
            if not signing._valid_identity(eff_id):
                sig_ok = False
                sig_err = f"invalid signing identity {eff_id!r}"
            else:
                ver = signing.verify_signature(
                    waivers_p,
                    sig_p,
                    signers_p,
                    identity=eff_id,
                    namespace=WAIVER_NAMESPACE,
                )
                if not ver.get("ok") or not ver.get("verified"):
                    sig_ok = False
                    sig_err = str(ver.get("error") or "Ed25519 waiver signature verification failed")

    if not sig_ok:
        return {
            "exists": True,
            "signature_checked": sig_checked,
            "signature_ok": False,
            "signature_error": sig_err,
            "active": {},
            "expired": [],
        }

    today = _today_utc()
    active: Dict[str, Dict[str, Any]] = {}
    expired: List[Dict[str, Any]] = []
    for item in doc["waivers"]:
        if not isinstance(item, dict):
            continue
        rid = str(item.get("rule_id") or "").strip()
        exp_s = str(item.get("expires") or "").strip()
        rsn = str(item.get("reason") or "").strip()
        op = str(item.get("operator") or "").strip()
        if not rid:
            continue
        exp_d = parse_iso_date(exp_s)
        if exp_d is None or exp_d < today or not rsn or not op:
            expired.append({
                "rule_id": rid,
                "expires": exp_s,
                "operator": op,
                "reason": rsn,
                "status": "expired" if (exp_d is not None and exp_d < today) else "invalid",
            })
        else:
            active[rid.upper()] = {
                "rule_id": rid,
                "expires": exp_s,
                "operator": op,
                "reason": rsn,
                "signed": sig_checked and sig_ok,
            }

    return {
        "exists": True,
        "signature_checked": sig_checked,
        "signature_ok": True,
        "signature_error": None,
        "active": active,
        "expired": expired,
    }


# ---------------------------------------------------------------------------
# Main Offline Stack Auditor (`audit_stack`)
# ---------------------------------------------------------------------------

def _classify_explicit_license(lic_str: str) -> Optional[Tuple[str, str, str]]:
    """Return `(rule_id, category, severity_commercial)` for an explicit license string, or None if permissive."""
    raw = str(lic_str or "").strip()
    low = raw.lower()
    if low in _UNKNOWN_LICENSE_TOKENS:
        return ("OSPO-UNKNOWN-LICENSE", "unknown_license", "high")
    if "agpl" in low:
        return ("OSPO-LICENSE-AGPL", "agpl", "critical")
    if "bsl" in low or "busl" in low:
        return ("OSPO-LICENSE-BSL", "bsl", "high")
    if "cc-by-nc" in low or "non-commercial" in low or "noncommercial" in low:
        return ("OSPO-NC-CC-BY-NC", "non_commercial", "critical")
    if "apple-sample" in low or "sample code license" in low:
        return ("OSPO-SAMPLE-CUT-CROSS-ENTROPY", "restrictive_sample", "high")
    if "odc-by" in low:
        return ("OSPO-SPLIT-ODC-BY", "split_dataset_terms", "medium")
    if "nvidia-open-model" in low or "nvidia open model" in low:
        return ("OSPO-SPLIT-NVIDIA-OPEN-MODEL", "split_model_terms", "medium")
    return None


def _canonical_db_sha256(doc: Dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(doc, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def audit_stack(
    root: Path,
    *,
    policy: str = "commercial",
    tier: str = "prod-verified",
    advisory_db: Optional[Dict[str, Any]] = None,
    advisory_db_path: Optional[Path] = None,
    advisory_overlay: Optional[Path] = None,
    allow_unsigned_overlay: bool = False,
    max_advisory_age_days: int = DEFAULT_ADVISORY_MAX_AGE_DAYS,
    warn_advisory_age_days: int = DEFAULT_ADVISORY_WARN_AGE_DAYS,
    allow_stale_advisories: bool = False,
    now_date: Optional[Any] = None,
    packages: Optional[Any] = None,
    licenses: Optional[Any] = None,
    models: Optional[Sequence[str]] = None,
    datasets: Optional[Sequence[str]] = None,
    tracking_uri: Optional[str] = None,
    mlflow_version: Optional[str] = None,
    ai_gateway_enabled: Optional[bool] = None,
    webhooks_enabled: bool = False,
    allow_loopback: bool = False,
    write_state: bool = True,
    allowed_signers: Optional[Path] = None,
    identity: Optional[str] = None,
    scan_env: Optional[bool] = None,
) -> Dict[str, Any]:
    """Run offline ML stack CVE, OSPO 4-rule license firewall, SSRF, advisory freshness, overlay, and signed waiver audit."""
    t0 = time.perf_counter()
    pol = str(policy or "commercial").strip().lower()
    if pol not in _VALID_POLICIES:
        raise ValueError(f"policy must be one of {_VALID_POLICIES}, got {policy!r}")
    ver_tier = str(tier or "prod-verified").strip().lower()
    if ver_tier not in _VALID_TIERS:
        raise ValueError(f"tier must be one of {_VALID_TIERS}, got {tier!r}")

    root_p = Path(root).resolve()
    eff_now_date = _coerce_date(now_date)
    eff_signers = Path(allowed_signers) if allowed_signers is not None else (
        (root_p / ALLOWED_SIGNERS_REL) if (root_p / ALLOWED_SIGNERS_REL).is_file() else None
    )

    advisory_db_source = "bundled"
    custom_db_untrusted = False
    custom_db_detail: Optional[str] = None
    bundled_paths = {_BUNDLED_ADVISORIES_CANONICAL.resolve(), _BUNDLED_ADVISORIES_LEGACY.resolve()}

    if advisory_db_path is not None:
        db_p = Path(advisory_db_path).resolve()
        if db_p in bundled_paths:
            db = advisory_db if advisory_db is not None else load_advisory_db(db_p)
        else:
            db_sig_p = db_p.with_name(db_p.name + ".sig")
            verified_custom = False
            if (
                not is_reparse_or_symlink(Path(advisory_db_path))
                and db_p.is_file()
                and db_sig_p.is_file()
                and not is_reparse_or_symlink(db_sig_p)
                and eff_signers is not None
                and eff_signers.is_file()
            ):
                raw_db_bytes = db_p.read_bytes()
                parsed_db = safe_json_loads(raw_db_bytes)
                if isinstance(parsed_db, dict) and parsed_db.get("schema") == ADVISORY_SCHEMA:
                    claimed_db_id = (
                        str(parsed_db.get("signing_identity")).strip()
                        if isinstance(parsed_db.get("signing_identity"), str) and str(parsed_db.get("signing_identity")).strip()
                        else None
                    )
                    db_eff_id, db_id_err = _resolve_authorized_identity(
                        eff_signers.resolve(),
                        expected_identity=identity,
                        claimed_identity=claimed_db_id,
                    )
                    if db_id_err is None and db_eff_id is not None:
                        db_ver = _verify_bytes_signature(
                            raw_db_bytes,
                            db_sig_p.read_bytes(),
                            eff_signers.resolve(),
                            identity=db_eff_id,
                            namespace=ADVISORY_OVERLAY_NAMESPACE,
                            filename=db_p.name,
                        )
                        if db_ver.get("ok") and db_ver.get("verified"):
                            verified_custom = True
                            db = parsed_db
            if verified_custom:
                advisory_db_source = "custom_verified"
            else:
                db = advisory_db if advisory_db is not None else load_advisory_db(db_p)
                advisory_db_source = "custom_untrusted"
                custom_db_untrusted = True
                custom_db_detail = (
                    f"Custom --advisory-db ({db_p.name}) is not cryptographically signed under "
                    f"{ADVISORY_OVERLAY_NAMESPACE} with allowed_signers."
                )
    elif advisory_db is not None:
        db = advisory_db
        try:
            bundled_db = load_advisory_db()
            if _canonical_db_sha256(db) != _canonical_db_sha256(bundled_db):
                advisory_db_source = "custom_untrusted"
                custom_db_untrusted = True
                custom_db_detail = "In-memory custom advisory_db differs from bundled verified advisories."
        except (OSError, ValueError):
            advisory_db_source = "custom_untrusted"
            custom_db_untrusted = True
            custom_db_detail = "Custom advisory_db could not be verified against bundled advisories."
    else:
        db = load_advisory_db()

    # Optional signed (or explicitly unsigned-dev) local advisory overlay merged onto base DB
    overlay_report: Optional[Dict[str, Any]] = None
    overlay_error: Optional[str] = None
    overlay_warning: Optional[str] = None
    if advisory_overlay is not None:
        ov_res = load_advisory_overlay(
            Path(advisory_overlay),
            allowed_signers=eff_signers,
            identity=identity,
            allow_unsigned=bool(allow_unsigned_overlay),
            now_date=eff_now_date,
            base_snapshot_date=str(db.get("snapshot_date") or "") or None,
        )
        overlay_report = {
            "ok": ov_res["ok"],
            "path": ov_res["path"],
            "signature_path": ov_res["signature_path"],
            "signature_checked": ov_res["signature_checked"],
            "verified": ov_res["verified"],
            "namespace": ov_res["namespace"],
            "identity": ov_res["identity"],
            "unsigned_warning": ov_res["unsigned_warning"],
            "error": ov_res["error"],
        }
        if ov_res["ok"] and isinstance(ov_res.get("overlay"), dict):
            try:
                db = merge_advisory_overlay(db, ov_res["overlay"])
            except ValueError as exc:
                overlay_report["ok"] = False
                overlay_report["error"] = str(exc)
                overlay_error = str(exc)
            else:
                overlay_warning = ov_res.get("unsigned_warning")
        else:
            overlay_error = str(ov_res.get("error") or "advisory overlay verification failed")

    # Evaluate advisory DB freshness against snapshot_date (including future-date rejection!)
    freshness = check_advisory_freshness(
        db,
        max_age_days=max_advisory_age_days,
        warn_age_days=warn_advisory_age_days,
        allow_stale=bool(allow_stale_advisories),
        now_date=eff_now_date,
    )

    # Fast cache path for `--tier dev-fast` (includes canonical advisory_db SHA-256 and returns deep copies)
    db_sha256 = _canonical_db_sha256(db)
    cache_key_obj = {
        "packages": packages,
        "licenses": licenses,
        "models": list(models) if models is not None else None,
        "datasets": list(datasets) if datasets is not None else None,
        "tracking_uri": tracking_uri,
        "mlflow_version": mlflow_version,
        "ai_gateway_enabled": ai_gateway_enabled,
        "webhooks_enabled": webhooks_enabled,
        "allow_loopback": allow_loopback,
        "identity": identity,
        "scan_env": scan_env,
        "snapshot_date": db.get("snapshot_date"),
        "advisory_db_sha256": db_sha256,
        "advisory_db_source": advisory_db_source,
        "advisory_overlay": str(advisory_overlay) if advisory_overlay is not None else None,
        "allow_unsigned_overlay": bool(allow_unsigned_overlay),
        "max_advisory_age_days": int(max_advisory_age_days),
        "warn_advisory_age_days": int(warn_advisory_age_days),
        "allow_stale_advisories": bool(allow_stale_advisories),
        "utc_date": eff_now_date.isoformat(),
    }
    fp_hex, _ = _collect_input_stat_fingerprint(
        root_p,
        policy=pol,
        extra_key_obj=cache_key_obj,
        allowed_signers=allowed_signers,
        advisory_overlay=advisory_overlay,
    )
    cache_slot = f"{root_p}::{pol}"
    if ver_tier == "dev-fast":
        cached = _DEV_FAST_CACHE.get(cache_slot)
        if cached is not None and cached[0] == fp_hex:
            res_cached = copy.deepcopy(cached[1])
            res_cached["cache_hit"] = True
            res_cached["verification_tier"] = "dev-fast"
            res_cached["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return res_cached

    # 1. Discover packages, lockfile PEP 740 provenance, licenses, models, datasets (100% offline!)
    pkg_versions: Dict[str, Optional[str]] = {}
    pkg_specifiers: Dict[str, List[Tuple[str, str]]] = {}
    lock_pinned: Set[str] = set()
    sources: List[str] = []
    lockfile_meta: List[Dict[str, Any]] = []
    manifest_licenses: Dict[str, str] = {}
    manifest_models: List[str] = []
    manifest_datasets: List[str] = []

    def _record_parsed_dep(name: str, ver: Optional[str], specs: Optional[Sequence[Tuple[str, str]]] = None) -> None:
        if name not in pkg_versions or (pkg_versions[name] is None and ver is not None):
            pkg_versions[name] = ver
        if specs and name not in lock_pinned:
            cur_s = pkg_specifiers.setdefault(name, [])
            for sp in specs:
                if sp not in cur_s:
                    cur_s.append(sp)

    if packages is not None:
        sources.append("explicit:packages")
        if isinstance(packages, dict):
            for k, v in packages.items():
                norm = normalize_pkg_name(k)
                if norm:
                    pkg_versions[norm] = str(v).strip() if v is not None else None
        elif isinstance(packages, (list, tuple, set)):
            for item in packages:
                parsed = parse_pep508_spec(str(item))
                if parsed:
                    _record_parsed_dep(parsed["name"], parsed["version"], parsed.get("specifiers"))
    else:
        for lf_name in ("pylock.toml", "uv.lock"):
            lfp = root_p / lf_name
            if lfp.is_file():
                found_p, meta_p = _parse_uv_or_pylock_toml(lfp)
                for k, v in found_p.items():
                    if k not in pkg_versions or (pkg_versions[k] is None and v is not None):
                        pkg_versions[k] = v
                    if v is not None:
                        lock_pinned.add(k)
                sources.append(lf_name)
                lockfile_meta.append(meta_p)
        pixi_p = root_p / "pixi.lock"
        if pixi_p.is_file():
            for k, v in _parse_pixi_lock(pixi_p).items():
                if k not in pkg_versions or (pkg_versions[k] is None and v is not None):
                    pkg_versions[k] = v
                if v is not None:
                    lock_pinned.add(k)
            sources.append("pixi.lock")
        for req_p in sorted(root_p.glob("requirements*.txt")):
            req_deps = parse_requirements_file(req_p, root_p)
            for k, entry in req_deps.items():
                _record_parsed_dep(k, entry.get("version"), entry.get("specifiers"))
            sources.append(req_p.name)
        pyp_p = root_p / "pyproject.toml"
        if pyp_p.is_file():
            try:
                pyp_text = pyp_p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pyp_text = ""
            pyp_deps, proj_lic = parse_pyproject_dependencies(pyp_text)
            for k, entry in pyp_deps.items():
                _record_parsed_dep(k, entry.get("version"), entry.get("specifiers"))
            if proj_lic:
                manifest_licenses["project"] = proj_lic
            sources.append("pyproject.toml")

        # Scan current environment via importlib.metadata if explicitly requested or if project has no lockfiles/inputs
        has_any_explicit = any(x is not None for x in (licenses, models, datasets, tracking_uri, mlflow_version))
        should_scan_env = bool(scan_env) if scan_env is not None else (not sources and not has_any_explicit)
        if should_scan_env:
            env_pkgs = _discover_installed_env_packages()
            for k, v in env_pkgs.items():
                if k not in pkg_versions:
                    pkg_versions[k] = v
            sources.append("importlib.metadata")

    # Data manifest (`experiments/data_manifest.json`)
    dm_path = root_p / "experiments" / "data_manifest.json"
    if dm_path.is_file():
        dm = _parse_data_manifest(dm_path)
        if dm:
            sources.append("experiments/data_manifest.json")
            if "data_license" in dm:
                manifest_licenses["dataset:data_manifest"] = str(dm.get("data_license") or "")
            if "model_weight_license" in dm:
                manifest_licenses["model_weight:data_manifest"] = str(dm.get("model_weight_license") or "")
            if "code_license" in dm:
                manifest_licenses["code:data_manifest"] = str(dm.get("code_license") or "")
            if isinstance(dm.get("models"), list):
                manifest_models.extend(str(m) for m in dm["models"] if m)
            if isinstance(dm.get("datasets"), list):
                manifest_datasets.extend(str(d) for d in dm["datasets"] if d)
            if isinstance(dm.get("licenses"), dict):
                for lk, lv in dm["licenses"].items():
                    manifest_licenses[str(lk)] = str(lv or "")

    # Merge explicit licenses, models, datasets
    all_licenses: Dict[str, str] = dict(manifest_licenses)
    if isinstance(licenses, dict):
        for lk, lv in licenses.items():
            all_licenses[str(lk)] = "" if lv is None else str(lv)
    elif isinstance(licenses, (list, tuple, set)):
        for idx, lv in enumerate(licenses):
            all_licenses[f"license[{idx}]"] = "" if lv is None else str(lv)

    all_models: List[str] = list(manifest_models) + [str(m) for m in (models or []) if m]
    all_datasets: List[str] = list(manifest_datasets) + [str(d) for d in (datasets or []) if d]

    findings: List[Dict[str, Any]] = []
    seen_finding_keys: Set[Tuple[str, str]] = set()

    def _add_finding(item: Dict[str, Any]) -> None:
        key = (str(item.get("rule_id", "")), str(item.get("subject", "")))
        if key not in seen_finding_keys:
            seen_finding_keys.add(key)
            findings.append(item)

    if custom_db_untrusted:
        _add_finding({
            "rule_id": "UNTRUSTED-CUSTOM-ADVISORY-DB",
            "category": "supply_chain",
            "severity": "critical" if ver_tier == "prod-verified" else "medium",
            "subject": str(advisory_db_path) if advisory_db_path is not None else "custom:advisory_db",
            "summary": custom_db_detail or "Untrusted custom advisory DB supplied without cryptographic verification.",
            "remediation": (
                "Use the bundled verified advisory DB (with signed --advisory-overlay) or sign the custom DB under "
                f"{ADVISORY_OVERLAY_NAMESPACE} and verify with --allowed-signers."
            ),
            "waived": False,
        })

    if advisory_overlay is not None and overlay_report is not None:
        if overlay_error is not None:
            _add_finding({
                "rule_id": "INVALID_ADVISORY_OVERLAY",
                "category": "supply_chain",
                "severity": "critical",
                "subject": str(advisory_overlay),
                "summary": f"Advisory overlay rejected ({ADVISORY_OVERLAY_NAMESPACE}): {overlay_error}",
                "remediation": (
                    f"Sign {Path(advisory_overlay).name} with an authorized Ed25519 key under namespace "
                    f"{ADVISORY_OVERLAY_NAMESPACE} and verify against allowed_signers, or pass --allow-unsigned-overlay for local dev."
                ),
                "waived": False,
            })
        else:
            sources.append(f"overlay:{Path(advisory_overlay).name}")
            if overlay_warning:
                _add_finding({
                    "rule_id": "UNSIGNED-ADVISORY-OVERLAY",
                    "category": "supply_chain",
                    "severity": "critical" if ver_tier == "prod-verified" else "medium",
                    "subject": str(advisory_overlay),
                    "summary": (
                        f"BLOCKED under prod-verified: {overlay_warning}"
                        if ver_tier == "prod-verified"
                        else overlay_warning
                    ),
                    "remediation": f"Sign the overlay under namespace {ADVISORY_OVERLAY_NAMESPACE} and provide allowed_signers.",
                    "waived": False,
                })
    elif allow_unsigned_overlay and ver_tier == "prod-verified":
        _add_finding({
            "rule_id": "UNSIGNED-ADVISORY-OVERLAY",
            "category": "supply_chain",
            "severity": "critical",
            "subject": "--allow-unsigned-overlay",
            "summary": "--allow-unsigned-overlay is forbidden under --tier prod-verified.",
            "remediation": f"Remove --allow-unsigned-overlay and sign overlays under {ADVISORY_OVERLAY_NAMESPACE}.",
            "waived": False,
        })

    if freshness.get("status") == "future_snapshot_date_rejected":
        _add_finding({
            "rule_id": "FUTURE_SNAPSHOT_DATE",
            "category": "supply_chain",
            "severity": "critical",
            "subject": f"advisories.json (snapshot={freshness['snapshot_date']}, now={freshness['now_date']})",
            "summary": freshness["message"],
            "remediation": "Supply an advisory DB or signed overlay whose snapshot_date is not more than 2 days in the future.",
            "waived": False,
        })
    elif freshness["stale_exceeded"]:
        if ver_tier == "prod-verified" and not allow_stale_advisories:
            _add_finding({
                "rule_id": "ADVISORY-DB-STALE",
                "category": "supply_chain",
                "severity": "high",
                "subject": f"advisories.json (snapshot={freshness['snapshot_date']}, age={freshness['age_days']}d)",
                "summary": freshness["message"],
                "remediation": "Refresh via --advisory-overlay <signed.json> or pass --allow-stale-advisories for explicit air-gap acknowledgement.",
                "waived": False,
            })
        else:
            _add_finding({
                "rule_id": "ADVISORY-DB-STALE-ACKNOWLEDGED" if allow_stale_advisories else "ADVISORY-DB-STALE-WARNING",
                "category": "supply_chain",
                "severity": "info" if allow_stale_advisories else "medium",
                "subject": f"advisories.json (snapshot={freshness['snapshot_date']}, age={freshness['age_days']}d)",
                "summary": freshness["message"],
                "remediation": "Refresh bundled advisories or supply a signed --advisory-overlay when connectivity allows.",
                "waived": False,
            })
    elif freshness["stale_warning"]:
        _add_finding({
            "rule_id": "ADVISORY-DB-STALE-WARNING",
            "category": "supply_chain",
            "severity": "medium",
            "subject": f"advisories.json (snapshot={freshness['snapshot_date']}, age={freshness['age_days']}d)",
            "summary": freshness["message"],
            "remediation": "Refresh bundled advisories or apply a signed --advisory-overlay.",
            "waived": False,
        })

    # 2. Package CVE & bug checks
    features = {
        "ai_gateway_enabled": bool(ai_gateway_enabled),
        "webhooks_enabled": bool(webhooks_enabled),
    }
    for cve in db.get("cves") or []:
        pkg = normalize_pkg_name(cve.get("package", ""))
        if pkg not in pkg_versions:
            continue
        req_feat = cve.get("requires_feature")
        if req_feat and not features.get(req_feat, False):
            continue
        ver = pkg_versions[pkg]
        specs = pkg_specifiers.get(pkg)
        if _package_matches_ranges(ver, specs, cve.get("affected_ranges")):
            _add_finding({
                "rule_id": str(cve["id"]),
                "category": "cve",
                "severity": str(cve.get("severity", "high")),
                "subject": _format_pkg_subject(pkg, ver, specs),
                "title": str(cve.get("title", "")),
                "summary": str(cve.get("summary", "")),
                "fixed_in": str(cve.get("fixed_in", "")),
                "remediation": str(cve.get("remediation", "")),
                "waived": False,
            })

    # 3. MLflow remote tracking URI & server audit (if tracking_uri or mlflow_version passed)
    mlflow_report: Optional[Dict[str, Any]] = None
    eff_mlflow_ver = mlflow_version or pkg_versions.get("mlflow")
    if tracking_uri is not None:
        mlflow_report = audit_mlflow_target(
            tracking_uri,
            server_version=eff_mlflow_ver,
            ai_gateway_enabled=ai_gateway_enabled,
            webhooks_enabled=webhooks_enabled,
            allow_loopback=allow_loopback,
            advisory_db=db,
        )
        for mf in mlflow_report["findings"]:
            _add_finding(dict(mf))
    elif mlflow_version is not None and "mlflow" not in pkg_versions:
        # Server version explicitly passed without tracking_uri
        for cve in db.get("cves") or []:
            if normalize_pkg_name(cve.get("package", "")) != "mlflow":
                continue
            req_feat = cve.get("requires_feature")
            if req_feat and not features.get(req_feat, False):
                continue
            if version_in_ranges(mlflow_version, cve.get("affected_ranges")):
                _add_finding({
                    "rule_id": str(cve["id"]),
                    "category": "cve",
                    "severity": str(cve.get("severity", "high")),
                    "subject": f"mlflow=={mlflow_version}",
                    "title": str(cve.get("title", "")),
                    "summary": str(cve.get("summary", "")),
                    "fixed_in": str(cve.get("fixed_in", "")),
                    "remediation": str(cve.get("remediation", "")),
                    "waived": False,
                })

    # 4. 4-Rule OSPO License Firewall (packages, models, datasets, explicit licenses)
    norm_models = {normalize_pkg_name(m): m for m in all_models}
    norm_datasets = {normalize_pkg_name(d): d for d in all_datasets}
    norm_lic_vals = {k: str(v).strip() for k, v in all_licenses.items()}

    for rule in db.get("license_rules") or []:
        rid = str(rule["id"])
        subj_norm = normalize_pkg_name(rule.get("subject", ""))
        kind = str(rule.get("kind", "package"))
        sev = str(rule.get("severity_commercial", "high")) if pol == "commercial" else str(rule.get("severity_research", "info"))
        if pol == "internal" and rule.get("category") in ("agpl", "bsl"):
            sev = "medium"

        matched_subject: Optional[str] = None
        if kind == "package" and subj_norm in pkg_versions:
            ver = pkg_versions[subj_norm]
            specs = pkg_specifiers.get(subj_norm)
            ranges = rule.get("affected_ranges")
            if not ranges or _package_matches_ranges(ver, specs, ranges):
                matched_subject = _format_pkg_subject(subj_norm, ver, specs)
        elif kind == "model":
            for nm, orig in norm_models.items():
                if nm == subj_norm or subj_norm in nm:
                    matched_subject = f"model:{orig}"
                    break
            if matched_subject is None and subj_norm in pkg_versions:
                matched_subject = f"package:{subj_norm}"
        elif kind == "dataset":
            for nd, orig in norm_datasets.items():
                if nd == subj_norm or subj_norm in nd:
                    matched_subject = f"dataset:{orig}"
                    break
        elif kind == "license":
            for lk, lv in norm_lic_vals.items():
                if subj_norm in normalize_pkg_name(lv):
                    matched_subject = f"{lk}={lv}"
                    break

        if matched_subject is not None:
            _add_finding({
                "rule_id": rid,
                "category": f"ospo:{rule.get('category', 'license')}",
                "severity": sev,
                "subject": matched_subject,
                "license": str(rule.get("license", "")),
                "summary": str(rule.get("summary", "")),
                "remediation": str(rule.get("recommendation", "")),
                "waived": False,
            })

    # Rule 4: Explicit license strings (UNKNOWN fails closed under commercial; AGPL/BSL/NC/split terms checked)
    for lk, lv in norm_lic_vals.items():
        cls = _classify_explicit_license(lv)
        if cls is None:
            continue
        rid, cat, sev_comm = cls
        sev = sev_comm if pol == "commercial" else "info"
        if pol == "internal" and cat in ("agpl", "bsl"):
            sev = "medium"
        _add_finding({
            "rule_id": rid,
            "category": f"ospo:{cat}",
            "severity": sev,
            "subject": f"{lk}={lv or 'UNKNOWN'}",
            "license": lv or "UNKNOWN",
            "summary": (
                f"License for {lk!r} is {lv or 'UNKNOWN'} (policy={pol!r}; fail-closed on UNKNOWN under commercial)."
                if cat == "unknown_license"
                else f"Declared license {lv!r} for {lk!r} triggered OSPO rule {rid} under policy={pol!r}."
            ),
            "remediation": (
                "Declare a verified SPDX license (e.g. Apache-2.0, MIT, BSD-3-Clause) or add a signed expiring waiver."
            ),
            "waived": False,
        })

    # 5. Retired / EOL package advisories
    for ret in db.get("retired") or []:
        pkg = normalize_pkg_name(ret.get("package", ""))
        if pkg not in pkg_versions:
            continue
        ver = pkg_versions[pkg]
        specs = pkg_specifiers.get(pkg)
        ranges = ret.get("affected_ranges")
        if not ranges or _package_matches_ranges(ver, specs, ranges):
            _add_finding({
                "rule_id": str(ret["id"]),
                "category": "eol",
                "severity": str(ret.get("severity", "medium")),
                "subject": _format_pkg_subject(pkg, ver, specs),
                "summary": str(ret.get("summary", "")),
                "remediation": f"Migrate to {ret.get('replacement', 'an actively maintained replacement')}.",
                "waived": False,
            })

    # 6. PEP 740 attestation/provenance check on lockfiles (advisory info/warning on prod-verified)
    pep740_checked = bool(lockfile_meta)
    pep740_present = any(m.get("has_pep740_attestations") for m in lockfile_meta)
    if ver_tier == "prod-verified" and lockfile_meta and not pep740_present:
        _add_finding({
            "rule_id": "PEP740-PROVENANCE-MISSING",
            "category": "supply_chain",
            "severity": "info",
            "subject": ",".join(m.get("file", "") for m in lockfile_meta),
            "summary": "Lockfile does not record PEP 740 package attestations/provenance metadata.",
            "remediation": "Generate PEP 751 pylock.toml / uv.lock with PEP 740 PyPI attestation verification for prod-verified builds.",
            "waived": False,
        })

    # 7. Load, signature-verify, and apply operator waivers (EXPIRED_WAIVER & INVALID_WAIVER_SIGNATURE fail closed!)
    waiver_info = _load_and_validate_waivers(root_p, allowed_signers=allowed_signers, identity=identity)
    waivers_applied: List[Dict[str, Any]] = []
    expired_waivers: List[Dict[str, Any]] = list(waiver_info["expired"])

    if not waiver_info["signature_ok"]:
        _add_finding({
            "rule_id": "INVALID_WAIVER_SIGNATURE",
            "category": "waiver",
            "severity": "critical",
            "subject": WAIVERS_REL,
            "summary": f"Waiver signature verification failed ({WAIVER_NAMESPACE}): {waiver_info['signature_error']}",
            "remediation": "Re-sign .claude/state/waivers.json with the authorized Ed25519 key under namespace nnharness.waiver/v1.",
            "waived": False,
        })

    for exp in expired_waivers:
        _add_finding({
            "rule_id": "EXPIRED_WAIVER",
            "category": "waiver",
            "severity": "high",
            "subject": f"{exp['rule_id']} (expired {exp['expires']})",
            "expired_rule_id": exp["rule_id"],
            "expires": exp["expires"],
            "operator": exp["operator"],
            "summary": f"Operator waiver for {exp['rule_id']} expired on {exp['expires']} and is no longer valid.",
            "remediation": f"Remediate {exp['rule_id']} or record a newly reviewed & signed waiver with a future expiry date.",
            "waived": False,
        })

    non_waivable_rules = {
        "EXPIRED_WAIVER",
        "INVALID_WAIVER_SIGNATURE",
        "INVALID_ADVISORY_OVERLAY",
        "FUTURE_SNAPSHOT_DATE",
        "SSRF-REMOTE-URI",
    }
    if ver_tier == "prod-verified":
        non_waivable_rules.update({"UNSIGNED-ADVISORY-OVERLAY", "UNTRUSTED-CUSTOM-ADVISORY-DB"})

    active_waivers: Dict[str, Dict[str, Any]] = waiver_info["active"]
    for f in findings:
        rid_u = str(f.get("rule_id", "")).upper()
        if rid_u in non_waivable_rules:
            continue
        if rid_u in active_waivers:
            f["waived"] = True
            f["waiver"] = active_waivers[rid_u]
            waivers_applied.append({
                "rule_id": f["rule_id"],
                "subject": f["subject"],
                "expires": active_waivers[rid_u]["expires"],
                "operator": active_waivers[rid_u]["operator"],
            })

    # 8. Summarize & compute fail-closed `ok`
    unwaived_blocking = [
        f for f in findings
        if not f.get("waived")
        and (
            f.get("severity") in _BLOCKING_SEVERITIES
            or str(f.get("rule_id", "")).upper() in non_waivable_rules
        )
    ]
    sev_counts = {"critical": 0, "high": 0, "medium": 0, "low": 0, "info": 0}
    for f in findings:
        if not f.get("waived"):
            sv = str(f.get("severity", "info")).lower()
            sev_counts[sv] = sev_counts.get(sv, 0) + 1

    ok = len(unwaived_blocking) == 0
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    report: Dict[str, Any] = {
        "schema": AUDIT_SCHEMA,
        "ok": ok,
        "finalize_ready": bool(ok and ver_tier == "prod-verified" and not custom_db_untrusted and not overlay_warning),
        "policy": pol,
        "verification_tier": ver_tier,
        "cache_hit": False,
        "snapshot_date": str(db.get("snapshot_date", "")),
        "advisory_db_source": advisory_db_source,
        "advisory_freshness": freshness,
        "advisory_overlay": overlay_report,
        "audited_at": iso_now(),
        "audited_ts": round(time.time(), 3),
        "elapsed_ms": elapsed_ms,
        "sources": sources,
        "packages_scanned": len(pkg_versions),
        "pep740": {
            "checked": pep740_checked,
            "attestations_present": pep740_present,
            "lockfiles": lockfile_meta,
        },
        "waivers": {
            "exists": waiver_info["exists"],
            "signature_checked": waiver_info["signature_checked"],
            "signature_ok": waiver_info["signature_ok"],
            "active_count": len(active_waivers),
            "applied": waivers_applied,
            "expired": expired_waivers,
        },
        "mlflow": mlflow_report,
        "summary": {
            "total_findings": len(findings),
            "blocking_count": len(unwaived_blocking),
            "waived_count": len(waivers_applied),
            "expired_waivers_count": len(expired_waivers),
            "critical": sev_counts["critical"],
            "high": sev_counts["high"],
            "medium": sev_counts["medium"],
            "low": sev_counts["low"],
            "info": sev_counts["info"],
        },
        "findings": findings,
    }

    if write_state and (root_p / ".claude").is_dir():
        try:
            atomic_write_json(root_p / AUDIT_STATE_REL, report)
        except OSError:
            pass

    if ver_tier == "dev-fast":
        _DEV_FAST_CACHE[cache_slot] = (fp_hex, copy.deepcopy(report))

    return report


def _print_human_audit(rep: Dict[str, Any]) -> None:
    status = "PASS" if rep["ok"] else "BLOCKED"
    sm = rep["summary"]
    print(
        f"nn audit-stack [{status}] policy={rep['policy']} tier={rep['verification_tier']} "
        f"snapshot={rep['snapshot_date']} pkgs={rep['packages_scanned']} "
        f"blocking={sm['blocking_count']} waived={sm['waived_count']} ({rep['elapsed_ms']:.1f}ms)"
    )
    for f in rep.get("findings") or []:
        tag = "WAIVED" if f.get("waived") else str(f.get("severity", "info")).upper()
        print(f"  [{tag}] {f['rule_id']} ({f['subject']}): {f['summary']}")
        if f.get("remediation") and not f.get("waived"):
            print(f"         -> {f['remediation']}")


def main(argv: Optional[List[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    if raw_argv and raw_argv[0] == "waive":
        wp = argparse.ArgumentParser(
            prog="nn audit-stack waive",
            description="Record an expiring, auditable (and optionally Ed25519-signed) OSPO/CVE waiver.",
        )
        wp.add_argument("--root", default=".", help="Project root directory.")
        wp.add_argument("--rule", required=True, dest="rule_id", help="Advisory/OSPO rule ID to waive.")
        wp.add_argument("--reason", required=True, help="Explicit justification for the waiver.")
        wp.add_argument("--expires", required=True, help="Expiry date (YYYY-MM-DD, must be today or future).")
        wp.add_argument("--operator", required=True, help="Human operator email or handle approving waiver.")
        wp.add_argument("--sign-key", default=None, help="Optional Ed25519 private key path (nnharness.waiver/v1).")
        wp.add_argument("--identity", default=signing.DEFAULT_IDENTITY, help="OpenSSH signing principal.")
        wp.add_argument("--json", action="store_true", dest="as_json")
        args = wp.parse_args(raw_argv[1:])
        res = add_waiver(
            Path(args.root),
            rule_id=args.rule_id,
            reason=args.reason,
            expires=args.expires,
            operator=args.operator,
            sign_key=Path(args.sign_key) if args.sign_key else None,
            identity=args.identity,
        )
        if args.as_json:
            print(json.dumps(res, indent=2, sort_keys=True))
        else:
            if res["ok"]:
                print(f"Waiver recorded for {args.rule_id} (expires {args.expires}) in {res['waivers_path']}")
            else:
                print(f"ERROR: {res.get('error')}", file=sys.stderr)
        return 0 if res["ok"] else 1

    if raw_argv and raw_argv[0] == "audit":
        raw_argv = raw_argv[1:]

    ap = argparse.ArgumentParser(
        prog="nn audit-stack",
        description="Offline ML stack CVE, OSPO license firewall, SSRF, and signed waiver auditor.",
    )
    ap.add_argument("--root", default=".", help="Project root directory.")
    ap.add_argument("--policy", choices=_VALID_POLICIES, default="commercial")
    ap.add_argument("--tier", choices=_VALID_TIERS, default="prod-verified")
    ap.add_argument("--tracking-uri", default=None, help="Remote MLflow tracking URI to validate for SSRF/CVEs.")
    ap.add_argument("--mlflow-version", default=None, help="MLflow server version (e.g. 3.18.0).")
    ap.add_argument("--ai-gateway", action="store_true", dest="ai_gateway", help="Flag MLflow AI Gateway / LiteLLM enabled.")
    ap.add_argument("--webhooks", action="store_true", help="Flag MLflow webhooks enabled.")
    ap.add_argument("--allow-loopback", action="store_true", help="Allow localhost/127.0.0.1 tracking URIs.")
    ap.add_argument("--advisory-db", default=None, help="Custom offline advisory JSON database path.")
    ap.add_argument("--advisory-overlay", default=None, help="Local JSON advisory overlay merged onto bundled advisories (Ed25519 verified under nnharness.advisories/v1 when .sig + allowed_signers provided).")
    ap.add_argument("--allowed-signers", default=None, help="OpenSSH allowed_signers file for verifying signed waivers and advisory overlays.")
    ap.add_argument("--allow-unsigned-overlay", action="store_true", help="Allow loading an unsigned local advisory overlay in dev mode with explicit warning.")
    ap.add_argument("--max-advisory-age-days", type=int, default=DEFAULT_ADVISORY_MAX_AGE_DAYS, help="Max advisory DB age in days before failing prod-verified (default: 120).")
    ap.add_argument("--warn-advisory-age-days", type=int, default=DEFAULT_ADVISORY_WARN_AGE_DAYS, help="Advisory DB age in days before emitting stale_warning (default: 60).")
    ap.add_argument("--allow-stale-advisories", action="store_true", help="Explicitly acknowledge stale advisories for air-gapped environments (prevents prod-verified staleness failure).")
    ap.add_argument("--identity", default=None, help="Expected OpenSSH signer principal for signed waivers and advisory overlays.")
    ap.add_argument("--model", action="append", default=[], help="Model/weight identifier to check (repeatable).")
    ap.add_argument("--dataset", action="append", default=[], help="Dataset identifier to check (repeatable).")
    ap.add_argument("--no-write-state", action="store_true", help="Do not write .claude/state/audit-stack.json.")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(raw_argv)

    custom_db_p = Path(args.advisory_db) if args.advisory_db else None
    try:
        db = load_advisory_db(custom_db_p) if custom_db_p is not None else load_advisory_db()
    except (OSError, ValueError, UnicodeDecodeError, RecursionError) as exc:
        err_msg = f"failed to load advisory DB: {exc}"
        if args.as_json:
            print(json.dumps({"ok": False, "error": err_msg}, indent=2, sort_keys=True))
        else:
            print(f"ERROR: {err_msg}", file=sys.stderr)
        return 2
    rep = audit_stack(
        Path(args.root),
        policy=args.policy,
        tier=args.tier,
        advisory_db=db if custom_db_p is not None else None,
        advisory_db_path=custom_db_p,
        advisory_overlay=Path(args.advisory_overlay) if args.advisory_overlay else None,
        allow_unsigned_overlay=bool(args.allow_unsigned_overlay),
        max_advisory_age_days=int(args.max_advisory_age_days),
        warn_advisory_age_days=int(args.warn_advisory_age_days),
        allow_stale_advisories=bool(args.allow_stale_advisories),
        models=args.model or None,
        datasets=args.dataset or None,
        tracking_uri=args.tracking_uri,
        mlflow_version=args.mlflow_version,
        ai_gateway_enabled=True if args.ai_gateway else None,
        webhooks_enabled=bool(args.webhooks),
        allow_loopback=bool(args.allow_loopback),
        allowed_signers=Path(args.allowed_signers) if args.allowed_signers else None,
        identity=args.identity,
        write_state=not args.no_write_state,
    )
    if args.as_json:
        print(json.dumps(rep, indent=2, sort_keys=True))
    else:
        _print_human_audit(rep)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
