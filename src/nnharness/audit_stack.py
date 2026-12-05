"""Offline-first Enterprise OSPO License Firewall, ML Stack CVE Auditor & Signed Waivers.

Pure Python 3.8+ standard library only (zero external deps, zero network calls).
Supports:
  - Offline CVE / bug / EOL scanning against bundled `data/advisories_2026_12.json`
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
import datetime
import hashlib
import ipaddress
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse

from nnharness import integrity, signing
from nnharness._common import atomic_write_json, iso_now, read_json_dict, sha256_file

WAIVER_NAMESPACE = "nnharness.waiver/v1"
ADVISORY_SCHEMA = "nnharness.advisories/v1"
WAIVERS_SCHEMA = "nnharness.waivers/v1"
AUDIT_SCHEMA = "nnharness.audit_stack/v1"
WAIVERS_REL = ".claude/state/waivers.json"
AUDIT_STATE_REL = ".claude/state/audit-stack.json"
ALLOWED_SIGNERS_REL = ".claude/state/allowed_signers"

_BUNDLED_ADVISORIES = Path(__file__).resolve().parent / "data" / "advisories_2026_12.json"

_VALID_POLICIES = ("commercial", "research", "internal")
_VALID_TIERS = ("dev-fast", "prod-verified")
_BLOCKING_SEVERITIES = frozenset({"critical", "high"})

_NORM_PKG_RE = re.compile(r"[-_.]+")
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
_REQ_LINE_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*(.*)$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_METADATA_HOSTS = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
    "instance-data.ec2.internal",
})
_METADATA_IPS = frozenset({
    "169.254.169.254",
    "169.254.170.2",
    "fd00:ec2::254",
    "100.100.100.200",
})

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


def normalize_pkg_name(name: str) -> str:
    """PEP 503 package/subject normalization (lowercase, collapse `[-_.]+` to `-`)."""
    return _NORM_PKG_RE.sub("-", str(name or "").strip().lower()).strip("-")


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


def load_advisory_db(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load the offline advisory JSON database (defaults to bundled `data/advisories_2026_12.json`)."""
    db_path = Path(path) if path is not None else _BUNDLED_ADVISORIES
    if not db_path.is_file():
        raise FileNotFoundError(f"Advisory DB not found: {db_path}")
    data = json.loads(db_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != ADVISORY_SCHEMA:
        raise ValueError(
            f"Invalid advisory DB schema in {db_path}: expected {ADVISORY_SCHEMA!r}, got {data.get('schema') if isinstance(data, dict) else type(data).__name__!r}"
        )
    return data


def _try_parse_obfuscated_ip(host: str) -> Optional[Any]:
    """Parse standard, hex (`0x7f000001`), decimal (`2852039166`), or octal (`0177.0.0.1`) IP literals."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    # Single integer IPv4 (decimal or hex)
    if re.match(r"^(?:0x[0-9a-f]+|\d+)$", host, re.I):
        try:
            val = int(host, 0)
            if 0 <= val <= 0xFFFFFFFF:
                return ipaddress.IPv4Address(val)
        except ValueError:
            pass
    # Dotted 2/3/4-part decimal/octal/hex IPv4 forms (POSIX inet_aton: 127.1, 169.254.43518, 0177.0.0.1)
    parts = host.split(".")
    if 2 <= len(parts) <= 4 and all(re.match(r"^(?:0x[0-9a-f]+|0[0-7]*|[1-9]\d*)$", p, re.I) for p in parts):
        try:
            nums: List[int] = []
            for p in parts:
                if p.lower().startswith("0x"):
                    nums.append(int(p, 16))
                elif len(p) > 1 and p.startswith("0"):
                    nums.append(int(p, 8))
                else:
                    nums.append(int(p, 10))
            if len(nums) == 4 and all(0 <= n <= 255 for n in nums):
                return ipaddress.IPv4Address(
                    (nums[0] << 24) | (nums[1] << 16) | (nums[2] << 8) | nums[3]
                )
            if len(nums) == 3 and 0 <= nums[0] <= 255 and 0 <= nums[1] <= 255 and 0 <= nums[2] <= 0xFFFF:
                return ipaddress.IPv4Address((nums[0] << 24) | (nums[1] << 16) | nums[2])
            if len(nums) == 2 and 0 <= nums[0] <= 255 and 0 <= nums[1] <= 0xFFFFFF:
                return ipaddress.IPv4Address((nums[0] << 24) | nums[1])
        except ValueError:
            pass
    return None


def validate_remote_uri_ssrf(uri: str, *, allow_loopback: bool = False) -> Tuple[bool, str]:
    """Validate a remote tracking/API URI against SSRF targets using stdlib `ipaddress` + `urlparse`.

    Rejects non-http/https schemes, cloud metadata endpoints (`169.254.169.254`, `metadata.google.internal`),
    and private/link-local/reserved/multicast/unspecified IPs (including IPv4-mapped IPv6 and obfuscated
    integer/octal IP literals). Loopback (`127.0.0.1`, `localhost`, `::1`) is blocked unless `allow_loopback=True`.
    """
    raw = str(uri or "").strip()
    if not raw:
        return False, "empty URI"
    if any(ch in raw for ch in ("\r", "\n", "\x00")):
        return False, "URI contains forbidden control characters"
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, f"disallowed URI scheme {scheme!r} (only http/https permitted)"
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False, "URI missing hostname"

    # Strip IPv6 zone index (e.g. fe80::1%eth0)
    if "%" in host:
        host = host.split("%", 1)[0]

    if host in _METADATA_HOSTS or host in _METADATA_IPS or host.endswith(".internal"):
        return False, f"blocked cloud metadata or internal host {host!r}"

    if host == "localhost" or host.endswith(".localhost"):
        if allow_loopback:
            return True, "ok (loopback explicitly allowed)"
        return False, f"loopback host {host!r} blocked (pass allow_loopback=True for local tracking servers)"

    ip = _try_parse_obfuscated_ip(host)
    if ip is not None:
        # Unwrap IPv4-mapped (::ffff:a.b.c.d), 6to4, Teredo, and NAT64 (64:ff9b::/96) FIRST
        # so [::ffff:127.0.0.1] resolves cleanly to loopback when allow_loopback=True!
        nat64_net = ipaddress.IPv6Network("64:ff9b::/96")
        check_ips: List[Any] = []
        queue: List[Any] = [ip]
        seen_ips: Set[str] = set()
        while queue:
            cur = queue.pop(0)
            cs = str(cur)
            if cs in seen_ips:
                continue
            seen_ips.add(cs)
            if isinstance(cur, ipaddress.IPv6Address):
                if cur.ipv4_mapped is not None:
                    # Pure IPv4-mapped IPv6: evaluate the unwrapped IPv4 directly
                    queue.append(cur.ipv4_mapped)
                    continue
                if cur.sixtofour is not None:
                    queue.append(cur.sixtofour)
                if cur.teredo is not None:
                    queue.extend(cur.teredo)
                if cur in nat64_net:
                    queue.append(ipaddress.IPv4Address(int(cur) & 0xFFFFFFFF))
            check_ips.append(cur)

        all_loopback = bool(check_ips) and all(c.is_loopback for c in check_ips)
        if all_loopback:
            if allow_loopback:
                return True, "ok (loopback explicitly allowed)"
            return False, f"loopback IP {str(check_ips[0])!r} blocked (pass allow_loopback=True for local tracking servers)"

        for cur in check_ips:
            cur_s = str(cur)
            if cur_s in _METADATA_IPS:
                return False, f"blocked cloud metadata IP {cur_s!r}"
            if cur.is_loopback:
                if allow_loopback:
                    continue
                return False, f"loopback IP {cur_s!r} blocked (pass allow_loopback=True for local tracking servers)"
            if cur.is_link_local:
                return False, f"link-local IP {cur_s!r} blocked (SSRF risk)"
            if cur.is_private:
                return False, f"private/RFC1918 IP {cur_s!r} blocked (SSRF risk)"
            if cur.is_unspecified:
                return False, f"unspecified IP {cur_s!r} blocked"
            if cur.is_multicast:
                return False, f"multicast IP {cur_s!r} blocked"
            if cur.is_reserved:
                return False, f"reserved IP {cur_s!r} blocked"
            if not cur.is_global:
                return False, f"non-global/shared IP {cur_s!r} blocked (SSRF risk, e.g. RFC 6598 CGNAT)"
        return True, "ok"

    # Reject local mDNS/link-local hostnames
    if host.endswith(".local"):
        return False, f"local network host {host!r} blocked (SSRF risk)"
    if "." not in host:
        return False, f"unqualified internal hostname {host!r} blocked (SSRF risk)"
    return True, "ok"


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
    """Extract `(normalized_name, version_or_none)` from a PEP 508 requirement string."""
    s = str(raw or "").strip()
    if not s or s.startswith("#") or s.startswith("-"):
        return None, None
    # Drop inline comment and environment marker `;`
    s = s.split(" #", 1)[0].split(";", 1)[0].strip()
    if "@" in s and "==" not in s:
        name_part = s.split("@", 1)[0].strip()
        m = _REQ_LINE_RE.match(name_part)
        return (normalize_pkg_name(m.group(1)), None) if m else (None, None)
    m = _REQ_LINE_RE.match(s)
    if not m:
        return None, None
    pkg = normalize_pkg_name(m.group(1))
    rest = m.group(2).strip()
    ver: Optional[str] = None
    if rest:
        # Prefer exact `==` pin; else extract version from `<=` / `>=` / `~=` if unambiguous
        for part in rest.split(","):
            part = part.strip()
            sm = _SPEC_RE.match(part)
            if sm and sm.group(1) in ("==", "==="):
                ver = sm.group(2).strip()
                break
        if ver is None:
            for part in rest.split(","):
                part = part.strip()
                sm = _SPEC_RE.match(part)
                if sm and sm.group(1) in ("<=", ">=", "~="):
                    ver = sm.group(2).strip()
                    break
    return pkg, ver


def _parse_uv_or_pylock_toml(path: Path) -> Tuple[Dict[str, Optional[str]], Dict[str, Any]]:
    """Parse `uv.lock` (`[[package]]`) or PEP 751 `pylock.toml` (`[[packages]]`) in pure stdlib."""
    pkgs: Dict[str, Optional[str]] = {}
    has_pep740 = False
    has_hashes = False
    pkg_count = 0
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return pkgs, {"packages": 0, "has_pep740_attestations": False, "has_hashes": False}

    cur_name: Optional[str] = None
    cur_ver: Optional[str] = None
    in_pkg = False

    def _flush() -> None:
        nonlocal cur_name, cur_ver, pkg_count
        if cur_name:
            norm = normalize_pkg_name(cur_name)
            if norm:
                pkgs[norm] = cur_ver
                pkg_count += 1
        cur_name = None
        cur_ver = None

    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith("#"):
            continue
        if ln.startswith("[[") and ln.endswith("]]"):
            hdr = ln[2:-2].strip()
            if hdr in ("package", "packages"):
                _flush()
                in_pkg = True
            else:
                if in_pkg and hdr.startswith(("package.", "packages.")):
                    pass  # sub-table of current package (e.g. [[packages.wheels]])
                else:
                    _flush()
                    in_pkg = False
            continue
        if ln.startswith("[") and ln.endswith("]"):
            hdr = ln[1:-1].strip()
            if in_pkg and hdr.startswith(("package.", "packages.")):
                if "attestation" in hdr or "provenance" in hdr:
                    has_pep740 = True
            else:
                _flush()
                in_pkg = False
            continue

        low = ln.lower()
        if "attestation" in low or "provenance" in low:
            has_pep740 = True
        if "sha256" in low:
            has_hashes = True
        if not in_pkg:
            continue
        m_name = re.match(r'^name\s*=\s*["\']([^"\']+)["\']', ln)
        if m_name and cur_name is None:
            cur_name = m_name.group(1)
            continue
        m_ver = re.match(r'^version\s*=\s*["\']([^"\']+)["\']', ln)
        if m_ver and cur_ver is None:
            cur_ver = m_ver.group(1)
            continue
    _flush()
    return pkgs, {
        "file": path.name,
        "packages": pkg_count,
        "has_pep740_attestations": has_pep740,
        "has_hashes": has_hashes,
    }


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
    """Extract dependencies & declared project license from `pyproject.toml` in pure stdlib."""
    pkgs: Dict[str, Optional[str]] = {}
    proj_license: Optional[str] = None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return pkgs, None

    section = ""
    in_deps_list = False
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith("#"):
            continue
        if ln.startswith("[") and ln.endswith("]"):
            section = ln.strip("[]").strip()
            in_deps_list = False
            continue
        if section == "project":
            m_lic_str = re.match(r'^license\s*=\s*["\']([^"\']+)["\']', ln)
            if m_lic_str:
                proj_license = m_lic_str.group(1).strip()
            m_lic_tbl = re.match(r'^license\s*=\s*\{[^}]*text\s*=\s*["\']([^"\']+)["\']', ln)
            if m_lic_tbl:
                proj_license = m_lic_tbl.group(1).strip()
        if section in ("project", "project.optional-dependencies"):
            if re.match(r"^(?:dependencies|[A-Za-z0-9_-]+)\s*=\s*\[", ln) and (
                section == "project.optional-dependencies" or ln.startswith("dependencies")
            ):
                in_deps_list = True
            if in_deps_list:
                for q in re.findall(r'["\']([^"\']+)["\']', ln):
                    pkg, ver = _parse_req_spec_str(q)
                    if pkg and (pkg not in pkgs or (pkgs[pkg] is None and ver is not None)):
                        pkgs[pkg] = ver
                if "]" in ln:
                    in_deps_list = False
    return pkgs, proj_license


def _parse_requirements_txt(path: Path) -> Dict[str, Optional[str]]:
    pkgs: Dict[str, Optional[str]] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return pkgs
    for raw_ln in text.splitlines():
        pkg, ver = _parse_req_spec_str(raw_ln)
        if pkg:
            pkgs[pkg] = ver
    return pkgs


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
    for req in sorted(root.glob("requirements*.txt")):
        cand_paths.append(req)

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


def audit_stack(
    root: Path,
    *,
    policy: str = "commercial",
    tier: str = "prod-verified",
    advisory_db: Optional[Dict[str, Any]] = None,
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
    """Run offline ML stack CVE, OSPO 4-rule license firewall, SSRF, and signed waiver audit."""
    t0 = time.perf_counter()
    pol = str(policy or "commercial").strip().lower()
    if pol not in _VALID_POLICIES:
        raise ValueError(f"policy must be one of {_VALID_POLICIES}, got {policy!r}")
    ver_tier = str(tier or "prod-verified").strip().lower()
    if ver_tier not in _VALID_TIERS:
        raise ValueError(f"tier must be one of {_VALID_TIERS}, got {tier!r}")

    root_p = Path(root).resolve()
    db = advisory_db if advisory_db is not None else load_advisory_db()

    # Fast cache path for `--tier dev-fast`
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
        "utc_date": _today_utc().isoformat(),
    }
    fp_hex, _ = _collect_input_stat_fingerprint(
        root_p, policy=pol, extra_key_obj=cache_key_obj, allowed_signers=allowed_signers
    )
    cache_slot = f"{root_p}::{pol}"
    if ver_tier == "dev-fast":
        cached = _DEV_FAST_CACHE.get(cache_slot)
        if cached is not None and cached[0] == fp_hex:
            res_cached = dict(cached[1])
            res_cached["cache_hit"] = True
            res_cached["verification_tier"] = "dev-fast"
            res_cached["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return res_cached

    # 1. Discover packages, lockfile PEP 740 provenance, licenses, models, datasets (100% offline!)
    pkg_versions: Dict[str, Optional[str]] = {}
    sources: List[str] = []
    lockfile_meta: List[Dict[str, Any]] = []
    manifest_licenses: Dict[str, str] = {}
    manifest_models: List[str] = []
    manifest_datasets: List[str] = []

    if packages is not None:
        sources.append("explicit:packages")
        if isinstance(packages, dict):
            for k, v in packages.items():
                norm = normalize_pkg_name(k)
                if norm:
                    pkg_versions[norm] = str(v).strip() if v is not None else None
        elif isinstance(packages, (list, tuple, set)):
            for item in packages:
                pk, pv = _parse_req_spec_str(str(item))
                if pk:
                    pkg_versions[pk] = pv
    else:
        for lf_name in ("pylock.toml", "uv.lock"):
            lfp = root_p / lf_name
            if lfp.is_file():
                found_p, meta_p = _parse_uv_or_pylock_toml(lfp)
                for k, v in found_p.items():
                    if k not in pkg_versions or (pkg_versions[k] is None and v is not None):
                        pkg_versions[k] = v
                sources.append(lf_name)
                lockfile_meta.append(meta_p)
        pixi_p = root_p / "pixi.lock"
        if pixi_p.is_file():
            for k, v in _parse_pixi_lock(pixi_p).items():
                if k not in pkg_versions or (pkg_versions[k] is None and v is not None):
                    pkg_versions[k] = v
            sources.append("pixi.lock")
        for req_p in sorted(root_p.glob("requirements*.txt")):
            for k, v in _parse_requirements_txt(req_p).items():
                if k not in pkg_versions or (pkg_versions[k] is None and v is not None):
                    pkg_versions[k] = v
            sources.append(req_p.name)
        pyp_p = root_p / "pyproject.toml"
        if pyp_p.is_file():
            found_pyp, proj_lic = _parse_pyproject_toml(pyp_p)
            for k, v in found_pyp.items():
                if k not in pkg_versions or (pkg_versions[k] is None and v is not None):
                    pkg_versions[k] = v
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
        if ver and version_in_ranges(ver, cve.get("affected_ranges")):
            _add_finding({
                "rule_id": str(cve["id"]),
                "category": "cve",
                "severity": str(cve.get("severity", "high")),
                "subject": f"{pkg}=={ver}",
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
            ranges = rule.get("affected_ranges")
            if not ranges or (ver and version_in_ranges(ver, ranges)):
                matched_subject = f"{subj_norm}=={ver}" if ver else subj_norm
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
        ranges = ret.get("affected_ranges")
        if not ranges or (ver and version_in_ranges(ver, ranges)):
            _add_finding({
                "rule_id": str(ret["id"]),
                "category": "eol",
                "severity": str(ret.get("severity", "medium")),
                "subject": f"{pkg}=={ver}" if ver else pkg,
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

    active_waivers: Dict[str, Dict[str, Any]] = waiver_info["active"]
    for f in findings:
        rid_u = str(f.get("rule_id", "")).upper()
        if rid_u in ("EXPIRED_WAIVER", "INVALID_WAIVER_SIGNATURE", "SSRF-REMOTE-URI"):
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
            or f.get("rule_id") in ("EXPIRED_WAIVER", "INVALID_WAIVER_SIGNATURE", "SSRF-REMOTE-URI")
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
        "policy": pol,
        "verification_tier": ver_tier,
        "cache_hit": False,
        "snapshot_date": str(db.get("snapshot_date", "")),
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
        _DEV_FAST_CACHE[cache_slot] = (fp_hex, dict(report))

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
    ap.add_argument("--identity", default=None, help="Expected OpenSSH signer principal for signed waivers.")
    ap.add_argument("--model", action="append", default=[], help="Model/weight identifier to check (repeatable).")
    ap.add_argument("--dataset", action="append", default=[], help="Dataset identifier to check (repeatable).")
    ap.add_argument("--no-write-state", action="store_true", help="Do not write .claude/state/audit-stack.json.")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(raw_argv)

    db = load_advisory_db(Path(args.advisory_db)) if args.advisory_db else load_advisory_db()
    rep = audit_stack(
        Path(args.root),
        policy=args.policy,
        tier=args.tier,
        advisory_db=db,
        models=args.model or None,
        datasets=args.dataset or None,
        tracking_uri=args.tracking_uri,
        mlflow_version=args.mlflow_version,
        ai_gateway_enabled=True if args.ai_gateway else None,
        webhooks_enabled=bool(args.webhooks),
        allow_loopback=bool(args.allow_loopback),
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
