#!/usr/bin/env python3
"""Opt-in Modal GPU burst driver plugin for `nn-training-harness` (Python 3.8+, pure stdlib).

Implements the uniform `nnharness.drivers` plugin protocol with:
  - Modal GPU burst job spec + persistent Modal Volume checkpoint & metrics mount
    (`volume_name`, `mount_path`)
  - Strict fail-closed `spend_cap_usd` & `timeout_s` enforcement (both estimated duration
    and worst-case timeout exposure are bounded against `spend_cap_usd`)
  - Injectable `modal` CLI runner + `dry_run=True` for 100% offline deterministic testing
  - Uniform methods: `DRIVER_NAME`, `submit`, `poll`, `logs`, `cancel`, `pull`, `cost_estimate`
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
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

__all__ = [
    "DRIVER_NAME",
    "PLUGIN_GROUP",
    "PLUGIN_PROTOCOL_VERSION",
    "DEFAULT_MODAL_GPU_RATES_USD",
    "MAX_TIMEOUT_S",
    "ModalDriver",
]

DRIVER_NAME = "modal"
PLUGIN_GROUP = "nnharness.drivers"
PLUGIN_PROTOCOL_VERSION = "nnharness.driver/v1"

MAX_TIMEOUT_S = 86400  # 24h hard Modal function timeout ceiling

DEFAULT_MODAL_GPU_RATES_USD: Dict[str, float] = {
    "T4": 0.59,
    "L4": 0.80,
    "A10G": 1.10,
    "L40S": 1.95,
    "A100": 2.10,
    "A100-40GB": 2.10,
    "A100-80GB": 2.50,
    "H100": 3.95,
    "H200": 4.54,
    "B200": 6.25,
}

_SAFE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
_SAFE_VOL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_SAFE_GPU_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}(?::[1-8])?$")
_SAFE_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,255}$")
_SAFE_MOUNT_RE = re.compile(r"^/[A-Za-z0-9._/-]{1,255}$")
_SAFE_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SAFE_APP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHELL_META_RE = re.compile(r"[;&|`$<>()\r\n\x00]")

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


def _check_sensitive_path(raw_path: str, *, label: str = "path") -> None:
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
        exp_posix = expanded.replace("\\", "/")
        if exp_posix.startswith("/"):
            candidates.append(posixpath.normpath(exp_posix))
        candidates.append(str(Path(expanded).resolve()))
        candidates.append(os.path.realpath(expanded))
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
                or "signing-key" in seg
                or "private_key" in seg
                or "private-key" in seg
                or seg.endswith(_SENSITIVE_KEY_SUFFIXES)
            ):
                raise ValueError(f"refusing sensitive {label} {raw!r} (blocked segment {seg!r})")
            if seg == ".config" and idx + 1 < len(parts) and parts[idx + 1] in ("gh", "gcloud", "aws", "kube"):
                raise ValueError(f"refusing sensitive {label} {raw!r} (blocked '.config/{parts[idx + 1]}')")


def _validate_mount_path(mount_path: str) -> str:
    mp = str(mount_path if mount_path is not None else "").strip()
    if _has_control_chars(mp) or _SHELL_META_RE.search(mp) or not _SAFE_MOUNT_RE.fullmatch(mp):
        raise ValueError(f"invalid Modal volume mount_path {mount_path!r}")
    if mp == "/" or ".." in mp.split("/"):
        raise ValueError(f"invalid Modal volume mount_path {mount_path!r}")
    _check_sensitive_path(mp, label="mount_path")
    return mp.rstrip("/")


def _validate_command(cmd: Any) -> List[str]:
    if isinstance(cmd, (list, tuple)):
        if not cmd:
            raise ValueError("command must not be empty")
        out: List[str] = []
        for tok in cmd:
            if not isinstance(tok, str) or not tok or _has_control_chars(tok):
                raise ValueError(f"invalid command token {tok!r}")
            out.append(tok)
        return out
    if isinstance(cmd, str):
        s = cmd.strip()
        if not s or _SHELL_META_RE.search(s):
            raise ValueError(f"invalid command string {cmd!r}: control or shell metacharacters forbidden")
        toks = shlex.split(s)
        if not toks:
            raise ValueError("command must not be empty")
        return toks
    raise ValueError("command must be a list of strings or a safe single-line command string")


def _parse_modal_gpu(gpu_raw: Any, gpu_count_override: Any = None) -> Tuple[str, int]:
    raw = str(gpu_raw if gpu_raw is not None else "H100").strip()
    if _has_control_chars(raw) or not _SAFE_GPU_RE.fullmatch(raw):
        raise ValueError(f"invalid Modal GPU spec {gpu_raw!r}")
    if ":" in raw:
        gtype, cnt_s = raw.split(":", 1)
        count = int(cnt_s)
    else:
        gtype = raw
        count = 1
    if gpu_count_override is not None:
        count = _validate_positive_int(gpu_count_override, "gpu_count", minimum=1, maximum=8)
    return gtype, count


def _invoke_runner(
    runner: Optional[Callable[..., Any]],
    argv: Sequence[str],
    *,
    stdin_text: Optional[str] = None,
    timeout_s: float = 120.0,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    cmd_list = [str(x) for x in argv]
    if runner is None:
        try:
            proc = subprocess.run(
                cmd_list,
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=float(timeout_s),
                env=env,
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
        if has_var_kw or "stdin_text" in sig.parameters:
            call_kwargs["stdin_text"] = stdin_text
        elif "input" in sig.parameters:
            call_kwargs["input"] = stdin_text
        if has_var_kw or "timeout_s" in sig.parameters:
            call_kwargs["timeout_s"] = timeout_s
        if has_var_kw or "env" in sig.parameters:
            call_kwargs["env"] = env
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


def _normalize_modal_state(raw_state: str) -> str:
    up = str(raw_state or "").strip().upper()
    if up in ("EPHEMERAL", "DEPLOYED", "RUNNING", "ACTIVE"):
        return "RUNNING"
    if up in ("INITIALIZING", "PENDING", "STARTING"):
        return "PENDING"
    if up in ("COMPLETED", "SUCCEEDED", "DONE"):
        return "SUCCEEDED"
    if up in ("STOPPED", "CANCELLED", "CANCELED"):
        return "CANCELLED"
    if up in ("FAILED", "ERROR", "TIMED_OUT"):
        return "FAILED"
    return "UNKNOWN"


class ModalDriver:
    """Opt-in Modal GPU burst driver with persistent Modal Volume mount & strict spend-cap/timeout guards."""

    DRIVER_NAME: str = DRIVER_NAME
    PLUGIN_GROUP: str = PLUGIN_GROUP
    PLUGIN_PROTOCOL_VERSION: str = PLUGIN_PROTOCOL_VERSION

    def __init__(
        self,
        *,
        runner: Optional[Callable[..., Any]] = None,
        modal_bin: str = "modal",
        spend_cap_usd: Optional[float] = None,
        max_timeout_s: int = MAX_TIMEOUT_S,
        price_table: Optional[Dict[str, float]] = None,
        cli_timeout_s: float = 120.0,
    ) -> None:
        if not modal_bin or _has_control_chars(modal_bin) or _SHELL_META_RE.search(modal_bin):
            raise ValueError(f"invalid modal_bin {modal_bin!r}")
        self.runner = runner
        self.modal_bin = str(modal_bin)
        self.max_timeout_s = _validate_positive_int(max_timeout_s, "max_timeout_s", minimum=1, maximum=MAX_TIMEOUT_S)
        self.cli_timeout_s = _validate_finite_nonneg(cli_timeout_s, "cli_timeout_s", allow_zero=False)
        self.spend_cap_usd: Optional[float] = (
            _validate_finite_nonneg(spend_cap_usd, "spend_cap_usd", allow_zero=True)
            if spend_cap_usd is not None
            else None
        )
        self.price_table: Dict[str, float] = dict(DEFAULT_MODAL_GPU_RATES_USD)
        if price_table:
            for k, v in price_table.items():
                self.price_table[str(k).upper()] = _validate_finite_nonneg(v, f"price_table[{k!r}]")

    def _resolve_spend_cap(self, override: Any = None) -> float:
        raw = override if override is not None else self.spend_cap_usd
        if raw is None:
            raise ValueError("spend_cap_usd is required (fail-closed: Modal GPU burst jobs require a finite cap)")
        return _validate_finite_nonneg(raw, "spend_cap_usd", allow_zero=True)

    def _validate_job_spec(self, job_spec: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(job_spec, dict):
            raise ValueError("job_spec must be a dict")
        name = str(job_spec.get("name") or job_spec.get("app_name") or "nn-modal-burst").strip()
        if _has_control_chars(name) or not _SAFE_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid Modal app name {name!r}")

        gpu_raw = job_spec.get("gpu") or job_spec.get("gpu_type") or "H100"
        gpu_type, gpu_count = _parse_modal_gpu(gpu_raw, job_spec.get("gpu_count"))
        gpu_spec = f"{gpu_type}:{gpu_count}" if gpu_count > 1 else gpu_type

        image = str(job_spec.get("image") or "nvcr.io/nvidia/pytorch:26.10-py3").strip()
        if _has_control_chars(image) or not _SAFE_IMAGE_RE.fullmatch(image):
            raise ValueError(f"invalid Modal container image {image!r}")

        volume_name = str(job_spec.get("volume_name") or f"nn-vol-{name.replace('.', '-')}").strip()
        if _has_control_chars(volume_name) or not _SAFE_VOL_RE.fullmatch(volume_name):
            raise ValueError(f"invalid Modal volume_name {volume_name!r}")

        mount_path = _validate_mount_path(str(job_spec.get("mount_path") or "/vol/runs"))

        hours_raw = job_spec.get("hours")
        timeout_raw = job_spec.get("timeout_s")
        if timeout_raw is not None:
            timeout_f = _validate_finite_nonneg(timeout_raw, "timeout_s", allow_zero=False)
            if timeout_f > float(self.max_timeout_s):
                raise ValueError(f"timeout_s {timeout_f} exceeds max_timeout_s {self.max_timeout_s}")
            timeout_s = int(math.ceil(timeout_f))
        elif hours_raw is not None:
            hrs_f = _validate_finite_nonneg(hours_raw, "hours", allow_zero=False)
            timeout_s = int(math.ceil(hrs_f * 3600.0))
            if timeout_s > self.max_timeout_s:
                raise ValueError(f"hours {hrs_f} translates to timeout_s {timeout_s} > max_timeout_s {self.max_timeout_s}")
        else:
            timeout_s = 3600

        hours = (
            _validate_finite_nonneg(hours_raw, "hours", allow_zero=False)
            if hours_raw is not None
            else float(timeout_s) / 3600.0
        )

        cpu = _validate_finite_nonneg(job_spec.get("cpu", 4.0), "cpu", allow_zero=False)
        memory_mb = _validate_positive_int(job_spec.get("memory_mb", 16384), "memory_mb", minimum=256, maximum=1048576)

        command = _validate_command(job_spec.get("command") or ["python3", "train.py"])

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

        local_mounts_raw = job_spec.get("local_mounts") or {}
        if not isinstance(local_mounts_raw, dict):
            raise ValueError("local_mounts must be a dict of {local_path: container_path}")
        local_mounts: Dict[str, str] = {}
        for lpath, cpath in local_mounts_raw.items():
            lp = str(lpath if lpath is not None else "").strip()
            _check_sensitive_path(lp, label="local_mounts local path")
            cp = _validate_mount_path(str(cpath))
            local_mounts[lp] = cp

        secret_name = job_spec.get("secret_name")
        if secret_name is not None:
            secret_name = str(secret_name).strip()
            if _has_control_chars(secret_name) or not _SAFE_VOL_RE.fullmatch(secret_name):
                raise ValueError(f"invalid Modal secret_name {secret_name!r}")

        hourly_override = job_spec.get("hourly_rate_usd")
        if hourly_override is not None:
            hourly_override = _validate_finite_nonneg(hourly_override, "hourly_rate_usd", allow_zero=True)

        return {
            "name": name,
            "gpu_type": gpu_type,
            "gpu_count": gpu_count,
            "gpu": gpu_spec,
            "image": image,
            "volume_name": volume_name,
            "mount_path": mount_path,
            "run_subdir": f"{mount_path}/{name}",
            "timeout_s": timeout_s,
            "hours": hours,
            "cpu": cpu,
            "memory_mb": memory_mb,
            "command": command,
            "envs": envs,
            "local_mounts": local_mounts,
            "secret_name": secret_name,
            "hourly_rate_usd": hourly_override,
            "spend_cap_usd": job_spec.get("spend_cap_usd"),
            "enforce_timeout_cap": bool(job_spec.get("enforce_timeout_cap", True)),
        }

    def render_modal_app_script(self, job_spec: Dict[str, Any]) -> str:
        """Render a self-contained Modal GPU burst Python wrapper mounting the persistent Volume."""
        cfg = self._validate_job_spec(job_spec)
        cap = self._resolve_spend_cap(cfg.get("spend_cap_usd"))
        envs = dict(cfg["envs"])
        envs["NN_SPEND_CAP_USD"] = f"{cap:.2f}"
        envs["NN_DRIVER"] = self.DRIVER_NAME
        envs["NN_MODAL_VOLUME"] = cfg["volume_name"]
        envs["NN_TIMEOUT_S"] = str(cfg["timeout_s"])
        envs["EXP_RUN_DIR"] = cfg["run_subdir"]

        lines = [
            "#!/usr/bin/env python3",
            '"""Generated Modal GPU burst app (install via: uv pip install modal)."""',
            "import os, subprocess, sys",
            "from pathlib import Path",
            "import modal",
            "",
            f"app = modal.App({cfg['name']!r})",
            f"vol = modal.Volume.from_name({cfg['volume_name']!r}, create_if_missing=True)",
            f"image = modal.Image.from_registry({cfg['image']!r})",
        ]
        for lp in sorted(cfg["local_mounts"]):
            cp = cfg["local_mounts"][lp]
            lines.append(
                f"image = image.add_local_file({lp!r}, remote_path={cp!r}) "
                f"if Path({lp!r}).is_file() else image.add_local_dir({lp!r}, remote_path={cp!r})"
            )
        secrets_expr = f"[modal.Secret.from_name({cfg['secret_name']!r})]" if cfg["secret_name"] else "[]"
        lines.extend([
            "",
            "@app.function(",
            "    image=image,",
            f"    gpu={cfg['gpu']!r},",
            f"    cpu={cfg['cpu']!r},",
            f"    memory={cfg['memory_mb']!r},",
            f"    timeout={cfg['timeout_s']!r},",
            f"    volumes={{{cfg['mount_path']!r}: vol}},",
            f"    secrets={secrets_expr},",
            ")",
            "def run_burst():",
            f"    env = dict(os.environ, **{envs!r})",
            f"    Path({cfg['run_subdir']!r}).mkdir(parents=True, exist_ok=True)",
            "    try:",
            f"        proc = subprocess.run({cfg['command']!r}, env=env, check=False)",
            "        return int(proc.returncode)",
            "    finally:",
            "        vol.commit()",
            "",
            "@app.local_entrypoint()",
            "def main():",
            "    rc = run_burst.remote()",
            "    sys.exit(rc)",
            "",
        ])
        return "\n".join(lines)

    # ------------------------------------------------------------------ Uniform Driver Protocol
    def cost_estimate(self, job_spec: Dict[str, Any], *, hours: float = 1.0) -> Dict[str, Any]:
        """Estimate Modal GPU burst cost (USD) and worst-case timeout exposure."""
        hrs = _validate_finite_nonneg(hours, "hours", allow_zero=True)
        cfg = self._validate_job_spec(job_spec)
        if cfg["hourly_rate_usd"] is not None:
            per_gpu_hr = float(cfg["hourly_rate_usd"])
        else:
            per_gpu_hr = self.price_table.get(cfg["gpu_type"].upper(), 2.50)
        hourly_total = per_gpu_hr * float(cfg["gpu_count"])
        est_cost = hourly_total * hrs
        max_timeout_cost = hourly_total * (float(cfg["timeout_s"]) / 3600.0)

        raw_cap = cfg.get("spend_cap_usd") if cfg.get("spend_cap_usd") is not None else self.spend_cap_usd
        cap: Optional[float] = None
        within_cap: Optional[bool] = None
        if raw_cap is not None:
            cap = _validate_finite_nonneg(raw_cap, "spend_cap_usd", allow_zero=True)
            bound = max(est_cost, max_timeout_cost) if cfg["enforce_timeout_cap"] else est_cost
            within_cap = bound <= (cap + 1e-9)

        return {
            "driver": self.DRIVER_NAME,
            "gpu_type": cfg["gpu_type"],
            "gpu_count": cfg["gpu_count"],
            "hours": round(hrs, 4),
            "timeout_s": cfg["timeout_s"],
            "hourly_rate_usd": round(hourly_total, 4),
            "estimated_cost_usd": round(est_cost, 4),
            "max_timeout_cost_usd": round(max_timeout_cost, 4),
            "spend_cap_usd": round(cap, 4) if cap is not None else None,
            "within_spend_cap": within_cap,
            "currency": "USD",
        }

    def submit(self, job_spec: Dict[str, Any], *, dry_run: bool = False) -> Dict[str, Any]:
        """Validate spec, enforce spend_cap_usd & timeout_s fail-closed, and submit via `modal run --detach`."""
        cfg = self._validate_job_spec(job_spec)
        cap = self._resolve_spend_cap(cfg.get("spend_cap_usd"))
        est = self.cost_estimate(job_spec, hours=cfg["hours"])
        est_usd = float(est["estimated_cost_usd"])
        max_to_usd = float(est["max_timeout_cost_usd"])
        if not math.isfinite(est_usd) or est_usd > (cap + 1e-9):
            raise ValueError(f"estimated cost ${est_usd:.4f} exceeds spend_cap_usd ${cap:.4f}")
        if cfg["enforce_timeout_cap"] and (not math.isfinite(max_to_usd) or max_to_usd > (cap + 1e-9)):
            raise ValueError(
                f"worst-case timeout_s ({cfg['timeout_s']}s) cost ${max_to_usd:.4f} exceeds spend_cap_usd ${cap:.4f}"
            )

        app_script = self.render_modal_app_script(job_spec)
        tag = hashlib.sha256(f"{cfg['name']}:{time.time():.6f}:{os.getpid()}".encode("utf-8")).hexdigest()[:10]
        cmd_preview = [self.modal_bin, "run", "--detach", "<modal_app.py>"]

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "driver": self.DRIVER_NAME,
                "job_id": f"ap-dryrun-{tag}",
                "app_id": f"ap-dryrun-{tag}",
                "name": cfg["name"],
                "volume_name": cfg["volume_name"],
                "mount_path": cfg["mount_path"],
                "remote_run_subdir": cfg["name"],
                "timeout_s": cfg["timeout_s"],
                "spend_cap_usd": cap,
                "cost_estimate": est,
                "modal_script": app_script,
                "cmd": cmd_preview,
            }

        tmp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".modal.py", prefix="nn-modal-", encoding="utf-8", delete=False
            ) as tf:
                tf.write(app_script)
                tmp_path = tf.name
            argv = [self.modal_bin, "run", "--detach", tmp_path]
            res = _invoke_runner(self.runner, argv, timeout_s=self.cli_timeout_s)
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

        if not res["ok"]:
            return {
                "ok": False,
                "dry_run": False,
                "driver": self.DRIVER_NAME,
                "name": cfg["name"],
                "volume_name": cfg["volume_name"],
                "mount_path": cfg["mount_path"],
                "error": res["stderr"] or res["stdout"] or f"modal exited with code {res['returncode']}",
                "returncode": res["returncode"],
                "cmd": res["cmd"],
                "cost_estimate": est,
            }

        app_id = self._extract_app_id(res["stdout"], default_id=f"ap-{tag}")
        return {
            "ok": True,
            "dry_run": False,
            "driver": self.DRIVER_NAME,
            "job_id": app_id,
            "app_id": app_id,
            "name": cfg["name"],
            "volume_name": cfg["volume_name"],
            "mount_path": cfg["mount_path"],
            "remote_run_subdir": cfg["name"],
            "timeout_s": cfg["timeout_s"],
            "spend_cap_usd": cap,
            "cost_estimate": est,
            "modal_script": app_script,
            "cmd": res["cmd"],
            "stdout": res["stdout"],
        }

    @staticmethod
    def _extract_app_id(stdout: str, *, default_id: str) -> str:
        text = str(stdout or "").strip()
        if text.startswith("{"):
            try:
                obj = json.loads(text)
                if isinstance(obj, dict):
                    cand = str(obj.get("app_id") or obj.get("job_id") or "").strip()
                    if cand and _SAFE_APP_ID_RE.fullmatch(cand):
                        return cand
            except ValueError:
                pass
        m = re.search(r"\b(ap-[A-Za-z0-9_-]{4,64})\b", text)
        if m:
            return m.group(1)
        return default_id

    @staticmethod
    def _extract_handle(handle: Any) -> Tuple[str, Dict[str, Any]]:
        if isinstance(handle, str):
            aid = handle.strip()
            meta: Dict[str, Any] = {"job_id": aid, "app_id": aid}
        elif isinstance(handle, dict):
            aid = str(handle.get("app_id") or handle.get("job_id") or handle.get("name") or "").strip()
            meta = dict(handle)
        else:
            raise ValueError(f"unsupported handle type {type(handle).__name__}")
        if not aid or _has_control_chars(aid) or not _SAFE_APP_ID_RE.fullmatch(aid):
            raise ValueError(f"invalid Modal handle app_id {aid!r}")
        return aid, meta

    def poll(self, handle: Any) -> Dict[str, Any]:
        """Poll Modal app status via `modal app list --json`."""
        aid, meta = self._extract_handle(handle)
        argv = [self.modal_bin, "app", "list", "--json"]
        res = _invoke_runner(self.runner, argv, timeout_s=self.cli_timeout_s)
        raw_state = "UNKNOWN"
        out = res["stdout"].strip()
        if out.startswith(("{", "[")):
            try:
                parsed = json.loads(out)
                rows = [parsed] if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    rid = str(row.get("App ID") or row.get("app_id") or row.get("id") or "")
                    rname = str(row.get("Description") or row.get("name") or "")
                    if rid == aid or (meta.get("name") and rname == str(meta["name"])):
                        raw_state = str(row.get("State") or row.get("state") or row.get("status") or "UNKNOWN")
                        break
            except ValueError:
                pass
        else:
            for line in out.splitlines():
                if aid in line:
                    for tok in ("EPHEMERAL", "DEPLOYED", "RUNNING", "STOPPED", "COMPLETED", "FAILED"):
                        if tok in line.upper():
                            raw_state = tok
                            break
                    if raw_state != "UNKNOWN":
                        break
        return {
            "ok": res["ok"],
            "driver": self.DRIVER_NAME,
            "job_id": aid,
            "app_id": aid,
            "state": _normalize_modal_state(raw_state),
            "raw_state": raw_state,
            "cmd": res["cmd"],
            "stdout": res["stdout"],
            "stderr": res["stderr"],
        }

    def logs(self, handle: Any, *, tail: int = 200) -> Dict[str, Any]:
        """Fetch Modal app logs via `modal app logs`."""
        aid, _ = self._extract_handle(handle)
        n_tail = _validate_positive_int(tail, "tail", minimum=1, maximum=100000)
        argv = [self.modal_bin, "app", "logs", aid]
        res = _invoke_runner(self.runner, argv, timeout_s=self.cli_timeout_s)
        lines = res["stdout"].splitlines()[-n_tail:]
        return {
            "ok": res["ok"],
            "driver": self.DRIVER_NAME,
            "job_id": aid,
            "tail": n_tail,
            "lines": lines,
            "logs": "\n".join(lines),
            "cmd": res["cmd"],
            "stderr": res["stderr"],
        }

    def cancel(self, handle: Any) -> Dict[str, Any]:
        """Stop a running Modal app via `modal app stop`."""
        aid, _ = self._extract_handle(handle)
        argv = [self.modal_bin, "app", "stop", aid]
        res = _invoke_runner(self.runner, argv, timeout_s=self.cli_timeout_s)
        return {
            "ok": res["ok"],
            "driver": self.DRIVER_NAME,
            "job_id": aid,
            "cancelled": res["ok"],
            "cmd": res["cmd"],
            "stdout": res["stdout"],
            "stderr": res["stderr"],
        }

    def pull(self, handle: Any, dest_dir: Union[str, Path]) -> Dict[str, Any]:
        """Download checkpoints & metrics from the persistent Modal Volume via `modal volume get`."""
        aid, meta = self._extract_handle(handle)
        raw_dest = str(dest_dir if dest_dir is not None else "").strip()
        _check_sensitive_path(raw_dest, label="dest_dir")
        dest_path = Path(raw_dest).resolve()
        dest_path.mkdir(parents=True, exist_ok=True)

        vol_name = str(meta.get("volume_name") or "").strip()
        if not vol_name or _has_control_chars(vol_name) or not _SAFE_VOL_RE.fullmatch(vol_name):
            raise ValueError(f"invalid or missing volume_name on handle: {vol_name!r}")
        remote_sub = str(meta.get("remote_run_subdir") or meta.get("name") or "/").strip()
        if _has_control_chars(remote_sub) or _SHELL_META_RE.search(remote_sub) or ".." in remote_sub.replace("\\", "/").split("/"):
            raise ValueError(f"invalid remote_run_subdir {remote_sub!r}")

        argv = [self.modal_bin, "volume", "get", "--force", vol_name, remote_sub, str(dest_path)]
        res = _invoke_runner(self.runner, argv, timeout_s=self.cli_timeout_s)
        return {
            "ok": res["ok"],
            "driver": self.DRIVER_NAME,
            "job_id": aid,
            "volume_name": vol_name,
            "remote_path": remote_sub,
            "dest_dir": str(dest_path),
            "cmd": res["cmd"],
            "stdout": res["stdout"],
            "stderr": res["stderr"],
        }
