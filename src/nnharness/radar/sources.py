"""Hardened pure-stdlib ecosystem & research collectors for `nnharness.radar` (Python 3.8+).

Built directly on `nnharness._net` (`validate_remote_uri_ssrf`, `safe_http_fetch`,
`safe_parse_xml`) with an injectable `http_fetch` transport so 100% of connectors are
deterministically testable offline without network calls. Enforces:
- Strict HTTPS-only + domain allowlist + SSRF validation BEFORE every fetch,
- DTD/XXE/Billion-Laughs blocked XML parsing (`safe_parse_xml`),
- OSV `/v1/querybatch` chunked <= 50 PURLs/call (under the 32 MiB HTTP/1.1 cap),
- Global serial >= 3.0s rate lock on arXiv requests,
- Per-source isolated non-advancing watermarks on 402/429/5xx/network/parse errors.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote, urlencode

from .._common import iso_now
from .._deps import normalize_pkg_name
from .._net import safe_http_fetch, safe_parse_xml, validate_remote_uri_ssrf

DEFAULT_ALLOWED_DOMAINS: Tuple[str, ...] = (
    "api.osv.dev",
    "api.deps.dev",
    "pypi.org",
    "endoflife.date",
    "api.github.com",
    "packages.ecosyste.ms",
    "huggingface.co",
    "api.openalex.org",
    "api.semanticscholar.org",
    "rss.arxiv.org",
    "export.arxiv.org",
    "arxiv.org",
    "www.anthropic.com",
    "anthropic.com",
    "deepmind.google",
    "openai.com",
    "pytorch.org",
    "developer.nvidia.com",
)

MAX_OSV_BATCH_PURLS = 50
MAX_GH_GRAPHQL_REPOS = 50
DEFAULT_MAX_BYTES = 4 * 1024 * 1024
ARXIV_MIN_INTERVAL_S = 3.0

_ARXIV_LOCK = threading.Lock()
_ARXIV_LAST_MONO: Optional[float] = None

_ARXIV_ID_RE = re.compile(r"\b(\d{4}\.\d{4,5})(?:v\d+)?\b")
_GH_REPO_URL_RE = re.compile(r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", re.I)
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_VER_FROM_FILENAME_RE = re.compile(
    r"-(\d+(?:\.\d+)*(?:(?:a|b|rc|dev|post)\d+)?)(?:-[^-]+)*\.(?:whl|tar\.gz|zip|tgz)$",
    re.I,
)


def reset_arxiv_rate_limiter() -> None:
    """Reset the global arXiv pacing timestamp (primarily for deterministic unit tests)."""
    global _ARXIV_LAST_MONO
    with _ARXIV_LOCK:
        _ARXIV_LAST_MONO = None


def _strip_arxiv_version(raw: str) -> str:
    s = str(raw or "").strip()
    m = _ARXIV_ID_RE.search(s)
    return m.group(1) if m else ""


def _extract_github_repo(text: str) -> str:
    m = _GH_REPO_URL_RE.search(str(text or ""))
    if not m:
        return ""
    slug = m.group(1).rstrip(".,);:]/").replace(".git", "")
    if slug.endswith("/issues") or slug.endswith("/pulls"):
        slug = slug.rsplit("/", 1)[0]
    parts = slug.split("/")
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return ""


def _guarded_fetch(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout_s: float = 15.0,
    max_bytes: int = DEFAULT_MAX_BYTES,
    allowed_domains: Optional[Sequence[str]] = None,
    etag: Optional[str] = None,
    http_fetch: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Enforce SSRF + HTTPS-only + domain-allowlist validation BEFORE invoking `http_fetch`."""
    doms = tuple(allowed_domains) if allowed_domains is not None else DEFAULT_ALLOWED_DOMAINS
    ok_uri, reason = validate_remote_uri_ssrf(
        url,
        allow_loopback=False,
        allow_http=False,
        allowed_domains=doms,
    )
    if not ok_uri:
        return {
            "ok": False,
            "status": 0,
            "url": url,
            "final_url": url,
            "headers": {},
            "body": b"",
            "not_modified": False,
            "etag": None,
            "error": f"SSRF check rejected URI: {reason}",
        }
    fetcher = http_fetch if http_fetch is not None else safe_http_fetch
    try:
        resp = fetcher(
            url,
            method=method,
            headers=headers,
            body=body,
            timeout_s=timeout_s,
            max_bytes=max_bytes,
            allow_loopback=False,
            allow_http=False,
            allowed_domains=doms,
            etag=etag,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "status": 0,
            "url": url,
            "final_url": url,
            "headers": {},
            "body": b"",
            "not_modified": False,
            "etag": None,
            "error": f"transport error: {type(exc).__name__}: {exc}",
        }
    if not isinstance(resp, dict):
        return {
            "ok": False,
            "status": 0,
            "url": url,
            "final_url": url,
            "headers": {},
            "body": b"",
            "not_modified": False,
            "etag": None,
            "error": "invalid response object from http_fetch",
        }
    return resp


def _decode_json_body(resp: Dict[str, Any]) -> Tuple[Optional[Any], Optional[str]]:
    raw = resp.get("body", b"")
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8", errors="replace")
    else:
        text = str(raw or "")
    if not text.strip():
        return None, "empty JSON response body"
    try:
        return json.loads(text), None
    except ValueError as exc:
        return None, f"invalid JSON response: {exc}"


def _source_result(
    source: str,
    *,
    ok: bool,
    items: Optional[List[Dict[str, Any]]] = None,
    status: int = 200,
    error: Optional[str] = None,
    etag: Optional[str] = None,
    not_modified: bool = False,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "source": source,
        "ok": bool(ok),
        "degraded": not bool(ok),
        "watermark_advance": bool(ok),
        "status": int(status),
        "not_modified": bool(not_modified),
        "etag": etag,
        "error": error,
        "items": list(items or []),
        "meta": dict(meta or {}),
    }


# ------------------------------------------------------------------ 1. OSV Batch (<= 50 PURLs/call)
def _purl_to_pkg(purl: str) -> str:
    s = str(purl or "").strip()
    if s.startswith("pkg:"):
        tail = s.split("/", 1)[1] if "/" in s else s[4:]
        tail = tail.split("@", 1)[0].split("?", 1)[0]
        return normalize_pkg_name(tail)
    return normalize_pkg_name(s)


