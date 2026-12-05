"""Canonical SSRF-hardened stdlib HTTP(S) transport and safe XML parser (Python 3.8+, pure stdlib).

Shared by `audit_stack.py`, `mirrors.py`, and `radar/` so URI validation, DNS-pinning
SSRF defenses, redirect re-validation, bounded streaming reads, conditional `ETag`
fetches, `Retry-After` backoff, and XXE/Billion-Laughs XML rejection never drift.
"""
from __future__ import annotations

import email.utils
import http.client
import ipaddress
import random
import re
import socket
import ssl
import time
import unicodedata
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urljoin, urlparse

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

_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.IPv6Network("64:ff9b:1::/48")
_IPV4_TRANSLATED = ipaddress.IPv6Network("::ffff:0:0/96")
_IPV4_COMPAT = ipaddress.IPv6Network("::/96")

_XML_FORBIDDEN_BYTES_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)
_XML_FORBIDDEN_TEXT_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)
_HEADER_CTRL_RE = re.compile(r"[\r\n\x00]")


def _try_parse_obfuscated_ip(host: str) -> Optional[Any]:
    """Parse standard IPv4/IPv6, integer/hex (`0x7f000001`, `2130706433`), or 2/3/4-part octal/hex IPv4."""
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
    # Dotted 2/3/4-part decimal/octal/hex IPv4 forms (POSIX inet_aton: 127.1, 0177.0.0.1, 169.254.43518)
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


def _normalize_host(raw_host: str) -> Tuple[Optional[str], Optional[str]]:
    """Normalize hostname with NFKC + IDNA ASCII punycode so fullwidth dots/homoglyphs cannot evade checks."""
    if not raw_host:
        return None, "URI missing hostname"
    if any(ch in raw_host for ch in ("\r", "\n", "\x00", "\t", " ", "\\", "@")):
        return None, "hostname contains forbidden characters"
    h = unicodedata.normalize("NFKC", raw_host).strip().lower().rstrip(".")
    if not h:
        return None, "URI missing hostname"
    if "%" in h:
        # Strip IPv6 zone identifier (e.g. fe80::1%eth0)
        h = h.split("%", 1)[0]
    if not h:
        return None, "URI missing hostname"
    # If non-ASCII remains, convert to IDNA ASCII punycode (fail-closed on invalid IDNA)
    if any(ord(c) > 127 for c in h):
        try:
            h = h.encode("idna").decode("ascii").lower().rstrip(".")
        except UnicodeError:
            return None, f"invalid internationalized hostname {raw_host!r}"
    if any(ch in h for ch in ("\r", "\n", "\x00", "\t", " ", "\\", "@")):
        return None, "normalized hostname contains forbidden characters"
    return h, None


def _check_ip_allowed(ip: Any, *, allow_loopback: bool = False) -> Tuple[bool, str]:
    """Validate an IPv4/IPv6 object and every embedded/translated IPv4 address against SSRF ranges."""
    check_ips: List[Any] = []
    queue: List[Any] = [ip]
    seen: Set[str] = set()
    while queue:
        cur = queue.pop(0)
        cs = str(cur)
        if cs in seen:
            continue
        seen.add(cs)
        if isinstance(cur, ipaddress.IPv6Address):
            if cur.ipv4_mapped is not None:
                queue.append(cur.ipv4_mapped)
                continue
            if cur.sixtofour is not None:
                queue.append(cur.sixtofour)
            if cur.teredo is not None:
                queue.extend(cur.teredo)
            if cur in _NAT64_WELL_KNOWN or cur in _NAT64_LOCAL_USE or cur in _IPV4_TRANSLATED:
                queue.append(ipaddress.IPv4Address(int(cur) & 0xFFFFFFFF))
            elif cur in _IPV4_COMPAT and int(cur) > 1:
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
        if isinstance(cur, ipaddress.IPv4Address) and cur in _CGNAT_NET:
            return False, f"non-global/shared CGNAT IP {cur_s!r} blocked (SSRF risk)"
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
            return False, f"non-global/shared IP {cur_s!r} blocked (SSRF risk)"
    return True, "ok"


