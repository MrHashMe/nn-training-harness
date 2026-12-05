#!/usr/bin/env python3
"""Opt-in SkyPilot cloud driver plugin for `nn-training-harness` (Python 3.8+, pure stdlib).

Implements the uniform `nnharness.drivers` plugin protocol with:
  - Spot-recovery SkyPilot task YAML generation (`use_spot`, `recovery_strategy`, `autostop`,
    `envs`, hardened `file_mounts` refusing sensitive host paths like `.env`, `.ssh`, `.aws`,
    `.kube`, and signing keys)
  - Fail-closed spend-cap enforcement + live spend-cap reservation ledger
  - Injectable CLI `runner` + `dry_run=True` for 100% offline deterministic testing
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
    "RECOVERY_STRATEGIES",
    "DEFAULT_GPU_RATES_USD",
    "SkyPilotDriver",
]

DRIVER_NAME = "skypilot"
PLUGIN_GROUP = "nnharness.drivers"
PLUGIN_PROTOCOL_VERSION = "nnharness.driver/v1"

RECOVERY_STRATEGIES: Tuple[str, ...] = ("FAILOVER", "EAGER_NEXT_REGION", "NONE")

# Reference on-demand hourly GPU rates (USD/GPU-hr); spot pricing applies `SPOT_DISCOUNT_FACTOR`.
DEFAULT_GPU_RATES_USD: Dict[str, float] = {
    "CPU": 0.15,
    "T4": 0.55,
    "L4": 0.85,
    "A10G": 1.20,
    "L40S": 1.95,
    "A100": 2.95,
    "A100-40GB": 2.95,
    "A100-80GB": 3.70,
    "H100": 4.50,
    "H200": 5.50,
    "B200": 8.00,
}
SPOT_DISCOUNT_FACTOR = 0.40

_SAFE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
_SAFE_CLOUD_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_SAFE_ACCEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}(?::[1-9][0-9]?)?$")
_SAFE_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SAFE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_REMOTE_PATH_RE = re.compile(r"^(?:~|/[A-Za-z0-9._/-]{1,255}|~/[A-Za-z0-9._/-]{1,255})$")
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


def _check_sensitive_local_path(raw_path: str, *, label: str = "file_mount") -> None:
    """Fail-closed check blocking root, system dirs, traversal, `.env`, `.ssh`, `.aws`, `.kube`, and signing keys."""
    raw = str(raw_path if raw_path is not None else "").strip()
    if not raw:
        raise ValueError(f"refusing empty {label} path")
    if _has_control_chars(raw):
        raise ValueError(f"refusing control characters in {label} path {raw!r}")
    if raw in ("/", "\\") or re.fullmatch(r"[A-Za-z]:[/\\]?", raw):
        raise ValueError(f"refusing root {label} path {raw!r}")

    raw_posix = raw.replace("\\", "/")
    raw_parts = [seg for seg in raw_posix.split("/") if seg]
    if ".." in raw_parts:
        raise ValueError(f"refusing path traversal '..' in {label} path {raw!r}")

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
            raise ValueError(f"refusing root/empty {label} path {raw!r}")
        norm_lo = norm.lower()
        if norm_lo in _SENSITIVE_MOUNT_PREFIXES or any(
            norm_lo.startswith(p + "/") for p in _SENSITIVE_MOUNT_PREFIXES
        ):
            raise ValueError(f"refusing sensitive system {label} path {raw!r}")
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
                raise ValueError(f"refusing sensitive {label} path {raw!r} (blocked segment {seg!r})")
            if seg == ".config" and idx + 1 < len(parts) and parts[idx + 1] in ("gh", "gcloud", "aws", "kube"):
                raise ValueError(f"refusing sensitive {label} path {raw!r} (blocked '.config/{parts[idx + 1]}')")


def _validate_remote_path(remote_path: str, *, label: str = "remote_path") -> str:
    rp = str(remote_path if remote_path is not None else "").strip()
    if not rp or _has_control_chars(rp) or _SHELL_META_RE.search(rp):
        raise ValueError(f"invalid {label} {remote_path!r}: control or shell metacharacters forbidden")
    if rp == "/" or not _SAFE_REMOTE_PATH_RE.fullmatch(rp):
        raise ValueError(f"invalid {label} {remote_path!r}: expected safe absolute or ~/ path")
    if ".." in rp.split("/"):
        raise ValueError(f"refusing path traversal '..' in {label} {remote_path!r}")
    _check_sensitive_local_path(rp.replace("~/", "/home/user/"), label=label)
    return rp


def _validate_command(cmd: Any, *, field_name: str = "command") -> List[str]:
    if isinstance(cmd, (list, tuple)):
        if not cmd:
            raise ValueError(f"{field_name} must not be empty")
        tokens: List[str] = []
        for item in cmd:
            if not isinstance(item, str) or not item:
                raise ValueError(f"{field_name} entries must be non-empty strings")
            if _has_control_chars(item):
                raise ValueError(f"{field_name} token must not contain control characters")
            tokens.append(item)
        return tokens
    if isinstance(cmd, str):
        s = cmd.strip()
        if not s:
            raise ValueError(f"{field_name} must not be empty")
        if _SHELL_META_RE.search(s):
            raise ValueError(f"{field_name} string contains forbidden shell metacharacters or control chars")
        try:
            tokens = shlex.split(s)
        except ValueError as exc:
            raise ValueError(f"invalid {field_name} quoting: {exc}") from exc
        if not tokens:
            raise ValueError(f"{field_name} must not be empty")
        return tokens
    raise ValueError(f"{field_name} must be a list of argv strings or a safe command string")


def _parse_accelerator(accel: Any, gpu_count_override: Any = None) -> Tuple[str, int]:
    raw = str(accel if accel is not None else "L4:1").strip()
    if _has_control_chars(raw) or not _SAFE_ACCEL_RE.fullmatch(raw):
        raise ValueError(f"invalid accelerator specification {accel!r}")
    if ":" in raw:
        gpu_type, cnt_s = raw.split(":", 1)
        count = int(cnt_s)
    else:
        gpu_type = raw
        count = 1
    if gpu_count_override is not None:
        count = _validate_positive_int(gpu_count_override, "gpu_count", minimum=1, maximum=64)
    return gpu_type, count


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


def _normalize_sky_state(raw_state: str) -> str:
    up = str(raw_state or "").strip().upper()
    if up in ("SUCCEEDED", "DONE", "COMPLETED"):
        return "SUCCEEDED"
    if up in ("RUNNING", "UP", "STARTING", "RECOVERING"):
        return "RUNNING"
    if up in ("PENDING", "SUBMITTED", "INIT", "SETTING_UP"):
        return "PENDING"
    if up in ("CANCELLED", "CANCELED", "CANCELLED_BY_USER", "STOPPED"):
        return "CANCELLED"
    if up in ("FAILED", "FAILED_SETUP", "FAILED_PRECHECKS", "FAILED_NO_RESOURCE", "FAILED_CONTROLLER", "FAILED_DRIVER"):
        return "FAILED"
    if "PREEMPT" in up:
        return "PREEMPTED"
    return "UNKNOWN"


class SkyPilotDriver:
    """Opt-in SkyPilot cloud driver with spot-recovery YAML generation & live spend-cap reservation."""

    DRIVER_NAME: str = DRIVER_NAME
    PLUGIN_GROUP: str = PLUGIN_GROUP
    PLUGIN_PROTOCOL_VERSION: str = PLUGIN_PROTOCOL_VERSION

    def __init__(
        self,
        *,
        runner: Optional[Callable[..., Any]] = None,
        sky_bin: str = "sky",
        scp_bin: str = "scp",
        spend_cap_usd: Optional[float] = None,
        ledger_path: Optional[Union[str, Path]] = None,
        price_table: Optional[Dict[str, float]] = None,
        timeout_s: float = 120.0,
    ) -> None:
        if not sky_bin or _has_control_chars(sky_bin) or _SHELL_META_RE.search(sky_bin):
            raise ValueError(f"invalid sky_bin {sky_bin!r}")
        if not scp_bin or _has_control_chars(scp_bin) or _SHELL_META_RE.search(scp_bin):
            raise ValueError(f"invalid scp_bin {scp_bin!r}")
        self.runner = runner
        self.sky_bin = str(sky_bin)
        self.scp_bin = str(scp_bin)
        self.timeout_s = _validate_finite_nonneg(timeout_s, "timeout_s", allow_zero=False)
        self.spend_cap_usd: Optional[float] = (
            _validate_finite_nonneg(spend_cap_usd, "spend_cap_usd", allow_zero=True)
            if spend_cap_usd is not None
            else None
        )
        self.price_table: Dict[str, float] = dict(DEFAULT_GPU_RATES_USD)
        if price_table:
            for k, v in price_table.items():
                self.price_table[str(k).upper()] = _validate_finite_nonneg(v, f"price_table[{k!r}]")
        self._ledger_path: Optional[Path] = Path(ledger_path) if ledger_path is not None else None
        self._reservations: Dict[str, float] = {}
        self._settled: Dict[str, float] = {}
        if self._ledger_path is not None and self._ledger_path.is_file():
            self._load_ledger()

    # ------------------------------------------------------------------ Spend-cap reservation ledger
    def _load_ledger(self) -> None:
        assert self._ledger_path is not None
        for idx, line in enumerate(self._ledger_path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"corrupt spend ledger row at line {idx}") from exc
            if not isinstance(row, dict) or not row.get("job_id"):
                raise ValueError(f"invalid spend ledger row at line {idx}")
            usd = _validate_finite_nonneg(row.get("usd"), f"ledger[{idx}].usd")
            jid = str(row["job_id"])
            ev = str(row.get("event") or "")
            if ev == "settle":
                if jid not in self._settled:
                    self._settled[jid] = usd
                    self._reservations.pop(jid, None)
            elif ev == "reserve":
                if jid not in self._settled:
                    self._reservations[jid] = usd

    def _append_ledger_row(self, row: Dict[str, Any]) -> None:
        if self._ledger_path is None:
            return
        self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass

    def committed_spend_usd(self) -> float:
        """Total USD currently reserved (open jobs) + settled (completed/cancelled jobs)."""
        return round(sum(self._reservations.values()) + sum(self._settled.values()), 6)

    def remaining_budget_usd(self, spend_cap_usd: Optional[float] = None) -> float:
        cap = self._resolve_spend_cap(spend_cap_usd)
        return round(max(0.0, cap - self.committed_spend_usd()), 6)

    def _resolve_spend_cap(self, override: Any = None) -> float:
        raw = override if override is not None else self.spend_cap_usd
        if raw is None:
            raise ValueError("spend_cap_usd is required (fail-closed: nothing paid starts without a finite cap)")
        return _validate_finite_nonneg(raw, "spend_cap_usd", allow_zero=True)

    def reserve_spend(self, job_id: str, estimated_usd: float, spend_cap_usd: Optional[float] = None) -> Dict[str, Any]:
        """Atomically reserve `estimated_usd` against `spend_cap_usd` (fail-closed if over cap)."""
        cap = self._resolve_spend_cap(spend_cap_usd)
        est = _validate_finite_nonneg(estimated_usd, "estimated_usd", allow_zero=True)
        cur = self.committed_spend_usd()
        if cur + est > cap + 1e-9:
            raise ValueError(
                f"spend cap refused reservation for {job_id!r}: "
                f"committed ${cur:.4f} + requested ${est:.4f} = ${cur + est:.4f} > spend_cap_usd ${cap:.4f}"
            )
        self._reservations[job_id] = est
        rec = {
            "event": "reserve",
            "driver": self.DRIVER_NAME,
            "job_id": job_id,
            "usd": round(est, 6),
            "spend_cap_usd": round(cap, 6),
            "ts": round(time.time(), 3),
        }
        self._append_ledger_row(rec)
        return rec

    def settle_spend(self, job_id: str, actual_usd: float) -> Dict[str, Any]:
        """Settle a prior reservation to `actual_usd` (idempotent first-settle wins)."""
        actual = _validate_finite_nonneg(actual_usd, "actual_usd", allow_zero=True)
        if job_id in self._settled:
            return {
                "event": "settle",
                "driver": self.DRIVER_NAME,
                "job_id": job_id,
                "usd": self._settled[job_id],
                "already_settled": True,
            }
        self._reservations.pop(job_id, None)
        self._settled[job_id] = actual
        rec = {
            "event": "settle",
            "driver": self.DRIVER_NAME,
            "job_id": job_id,
            "usd": round(actual, 6),
            "ts": round(time.time(), 3),
        }
        self._append_ledger_row(rec)
        return rec

    # ------------------------------------------------------------------ Validation & YAML generation
    def _validate_job_spec(self, job_spec: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(job_spec, dict):
            raise ValueError("job_spec must be a dict")
        name = str(job_spec.get("name") or "nn-sky-job").strip()
        if _has_control_chars(name) or not _SAFE_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid SkyPilot job name {name!r}")

        cloud = job_spec.get("cloud")
        if cloud is not None:
            cloud = str(cloud).strip().lower()
            if _has_control_chars(cloud) or not _SAFE_CLOUD_RE.fullmatch(cloud):
                raise ValueError(f"invalid SkyPilot cloud {cloud!r}")

        accel_raw = job_spec.get("accelerators") or job_spec.get("gpu_type") or "L4:1"
        gpu_type, gpus_per_node = _parse_accelerator(accel_raw, job_spec.get("gpu_count"))
        num_nodes = _validate_positive_int(job_spec.get("num_nodes", 1), "num_nodes", minimum=1, maximum=1024)

        use_spot = job_spec.get("use_spot", True)
        if not isinstance(use_spot, bool):
            raise ValueError(f"use_spot must be a bool, got {use_spot!r}")

        recovery_strategy = str(job_spec.get("recovery_strategy") or ("FAILOVER" if use_spot else "NONE")).strip().upper()
        if recovery_strategy not in RECOVERY_STRATEGIES:
            raise ValueError(
                f"invalid recovery_strategy {recovery_strategy!r}; allowed: {', '.join(RECOVERY_STRATEGIES)}"
            )

        raw_autostop = job_spec.get("autostop", {"idle_minutes": 15, "down": True})
        if isinstance(raw_autostop, int) and not isinstance(raw_autostop, bool):
            autostop = {"idle_minutes": _validate_positive_int(raw_autostop, "autostop", minimum=1, maximum=10080), "down": True}
        elif isinstance(raw_autostop, dict):
            idle_m = _validate_positive_int(raw_autostop.get("idle_minutes", 15), "autostop.idle_minutes", minimum=1, maximum=10080)
            down = bool(raw_autostop.get("down", True))
            autostop = {"idle_minutes": idle_m, "down": down}
        else:
            raise ValueError(f"invalid autostop config {raw_autostop!r}")

        envs_raw = job_spec.get("envs") or job_spec.get("env") or {}
        if not isinstance(envs_raw, dict):
            raise ValueError("envs must be a dict")
        envs: Dict[str, str] = {}
        for k, v in envs_raw.items():
            ks = str(k)
            vs = str(v)
            if not _SAFE_ENV_KEY_RE.fullmatch(ks):
                raise ValueError(f"invalid env key {ks!r}")
            if _has_control_chars(vs):
                raise ValueError(f"env value for {ks!r} must not contain control characters")
            envs[ks] = vs

        mounts_raw = job_spec.get("file_mounts") or {}
        if not isinstance(mounts_raw, dict):
            raise ValueError("file_mounts must be a dict of {remote_path: local_path}")
        file_mounts: Dict[str, str] = {}
        for rpath, lpath in mounts_raw.items():
            rp = _validate_remote_path(str(rpath), label="file_mounts remote path")
            lp = str(lpath if lpath is not None else "").strip()
            _check_sensitive_local_path(lp, label="file_mounts local path")
            file_mounts[rp] = lp

        workdir = job_spec.get("workdir")
        if workdir is not None:
            wd_s = str(workdir).strip()
            _check_sensitive_local_path(wd_s, label="workdir")
            workdir = wd_s

        command = _validate_command(job_spec.get("command") or job_spec.get("run") or ["python3", "train.py"], field_name="command")
        setup_raw = job_spec.get("setup")
        setup_cmd = _validate_command(setup_raw, field_name="setup") if setup_raw is not None else None

        hours = _validate_finite_nonneg(job_spec.get("hours", 1.0), "hours", allow_zero=False)
        remote_run_dir = _validate_remote_path(
            str(job_spec.get("remote_run_dir") or f"~/sky_runs/{name}"),
            label="remote_run_dir",
        )
        hourly_override = job_spec.get("hourly_rate_usd")
        if hourly_override is not None:
            hourly_override = _validate_finite_nonneg(hourly_override, "hourly_rate_usd", allow_zero=True)

        return {
            "name": name,
            "cloud": cloud,
            "gpu_type": gpu_type,
            "gpus_per_node": gpus_per_node,
            "accelerators": f"{gpu_type}:{gpus_per_node}",
            "num_nodes": num_nodes,
            "use_spot": use_spot,
            "recovery_strategy": recovery_strategy,
            "autostop": autostop,
            "envs": envs,
            "file_mounts": file_mounts,
            "workdir": workdir,
            "command": command,
            "setup": setup_cmd,
            "hours": hours,
            "remote_run_dir": remote_run_dir,
            "hourly_rate_usd": hourly_override,
            "spend_cap_usd": job_spec.get("spend_cap_usd"),
        }

    def render_task_yaml(self, job_spec: Dict[str, Any], *, reservation_id: Optional[str] = None) -> str:
        """Render a validated, YAML-injection-safe SkyPilot task YAML with spot recovery & autostop."""
        cfg = self._validate_job_spec(job_spec)
        cap = self._resolve_spend_cap(cfg.get("spend_cap_usd"))
        envs = dict(cfg["envs"])
        envs["NN_SPEND_CAP_USD"] = f"{cap:.2f}"
        envs["NN_DRIVER"] = self.DRIVER_NAME
        envs["EXP_RUN_DIR"] = cfg["remote_run_dir"]
        if reservation_id:
            envs["NN_RESERVATION_ID"] = str(reservation_id)

        lines: List[str] = [
            "# Generated by nn-training-harness SkyPilotDriver",
            f"name: {json.dumps(cfg['name'])}",
            f"num_nodes: {cfg['num_nodes']}",
            "resources:",
            f"  accelerators: {json.dumps(cfg['accelerators'])}",
            f"  use_spot: {'true' if cfg['use_spot'] else 'false'}",
        ]
        if cfg["cloud"]:
            lines.append(f"  cloud: {json.dumps(cfg['cloud'])}")
        if cfg["use_spot"] and cfg["recovery_strategy"] != "NONE":
            lines.append(f"  job_recovery: {json.dumps(cfg['recovery_strategy'])}")
        lines.extend([
            "  autostop:",
            f"    idle_minutes: {cfg['autostop']['idle_minutes']}",
            f"    down: {'true' if cfg['autostop']['down'] else 'false'}",
        ])
        if cfg["workdir"]:
            lines.append(f"workdir: {json.dumps(cfg['workdir'])}")
        if envs:
            lines.append("envs:")
            for k in sorted(envs):
                lines.append(f"  {k}: {json.dumps(envs[k])}")
        if cfg["file_mounts"]:
            lines.append("file_mounts:")
            for rp in sorted(cfg["file_mounts"]):
                lines.append(f"  {json.dumps(rp)}: {json.dumps(cfg['file_mounts'][rp])}")
        if cfg["setup"]:
            setup_str = " ".join(shlex.quote(tok) for tok in cfg["setup"])
            lines.append(f"setup: {json.dumps(setup_str)}")
        run_str = " ".join(shlex.quote(tok) for tok in cfg["command"])
        lines.append(f"run: {json.dumps(run_str)}")
        return "\n".join(lines) + "\n"

    # ------------------------------------------------------------------ Uniform Driver Protocol
    def cost_estimate(self, job_spec: Dict[str, Any], *, hours: float = 1.0) -> Dict[str, Any]:
        """Estimate GPU cluster cost (USD) with spot discount and spend-cap comparison."""
        hrs = _validate_finite_nonneg(hours, "hours", allow_zero=True)
        cfg = self._validate_job_spec(job_spec)
        total_gpus = cfg["num_nodes"] * cfg["gpus_per_node"]
        if cfg["hourly_rate_usd"] is not None:
            per_gpu_hr = float(cfg["hourly_rate_usd"])
        else:
            base = self.price_table.get(cfg["gpu_type"].upper(), 2.50)
            per_gpu_hr = base * (SPOT_DISCOUNT_FACTOR if cfg["use_spot"] else 1.0)
        hourly_total = per_gpu_hr * float(total_gpus)
        est_cost = hourly_total * hrs

        raw_cap = cfg.get("spend_cap_usd") if cfg.get("spend_cap_usd") is not None else self.spend_cap_usd
        cap: Optional[float] = None
        within_cap: Optional[bool] = None
        if raw_cap is not None:
            cap = _validate_finite_nonneg(raw_cap, "spend_cap_usd", allow_zero=True)
            within_cap = (self.committed_spend_usd() + est_cost) <= (cap + 1e-9)

        return {
            "driver": self.DRIVER_NAME,
            "gpu_type": cfg["gpu_type"],
            "gpu_count": total_gpus,
            "num_nodes": cfg["num_nodes"],
            "spot": cfg["use_spot"],
            "recovery_strategy": cfg["recovery_strategy"],
            "hours": round(hrs, 4),
            "hourly_rate_usd": round(hourly_total, 4),
            "estimated_cost_usd": round(est_cost, 4),
            "committed_usd": round(self.committed_spend_usd(), 4),
            "spend_cap_usd": round(cap, 4) if cap is not None else None,
            "within_spend_cap": within_cap,
            "currency": "USD",
        }

    def submit(self, job_spec: Dict[str, Any], *, dry_run: bool = False) -> Dict[str, Any]:
        """Validate spec, enforce spend cap & reservation, render YAML, and submit via `sky` CLI."""
        cfg = self._validate_job_spec(job_spec)
        cap = self._resolve_spend_cap(cfg.get("spend_cap_usd"))
        est = self.cost_estimate(job_spec, hours=cfg["hours"])
        est_usd = float(est["estimated_cost_usd"])
        if not math.isfinite(est_usd) or (self.committed_spend_usd() + est_usd) > (cap + 1e-9):
            raise ValueError(
                f"spend cap exceeded: committed ${self.committed_spend_usd():.4f} + "
                f"estimated ${est_usd:.4f} > spend_cap_usd ${cap:.4f}"
            )

        res_id = hashlib.sha256(f"{cfg['name']}:{time.time():.6f}:{os.getpid()}".encode("utf-8")).hexdigest()[:12]
        yaml_text = self.render_task_yaml(job_spec, reservation_id=res_id)

        if cfg["use_spot"]:
            cmd_preview = [self.sky_bin, "jobs", "launch", "-y", "-n", cfg["name"], "<task.yaml>"]
        else:
            cmd_preview = [
                self.sky_bin,
                "launch",
                "-y",
                "-c",
                cfg["name"],
                "--idle-minutes-to-autostop",
                str(cfg["autostop"]["idle_minutes"]),
            ]
            if cfg["autostop"]["down"]:
                cmd_preview.append("--down")
            cmd_preview.append("<task.yaml>")

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "driver": self.DRIVER_NAME,
                "job_id": f"dryrun-{cfg['name']}-{res_id[:6]}",
                "name": cfg["name"],
                "cluster_name": cfg["name"],
                "use_spot": cfg["use_spot"],
                "recovery_strategy": cfg["recovery_strategy"],
                "remote_run_dir": cfg["remote_run_dir"],
                "spend_cap_usd": cap,
                "would_reserve_usd": est_usd,
                "cost_estimate": est,
                "yaml": yaml_text,
                "cmd": cmd_preview,
            }

        reservation = self.reserve_spend(f"{cfg['name']}-{res_id[:6]}", est_usd, spend_cap_usd=cap)
        tmp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".sky.yaml", prefix="nn-sky-", encoding="utf-8", delete=False
            ) as tf:
                tf.write(yaml_text)
                tmp_path = tf.name

            if cfg["use_spot"]:
                argv = [self.sky_bin, "jobs", "launch", "-y", "-n", cfg["name"], tmp_path]
            else:
                argv = [
                    self.sky_bin,
                    "launch",
                    "-y",
                    "-c",
                    cfg["name"],
                    "--idle-minutes-to-autostop",
                    str(cfg["autostop"]["idle_minutes"]),
                ]
                if cfg["autostop"]["down"]:
                    argv.append("--down")
                argv.append(tmp_path)

            res = _invoke_runner(self.runner, argv, timeout_s=self.timeout_s)
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

        if not res["ok"]:
            self.settle_spend(reservation["job_id"], 0.0)
            return {
                "ok": False,
                "dry_run": False,
                "driver": self.DRIVER_NAME,
                "name": cfg["name"],
                "error": res["stderr"] or res["stdout"] or f"sky exited with code {res['returncode']}",
                "returncode": res["returncode"],
                "cmd": res["cmd"],
                "yaml": yaml_text,
                "cost_estimate": est,
            }

        parsed_id = self._extract_job_id(res["stdout"], default_id=reservation["job_id"])
        return {
            "ok": True,
            "dry_run": False,
            "driver": self.DRIVER_NAME,
            "job_id": parsed_id,
            "reservation_job_id": reservation["job_id"],
            "name": cfg["name"],
            "cluster_name": cfg["name"],
            "use_spot": cfg["use_spot"],
            "recovery_strategy": cfg["recovery_strategy"],
            "remote_run_dir": cfg["remote_run_dir"],
            "spend_cap_usd": cap,
            "reserved_usd": est_usd,
            "cost_estimate": est,
            "yaml": yaml_text,
            "cmd": res["cmd"],
            "stdout": res["stdout"],
        }

    @staticmethod
    def _extract_job_id(stdout: str, *, default_id: str) -> str:
        text = str(stdout or "").strip()
        if text.startswith("{"):
            try:
                obj = json.loads(text)
                if isinstance(obj, dict) and obj.get("job_id"):
                    cand = str(obj["job_id"]).strip()
                    if _SAFE_JOB_ID_RE.fullmatch(cand):
                        return cand
            except ValueError:
                pass
        m = re.search(r"(?:Job ID|Managed job ID|job_id)\s*[:=#]\s*([A-Za-z0-9][A-Za-z0-9._-]{0,63})", text, re.I)
        if m:
            return m.group(1)
        return default_id

    @staticmethod
    def _extract_handle_id(handle: Any) -> Tuple[str, Dict[str, Any]]:
        if isinstance(handle, str):
            jid = handle.strip()
            meta: Dict[str, Any] = {"job_id": jid, "use_spot": True}
        elif isinstance(handle, dict):
            jid = str(handle.get("job_id") or handle.get("cluster_name") or handle.get("name") or "").strip()
            meta = dict(handle)
        else:
            raise ValueError(f"unsupported handle type {type(handle).__name__}")
        if not jid or _has_control_chars(jid) or not _SAFE_JOB_ID_RE.fullmatch(jid):
            raise ValueError(f"invalid SkyPilot handle job_id {jid!r}")
        return jid, meta

    def poll(self, handle: Any) -> Dict[str, Any]:
        """Poll SkyPilot job or cluster status via `sky jobs queue` / `sky status`."""
        jid, meta = self._extract_handle_id(handle)
        use_spot = bool(meta.get("use_spot", True))
        if use_spot:
            argv = [self.sky_bin, "jobs", "queue", "--refresh"]
        else:
            cname = str(meta.get("cluster_name") or jid)
            if not _SAFE_JOB_ID_RE.fullmatch(cname):
                raise ValueError(f"invalid cluster_name {cname!r}")
            argv = [self.sky_bin, "status", "--refresh", cname]
        res = _invoke_runner(self.runner, argv, timeout_s=self.timeout_s)
        raw_state = "UNKNOWN"
        out = res["stdout"].strip()
        if out.startswith(("{", "[")):
            try:
                parsed = json.loads(out)
                if isinstance(parsed, dict):
                    raw_state = str(parsed.get("status") or parsed.get("state") or "UNKNOWN")
                elif isinstance(parsed, list):
                    for row in parsed:
                        if isinstance(row, dict) and str(row.get("job_id") or row.get("name") or "") in (jid, str(meta.get("name") or "")):
                            raw_state = str(row.get("status") or row.get("state") or "UNKNOWN")
                            break
            except ValueError:
                pass
        else:
            for line in out.splitlines():
                if jid in line or (meta.get("name") and str(meta["name"]) in line):
                    for tok in ("SUCCEEDED", "RECOVERING", "RUNNING", "PENDING", "CANCELLED", "FAILED", "INIT", "UP", "STOPPED"):
                        if tok in line.upper():
                            raw_state = tok
                            break
                    if raw_state != "UNKNOWN":
                        break
        state = _normalize_sky_state(raw_state)
        return {
            "ok": res["ok"],
            "driver": self.DRIVER_NAME,
            "job_id": jid,
            "state": state,
            "raw_state": raw_state,
            "cmd": res["cmd"],
            "stdout": res["stdout"],
            "stderr": res["stderr"],
        }

    def logs(self, handle: Any, *, tail: int = 200) -> Dict[str, Any]:
        """Fetch SkyPilot job logs via `sky jobs logs` / `sky logs`."""
        jid, meta = self._extract_handle_id(handle)
        n_tail = _validate_positive_int(tail, "tail", minimum=1, maximum=100000)
        use_spot = bool(meta.get("use_spot", True))
        if use_spot:
            argv = [self.sky_bin, "jobs", "logs", "--no-follow", jid]
        else:
            cname = str(meta.get("cluster_name") or jid)
            if not _SAFE_JOB_ID_RE.fullmatch(cname):
                raise ValueError(f"invalid cluster_name {cname!r}")
            argv = [self.sky_bin, "logs", "--no-follow", cname, jid]
        res = _invoke_runner(self.runner, argv, timeout_s=self.timeout_s)
        all_lines = res["stdout"].splitlines()
        tailed = all_lines[-n_tail:]
        return {
            "ok": res["ok"],
            "driver": self.DRIVER_NAME,
            "job_id": jid,
            "tail": n_tail,
            "lines": tailed,
            "logs": "\n".join(tailed),
            "cmd": res["cmd"],
            "stderr": res["stderr"],
        }

    def cancel(self, handle: Any, *, settled_usd: float = 0.0) -> Dict[str, Any]:
        """Cancel a SkyPilot managed job or tear down cluster and settle live spend reservation."""
        jid, meta = self._extract_handle_id(handle)
        settled = _validate_finite_nonneg(settled_usd, "settled_usd", allow_zero=True)
        use_spot = bool(meta.get("use_spot", True))
        if use_spot:
            argv = [self.sky_bin, "jobs", "cancel", "-y", jid]
        else:
            cname = str(meta.get("cluster_name") or jid)
            if not _SAFE_JOB_ID_RE.fullmatch(cname):
                raise ValueError(f"invalid cluster_name {cname!r}")
            argv = [self.sky_bin, "down", "-y", cname]
        res = _invoke_runner(self.runner, argv, timeout_s=self.timeout_s)
        res_jid = str(meta.get("reservation_job_id") or jid)
        if res["ok"]:
            self.settle_spend(res_jid, settled)
        return {
            "ok": res["ok"],
            "driver": self.DRIVER_NAME,
            "job_id": jid,
            "cancelled": res["ok"],
            "settled_usd": settled if res["ok"] else None,
            "cmd": res["cmd"],
            "stdout": res["stdout"],
            "stderr": res["stderr"],
        }

    def pull(self, handle: Any, dest_dir: Union[str, Path]) -> Dict[str, Any]:
        """Pull remote run artifacts (`metrics.jsonl`, `result.json`, checkpoints) into `dest_dir`."""
        jid, meta = self._extract_handle_id(handle)
        raw_dest = str(dest_dir if dest_dir is not None else "").strip()
        _check_sensitive_local_path(raw_dest, label="dest_dir")
        dest_path = Path(raw_dest).resolve()
        dest_path.mkdir(parents=True, exist_ok=True)

        cname = str(meta.get("cluster_name") or meta.get("name") or jid)
        if not _SAFE_JOB_ID_RE.fullmatch(cname):
            raise ValueError(f"invalid cluster_name {cname!r}")
        remote_dir = _validate_remote_path(str(meta.get("remote_run_dir") or f"~/sky_runs/{cname}"), label="remote_run_dir")
        remote_spec = f"{cname}:{shlex.quote(remote_dir)}"
        argv = [self.scp_bin, "-r", "-o", "BatchMode=yes", "--", remote_spec, str(dest_path)]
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