def _extract_osv_ranges(vuln: Dict[str, Any], fallback_pkg: str) -> Tuple[str, List[List[str]], Optional[str]]:
    pkg_name = fallback_pkg
    ranges_out: List[List[str]] = []
    fixed_ver: Optional[str] = None
    for aff in vuln.get("affected") or []:
        if not isinstance(aff, dict):
            continue
        pinfo = aff.get("package") if isinstance(aff.get("package"), dict) else {}
        if pinfo.get("name"):
            pkg_name = normalize_pkg_name(str(pinfo["name"]))
        for rng in aff.get("ranges") or []:
            if not isinstance(rng, dict):
                continue
            intro: Optional[str] = None
            fix: Optional[str] = None
            last_aff: Optional[str] = None
            for ev in rng.get("events") or []:
                if not isinstance(ev, dict):
                    continue
                if "introduced" in ev and ev["introduced"] not in (None, "", "0"):
                    intro = str(ev["introduced"]).strip()
                if "fixed" in ev and ev["fixed"]:
                    fix = str(ev["fixed"]).strip()
                    fixed_ver = fixed_ver or fix
                if "last_affected" in ev and ev["last_affected"]:
                    last_aff = str(ev["last_affected"]).strip()
            conj: List[str] = []
            if intro:
                conj.append(f">={intro}")
            if fix:
                conj.append(f"<{fix}")
            elif last_aff:
                conj.append(f"<={last_aff}")
            if conj:
                ranges_out.append(conj)
        for ver in aff.get("versions") or []:
            vs = str(ver or "").strip()
            if vs and not ranges_out:
                ranges_out.append([f"=={vs}"])
                break
    return pkg_name, ranges_out, fixed_ver


def fetch_osv_batch(
    purls: Sequence[str],
    *,
    http_fetch: Optional[Callable[..., Dict[str, Any]]] = None,
    batch_size: int = MAX_OSV_BATCH_PURLS,
    timeout_s: float = 15.0,
) -> Dict[str, Any]:
    """Query `api.osv.dev/v1/querybatch` strictly chunked <= 50 PURLs/request (< 32 MiB HTTP/1.1 cap)."""
    clean_purls = [str(p).strip() for p in (purls or ()) if str(p or "").strip()]
    if not clean_purls:
        return _source_result("osv", ok=True, items=[], meta={"batches": 0})

    eff_batch = max(1, min(int(batch_size), MAX_OSV_BATCH_PURLS))
    items: List[Dict[str, Any]] = []
    batches = 0
    errors: List[str] = []
    last_status = 200

    for idx in range(0, len(clean_purls), eff_batch):
        chunk = clean_purls[idx: idx + eff_batch]
        batches += 1
        payload = json.dumps({"queries": [{"package": {"purl": p}} for p in chunk]}).encode("utf-8")
        resp = _guarded_fetch(
            "https://api.osv.dev/v1/querybatch",
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            body=payload,
            timeout_s=timeout_s,
            allowed_domains=("api.osv.dev",),
            http_fetch=http_fetch,
        )
        last_status = int(resp.get("status") or 0)
        if not resp.get("ok"):
            errors.append(str(resp.get("error") or f"HTTP {last_status}"))
            continue
        doc, err = _decode_json_body(resp)
        if err or not isinstance(doc, dict):
            errors.append(err or "OSV response not a JSON object")
            continue
        results = doc.get("results")
        if not isinstance(results, list):
            errors.append("OSV response missing 'results' list")
            continue

        for purl, entry in zip(chunk, results):
            if not isinstance(entry, dict):
                continue
            for vuln in entry.get("vulns") or []:
                if not isinstance(vuln, dict):
                    continue
                vid = str(vuln.get("id") or "").strip()
                if not vid:
                    continue
                aliases = [str(a).strip() for a in (vuln.get("aliases") or []) if str(a or "").strip()]
                cves = [a for a in ([vid] + aliases) if a.upper().startswith("CVE-")]
                ghsas = [a for a in ([vid] + aliases) if a.upper().startswith("GHSA-")]
                pkg_name, aff_ranges, fixed_in = _extract_osv_ranges(vuln, _purl_to_pkg(purl))
                db_spec = vuln.get("database_specific") if isinstance(vuln.get("database_specific"), dict) else {}
                sev = str(db_spec.get("severity") or vuln.get("severity_label") or "high").strip().lower()
                if sev in ("moderate",):
                    sev = "medium"
                if sev not in ("critical", "high", "medium", "low", "info"):
                    sev = "high"
                refs = [
                    str(r.get("url")).strip()
                    for r in (vuln.get("references") or [])
                    if isinstance(r, dict) and r.get("url")
                ]
                items.append({
                    "source": "osv",
                    "kind": "security_advisory",
                    "track": "track4_security_eol",
                    "title": str(vuln.get("summary") or f"{vid} affecting {pkg_name}").strip(),
                    "summary": str(vuln.get("details") or vuln.get("summary") or "").strip()[:1800],
                    "url": refs[0] if refs else f"https://osv.dev/vulnerability/{vid}",
                    "published_at": str(vuln.get("published") or vuln.get("modified") or iso_now()),
                    "osv_id": vid,
                    "cve_ids": sorted(set(cves)),
                    "ghsa_ids": sorted(set(ghsas)),
                    "aliases": sorted(set(aliases)),
                    "purl": purl,
                    "package": pkg_name,
                    "affected_ranges": aff_ranges,
                    "fixed_in": fixed_in,
                    "severity": sev,
                    "is_security": True,
                    "is_kev": bool(db_spec.get("cisa_kev") or vuln.get("is_kev")),
                })

    ok = len(errors) == 0
    return _source_result(
        "osv",
        ok=ok,
        items=items,
        status=last_status if not ok else 200,
        error="; ".join(errors) if errors else None,
        meta={"batches": batches, "purls_queried": len(clean_purls)},
    )