def _domain_allowed(host: str, allowed_domains: Sequence[str]) -> bool:
    if not allowed_domains:
        return False
    h = host.strip().lower().rstrip(".")
    for raw_dom in allowed_domains:
        d = str(raw_dom or "").strip().lower().lstrip(".").rstrip(".")
        if not d:
            continue
        if h == d or h.endswith("." + d):
            return True
    return False


def validate_remote_uri_ssrf(
    uri: str,
    *,
    allow_loopback: bool = False,
    allow_http: bool = True,
    allowed_domains: Optional[Sequence[str]] = None,
) -> Tuple[bool, str]:
    """Validate a remote URI against SSRF targets, parser differentials, and optional domain allowlists.

    Rejects:
    - Backslashes (`\\`) before query/fragment (prevents WHATWG `169.254.169.254\\@public.com` differential)
    - Embedded userinfo (`@`, `username`, `password`)
    - Non-http(s) schemes (or `http` when `allow_http=False`)
    - Control chars (`\\r`, `\\n`, `\\x00`, `\\t`), invalid ports, fullwidth/IDN tricks
    - Cloud metadata endpoints, loopback (unless `allow_loopback=True`), RFC1918, ULA, CGNAT,
      link-local, multicast, reserved, IPv4-mapped/translated/compatible IPv6, NAT64, 6to4, Teredo,
      and obfuscated integer/octal/hex IP literals.
    """
    raw = str(uri or "").strip()
    if not raw:
        return False, "empty URI"
    if any(ch in raw for ch in ("\r", "\n", "\x00", "\t")):
        return False, "URI contains forbidden control characters"

    # Reject backslash in scheme/authority/path (prevents WHATWG backslash authority parser differential)
    pre_qf = raw.split("#", 1)[0].split("?", 1)[0]
    if "\\" in pre_qf:
        return False, "URI contains forbidden backslash (URL parser differential risk)"

    try:
        parsed = urlparse(raw)
    except ValueError as exc:
        return False, f"malformed URI: {exc}"

    scheme = (parsed.scheme or "").lower()
    allowed_schemes = ("http", "https") if allow_http else ("https",)
    if scheme not in allowed_schemes:
        return False, f"disallowed URI scheme {scheme!r} (allowed: {'/'.join(allowed_schemes)})"

    netloc = parsed.netloc or ""
    if parsed.username is not None or parsed.password is not None or "@" in netloc:
        return False, "URI must not contain embedded userinfo (@)"

    try:
        _ = parsed.port
    except ValueError:
        return False, "URI contains invalid port"

    raw_host = parsed.hostname or ""
    host, host_err = _normalize_host(raw_host)
    if host_err or not host:
        return False, host_err or "URI missing hostname"

    if host in _METADATA_HOSTS or host in _METADATA_IPS or host.endswith(".internal"):
        return False, f"blocked cloud metadata or internal host {host!r}"

    if host == "localhost" or host.endswith(".localhost"):
        if not allow_loopback:
            return False, f"loopback host {host!r} blocked (pass allow_loopback=True for local tracking servers)"
        if allowed_domains is not None and not _domain_allowed(host, allowed_domains):
            return False, f"host {host!r} not in allowed_domains"
        return True, "ok (loopback explicitly allowed)"

    ip = _try_parse_obfuscated_ip(host)
    if ip is not None:
        ok_ip, reason_ip = _check_ip_allowed(ip, allow_loopback=allow_loopback)
        if not ok_ip:
            return False, reason_ip
        if allowed_domains is not None and not _domain_allowed(host, allowed_domains):
            return False, f"IP host {host!r} not in allowed_domains"
        return True, reason_ip

    if host.endswith(".local"):
        return False, f"local network host {host!r} blocked (SSRF risk)"
    if "." not in host:
        return False, f"unqualified internal hostname {host!r} blocked (SSRF risk)"
    if allowed_domains is not None and not _domain_allowed(host, allowed_domains):
        return False, f"host {host!r} not in allowed_domains"
    return True, "ok"


