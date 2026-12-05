#!/usr/bin/env python3
"""Opt-in RunPod, Prime Intellect & Lambda Labs cloud drivers for `nn-training-harness` (Python 3.8+, pure stdlib).

Implements the uniform `nnharness.drivers` plugin protocol for three pure-stdlib REST GPU providers:
  - `RunPodDriver` (`api.runpod.io`)
  - `PrimeIntellectDriver` (`api.primeintellect.ai`)
  - `LambdaDriver` (`cloud.lambdalabs.com`)

Security & Metering Invariants:
  - Strict HTTPS + exact provider host allowlist + SSRF validation via `nnharness._net.safe_http_fetch`
    and `nnharness._net.validate_remote_uri_ssrf` BEFORE any transport call (even mock transports).
  - Hardened SSH/SCP `logs()` & `pull()` helper using `shlex.quote()` and `BatchMode=yes`.
  - Real-time per-minute metering (`accrued_cost_usd(elapsed_s, rate_per_hr)`) with fail-closed
    spend-cap auto-cancel check during `poll()` / `check_spend_cap()`.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import math
import os
import posixpath
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse

__all__ = [
    "PLUGIN_GROUP",
    "PLUGIN_PROTOCOL_VERSION",
    "PROVIDER_HOST_ALLOWLIST",
    "accrued_cost_usd",
    "RunPodDriver",
    "PrimeIntellectDriver",
    "LambdaDriver",
]

PLUGIN_GROUP = "nnharness.drivers"
PLUGIN_PROTOCOL_VERSION = "nnharness.driver/v1"

PROVIDER_HOST_ALLOWLIST: Dict[str, Tuple[str, ...]] = {
    "runpod": ("api.runpod.io",),
    "prime_intellect": ("api.primeintellect.ai",),
    "lambda": ("cloud.lambdalabs.com",),
}


def _import_net_module() -> Any:
    """Import `nnharness._net` with fallback to repo `src/` or vendored `.claude/` layout."""
    try:
        from nnharness import _net  # type: ignore

        return _net
    except ImportError:
        here = Path(__file__).resolve()
        for parent in here.parents:
            for cand in (parent / "src", parent / ".claude"):
                if (cand / "nnharness" / "_net.py").is_file():
                    cand_s = str(cand)
                    if cand_s not in sys.path:
                        sys.path.insert(0, cand_s)
                    from nnharness import _net  # type: ignore

                    return _net
        raise


_NET = _import_net_module()
safe_http_fetch = _NET.safe_http_fetch
validate_remote_uri_ssrf = _NET.validate_remote_uri_ssrf

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_GPU_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._/-]{0,63}$")
_SAFE_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,255}$")
_SAFE_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SAFE_SSH_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,31}$")
_SAFE_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:-]{0,253}$")
_SAFE_REMOTE_PATH_RE = re.compile(r"^(?:~|/[A-Za-z0-9._/-]{1,255}|~/[A-Za-z0-9._/-]{1,255})$")
_SHELL_META_RE = re.compile(r"[;&|`$<>()\r\n\x00]")

_BLOCKED_SSH_HOSTS = frozenset({
    "169.254.169.254",
    "169.254.170.2",
    "100.100.100.200",
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
})

_SENSITIVE_MOUNT_PREFIXES = frozenset({
    "/etc", "/proc", "/sys", "/dev", "/root", "/var/run", "/run",
    "/private/etc", "/private/var/run", "/private/var/db",
})
_SENSITIVE_MOUNT_SEGMENTS = frozenset({
    ".ssh", ".aws", ".gnupg", ".kube", ".docker", ".git-credentials",
    ".netrc", ".pypirc", ".npmrc", "docker.sock", ".env",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
    "credentials", "credentials.json", "service-account.json",
})
_SENSITIVE_KEY_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx")


def _has_control_chars(val: Any) -> bool:
    s = str(val if val is not None else "")
    return any(ch in s for ch in ("\r", "\n", "\x00"))


def _validate_finite_nonneg(val: Any, field_name: str, *, allow_zero: bool = True) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{field_name} must be a finite numeric value, got {val!r}")
    fv = float(val)
    if not math.isfinite(fv):
        raise ValueError(f"{field_name} must be finite, got {val!r}")
    if allow_zero:
        if fv < 0.0:
            raise ValueError(f"{field_name} must be >= 0, got {fv!r}")
    else:
        if fv <= 0.0:
            raise ValueError(f"{field_name} must be > 0, got {fv!r}")
    return fv


def _validate_positive_int(val: Any, field_name: str, *, minimum: int = 1, maximum: int = 100000) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{field_name} must be an integer, got {val!r}")
    if val < minimum or val > maximum:
        raise ValueError(f"{field_name} must be in [{minimum}, {maximum}], got {val!r}")
    return int(val)


def accrued_cost_usd(elapsed_s: float, rate_per_hr: float, *, min_billable_minutes: int = 1) -> float:
    """Compute real-time per-minute metered GPU cost (USD), rounding partial minutes UP fail-safely."""
    el = _validate_finite_nonneg(elapsed_s, "elapsed_s", allow_zero=True)
    rate = _validate_finite_nonneg(rate_per_hr, "rate_per_hr", allow_zero=True)
    min_mins = _validate_positive_int(min_billable_minutes, "min_billable_minutes", minimum=1, maximum=60)
    if el == 0.0 or rate == 0.0:
        return 0.0
    billable_minutes = max(min_mins, int(math.ceil(el / 60.0)))
    return round((float(billable_minutes) / 60.0) * rate, 6)


def _check_sensitive_dest_path(raw_path: str, *, label: str = "dest_dir") -> None:
    raw = str(raw_path if raw_path is not None else "").strip()
    if not raw:
        raise ValueError(f"refusing empty {label}")
    if _has_control_chars(raw):
        raise ValueError(f"refusing control characters in {label} {raw!r}")
    if raw in ("/", "\\") or re.fullmatch(r"[A-Za-z]:[/\\]?", raw):
        raise ValueError(f"refusing root {label} {raw!r}")
    raw_posix = raw.replace("\\", "/")
    if ".." in [seg for seg in raw_posix.split("/") if seg]:
        raise ValueError(f"refusing path traversal '..' in {label} {raw!r}")
    candidates: List[str] = [raw]
    if raw_posix.startswith("/"):
        candidates.append(posixpath.normpath(raw_posix))
    try:
        expanded = os.path.expanduser(raw)
        candidates.append(expanded)
        candidates.append(str(Path(expanded).resolve()))
    except OSError:
        pass
    for cand in candidates:
        norm = cand.replace("\\", "/")
        if norm.startswith("/"):
            norm = re.sub(r"^/+", "/", norm)
        norm = norm.rstrip("/")
        if not norm or norm == "/" or re.fullmatch(r"[A-Za-z]:", norm):
            raise ValueError(f"refusing root/empty {label} {raw!r}")
        norm_lo = norm.lower()
        if norm_lo in _SENSITIVE_MOUNT_PREFIXES or any(
            norm_lo.startswith(p + "/") for p in _SENSITIVE_MOUNT_PREFIXES
        ):
            raise ValueError(f"refusing sensitive system {label} {raw!r}")
        parts = [seg.lower() for seg in norm.split("/") if seg]
        for idx, seg in enumerate(parts):
            if (
                seg in _SENSITIVE_MOUNT_SEGMENTS
                or seg.startswith(".env.")
                or seg.endswith(".env")
                or "_ed25519" in seg
                or "signing_key" in seg
                or seg.endswith(_SENSITIVE_KEY_SUFFIXES)
            ):
                raise ValueError(f"refusing sensitive {label} {raw!r} (blocked segment {seg!r})")
            if seg == ".config" and idx + 1 < len(parts) and parts[idx + 1] in ("gh", "gcloud", "aws", "kube"):
                raise ValueError(f"refusing sensitive {label} {raw!r} (blocked '.config/{parts[idx + 1]}')")


def _validate_remote_path(remote_path: str, *, label: str = "remote_path") -> str:
    rp = str(remote_path if remote_path is not None else "").strip()
    if not rp or _has_control_chars(rp) or _SHELL_META_RE.search(rp):
        raise ValueError(f"invalid {label} {remote_path!r}: control or shell metacharacters forbidden")
    if rp == "/" or not _SAFE_REMOTE_PATH_RE.fullmatch(rp) or ".." in rp.split("/"):
        raise ValueError(f"invalid {label} {remote_path!r}")
    return rp


def _invoke_runner(
    runner: Optional[Callable[..., Any]],
    argv: Sequence[str],
    *,
    timeout_s: float = 120.0,
) -> Dict[str, Any]:
    cmd_list = [str(x) for x in argv]
    if runner is None:
        try:
            proc = subprocess.run(
                cmd_list,
                capture_output=True,
                text=True,
                timeout=float(timeout_s),
                shell=False,
            )
            return {
                "ok": proc.returncode == 0,
                "returncode": int(proc.returncode),
                "stdout": str(proc.stdout or ""),
                "stderr": str(proc.stderr or ""),
                "cmd": cmd_list,
            }
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "ok": False,
                "returncode": -1,
                "stdout": "",
                "stderr": f"{type(exc).__name__}: {exc}",
                "cmd": cmd_list,
            }

    call_kwargs: Dict[str, Any] = {}
    try:
        sig = inspect.signature(runner)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if has_var_kw or "timeout_s" in sig.parameters:
            call_kwargs["timeout_s"] = timeout_s
    except (TypeError, ValueError):
        pass

    res = runner(cmd_list, **call_kwargs)
    if isinstance(res, dict):
        rc = int(res.get("returncode", 0 if res.get("ok", True) else 1))
        ok = bool(res.get("ok", rc == 0))
        return {
            "ok": ok,
            "returncode": rc,
            "stdout": str(res.get("stdout") or ""),
            "stderr": str(res.get("stderr") or ""),
            "cmd": cmd_list,
            "raw": res,
        }
    if isinstance(res, (tuple, list)) and len(res) >= 2:
        rc = int(res[0])
        out = str(res[1] or "")
        err = str(res[2] or "") if len(res) >= 3 else ""
        return {"ok": rc == 0, "returncode": rc, "stdout": out, "stderr": err, "cmd": cmd_list}
    if isinstance(res, str):
        return {"ok": True, "returncode": 0, "stdout": res, "stderr": "", "cmd": cmd_list}
    rc = int(getattr(res, "returncode", 0))
    return {
        "ok": rc == 0,
        "returncode": rc,
        "stdout": str(getattr(res, "stdout", "") or ""),
        "stderr": str(getattr(res, "stderr", "") or ""),
        "cmd": cmd_list,
    }


def _normalize_rest_state(raw_state: str) -> str:
    up = str(raw_state or "").strip().upper()
    if up in ("RUNNING", "ACTIVE", "UP", "READY"):
        return "RUNNING"
    if up in ("PENDING", "PROVISIONING", "BOOTING", "STARTING", "CREATED", "INITIALIZING"):
        return "PENDING"
    if up in ("EXITED", "COMPLETED", "SUCCEEDED", "DONE"):
        return "SUCCEEDED"
    if up in ("TERMINATED", "TERMINATING", "STOPPED", "CANCELLED", "CANCELED", "DELETED"):
        return "CANCELLED"
    if up in ("FAILED", "ERROR", "UNHEALTHY"):
        return "FAILED"
    if "PREEMPT" in up:
        return "PREEMPTED"
    return "UNKNOWN"


class _BaseRestGPUDriver:
    """Shared SSRF-hardened stdlib REST + SSH pull/log + per-minute metering base class."""

    DRIVER_NAME: str = ""
    PLUGIN_GROUP: str = PLUGIN_GROUP
    PLUGIN_PROTOCOL_VERSION: str = PLUGIN_PROTOCOL_VERSION
    ALLOWED_HOSTS: Tuple[str, ...] = ()
    DEFAULT_API_BASE: str = ""
    API_KEY_ENV: str = ""
    DEFAULT_GPU_RATES_USD: Dict[str, float] = {}

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        http_fetch: Optional[Callable[..., Dict[str, Any]]] = None,
        runner: Optional[Callable[..., Any]] = None,
        ssh_bin: str = "ssh",
        scp_bin: str = "scp",
        spend_cap_usd: Optional[float] = None,
        price_table: Optional[Dict[str, float]] = None,
        timeout_s: float = 30.0,
    ) -> None:
        if not ssh_bin or _has_control_chars(ssh_bin) or _SHELL_META_RE.search(ssh_bin):
            raise ValueError(f"invalid ssh_bin {ssh_bin!r}")
        if not scp_bin or _has_control_chars(scp_bin) or _SHELL_META_RE.search(scp_bin):
            raise ValueError(f"invalid scp_bin {scp_bin!r}")
        base_url = str(api_base or self.DEFAULT_API_BASE).strip().rstrip("/")
        self._assert_allowed_https_url(base_url)

        self.api_base = base_url
        self._api_key = api_key if api_key is not None else os.environ.get(self.API_KEY_ENV, "")
        if self._api_key and _has_control_chars(self._api_key):
            raise ValueError("api_key must not contain control characters")
        self.http_fetch = http_fetch
        self.runner = runner
        self.ssh_bin = str(ssh_bin)
        self.scp_bin = str(scp_bin)
        self.timeout_s = _validate_finite_nonneg(timeout_s, "timeout_s", allow_zero=False)
        self.spend_cap_usd: Optional[float] = (
            _validate_finite_nonneg(spend_cap_usd, "spend_cap_usd", allow_zero=True)
            if spend_cap_usd is not None
            else None
        )
        self.price_table: Dict[str, float] = dict(self.DEFAULT_GPU_RATES_USD)
        if price_table:
            for k, v in price_table.items():
                self.price_table[str(k).upper()] = _validate_finite_nonneg(v, f"price_table[{k!r}]")

    # ------------------------------------------------------------------ SSRF & HTTPS enforcement
    def _assert_allowed_https_url(self, url: str) -> str:
        """Fail-closed URL validation: HTTPS only, no SSRF/private/loopback/metadata, exact provider host."""
        ok, reason = validate_remote_uri_ssrf(
            url,
            allow_loopback=False,
            allow_http=False,
            allowed_domains=self.ALLOWED_HOSTS,
        )
        if not ok:
            raise ValueError(f"{self.DRIVER_NAME}: SSRF/allowlist rejected URL {url!r}: {reason}")
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if host not in self.ALLOWED_HOSTS:
            raise ValueError(
                f"{self.DRIVER_NAME}: host {host!r} not in strict provider allowlist {list(self.ALLOWED_HOSTS)}"
            )
        return url

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if _has_control_chars(path) or not str(path).startswith("/"):
            raise ValueError(f"invalid API path {path!r}")
        url = self._assert_allowed_https_url(f"{self.api_base}{path}")
        headers: Dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        body_bytes = json.dumps(payload, sort_keys=True).encode("utf-8") if payload is not None else None

        transport = self.http_fetch if self.http_fetch is not None else safe_http_fetch
        call_kwargs: Dict[str, Any] = {
            "method": method.upper(),
            "headers": headers,
            "body": body_bytes,
            "timeout_s": self.timeout_s,
            "allow_loopback": False,
            "allow_http": False,
            "allowed_domains": self.ALLOWED_HOSTS,
            "max_redirects": 0,
        }
        if self.http_fetch is not None:
            # Adapt cleanly if a test mock takes a subset of kwargs
            try:
                sig = inspect.signature(self.http_fetch)
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                if not has_var_kw:
                    call_kwargs = {k: v for k, v in call_kwargs.items() if k in sig.parameters}
            except (TypeError, ValueError):
                pass

        resp = transport(url, **call_kwargs)
        if not isinstance(resp, dict):
            raise ValueError(f"{self.DRIVER_NAME}: unexpected transport response type {type(resp).__name__}")
        raw_body = resp.get("body", b"")
        if isinstance(raw_body, (bytes, bytearray)):
            body_text = bytes(raw_body).decode("utf-8", errors="replace")
        else:
            body_text = str(raw_body or "")
        parsed_json: Any = None
        if body_text.strip():
            try:
                parsed_json = json.loads(body_text)
            except ValueError:
                parsed_json = None
        return {
            "ok": bool(resp.get("ok", False)),
            "status": int(resp.get("status", 0)),
            "url": url,
            "data": parsed_json,
            "body_text": body_text,
            "error": resp.get("error"),
        }

    # ------------------------------------------------------------------ Common validation & metering
    def _resolve_spend_cap(self, override: Any = None) -> float:
        raw = override if override is not None else self.spend_cap_usd
        if raw is None:
            raise ValueError(f"{self.DRIVER_NAME}: spend_cap_usd is required (fail-closed)")
        return _validate_finite_nonneg(raw, "spend_cap_usd", allow_zero=True)

    def _validate_common_spec(self, job_spec: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(job_spec, dict):
            raise ValueError("job_spec must be a dict")
        name = str(job_spec.get("name") or f"nn-{self.DRIVER_NAME}-job").strip()
        if _has_control_chars(name) or not _SAFE_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid job name {name!r}")

        gpu_type = str(job_spec.get("gpu_type") or job_spec.get("instance_type") or self._default_gpu_type()).strip()
        if _has_control_chars(gpu_type) or not _SAFE_GPU_RE.fullmatch(gpu_type):
            raise ValueError(f"invalid gpu_type {gpu_type!r}")
        gpu_count = _validate_positive_int(job_spec.get("gpu_count", 1), "gpu_count", minimum=1, maximum=64)

        image = str(job_spec.get("image") or "nvcr.io/nvidia/pytorch:26.10-py3").strip()
        if _has_control_chars(image) or not _SAFE_IMAGE_RE.fullmatch(image):
            raise ValueError(f"invalid container image {image!r}")

        hours = _validate_finite_nonneg(job_spec.get("hours", 1.0), "hours", allow_zero=False)
        disk_gb = _validate_positive_int(job_spec.get("disk_gb", 100), "disk_gb", minimum=10, maximum=16384)
        region = job_spec.get("region")
        if region is not None:
            region = str(region).strip()
            if _has_control_chars(region) or not _SAFE_NAME_RE.fullmatch(region):
                raise ValueError(f"invalid region {region!r}")

        envs_raw = job_spec.get("envs") or job_spec.get("env") or {}
        if not isinstance(envs_raw, dict):
            raise ValueError("envs must be a dict")
        envs: Dict[str, str] = {}
        for k, v in envs_raw.items():
            ks, vs = str(k), str(v)
            if not _SAFE_ENV_KEY_RE.fullmatch(ks):
                raise ValueError(f"invalid env key {ks!r}")
            if _has_control_chars(vs):
                raise ValueError(f"env value for {ks!r} must not contain control characters")
            envs[ks] = vs

        hourly_override = job_spec.get("hourly_rate_usd")
        if hourly_override is not None:
            hourly_override = _validate_finite_nonneg(hourly_override, "hourly_rate_usd", allow_zero=True)

        remote_run_dir = _validate_remote_path(
            str(job_spec.get("remote_run_dir") or f"/workspace/runs/{name}"),
            label="remote_run_dir",
        )
        remote_log_path = _validate_remote_path(
            str(job_spec.get("remote_log_path") or f"{remote_run_dir}/train.log"),
            label="remote_log_path",
        )

        ssh_key_names_raw = job_spec.get("ssh_key_names") or []
        if not isinstance(ssh_key_names_raw, (list, tuple)):
            raise ValueError("ssh_key_names must be a list of strings")
        ssh_key_names: List[str] = []
        for sk in ssh_key_names_raw:
            sks = str(sk).strip()
            if not sks or _has_control_chars(sks) or not _SAFE_NAME_RE.fullmatch(sks):
                raise ValueError(f"invalid ssh_key_name {sk!r}")
            ssh_key_names.append(sks)

        return {
            "name": name,
            "gpu_type": gpu_type,
            "gpu_count": gpu_count,
            "image": image,
            "hours": hours,
            "disk_gb": disk_gb,
            "region": region,
            "envs": envs,
            "hourly_rate_usd": hourly_override,
            "spend_cap_usd": job_spec.get("spend_cap_usd"),
            "remote_run_dir": remote_run_dir,
            "remote_log_path": remote_log_path,
            "ssh_key_names": ssh_key_names,
            "spot": bool(job_spec.get("spot", False)),
        }

    def _default_gpu_type(self) -> str:
        return "H100"

    def _lookup_rate_per_gpu_hr(self, gpu_type: str) -> float:
        gu = gpu_type.upper()
        if gu in self.price_table:
            return self.price_table[gu]
        for key, rate in self.price_table.items():
            if key in gu:
                return rate
        return 2.50

    def cost_estimate(self, job_spec: Dict[str, Any], *, hours: float = 1.0) -> Dict[str, Any]:
        """Estimate GPU instance cost (USD) with spend-cap check."""
        hrs = _validate_finite_nonneg(hours, "hours", allow_zero=True)
        cfg = self._validate_common_spec(job_spec)
        per_gpu_hr = (
            float(cfg["hourly_rate_usd"])
            if cfg["hourly_rate_usd"] is not None
            else self._lookup_rate_per_gpu_hr(cfg["gpu_type"])
        )
        hourly_total = per_gpu_hr * float(cfg["gpu_count"])
        est_usd = hourly_total * hrs

        raw_cap = cfg.get("spend_cap_usd") if cfg.get("spend_cap_usd") is not None else self.spend_cap_usd
        cap: Optional[float] = None
        within_cap: Optional[bool] = None
        if raw_cap is not None:
            cap = _validate_finite_nonneg(raw_cap, "spend_cap_usd", allow_zero=True)
            within_cap = est_usd <= (cap + 1e-9)

        return {
            "driver": self.DRIVER_NAME,
            "gpu_type": cfg["gpu_type"],
            "gpu_count": cfg["gpu_count"],
            "hours": round(hrs, 4),
            "hourly_rate_usd": round(hourly_total, 4),
            "estimated_cost_usd": round(est_usd, 4),
            "spend_cap_usd": round(cap, 4) if cap is not None else None,
            "within_spend_cap": within_cap,
            "spot": cfg["spot"],
            "currency": "USD",
        }

    # Provider hooks overridden by subclasses
    def _build_submit_request(self, cfg: Dict[str, Any], cap: float) -> Tuple[str, str, Dict[str, Any]]:
        raise NotImplementedError

    def _extract_submitted_id(self, data: Any, default_id: str) -> str:
        raise NotImplementedError

    def _build_poll_request(self, job_id: str) -> Tuple[str, str]:
        raise NotImplementedError

    def _parse_poll_response(self, data: Any) -> Tuple[str, Dict[str, Any]]:
        raise NotImplementedError

    def _build_cancel_request(self, job_id: str) -> Tuple[str, str, Optional[Dict[str, Any]]]:
        raise NotImplementedError

    def submit(self, job_spec: Dict[str, Any], *, dry_run: bool = False) -> Dict[str, Any]:
        """Validate spec, enforce spend_cap_usd fail-closed, and launch via provider HTTPS REST API."""
        cfg = self._validate_common_spec(job_spec)
        cap = self._resolve_spend_cap(cfg.get("spend_cap_usd"))
        est = self.cost_estimate(job_spec, hours=cfg["hours"])
        est_usd = float(est["estimated_cost_usd"])
        if not math.isfinite(est_usd) or est_usd > (cap + 1e-9):
            raise ValueError(
                f"{self.DRIVER_NAME}: estimated cost ${est_usd:.4f} exceeds spend_cap_usd ${cap:.4f}"
            )

        method, path, payload = self._build_submit_request(cfg, cap)
        url = self._assert_allowed_https_url(f"{self.api_base}{path}")
        tag = hashlib.sha256(f"{self.DRIVER_NAME}:{cfg['name']}:{time.time():.6f}".encode("utf-8")).hexdigest()[:10]
        now = round(time.time(), 3)

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "driver": self.DRIVER_NAME,
                "job_id": f"dryrun-{self.DRIVER_NAME}-{tag}",
                "name": cfg["name"],
                "method": method,
                "url": url,
                "payload": payload,
                "hourly_rate_usd": est["hourly_rate_usd"],
                "spend_cap_usd": cap,
                "started_at": now,
                "remote_run_dir": cfg["remote_run_dir"],
                "remote_log_path": cfg["remote_log_path"],
                "cost_estimate": est,
            }

        resp = self._request_json(method, path, payload=payload)
        if not resp["ok"]:
            return {
                "ok": False,
                "dry_run": False,
                "driver": self.DRIVER_NAME,
                "name": cfg["name"],
                "status": resp["status"],
                "url": resp["url"],
                "error": resp["error"] or f"HTTP {resp['status']}",
                "cost_estimate": est,
            }

        jid = self._extract_submitted_id(resp["data"], default_id=f"{self.DRIVER_NAME}-{tag}")
        ssh_info = self._extract_ssh_info(resp["data"])
        out: Dict[str, Any] = {
            "ok": True,
            "dry_run": False,
            "driver": self.DRIVER_NAME,
            "job_id": jid,
            "name": cfg["name"],
            "url": resp["url"],
            "hourly_rate_usd": est["hourly_rate_usd"],
            "spend_cap_usd": cap,
            "started_at": now,
            "remote_run_dir": cfg["remote_run_dir"],
            "remote_log_path": cfg["remote_log_path"],
            "cost_estimate": est,
        }
        out.update(ssh_info)
        return out

    @staticmethod
    def _extract_ssh_info(data: Any) -> Dict[str, Any]:
        info: Dict[str, Any] = {}
        if not isinstance(data, dict):
            return info
        host = data.get("ssh_host") or data.get("ip") or data.get("publicIp")
        if host and isinstance(host, str):
            info["ssh_host"] = host.strip()
        port = data.get("ssh_port")
        if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
            info["ssh_port"] = port
        user = data.get("ssh_user")
        if user and isinstance(user, str):
            info["ssh_user"] = user.strip()
        return info

    @staticmethod
    def _extract_handle(handle: Any) -> Tuple[str, Dict[str, Any]]:
        if isinstance(handle, str):
            jid = handle.strip()
            meta: Dict[str, Any] = {"job_id": jid}
        elif isinstance(handle, dict):
            jid = str(handle.get("job_id") or handle.get("id") or handle.get("pod_id") or handle.get("instance_id") or "").strip()
            meta = dict(handle)
        else:
            raise ValueError(f"unsupported handle type {type(handle).__name__}")
        if not jid or _has_control_chars(jid) or not _SAFE_ID_RE.fullmatch(jid):
            raise ValueError(f"invalid handle job_id {jid!r}")
        return jid, meta

    def check_spend_cap(
        self,
        handle: Any,
        *,
        elapsed_s: Optional[float] = None,
        rate_per_hr: Optional[float] = None,
        spend_cap_usd: Optional[float] = None,
        auto_cancel: bool = False,
    ) -> Dict[str, Any]:
        """Real-time per-minute metering & fail-closed spend-cap auto-cancel check."""
        jid, meta = self._extract_handle(handle)
        cap = self._resolve_spend_cap(spend_cap_usd if spend_cap_usd is not None else meta.get("spend_cap_usd"))
        rate_raw = rate_per_hr if rate_per_hr is not None else meta.get("hourly_rate_usd")
        if rate_raw is None:
            raise ValueError("hourly_rate_usd is required on handle or rate_per_hr argument for metering")
        rate = _validate_finite_nonneg(rate_raw, "hourly_rate_usd", allow_zero=True)
        if elapsed_s is not None:
            el = _validate_finite_nonneg(elapsed_s, "elapsed_s", allow_zero=True)
        else:
            started_at = meta.get("started_at")
            if started_at is None:
                el = 0.0
            else:
                st = _validate_finite_nonneg(started_at, "started_at", allow_zero=True)
                el = max(0.0, time.time() - st)

        accrued = accrued_cost_usd(el, rate)
        cap_exceeded = (accrued > cap) or (el > 0.0 and cap > 0.0 and accrued >= cap) or (el > 0.0 and cap == 0.0 and accrued > 0.0)
        cancel_res: Optional[Dict[str, Any]] = None
        auto_cancelled = False
        if cap_exceeded and auto_cancel:
            cancel_res = self.cancel(meta)
            auto_cancelled = bool(cancel_res.get("cancelled", False))

        return {
            "driver": self.DRIVER_NAME,
            "job_id": jid,
            "elapsed_s": round(el, 3),
            "hourly_rate_usd": round(rate, 4),
            "accrued_cost_usd": accrued,
            "spend_cap_usd": round(cap, 4),
            "cap_exceeded": cap_exceeded,
            "auto_cancelled": auto_cancelled,
            "cancel_result": cancel_res,
        }

    def poll(
        self,
        handle: Any,
        *,
        elapsed_s: Optional[float] = None,
        auto_cancel_on_cap: bool = True,
    ) -> Dict[str, Any]:
        """Poll instance status via REST and enforce per-minute spend-cap auto-cancel if active."""
        jid, meta = self._extract_handle(handle)
        method, path = self._build_poll_request(jid)
        resp = self._request_json(method, path)
        if not resp["ok"]:
            return {
                "ok": False,
                "driver": self.DRIVER_NAME,
                "job_id": jid,
                "state": "UNKNOWN",
                "status": resp["status"],
                "error": resp["error"] or f"HTTP {resp['status']}",
            }

        raw_state, extra = self._parse_poll_response(resp["data"])
        state = _normalize_rest_state(raw_state)
        result: Dict[str, Any] = {
            "ok": True,
            "driver": self.DRIVER_NAME,
            "job_id": jid,
            "state": state,
            "raw_state": raw_state,
            "url": resp["url"],
        }
        result.update(extra)

        rate_raw = meta.get("hourly_rate_usd")
        cap_raw = meta.get("spend_cap_usd") if meta.get("spend_cap_usd") is not None else self.spend_cap_usd
        if rate_raw is not None and cap_raw is not None and (elapsed_s is not None or meta.get("started_at") is not None):
            should_auto = bool(auto_cancel_on_cap and state in ("RUNNING", "PENDING"))
            meter = self.check_spend_cap(
                meta,
                elapsed_s=elapsed_s,
                rate_per_hr=rate_raw,
                spend_cap_usd=cap_raw,
                auto_cancel=should_auto,
            )
            result["elapsed_s"] = meter["elapsed_s"]
            result["accrued_cost_usd"] = meter["accrued_cost_usd"]
            result["spend_cap_usd"] = meter["spend_cap_usd"]
            result["cap_exceeded"] = meter["cap_exceeded"]
            result["auto_cancelled"] = meter["auto_cancelled"]
            if meter["auto_cancelled"]:
                result["state"] = "CANCELLED"
                result["cancel_reason"] = "spend_cap_exceeded"
        return result

    def cancel(self, handle: Any) -> Dict[str, Any]:
        """Terminate/delete GPU instance via provider HTTPS REST API."""
        jid, _ = self._extract_handle(handle)
        method, path, payload = self._build_cancel_request(jid)
        resp = self._request_json(method, path, payload=payload)
        return {
            "ok": resp["ok"],
            "driver": self.DRIVER_NAME,
            "job_id": jid,
            "cancelled": resp["ok"],
            "status": resp["status"],
            "url": resp["url"],
            "error": resp["error"],
        }

    # ------------------------------------------------------------------ Hardened SSH logs & pull helper
    def _resolve_ssh_target(self, meta: Dict[str, Any]) -> Tuple[str, str, int, Optional[str]]:
        host = str(meta.get("ssh_host") or "").strip()
        if not host or _has_control_chars(host) or _SHELL_META_RE.search(host) or not _SAFE_SSH_HOST_RE.fullmatch(host):
            raise ValueError(f"{self.DRIVER_NAME}: invalid or missing ssh_host {host!r}")
        if host.lower() in _BLOCKED_SSH_HOSTS or host.lower().endswith(".internal"):
            raise ValueError(f"{self.DRIVER_NAME}: refusing metadata/internal ssh_host {host!r}")
        user = str(meta.get("ssh_user") or "root").strip()
        if _has_control_chars(user) or not _SAFE_SSH_USER_RE.fullmatch(user):
            raise ValueError(f"{self.DRIVER_NAME}: invalid ssh_user {user!r}")
        port = _validate_positive_int(meta.get("ssh_port", 22), "ssh_port", minimum=1, maximum=65535)
        key_path = meta.get("ssh_key_path")
        if key_path is not None:
            kp = str(key_path).strip()
            if not kp or _has_control_chars(kp) or ".." in kp.replace("\\", "/").split("/"):
                raise ValueError(f"{self.DRIVER_NAME}: invalid ssh_key_path {key_path!r}")
            key_path = kp
        return host, user, port, key_path

    def logs(self, handle: Any, *, tail: int = 200) -> Dict[str, Any]:
        """Stream/tail training logs from the rented GPU instance over hardened SSH."""
        jid, meta = self._extract_handle(handle)
        n_tail = _validate_positive_int(tail, "tail", minimum=1, maximum=100000)
        host, user, port, key_path = self._resolve_ssh_target(meta)
        remote_log = _validate_remote_path(
            str(meta.get("remote_log_path") or f"/workspace/runs/{jid}/train.log"),
            label="remote_log_path",
        )
        argv: List[str] = [
            self.ssh_bin,
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=15",
            "-o", "StrictHostKeyChecking=accept-new",
            "-p", str(port),
        ]
        if key_path:
            argv.extend(["-i", key_path])
        argv.extend(["--", f"{user}@{host}", f"tail -n {n_tail} -- {shlex.quote(remote_log)}"])
        res = _invoke_runner(self.runner, argv, timeout_s=self.timeout_s)
        lines = res["stdout"].splitlines()[-n_tail:]
        return {
            "ok": res["ok"],
            "driver": self.DRIVER_NAME,
            "job_id": jid,
            "tail": n_tail,
            "remote_log_path": remote_log,
            "lines": lines,
            "logs": "\n".join(lines),
            "cmd": res["cmd"],
            "stderr": res["stderr"],
        }

    def pull(self, handle: Any, dest_dir: Union[str, Path]) -> Dict[str, Any]:
        """Pull run directory artifacts (`metrics.jsonl`, `result.json`, checkpoints) via hardened SCP."""
        jid, meta = self._extract_handle(handle)
        raw_dest = str(dest_dir if dest_dir is not None else "").strip()
        _check_sensitive_dest_path(raw_dest, label="dest_dir")
        dest_path = Path(raw_dest).resolve()
        dest_path.mkdir(parents=True, exist_ok=True)

        host, user, port, key_path = self._resolve_ssh_target(meta)
        remote_dir = _validate_remote_path(
            str(meta.get("remote_run_dir") or f"/workspace/runs/{jid}"),
            label="remote_run_dir",
        )
        argv: List[str] = [
            self.scp_bin,
            "-r",
            "-P", str(port),
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=15",
            "-o", "StrictHostKeyChecking=accept-new",
        ]
        if key_path:
            argv.extend(["-i", key_path])
        argv.extend(["--", f"{user}@{host}:{shlex.quote(remote_dir)}", str(dest_path)])
        res = _invoke_runner(self.runner, argv, timeout_s=self.timeout_s)
        return {
            "ok": res["ok"],
            "driver": self.DRIVER_NAME,
            "job_id": jid,
            "dest_dir": str(dest_path),
            "remote_run_dir": remote_dir,
            "cmd": res["cmd"],
            "stdout": res["stdout"],
            "stderr": res["stderr"],
        }


class RunPodDriver(_BaseRestGPUDriver):
    """Pure-stdlib REST + SSH driver for RunPod (`https://api.runpod.io`)."""

    DRIVER_NAME = "runpod"
    ALLOWED_HOSTS = PROVIDER_HOST_ALLOWLIST["runpod"]
    DEFAULT_API_BASE = "https://api.runpod.io"
    API_KEY_ENV = "RUNPOD_API_KEY"
    DEFAULT_GPU_RATES_USD = {
        "RTX4090": 0.44,
        "RTX5090": 0.89,
        "L40S": 0.86,
        "A100": 1.64,
        "A100-80GB": 1.64,
        "H100": 2.69,
        "H200": 3.59,
        "B200": 5.49,
    }

    def _default_gpu_type(self) -> str:
        return "NVIDIA H100 80GB HBM3"

    def _build_submit_request(self, cfg: Dict[str, Any], cap: float) -> Tuple[str, str, Dict[str, Any]]:
        envs = dict(cfg["envs"])
        envs["NN_SPEND_CAP_USD"] = f"{cap:.2f}"
        envs["EXP_RUN_DIR"] = cfg["remote_run_dir"]
        payload: Dict[str, Any] = {
            "name": cfg["name"],
            "imageName": cfg["image"],
            "gpuTypeIds": [cfg["gpu_type"]],
            "gpuCount": cfg["gpu_count"],
            "containerDiskInGb": cfg["disk_gb"],
            "interruptible": cfg["spot"],
            "env": envs,
        }
        if cfg["region"]:
            payload["dataCenterIds"] = [cfg["region"]]
        return "POST", "/v1/pods", payload

    def _extract_submitted_id(self, data: Any, default_id: str) -> str:
        if isinstance(data, dict):
            cand = str(data.get("id") or data.get("podId") or data.get("job_id") or "").strip()
            if cand and _SAFE_ID_RE.fullmatch(cand):
                return cand
        return default_id

    def _build_poll_request(self, job_id: str) -> Tuple[str, str]:
        return "GET", f"/v1/pods/{job_id}"

    def _parse_poll_response(self, data: Any) -> Tuple[str, Dict[str, Any]]:
        if isinstance(data, dict):
            raw = str(data.get("desiredStatus") or data.get("status") or data.get("state") or "UNKNOWN")
            return raw, self._extract_ssh_info(data)
        return "UNKNOWN", {}

    def _build_cancel_request(self, job_id: str) -> Tuple[str, str, Optional[Dict[str, Any]]]:
        return "DELETE", f"/v1/pods/{job_id}", None


class PrimeIntellectDriver(_BaseRestGPUDriver):
    """Pure-stdlib REST + SSH driver for Prime Intellect (`https://api.primeintellect.ai`)."""

    DRIVER_NAME = "prime_intellect"
    ALLOWED_HOSTS = PROVIDER_HOST_ALLOWLIST["prime_intellect"]
    DEFAULT_API_BASE = "https://api.primeintellect.ai"
    API_KEY_ENV = "PRIME_API_KEY"
    DEFAULT_GPU_RATES_USD = {
        "RTX4090": 0.42,
        "L40S": 0.85,
        "A100": 1.45,
        "A100-80GB": 1.45,
        "H100": 2.35,
        "H200": 3.20,
        "B200": 5.10,
    }

    def _default_gpu_type(self) -> str:
        return "H100_80GB"

    def _build_submit_request(self, cfg: Dict[str, Any], cap: float) -> Tuple[str, str, Dict[str, Any]]:
        envs = dict(cfg["envs"])
        envs["NN_SPEND_CAP_USD"] = f"{cap:.2f}"
        envs["EXP_RUN_DIR"] = cfg["remote_run_dir"]
        payload: Dict[str, Any] = {
            "pod": {
                "name": cfg["name"],
                "gpuType": cfg["gpu_type"],
                "gpuCount": cfg["gpu_count"],
                "image": cfg["image"],
                "diskSize": cfg["disk_gb"],
                "envVars": [{"key": k, "value": v} for k, v in sorted(envs.items())],
            }
        }
        if cfg["region"]:
            payload["pod"]["region"] = cfg["region"]
        return "POST", "/api/v1/pods/", payload

    def _extract_submitted_id(self, data: Any, default_id: str) -> str:
        if isinstance(data, dict):
            pod = data.get("pod") if isinstance(data.get("pod"), dict) else data
            cand = str(pod.get("id") or pod.get("pod_id") or data.get("id") or "").strip()
            if cand and _SAFE_ID_RE.fullmatch(cand):
                return cand
        return default_id

    def _build_poll_request(self, job_id: str) -> Tuple[str, str]:
        return "GET", f"/api/v1/pods/{job_id}"

    def _parse_poll_response(self, data: Any) -> Tuple[str, Dict[str, Any]]:
        if isinstance(data, dict):
            pod = data.get("pod") if isinstance(data.get("pod"), dict) else data
            raw = str(pod.get("status") or pod.get("state") or "UNKNOWN")
            return raw, self._extract_ssh_info(pod)
        return "UNKNOWN", {}

    def _build_cancel_request(self, job_id: str) -> Tuple[str, str, Optional[Dict[str, Any]]]:
        return "DELETE", f"/api/v1/pods/{job_id}", None


class LambdaDriver(_BaseRestGPUDriver):
    """Pure-stdlib REST + SSH driver for Lambda Cloud (`https://cloud.lambdalabs.com`)."""

    DRIVER_NAME = "lambda"
    ALLOWED_HOSTS = PROVIDER_HOST_ALLOWLIST["lambda"]
    DEFAULT_API_BASE = "https://cloud.lambdalabs.com"
    API_KEY_ENV = "LAMBDA_API_KEY"
    DEFAULT_GPU_RATES_USD = {
        "A10": 0.75,
        "A100": 1.29,
        "A100-80GB": 1.79,
        "H100": 2.49,
        "H200": 3.49,
        "B200": 4.99,
        "GPU_1X_H100_SXM5": 2.99,
        "GPU_8X_H100_SXM5": 23.92,
    }

    def _default_gpu_type(self) -> str:
        return "gpu_1x_h100_sxm5"

    def _build_submit_request(self, cfg: Dict[str, Any], cap: float) -> Tuple[str, str, Dict[str, Any]]:
        payload: Dict[str, Any] = {
            "region_name": cfg["region"] or "us-west-1",
            "instance_type_name": cfg["gpu_type"],
            "ssh_key_names": cfg["ssh_key_names"] or ["default"],
            "quantity": 1,
            "name": cfg["name"],
        }
        return "POST", "/api/v1/instance-operations/launch", payload

    def _extract_submitted_id(self, data: Any, default_id: str) -> str:
        if isinstance(data, dict):
            inner = data.get("data") if isinstance(data.get("data"), dict) else data
            ids = inner.get("instance_ids")
            if isinstance(ids, list) and ids:
                cand = str(ids[0]).strip()
                if cand and _SAFE_ID_RE.fullmatch(cand):
                    return cand
            cand = str(inner.get("id") or data.get("id") or "").strip()
            if cand and _SAFE_ID_RE.fullmatch(cand):
                return cand
        return default_id

    def _build_poll_request(self, job_id: str) -> Tuple[str, str]:
        return "GET", f"/api/v1/instances/{job_id}"

    def _parse_poll_response(self, data: Any) -> Tuple[str, Dict[str, Any]]:
        if isinstance(data, dict):
            inner = data.get("data") if isinstance(data.get("data"), dict) else data
            raw = str(inner.get("status") or inner.get("state") or "UNKNOWN")
            return raw, self._extract_ssh_info(inner)
        return "UNKNOWN", {}

    def _build_cancel_request(self, job_id: str) -> Tuple[str, str, Optional[Dict[str, Any]]]:
        return "POST", "/api/v1/instance-operations/terminate", {"instance_ids": [job_id]}