# ------------------------------------------------------------------ 2. deps.dev v3
def fetch_deps_dev(
    purls: Sequence[str],
    *,
    http_fetch: Optional[Callable[..., Dict[str, Any]]] = None,
    timeout_s: float = 15.0,
) -> Dict[str, Any]:
    """Query `api.deps.dev/v3` for SPDX licenses, OpenSSF Scorecard scores, and advisories."""
    clean_purls = [str(p).strip() for p in (purls or ()) if str(p or "").strip()]
    if not clean_purls:
        return _source_result("deps_dev", ok=True, items=[])

    items: List[Dict[str, Any]] = []
    errors: List[str] = []
    last_status = 200

    for purl in clean_purls:
        enc = quote(purl, safe="")
        url = f"https://api.deps.dev/v3/purl/{enc}"
        resp = _guarded_fetch(
            url,
            headers={"Accept": "application/json"},
            timeout_s=timeout_s,
            allowed_domains=("api.deps.dev",),
            http_fetch=http_fetch,
        )
        last_status = int(resp.get("status") or 0)
        if not resp.get("ok"):
            errors.append(f"{purl}: {resp.get('error') or f'HTTP {last_status}'}")
            continue
        doc, err = _decode_json_body(resp)
        if err or not isinstance(doc, dict):
            errors.append(f"{purl}: {err or 'invalid JSON'}")
            continue

        ver_obj = doc.get("version") if isinstance(doc.get("version"), dict) else doc
        pkg_name = _purl_to_pkg(purl)
        version_str = ""
        vkey = ver_obj.get("versionKey") if isinstance(ver_obj.get("versionKey"), dict) else {}
        if vkey.get("name"):
            pkg_name = normalize_pkg_name(str(vkey["name"]))
        if vkey.get("version"):
            version_str = str(vkey["version"]).strip()
        licenses = [str(x).strip() for x in (ver_obj.get("licenses") or []) if str(x or "").strip()]
        advisories = []
        for ak in ver_obj.get("advisoryKeys") or []:
            if isinstance(ak, dict) and ak.get("id"):
                advisories.append(str(ak["id"]).strip())
            elif isinstance(ak, str) and ak.strip():
                advisories.append(ak.strip())
        scorecard = doc.get("scorecard") if isinstance(doc.get("scorecard"), dict) else {}
        sc_score = scorecard.get("overallScore")

        items.append({
            "source": "deps_dev",
            "kind": "package_metadata",
            "track": "track4_security_eol",
            "title": f"{pkg_name}@{version_str or 'latest'} deps.dev metadata",
            "summary": (
                f"SPDX licenses: {', '.join(licenses) or 'unknown'}; "
                f"advisories: {len(advisories)}; OpenSSF Scorecard: {sc_score}"
            ),
            "url": f"https://deps.dev/pypi/{pkg_name}/{version_str}" if version_str else f"https://deps.dev/pypi/{pkg_name}",
            "published_at": str(ver_obj.get("publishedAt") or iso_now()),
            "purl": purl,
            "package": pkg_name,
            "version": version_str,
            "licenses": licenses,
            "spdx": licenses[0] if licenses else "",
            "advisory_ids": sorted(set(advisories)),
            "cve_ids": [a for a in advisories if a.upper().startswith("CVE-")],
            "ghsa_ids": [a for a in advisories if a.upper().startswith("GHSA-")],
            "osv_id": advisories[0] if advisories else "",
            "scorecard_score": sc_score,
            "is_security": bool(advisories),
        })

    ok = len(errors) == 0
    return _source_result(
        "deps_dev",
        ok=ok,
        items=items,
        status=last_status if not ok else 200,
        error="; ".join(errors) if errors else None,
        meta={"queried": len(clean_purls)},
    )


# ------------------------------------------------------------------ 3. PyPI PEP 691 Simple JSON (Yanked + PEP 740 + PEP 639)
def _version_from_filename(fname: str) -> str:
    m = _VER_FROM_FILENAME_RE.search(str(fname or ""))
    return m.group(1) if m else ""


def fetch_pypi_simple(
    packages: Sequence[str],
    *,
    http_fetch: Optional[Callable[..., Dict[str, Any]]] = None,
    timeout_s: float = 15.0,
) -> Dict[str, Any]:
    """Query PyPI PEP 691 Simple JSON (`application/vnd.pypi.simple.v1+json`) for yanked releases & PEP 740 provenance."""
    clean_pkgs = [normalize_pkg_name(p) for p in (packages or ()) if normalize_pkg_name(p)]
    if not clean_pkgs:
        return _source_result("pypi_simple", ok=True, items=[])

    items: List[Dict[str, Any]] = []
    errors: List[str] = []
    last_status = 200

    for pkg in clean_pkgs:
        url = f"https://pypi.org/simple/{quote(pkg, safe='')}/"
        resp = _guarded_fetch(
            url,
            headers={"Accept": "application/vnd.pypi.simple.v1+json"},
            timeout_s=timeout_s,
            allowed_domains=("pypi.org",),
            http_fetch=http_fetch,
        )
        last_status = int(resp.get("status") or 0)
        if not resp.get("ok"):
            errors.append(f"{pkg}: {resp.get('error') or f'HTTP {last_status}'}")
            continue
        doc, err = _decode_json_body(resp)
        if err or not isinstance(doc, dict):
            errors.append(f"{pkg}: {err or 'invalid JSON'}")
            continue

        files = doc.get("files") if isinstance(doc.get("files"), list) else []
        versions = doc.get("versions") if isinstance(doc.get("versions"), list) else []
        yanked_by_ver: Dict[str, Dict[str, Any]] = {}
        latest_file: Optional[Dict[str, Any]] = None

        for f in files:
            if not isinstance(f, dict):
                continue
            fname = str(f.get("filename") or "")
            ver = str(f.get("version") or _version_from_filename(fname) or "").strip()
            yank_raw = f.get("yanked", False)
            is_yanked = bool(yank_raw) and yank_raw is not False
            yank_reason = str(yank_raw).strip() if isinstance(yank_raw, str) else ("yanked" if is_yanked else "")
            prov = f.get("provenance")
            spdx = str(f.get("license-expression") or f.get("license_expression") or "").strip()
            upload_time = str(f.get("upload-time") or f.get("upload_time") or "").strip()

            if is_yanked and ver:
                yanked_by_ver[ver] = {
                    "version": ver,
                    "filename": fname,
                    "yank_reason": yank_reason,
                    "provenance": prov,
                    "spdx": spdx,
                    "upload_time": upload_time,
                }
            elif not is_yanked:
                latest_file = {
                    "version": ver or (str(versions[-1]) if versions else ""),
                    "filename": fname,
                    "provenance": prov,
                    "spdx": spdx,
                    "upload_time": upload_time,
                }

        def _parse_iso_dt(raw: str) -> Optional[datetime]:
            s = str(raw or "").strip()
            if not s:
                return None
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(s)
                return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
            except ValueError:
                return None

        ref_dt = _parse_iso_dt(latest_file["upload_time"]) if (latest_file and latest_file.get("upload_time")) else None
        if ref_dt is None:
            ref_dt = datetime.now(timezone.utc)
        cutoff_dt = ref_dt - timedelta(days=180)
        recent_yanks: List[Tuple[str, Dict[str, Any]]] = []
        for ver, yinfo in yanked_by_ver.items():
            ydt = _parse_iso_dt(yinfo.get("upload_time") or "")
            if ydt is not None and ydt < cutoff_dt:
                continue
            recent_yanks.append((ver, yinfo))
        recent_yanks.sort(key=lambda pair: (pair[1].get("upload_time") or "", pair[0]), reverse=True)

        for ver, yinfo in recent_yanks[:3]:
            items.append({
                "source": "pypi_simple",
                "kind": "pypi_yanked",
                "track": "track4_security_eol",
                "title": f"YANKED PyPI release: {pkg}=={ver}",
                "summary": f"PyPI PEP 691 marked {pkg}=={ver} as yanked: {yinfo['yank_reason'] or 'no reason provided'}",
                "url": f"https://pypi.org/project/{pkg}/{ver}/",
                "published_at": yinfo["upload_time"] or iso_now(),
                "package": pkg,
                "version": ver,
                "purl": f"pkg:pypi/{pkg}@{ver}",
                "yanked": True,
                "yank_reason": yinfo["yank_reason"],
                "has_pep740_provenance": bool(yinfo["provenance"]),
                "provenance_url": yinfo["provenance"] or "",
                "spdx": yinfo["spdx"],
                "severity": "critical",
                "is_security": True,
                "affected_ranges": [[f"=={ver}"]],
            })

        if latest_file and latest_file.get("version"):
            lver = latest_file["version"]
            items.append({
                "source": "pypi_simple",
                "kind": "release",
                "track": "track2_ml_training",
                "title": f"{pkg} {lver} released on PyPI",
                "summary": (
                    f"Latest PyPI release {pkg}=={lver}; "
                    f"PEP 740 provenance={'present' if latest_file['provenance'] else 'absent'}; "
                    f"SPDX={latest_file['spdx'] or 'unspecified'}."
                ),
                "url": f"https://pypi.org/project/{pkg}/{lver}/",
                "published_at": latest_file["upload_time"] or iso_now(),
                "package": pkg,
                "version": lver,
                "purl": f"pkg:pypi/{pkg}@{lver}",
                "yanked": False,
                "has_pep740_provenance": bool(latest_file["provenance"]),
                "provenance_url": latest_file["provenance"] or "",
                "spdx": latest_file["spdx"],
                "is_security": False,
            })

    ok = len(errors) == 0
    return _source_result(
        "pypi_simple",
        ok=ok,
        items=items,
        status=last_status if not ok else 200,
        error="; ".join(errors) if errors else None,
        meta={"packages": len(clean_pkgs)},
    )