def resolve_and_check_host(
    host: str,
    port: int,
    *,
    allow_loopback: bool = False,
) -> Tuple[bool, List[str], str]:
    """Resolve all A/AAAA DNS records for `host` and fail closed if ANY returned IP is disallowed."""
    norm_host, err = _normalize_host(host)
    if err or not norm_host:
        return False, [], err or "empty host"
    if norm_host in _METADATA_HOSTS or norm_host in _METADATA_IPS or norm_host.endswith(".internal"):
        return False, [], f"blocked cloud metadata or internal host {norm_host!r}"

    lit_ip = _try_parse_obfuscated_ip(norm_host)
    if lit_ip is not None:
        ok_ip, rsn = _check_ip_allowed(lit_ip, allow_loopback=allow_loopback)
        return (True, [str(lit_ip)], rsn) if ok_ip else (False, [], rsn)

    try:
        infos = socket.getaddrinfo(norm_host, int(port), type=socket.SOCK_STREAM)
    except (OSError, ValueError) as exc:
        return False, [], f"DNS resolution failed for {norm_host!r}: {exc}"

    if not infos:
        return False, [], f"DNS resolution returned no addresses for {norm_host!r}"

    ips: List[str] = []
    seen: Set[str] = set()
    for _fam, _type, _proto, _canon, sockaddr in infos:
        raw_ip = str(sockaddr[0])
        clean_ip = raw_ip.split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(clean_ip)
        except ValueError:
            return False, [], f"unparseable resolved IP {raw_ip!r}"
        ok_ip, rsn = _check_ip_allowed(ip_obj, allow_loopback=allow_loopback)
        if not ok_ip:
            return False, [], f"DNS record for {norm_host!r} resolved to blocked address: {rsn}"
        s_ip = str(ip_obj)
        if s_ip not in seen:
            seen.add(s_ip)
            ips.append(s_ip)

    if not ips:
        return False, [], f"DNS resolution produced no usable addresses for {norm_host!r}"
    return True, ips, "ok"


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection connecting directly to a pre-validated pinned IP (zero DNS re-resolution)."""

    def __init__(self, pinned_ip: str, port: int, timeout: float = 15.0) -> None:
        super().__init__(pinned_ip, port=port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._pinned_ip, self.port), self.timeout, getattr(self, "source_address", None),
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection connecting to a pinned IP while preserving TLS SNI & hostname certificate check."""

    def __init__(
        self,
        pinned_ip: str,
        sni_host: str,
        port: int,
        timeout: float = 15.0,
        context: Optional[ssl.SSLContext] = None,
    ) -> None:
        ctx = context if context is not None else ssl.create_default_context()
        super().__init__(sni_host, port=port, timeout=timeout, context=ctx)
        self._pinned_ip = pinned_ip
        self._sni_host = sni_host
        self._tls_context: ssl.SSLContext = ctx

    def connect(self) -> None:
        raw_sock = socket.create_connection(
            (self._pinned_ip, self.port), self.timeout, getattr(self, "source_address", None),
        )
        try:
            self.sock = self._tls_context.wrap_socket(raw_sock, server_hostname=self._sni_host)
        except Exception:
            try:
                raw_sock.close()
            except OSError:
                pass
            raise


def _parse_retry_after(value: Optional[str], cap_s: float) -> float:
    if not value:
        return min(1.0, cap_s)
    s = str(value).strip()
    try:
        secs = float(s)
        return max(0.0, min(secs, cap_s))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt is not None:
            delta = dt.timestamp() - time.time()
            return max(0.0, min(delta, cap_s))
    except Exception:  # noqa: BLE001
        pass
    return min(1.0, cap_s)


def _format_host_header(host: str, port: int, scheme: str) -> str:
    h_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    default_port = 443 if scheme == "https" else 80
    return h_fmt if port == default_port else f"{h_fmt}:{port}"