# ------------------------------------------------------------------ 4. endoflife.date v1
def fetch_endoflife(
    products: Sequence[str],
    *,
    http_fetch: Optional[Callable[..., Dict[str, Any]]] = None,
    timeout_s: float = 15.0,
) -> Dict[str, Any]:
    """Query `endoflife.date/api/v1/products/{product}` for runtime/OS/CUDA EOL lifecycle alerts."""
    clean_prods = [str(p).strip().lower() for p in (products or ()) if str(p or "").strip()]
    if not clean_prods:
        return _source_result("endoflife", ok=True, items=[])

    items: List[Dict[str, Any]] = []
    errors: List[str] = []
    last_status = 200

    for prod in clean_prods:
        url = f"https://endoflife.date/api/v1/products/{quote(prod, safe='')}"
        resp = _guarded_fetch(
            url,
            headers={"Accept": "application/json"},
            timeout_s=timeout_s,
            allowed_domains=("endoflife.date",),
            http_fetch=http_fetch,
        )
        last_status = int(resp.get("status") or 0)
        if not resp.get("ok"):
            errors.append(f"{prod}: {resp.get('error') or f'HTTP {last_status}'}")
            continue
        doc, err = _decode_json_body(resp)
        if err:
            errors.append(f"{prod}: {err}")
            continue

        releases: List[Dict[str, Any]] = []
        if isinstance(doc, dict):
            res = doc.get("result") if isinstance(doc.get("result"), dict) else doc
            raw_rels = res.get("releases") if isinstance(res.get("releases"), list) else []
            releases = [r for r in raw_rels if isinstance(r, dict)]
        elif isinstance(doc, list):
            releases = [r for r in doc if isinstance(r, dict)]

        for rel in releases[:12]:
            cycle = str(rel.get("name") or rel.get("cycle") or "").strip()
            eol = rel.get("eolFrom") if "eolFrom" in rel else rel.get("eol")
            is_eol = bool(rel.get("isEol")) or (eol is True)
            if not cycle:
                continue
            if is_eol or (isinstance(eol, str) and eol):
                items.append({
                    "source": "endoflife",
                    "kind": "eol",
                    "track": "track4_security_eol",
                    "title": f"{prod} {cycle} EOL status ({eol})",
                    "summary": f"Product {prod} cycle {cycle}: is_eol={is_eol}, eol_date={eol}, latest={rel.get('latest')}",
                    "url": f"https://endoflife.date/{prod}",
                    "published_at": str(rel.get("releaseDate") or iso_now()),
                    "package": prod,
                    "version": cycle,
                    "is_eol": is_eol,
                    "eol_date": str(eol) if isinstance(eol, str) else "",
                    "is_security": is_eol,
                    "severity": "high" if is_eol else "medium",
                })

    ok = len(errors) == 0
    return _source_result(
        "endoflife",
        ok=ok,
        items=items,
        status=last_status if not ok else 200,
        error="; ".join(errors) if errors else None,
        meta={"products": len(clean_prods)},
    )


# ------------------------------------------------------------------ 5. GitHub GraphQL Aliased Batch + REST ETag 304
def _build_github_graphql_query(repos: Sequence[str]) -> str:
    blocks: List[str] = []
    for idx, slug in enumerate(repos):
        owner, name = slug.split("/", 1)
        o_q = json.dumps(owner)
        n_q = json.dumps(name)
        blocks.append(
            f"r{idx}: repository(owner: {o_q}, name: {n_q}) {{"
            " nameWithOwner isArchived createdAt pushedAt stargazerCount forkCount"
            " licenseInfo { spdxId name }"
            ' licenseObj: object(expression: "HEAD:LICENSE") { ... on Blob { oid text } }'
            " latestRelease { tagName name publishedAt url description isPrerelease }"
            " defaultBranchRef { target { ... on Commit { history { totalCount } } } }"
            " }"
        )
    return "query { " + " ".join(blocks) + " }"