def safe_http_fetch(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout_s: float = 15.0,
    max_bytes: int = 4 * 1024 * 1024,
    max_redirects: int = 5,
    allow_loopback: bool = False,
    allow_http: bool = False,
    allowed_domains: Optional[Sequence[str]] = None,
    etag: Optional[str] = None,
    max_retries: int = 2,
) -> Dict[str, Any]:
    """SSRF-safe, IP-pinned, size-bounded stdlib HTTP(S) fetch with redirect re-validation, ETag & Retry-After.

    Never follows a redirect without re-running full SSRF validation + DNS IP pinning.
    Streams response body in 64 KiB chunks and fails closed if size exceeds `max_bytes`.
    """
    cur_url = str(url or "").strip()
    cur_method = str(method or "GET").strip().upper()
    req_body = body
    cap_bytes = max(1, int(max_bytes))
    req_timeout = max(0.5, float(timeout_s))

    base_headers: Dict[str, str] = {"User-Agent": "nn-training-harness/stdlib"}
    if isinstance(headers, dict):
        for hk, hv in headers.items():
            ks = str(hk or "").strip()
            vs = str(hv or "").strip()
            if not ks or _HEADER_CTRL_RE.search(ks) or _HEADER_CTRL_RE.search(vs):
                return {
                    "ok": False,
                    "status": 0,
                    "url": str(url),
                    "final_url": cur_url,
                    "headers": {},
                    "body": b"",
                    "not_modified": False,
                    "etag": None,
                    "resolved_ip": None,
                    "error": f"invalid HTTP header {ks!r}",
                }
            base_headers[ks] = vs
    if etag:
        et_s = str(etag).strip()
        if not _HEADER_CTRL_RE.search(et_s):
            base_headers["If-None-Match"] = et_s

    def _fail(msg: str, status: int = 0, resolved_ip: Optional[str] = None, resp_hdrs: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        return {
            "ok": False,
            "status": status,
            "url": str(url),
            "final_url": cur_url,
            "headers": resp_hdrs or {},
            "body": b"",
            "not_modified": False,
            "etag": (resp_hdrs or {}).get("etag"),
            "resolved_ip": resolved_ip,
            "error": msg,
        }

    orig_origin: Optional[Tuple[str, str, int]] = None
    cur_headers = dict(base_headers)

    for hop in range(max(0, int(max_redirects)) + 1):
        ok_uri, rsn_uri = validate_remote_uri_ssrf(
            cur_url,
            allow_loopback=allow_loopback,
            allow_http=allow_http,
            allowed_domains=allowed_domains,
        )
        if not ok_uri:
            return _fail(f"SSRF check rejected URI: {rsn_uri}")

        parsed = urlparse(cur_url)
        scheme = parsed.scheme.lower()
        host, host_err = _normalize_host(parsed.hostname or "")
        if host_err or not host:
            return _fail(host_err or "missing host")
        port = parsed.port or (443 if scheme == "https" else 80)
        origin = (scheme, host, port)
        if orig_origin is None:
            orig_origin = origin
        elif origin != orig_origin:
            # Strip credentials on cross-origin redirect
            for drop_k in list(cur_headers.keys()):
                if drop_k.lower() in ("authorization", "cookie", "proxy-authorization"):
                    del cur_headers[drop_k]

        ok_dns, ips, rsn_dns = resolve_and_check_host(host, port, allow_loopback=allow_loopback)
        if not ok_dns or not ips:
            return _fail(f"SSRF DNS check failed: {rsn_dns}")
        pinned_ip = ips[0]

        req_target = parsed.path or "/"
        if parsed.query:
            req_target = f"{req_target}?{parsed.query}"

        send_headers = dict(cur_headers)
        send_headers["Host"] = _format_host_header(host, port, scheme)

        status = 0
        resp_hdrs: Dict[str, str] = {}
        chunks: List[bytes] = []
        retries_done = 0

        while True:
            conn: Optional[http.client.HTTPConnection] = None
            try:
                if scheme == "https":
                    conn = _PinnedHTTPSConnection(pinned_ip, host, port, timeout=req_timeout)
                else:
                    conn = _PinnedHTTPConnection(pinned_ip, port, timeout=req_timeout)
                conn.request(cur_method, req_target, body=req_body, headers=send_headers)
                resp = conn.getresponse()
                status = int(resp.status)
                resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}

                if status == 304:
                    return {
                        "ok": True,
                        "status": 304,
                        "url": str(url),
                        "final_url": cur_url,
                        "headers": resp_hdrs,
                        "body": b"",
                        "not_modified": True,
                        "etag": resp_hdrs.get("etag") or etag,
                        "resolved_ip": pinned_ip,
                        "error": None,
                    }

                if status in (429, 503) and retries_done < max(0, int(max_retries)):
                    delay = _parse_retry_after(resp_hdrs.get("retry-after"), min(req_timeout, 10.0))
                    jitter = random.uniform(0.0, 0.25)
                    conn.close()
                    conn = None
                    time.sleep(min(delay + jitter, req_timeout))
                    retries_done += 1
                    continue

                if status in (301, 302, 303, 307, 308):
                    loc = resp_hdrs.get("location")
                    if not loc:
                        return _fail(f"HTTP {status} redirect missing Location header", status=status, resolved_ip=pinned_ip, resp_hdrs=resp_hdrs)
                    if hop >= max(0, int(max_redirects)):
                        return _fail(f"exceeded max_redirects ({max_redirects})", status=status, resolved_ip=pinned_ip, resp_hdrs=resp_hdrs)
                    cur_url = urljoin(cur_url, loc.strip())
                    if status == 303 and cur_method not in ("GET", "HEAD"):
                        cur_method = "GET"
                        req_body = None
                    break  # follow redirect in outer hop loop

                # Stream body with hard byte cap (64 KiB chunks)
                total = 0
                chunks = []
                while True:
                    block = resp.read(65536)
                    if not block:
                        break
                    total += len(block)
                    if total > cap_bytes:
                        return _fail(
                            f"response body exceeded max_bytes ({cap_bytes} bytes)",
                            status=status,
                            resolved_ip=pinned_ip,
                            resp_hdrs=resp_hdrs,
                        )
                    chunks.append(block)
                payload = b"".join(chunks)
                ok_status = 200 <= status < 300
                return {
                    "ok": ok_status,
                    "status": status,
                    "url": str(url),
                    "final_url": cur_url,
                    "headers": resp_hdrs,
                    "body": payload,
                    "not_modified": False,
                    "etag": resp_hdrs.get("etag"),
                    "resolved_ip": pinned_ip,
                    "error": None if ok_status else f"HTTP {status}",
                }
            except (OSError, http.client.HTTPException, ssl.SSLError, ValueError) as exc:
                return _fail(f"HTTP fetch error: {type(exc).__name__}: {exc}", resolved_ip=pinned_ip)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass

    return _fail(f"exceeded max_redirects ({max_redirects})")