def fetch_github_graphql_batch(
    repos: Sequence[str],
    *,
    token: Optional[str] = None,
    http_fetch: Optional[Callable[..., Dict[str, Any]]] = None,
    batch_size: int = MAX_GH_GRAPHQL_REPOS,
    timeout_s: float = 20.0,
) -> Dict[str, Any]:
    """Fetch up to 50 repos/request via a single aliased GitHub GraphQL query."""
    clean_repos = [str(r).strip() for r in (repos or ()) if _REPO_SLUG_RE.match(str(r or "").strip())]
    if not clean_repos:
        return _source_result("github_graphql", ok=True, items=[], meta={"batches": 0})

    eff_batch = max(1, min(int(batch_size), MAX_GH_GRAPHQL_REPOS))
    items: List[Dict[str, Any]] = []
    errors: List[str] = []
    batches = 0
    last_status = 200

    hdrs: Dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "nn-training-harness-radar/stdlib",
    }
    if token:
        hdrs["Authorization"] = f"Bearer {str(token).strip()}"

    for idx in range(0, len(clean_repos), eff_batch):
        chunk = clean_repos[idx: idx + eff_batch]
        batches += 1
        query = _build_github_graphql_query(chunk)
        resp = _guarded_fetch(
            "https://api.github.com/graphql",
            method="POST",
            headers=hdrs,
            body=json.dumps({"query": query}).encode("utf-8"),
            timeout_s=timeout_s,
            allowed_domains=("api.github.com",),
            http_fetch=http_fetch,
        )
        last_status = int(resp.get("status") or 0)
        if not resp.get("ok"):
            errors.append(str(resp.get("error") or f"HTTP {last_status}"))
            continue
        doc, err = _decode_json_body(resp)
        if err or not isinstance(doc, dict):
            errors.append(err or "GraphQL response not a JSON object")
            continue
        if isinstance(doc.get("errors"), list) and doc["errors"] and not doc.get("data"):
            errors.append(str(doc["errors"][0].get("message") if isinstance(doc["errors"][0], dict) else doc["errors"][0]))
            continue

        data = doc.get("data") if isinstance(doc.get("data"), dict) else {}
        for j, slug in enumerate(chunk):
            node = data.get(f"r{j}")
            if not isinstance(node, dict):
                continue
            full_name = str(node.get("nameWithOwner") or slug).strip()
            lic_info = node.get("licenseInfo") if isinstance(node.get("licenseInfo"), dict) else {}
            spdx = str(lic_info.get("spdxId") or lic_info.get("name") or "").strip()
            lic_obj = node.get("licenseObj") if isinstance(node.get("licenseObj"), dict) else {}
            lic_text = str(lic_obj.get("text") or "")
            lic_oid = str(lic_obj.get("oid") or "").strip()
            lic_sha = hashlib.sha256(lic_text.encode("utf-8")).hexdigest() if lic_text else lic_oid
            rel = node.get("latestRelease") if isinstance(node.get("latestRelease"), dict) else {}
            tag = str(rel.get("tagName") or "").strip()
            rel_title = str(rel.get("name") or f"{full_name} {tag}".strip()).strip()
            rel_desc = str(rel.get("description") or "").strip()[:1800]
            rel_url = str(rel.get("url") or f"https://github.com/{full_name}").strip()
            pub_at = str(rel.get("publishedAt") or node.get("pushedAt") or iso_now()).strip()

            commits = 0
            dbr = node.get("defaultBranchRef") if isinstance(node.get("defaultBranchRef"), dict) else {}
            tgt = dbr.get("target") if isinstance(dbr.get("target"), dict) else {}
            hist = tgt.get("history") if isinstance(tgt.get("history"), dict) else {}
            if isinstance(hist.get("totalCount"), int):
                commits = int(hist["totalCount"])

            items.append({
                "source": "github_graphql",
                "kind": "release" if tag else "repo_snapshot",
                "track": "track2_ml_training",
                "title": rel_title,
                "summary": rel_desc or f"Repository {full_name} snapshot (license={spdx or 'unknown'}, archived={bool(node.get('isArchived'))})",
                "url": rel_url,
                "published_at": pub_at,
                "repo": full_name,
                "tag": tag,
                "version": tag.lstrip("v") if tag else "",
                "is_prerelease": bool(rel.get("isPrerelease", False)),
                "is_archived": bool(node.get("isArchived", False)),
                "spdx": spdx,
                "license_sha": lic_sha,
                "license_text_excerpt": lic_text[:1000],
                "repo_created_at": str(node.get("createdAt") or ""),
                "pushed_at": str(node.get("pushedAt") or ""),
                "stars": int(node.get("stargazerCount") or 0),
                "forks": int(node.get("forkCount") or 0),
                "commits": commits,
                "has_code": True,
                "is_security": False,
            })

    ok = len(errors) == 0
    return _source_result(
        "github_graphql",
        ok=ok,
        items=items,
        status=last_status if not ok else 200,
        error="; ".join(errors) if errors else None,
        meta={"batches": batches, "repos": len(clean_repos)},
    )


def fetch_github_releases_etag(
    repo: str,
    *,
    etag: Optional[str] = None,
    token: Optional[str] = None,
    http_fetch: Optional[Callable[..., Dict[str, Any]]] = None,
    per_page: int = 5,
    timeout_s: float = 15.0,
) -> Dict[str, Any]:
    """Fetch GitHub releases with `If-None-Match` conditional `ETag` (`304 Not Modified` = 0 quota)."""
    slug = str(repo or "").strip()
    if not _REPO_SLUG_RE.match(slug):
        return _source_result(f"github_releases:{slug}", ok=False, status=0, error=f"invalid repo slug: {slug!r}")
    owner, name = slug.split("/", 1)
    url = f"https://api.github.com/repos/{owner}/{name}/releases?per_page={max(1, min(int(per_page), 30))}"
    hdrs: Dict[str, str] = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "nn-training-harness-radar/stdlib",
    }
    if token:
        hdrs["Authorization"] = f"Bearer {str(token).strip()}"

    resp = _guarded_fetch(
        url,
        headers=hdrs,
        etag=etag,
        timeout_s=timeout_s,
        allowed_domains=("api.github.com",),
        http_fetch=http_fetch,
    )
    status = int(resp.get("status") or 0)
    resp_etag = resp.get("etag") or (resp.get("headers") or {}).get("etag") or etag
    if status == 304 or resp.get("not_modified"):
        return _source_result(
            f"github_releases:{slug}",
            ok=True,
            items=[],
            status=304,
            etag=resp_etag,
            not_modified=True,
        )
    if not resp.get("ok"):
        return _source_result(
            f"github_releases:{slug}",
            ok=False,
            status=status,
            etag=etag,
            error=str(resp.get("error") or f"HTTP {status}"),
        )
    doc, err = _decode_json_body(resp)
    if err or not isinstance(doc, list):
        return _source_result(
            f"github_releases:{slug}",
            ok=False,
            status=status,
            etag=etag,
            error=err or "GitHub releases response not a list",
        )
    items: List[Dict[str, Any]] = []
    for rel in doc:
        if not isinstance(rel, dict):
            continue
        tag = str(rel.get("tag_name") or "").strip()
        items.append({
            "source": "github_releases",
            "kind": "release",
            "track": "track1_peer_harnesses",
            "title": str(rel.get("name") or f"{slug} {tag}".strip()).strip(),
            "summary": str(rel.get("body") or "").strip()[:1800],
            "url": str(rel.get("html_url") or f"https://github.com/{slug}/releases/tag/{tag}"),
            "published_at": str(rel.get("published_at") or rel.get("created_at") or iso_now()),
            "repo": slug,
            "tag": tag,
            "version": tag.lstrip("v") if tag else "",
            "is_prerelease": bool(rel.get("prerelease", False)),
            "has_code": True,
            "is_security": False,
        })
    return _source_result(
        f"github_releases:{slug}",
        ok=True,
        items=items,
        status=status or 200,
        etag=resp_etag,
    )