def safe_parse_xml(raw: Any) -> ET.Element:
    """Safely parse XML bytes/str, rejecting `<!DOCTYPE` / `<!ENTITY` declarations (XXE / Billion Laughs)."""
    if isinstance(raw, (bytes, bytearray)):
        raw_bytes = bytes(raw)
        if _XML_FORBIDDEN_BYTES_RE.search(raw_bytes):
            raise ValueError("Refusing XML containing forbidden <!DOCTYPE or <!ENTITY declaration")
        # Also decode UTF-16/UTF-8 text so multi-byte encodings cannot hide <!DOCTYPE
        if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
            decoded = raw_bytes.decode("utf-16", errors="replace")
        else:
            decoded = raw_bytes.decode("utf-8", errors="replace")
        if _XML_FORBIDDEN_TEXT_RE.search(decoded):
            raise ValueError("Refusing XML containing forbidden <!DOCTYPE or <!ENTITY declaration")
        try:
            return ET.fromstring(raw_bytes)  # noqa: S314 -- pre-parse DOCTYPE/ENTITY guard rejects XXE/entity expansion
        except ET.ParseError as exc:
            raise ValueError(f"Invalid XML: {exc}") from exc
    if isinstance(raw, str):
        if _XML_FORBIDDEN_TEXT_RE.search(raw):
            raise ValueError("Refusing XML containing forbidden <!DOCTYPE or <!ENTITY declaration")
        try:
            return ET.fromstring(raw)  # noqa: S314 -- pre-parse DOCTYPE/ENTITY guard rejects XXE/entity expansion
        except ET.ParseError as exc:
            raise ValueError(f"Invalid XML: {exc}") from exc
    raise ValueError(f"Expected bytes or str for XML parsing, got {type(raw).__name__}")