# ------------------------------------------------------------------ 6. ecosyste.ms Polite Pool
def fetch_ecosystems(
    packages: Sequence[str],
    *,
    http_fetch: Optional[Callable[..., Dict[str, Any]]] = None,
    contact: str = "nn-training-harness-radar",
    timeout_s: float = 15.0,
) -> Dict[str, Any]:
    """Query `packages.ecosyste.ms` with polite-pool `User-Agent` for cross-forge metadata."""
    clean_pkgs = [normalize_pkg_name(p) for p in (packages or ()) if normalize_pkg_name(p)]
    if not clean_pkgs:
        return _source_result("ecosystems", ok=True, items=[])

    items: List[Dict[str, Any]] = []
    errors: List[str] = []
    last_status = 200
    ua = f"nn-training-harness-radar/1.0 ({contact})"

    for pkg in clean_pkgs:
        url = f"https://packages.ecosyste.ms/api/v1/registries/pypi.org/packages/{quote(pkg, safe='')}"
        resp = _guarded_fetch(
            url,
            headers={"Accept": "application/json", "User-Agent": ua},
            timeout_s=timeout_s,
            allowed_domains=("packages.ecosyste.ms",),
            http_fetch=http_fetch,
        )
        last_status = int(resp.get("status") or 0)
        if not resp.get("ok"):
            errors.append(f"{pkg}: {resp.get('error') or f'HTTP {last_status}'}")
            continue
        doc, err = _decode_json_body(resp)
        if err or not isinstance(doc, dict):
            errors.append(f"{pkg}: {err or 'invalid JSON'}")
            continue
        ver = str(doc.get("latest_release_number") or "").strip()
        repo_url = str(doc.get("repository_url") or "").strip()
        lic = str(doc.get("normalized_licenses") or doc.get("licenses") or "").strip()
        if isinstance(doc.get("normalized_licenses"), list) and doc["normalized_licenses"]:
            lic = str(doc["normalized_licenses"][0]).strip()
        items.append({
            "source": "ecosystems",
            "kind": "release" if ver else "package_metadata",
            "track": "track2_ml_training",
            "title": f"{pkg} {ver} (ecosyste.ms)".strip(),
            "summary": str(doc.get("description") or f"{pkg} latest={ver} license={lic}").strip()[:1200],
            "url": str(doc.get("registry_url") or repo_url or f"https://pypi.org/project/{pkg}/"),
            "published_at": str(doc.get("latest_release_published_at") or doc.get("updated_at") or iso_now()),
            "package": pkg,
            "version": ver,
            "repo": _extract_github_repo(repo_url),
            "spdx": lic,
            "is_archived": bool(doc.get("status") == "archived"),
            "is_security": False,
        })

    ok = len(errors) == 0
    return _source_result(
        "ecosystems",
        ok=ok,
        items=items,
        status=last_status if not ok else 200,
        error="; ".join(errors) if errors else None,
        meta={"packages": len(clean_pkgs)},
    )


# ------------------------------------------------------------------ 7. Hugging Face Daily Papers
def fetch_hf_daily_papers(
    *,
    http_fetch: Optional[Callable[..., Dict[str, Any]]] = None,
    limit: int = 50,
    timeout_s: float = 15.0,
) -> Dict[str, Any]:
    """Fetch `huggingface.co/api/daily_papers` low-latency frontier papers."""
    url = "https://huggingface.co/api/daily_papers"
    resp = _guarded_fetch(
        url,
        headers={"Accept": "application/json"},
        timeout_s=timeout_s,
        allowed_domains=("huggingface.co",),
        http_fetch=http_fetch,
    )
    status = int(resp.get("status") or 0)
    if not resp.get("ok"):
        return _source_result("hf_daily_papers", ok=False, status=status, error=str(resp.get("error") or f"HTTP {status}"))
    doc, err = _decode_json_body(resp)
    if err or not isinstance(doc, list):
        return _source_result("hf_daily_papers", ok=False, status=status, error=err or "HF Daily Papers response not a list")

    items: List[Dict[str, Any]] = []
    for row in doc[: max(1, int(limit))]:
        if not isinstance(row, dict):
            continue
        paper = row.get("paper") if isinstance(row.get("paper"), dict) else row
        arxiv_id = _strip_arxiv_version(str(paper.get("id") or row.get("id") or ""))
        title = str(paper.get("title") or row.get("title") or "").strip()
        summary = str(paper.get("summary") or row.get("summary") or "").strip()[:1800]
        gh_repo = _extract_github_repo(str(paper.get("githubRepo") or row.get("githubRepo") or summary))
        org = ""
        if isinstance(paper.get("organization"), dict):
            org = str(paper["organization"].get("name") or "").strip()
        items.append({
            "source": "hf_daily_papers",
            "kind": "paper",
            "track": "track5_citation_seeds",
            "title": title,
            "summary": summary,
            "url": f"https://huggingface.co/papers/{arxiv_id}" if arxiv_id else "https://huggingface.co/papers",
            "published_at": str(row.get("publishedAt") or paper.get("publishedAt") or iso_now()),
            "arxiv_id": arxiv_id,
            "repo": gh_repo,
            "has_code": bool(gh_repo or paper.get("githubRepo") or paper.get("projectPage")),
            "has_weights": bool(paper.get("hfModels") or row.get("numModels")),
            "upvotes": int(paper.get("upvotes") or row.get("upvotes") or 0),
            "org": org,
            "is_security": False,
        })
    return _source_result("hf_daily_papers", ok=True, items=items, status=status or 200)


# ------------------------------------------------------------------ 8. OpenAlex Citation Graph (`cites:`)
def _reconstruct_openalex_abstract(inv_idx: Any) -> str:
    if not isinstance(inv_idx, dict):
        return ""
    pos_words: List[Tuple[int, str]] = []
    for word, positions in inv_idx.items():
        if isinstance(positions, list):
            for pos in positions:
                if isinstance(pos, int) and pos >= 0:
                    pos_words.append((pos, str(word)))
    pos_words.sort(key=lambda pair: pair[0])
    return " ".join(w for _, w in pos_words[:300])


def fetch_openalex_citations(
    work_ids: Sequence[str],
    *,
    api_key: Optional[str] = None,
    http_fetch: Optional[Callable[..., Dict[str, Any]]] = None,
    per_page: int = 25,
    timeout_s: float = 15.0,
) -> Dict[str, Any]:
    """Fetch forward citations via OpenAlex `filter=cites:<ID>&corpus=all`."""
    clean_ids = [str(w).strip() for w in (work_ids or ()) if str(w or "").strip()]
    if not clean_ids:
        return _source_result("openalex", ok=True, items=[])

    items: List[Dict[str, Any]] = []
    errors: List[str] = []
    last_status = 200

    for wid in clean_ids:
        params: Dict[str, str] = {
            "filter": f"cites:{wid}",
            "corpus": "all",
            "per-page": str(max(1, min(int(per_page), 50))),
            "sort": "publication_date:desc",
        }
        if api_key:
            params["api_key"] = str(api_key).strip()
        url = f"https://api.openalex.org/works?{urlencode(params)}"
        resp = _guarded_fetch(
            url,
            headers={"Accept": "application/json"},
            timeout_s=timeout_s,
            allowed_domains=("api.openalex.org",),
            http_fetch=http_fetch,
        )
        last_status = int(resp.get("status") or 0)
        if not resp.get("ok"):
            errors.append(f"{wid}: {resp.get('error') or f'HTTP {last_status}'}")
            continue
        doc, err = _decode_json_body(resp)
        if err or not isinstance(doc, dict):
            errors.append(f"{wid}: {err or 'invalid JSON'}")
            continue
        for w in doc.get("results") or []:
            if not isinstance(w, dict):
                continue
            title = str(w.get("display_name") or w.get("title") or "").strip()
            doi = str(w.get("doi") or "").strip().lower()
            if doi.startswith("https://doi.org/"):
                doi = doi[len("https://doi.org/"):]
            ids_obj = w.get("ids") if isinstance(w.get("ids"), dict) else {}
            arxiv_id = _strip_arxiv_version(str(ids_obj.get("arxiv") or w.get("id") or doi))
            abstract = str(w.get("abstract") or "") or _reconstruct_openalex_abstract(w.get("abstract_inverted_index"))
            gh_repo = _extract_github_repo(abstract)
            ploc = w.get("primary_location") if isinstance(w.get("primary_location"), dict) else {}
            landing = str(ploc.get("landing_page_url") or w.get("id") or "")
            items.append({
                "source": "openalex",
                "kind": "paper",
                "track": "track5_citation_seeds",
                "title": title,
                "summary": abstract[:1800],
                "url": landing,
                "published_at": str(w.get("publication_date") or iso_now()),
                "arxiv_id": arxiv_id,
                "doi": doi,
                "openalex_id": str(w.get("id") or "").rsplit("/", 1)[-1],
                "cited_seed_id": wid,
                "citations": int(w.get("cited_by_count") or 0),
                "repo": gh_repo,
                "has_code": bool(gh_repo),
                "is_security": False,
            })

    ok = len(errors) == 0
    return _source_result(
        "openalex",
        ok=ok,
        items=items,
        status=last_status if not ok else 200,
        error="; ".join(errors) if errors else None,
        meta={"seeds": len(clean_ids)},
    )


# ------------------------------------------------------------------ 9. Semantic Scholar Recommendations (pos + neg seeds!)
def fetch_semantic_scholar_recs(
    pos_ids: Sequence[str],
    neg_ids: Sequence[str] = (),
    *,
    api_key: Optional[str] = None,
    http_fetch: Optional[Callable[..., Dict[str, Any]]] = None,
    limit: int = 25,
    timeout_s: float = 15.0,
) -> Dict[str, Any]:
    """Query Semantic Scholar `POST /recommendations/v1/papers` with positive & dismissed negative paper IDs."""
    pos_clean = [str(x).strip() for x in (pos_ids or ()) if str(x or "").strip()]
    neg_clean = [str(x).strip() for x in (neg_ids or ()) if str(x or "").strip()]
    if not pos_clean:
        return _source_result("semantic_scholar", ok=True, items=[], meta={"pos": 0, "neg": len(neg_clean)})

    fields = "paperId,externalIds,title,abstract,year,publicationDate,url,citationCount,openAccessPdf,authors"
    url = f"https://api.semanticscholar.org/recommendations/v1/papers?limit={max(1, min(int(limit), 100))}&fields={fields}"
    hdrs: Dict[str, str] = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        hdrs["x-api-key"] = str(api_key).strip()
    body = json.dumps({"positivePaperIds": pos_clean, "negativePaperIds": neg_clean}).encode("utf-8")

    resp = _guarded_fetch(
        url,
        method="POST",
        headers=hdrs,
        body=body,
        timeout_s=timeout_s,
        allowed_domains=("api.semanticscholar.org",),
        http_fetch=http_fetch,
    )
    status = int(resp.get("status") or 0)
    if not resp.get("ok"):
        return _source_result(
            "semantic_scholar",
            ok=False,
            status=status,
            error=str(resp.get("error") or f"HTTP {status}"),
            meta={"pos": len(pos_clean), "neg": len(neg_clean)},
        )
    doc, err = _decode_json_body(resp)
    if err or not isinstance(doc, dict):
        return _source_result("semantic_scholar", ok=False, status=status, error=err or "invalid JSON")

    items: List[Dict[str, Any]] = []
    for p in doc.get("recommendedPapers") or []:
        if not isinstance(p, dict):
            continue
        ext = p.get("externalIds") if isinstance(p.get("externalIds"), dict) else {}
        arxiv_id = _strip_arxiv_version(str(ext.get("ArXiv") or ""))
        doi = str(ext.get("DOI") or "").strip().lower()
        abstract = str(p.get("abstract") or "").strip()
        gh_repo = _extract_github_repo(abstract)
        items.append({
            "source": "semantic_scholar",
            "kind": "paper",
            "track": "track5_citation_seeds",
            "title": str(p.get("title") or "").strip(),
            "summary": abstract[:1800],
            "url": str(p.get("url") or (f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else "")),
            "published_at": str(p.get("publicationDate") or iso_now()),
            "arxiv_id": arxiv_id,
            "doi": doi,
            "s2_paper_id": str(p.get("paperId") or "").strip(),
            "citations": int(p.get("citationCount") or 0),
            "repo": gh_repo,
            "has_code": bool(gh_repo),
            "is_security": False,
        })
    return _source_result(
        "semantic_scholar",
        ok=True,
        items=items,
        status=status or 200,
        meta={"pos": len(pos_clean), "neg": len(neg_clean)},
    )


# ------------------------------------------------------------------ 10 & 11. arXiv 3s-Locked RSS & Lab Atom/RSS Feeds
def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _parse_feed_xml(raw_xml: Any, *, source_name: str, track: str, org: str = "") -> List[Dict[str, Any]]:
    """Parse RSS 2.0 or Atom 1.0 strictly via `safe_parse_xml` (DTD/XXE blocked)."""
    root_el = safe_parse_xml(raw_xml)
    items: List[Dict[str, Any]] = []
    root_name = _local_tag(root_el.tag)

    def _child_text(parent: ET.Element, *names: str) -> str:
        want = set(names)
        for ch in parent:
            if _local_tag(ch.tag) in want and ch.text:
                return ch.text.strip()
        return ""

    if root_name == "feed":
        # Atom 1.0
        for entry in root_el:
            if _local_tag(entry.tag) != "entry":
                continue
            title = _child_text(entry, "title")
            summary = _child_text(entry, "summary", "content")
            pub = _child_text(entry, "published", "updated") or iso_now()
            link = ""
            for ch in entry:
                if _local_tag(ch.tag) == "link":
                    href = ch.attrib.get("href", "").strip()
                    if href:
                        link = href
                        if ch.attrib.get("rel", "alternate") == "alternate":
                            break
            if not link:
                link = _child_text(entry, "id")
            arxiv_id = _strip_arxiv_version(link + " " + _child_text(entry, "id"))
            gh_repo = _extract_github_repo(summary + " " + link)
            items.append({
                "source": source_name,
                "kind": "paper" if arxiv_id else "blog_post",
                "track": track,
                "title": title,
                "summary": summary[:1800],
                "url": link,
                "published_at": pub,
                "arxiv_id": arxiv_id,
                "repo": gh_repo,
                "has_code": bool(gh_repo),
                "org": org,
                "is_security": False,
            })
    else:
        # RSS 2.0 / RDF
        nodes = [el for el in root_el.iter() if _local_tag(el.tag) == "item"]
        for it in nodes:
            title = _child_text(it, "title")
            summary = _child_text(it, "description", "summary", "encoded")
            link = _child_text(it, "link", "guid")
            pub = _child_text(it, "pubdate", "date", "published") or iso_now()
            arxiv_id = _strip_arxiv_version(link + " " + _child_text(it, "guid"))
            gh_repo = _extract_github_repo(summary + " " + link)
            items.append({
                "source": source_name,
                "kind": "paper" if arxiv_id else "blog_post",
                "track": track,
                "title": title,
                "summary": summary[:1800],
                "url": link,
                "published_at": pub,
                "arxiv_id": arxiv_id,
                "repo": gh_repo,
                "has_code": bool(gh_repo),
                "org": org,
                "is_security": False,
            })
    return items


def fetch_arxiv_rss(
    categories: Sequence[str],
    *,
    http_fetch: Optional[Callable[..., Dict[str, Any]]] = None,
    min_interval_s: float = ARXIV_MIN_INTERVAL_S,
    sleep_fn: Optional[Callable[[float], None]] = None,
    monotonic_fn: Optional[Callable[[], float]] = None,
    timeout_s: float = 15.0,
) -> Dict[str, Any]:
    """Fetch arXiv category RSS feeds under a strict global >= 3.0s serial rate lock & DTD-safe XML parser."""
    global _ARXIV_LAST_MONO
    clean_cats = [str(c).strip() for c in (categories or ()) if str(c or "").strip()]
    if not clean_cats:
        return _source_result("arxiv_rss", ok=True, items=[])

    eff_interval = max(ARXIV_MIN_INTERVAL_S, float(min_interval_s))
    sleeper = sleep_fn if sleep_fn is not None else time.sleep
    clock = monotonic_fn if monotonic_fn is not None else time.monotonic

    items: List[Dict[str, Any]] = []
    errors: List[str] = []
    last_status = 200
    sleeps_recorded: List[float] = []

    for cat in clean_cats:
        with _ARXIV_LOCK:
            now_m = float(clock())
            if _ARXIV_LAST_MONO is not None:
                elapsed = now_m - _ARXIV_LAST_MONO
                wait_s = eff_interval - elapsed
                if wait_s > 0.0:
                    sleeper(wait_s)
                    sleeps_recorded.append(round(wait_s, 4))
                    now_m = float(clock())
            _ARXIV_LAST_MONO = now_m

            url = f"https://rss.arxiv.org/rss/{quote(cat, safe='.-_')}"
            resp = _guarded_fetch(
                url,
                headers={"Accept": "application/rss+xml, application/xml, text/xml"},
                timeout_s=timeout_s,
                allowed_domains=("rss.arxiv.org", "export.arxiv.org", "arxiv.org"),
                http_fetch=http_fetch,
            )

        last_status = int(resp.get("status") or 0)
        if not resp.get("ok"):
            errors.append(f"{cat}: {resp.get('error') or f'HTTP {last_status}'}")
            continue
        try:
            parsed = _parse_feed_xml(resp.get("body", b""), source_name="arxiv_rss", track="track5_citation_seeds")
            for p in parsed:
                p["category"] = cat
            items.extend(parsed)
        except ValueError as exc:
            errors.append(f"{cat}: XML parse blocked: {exc}")

    ok = len(errors) == 0
    return _source_result(
        "arxiv_rss",
        ok=ok,
        items=items,
        status=last_status if not ok else 200,
        error="; ".join(errors) if errors else None,
        meta={"categories": clean_cats, "sleeps_s": sleeps_recorded},
    )


def fetch_atom_rss_feed(
    url: str,
    *,
    source_name: str = "lab_feed",
    org: str = "",
    http_fetch: Optional[Callable[..., Dict[str, Any]]] = None,
    allowed_domains: Optional[Sequence[str]] = None,
    timeout_s: float = 15.0,
) -> Dict[str, Any]:
    """Fetch an official lab engineering RSS/Atom feed via SSRF-safe HTTPS + DTD-blocked XML parser."""
    resp = _guarded_fetch(
        url,
        headers={"Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml"},
        timeout_s=timeout_s,
        allowed_domains=allowed_domains,
        http_fetch=http_fetch,
    )
    status = int(resp.get("status") or 0)
    if not resp.get("ok"):
        return _source_result(source_name, ok=False, status=status, error=str(resp.get("error") or f"HTTP {status}"))
    try:
        items = _parse_feed_xml(resp.get("body", b""), source_name=source_name, track="track6_lab_feeds", org=org)
    except ValueError as exc:
        return _source_result(source_name, ok=False, status=status, error=f"XML parse blocked: {exc}")
    return _source_result(source_name, ok=True, items=items, status=status or 200)


# ------------------------------------------------------------------ 12. Per-Source Isolated Non-Advancing Watermarks
def apply_source_watermarks(
    watermarks: Dict[str, Any],
    source_results: Sequence[Dict[str, Any]],
    *,
    now_iso: Optional[str] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Advance per-source watermarks strictly for healthy sources; NEVER advance degraded sources (402/429/5xx).

    Also snapshots per-repo `license_sha` baselines cleanly for future `LICENSE` flip detection.
    """
    ts = now_iso or iso_now()
    wm = json.loads(json.dumps(watermarks)) if isinstance(watermarks, dict) else {}
    sources_map = wm.setdefault("sources", {})
    lic_map = wm.setdefault("license_shas", {})
    degraded: List[Dict[str, Any]] = []

    for res in source_results or ():
        if not isinstance(res, dict):
            continue
        sname = str(res.get("source") or "unknown").strip()
        cur = sources_map.setdefault(sname, {"last_ok_at": None, "etag": None, "consecutive_errors": 0})
        if res.get("ok") and res.get("watermark_advance", True):
            cur["last_ok_at"] = ts
            if res.get("etag"):
                cur["etag"] = res["etag"]
            cur["consecutive_errors"] = 0
            cur["last_error"] = None
            cur["last_status"] = int(res.get("status") or 200)
        else:
            # CRITICAL INVARIANT: Do NOT advance `last_ok_at` or overwrite `etag` on degraded source!
            cur["consecutive_errors"] = int(cur.get("consecutive_errors") or 0) + 1
            cur["last_error"] = str(res.get("error") or f"HTTP {res.get('status')}")
            cur["last_status"] = int(res.get("status") or 0)
            degraded.append({
                "source": sname,
                "status": cur["last_status"],
                "error": cur["last_error"],
                "watermark_preserved": cur.get("last_ok_at"),
            })

        # Record first-seen LICENSE SHA baselines (flip detection happens in triage BEFORE updating)
        for it in res.get("items") or []:
            if isinstance(it, dict) and it.get("repo") and it.get("license_sha"):
                repo = str(it["repo"]).strip()
                if repo not in lic_map:
                    lic_map[repo] = {
                        "sha": str(it["license_sha"]),
                        "spdx": str(it.get("spdx") or ""),
                        "recorded_at": ts,
                    }

    wm["updated_at"] = ts
    return wm, degraded
