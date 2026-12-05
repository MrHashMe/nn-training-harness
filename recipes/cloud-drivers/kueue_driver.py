#!/usr/bin/env python3
"""Opt-in Kubernetes Kueue driver plugin for `nn-training-harness` (Python 3.8+, pure stdlib).

Implements the uniform `nnharness.drivers` plugin protocol backed by `recipes/cluster/cluster_blueprints.py`:
  - Builds & validates `ClusterBlueprintSpec` via `validate_cluster_spec` (fail-closed on root,
    privileged, hostNetwork, sensitive mounts, invalid DNS labels, negative/NaN spend caps)
  - Renders hardened Kueue `0.21.0` `ClusterQueue` + `LocalQueue` + `TrainJob` YAML
  - Executes via `kubectl` with injectable `runner` + `dry_run=True` for 100% offline testing
  - Tracks Kueue admission/preemption conditions (`Admitted`, `Evicted`, `Preempted`, `Finished`, `Failed`)
  - Streams pod logs (`logs()` + `stream_logs()`) and pulls run artifacts via `kubectl cp`
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import math
import os
import posixpath
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple, Union

__all__ = [
    "DRIVER_NAME",
    "PLUGIN_GROUP",
    "PLUGIN_PROTOCOL_VERSION",
    "KUEUE_CONDITION_NAMES",
    "DEFAULT_KUEUE_GPU_RATES_USD",
    "render_kueue_yaml",
    "parse_kueue_conditions",
    "KueueDriver",
]

DRIVER_NAME = "kueue"
PLUGIN_GROUP = "nnharness.drivers"
PLUGIN_PROTOCOL_VERSION = "nnharness.driver/v1"

KUEUE_CONDITION_NAMES: Tuple[str, ...] = ("Admitted", "Evicted", "Preempted", "Finished", "Failed")

DEFAULT_KUEUE_GPU_RATES_USD: Dict[str, float] = {
    "NVIDIA-L4": 0.75,
    "NVIDIA-A100": 2.40,
    "NVIDIA-H100": 3.80,
    "NVIDIA-H200": 4.60,
    "NVIDIA-B200": 6.50,
}

_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_POD_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,252}$")
_SHELL_META_RE = re.compile(r"[;&|`$<>()\r\n\x00]")

_SENSITIVE_MOUNT_PREFIXES = frozenset({
    "/etc", "/proc", "/sys", "/dev", "/root", "/var/run", "/run",
    "/private/etc", "/private/var/run", "/private/var/db",
})
_SENSITIVE_MOUNT_SEGMENTS = frozenset({
    ".ssh", ".aws", ".gnupg", ".kube", ".docker", ".git-credentials",
    ".netrc", ".pypirc", ".npmrc", "docker.sock", ".env",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
})
_SENSITIVE_KEY_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks")

_CLUSTER_BP_CACHE: Optional[Any] = None


def _load_cluster_blueprints() -> Any:
    """Load `recipes/cluster/cluster_blueprints.py` without mutating sys.path permanently."""
    global _CLUSTER_BP_CACHE
    if _CLUSTER_BP_CACHE is not None:
        return _CLUSTER_BP_CACHE
    try:
        import cluster_blueprints as cb  # type: ignore

        _CLUSTER_BP_CACHE = cb
        return cb
    except ImportError:
        pass

    here = Path(__file__).resolve()
    candidates = [
        here.parents[1] / "cluster" / "cluster_blueprints.py",
        here.parents[2] / "recipes" / "cluster" / "cluster_blueprints.py",
    ]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("_nnharness_cluster_blueprints", str(path))
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                import sys

                sys.modules[spec.name] = mod
                spec.loader.exec_module(mod)
                _CLUSTER_BP_CACHE = mod
                return mod
    raise ImportError("Could not locate recipes/cluster/cluster_blueprints.py")


def render_kueue_yaml(spec: Any) -> str:
    """Validate `ClusterBlueprintSpec` and render hardened Kueue YAML via `cluster_blueprints`."""
    cb = _load_cluster_blueprints()
    fn = getattr(cb, "render_kueue_yaml", None) or getattr(cb, "render_kueue_blueprint")
    return str(fn(spec))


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


def _invoke_runner(
    runner: Optional[Callable[..., Any]],
    argv: Sequence[str],
    *,
    stdin_text: Optional[str] = None,
    timeout_s: float = 120.0,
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


def parse_kueue_conditions(payload: Any) -> Dict[str, Any]:
    """Parse Kueue `Workload` / `TrainJob` `status.conditions` into canonical state & flags.

    Tracks: `Admitted`, `Evicted`, `Preempted`, `Finished`, `Failed`.
    """
    obj: Dict[str, Any] = {}
    if isinstance(payload, str) and payload.strip():
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = {}
    if isinstance(payload, dict):
        if isinstance(payload.get("items"), list) and payload["items"]:
            first = payload["items"][0]
            if isinstance(first, dict):
                obj = first
        else:
            obj = payload

    status = obj.get("status") if isinstance(obj.get("status"), dict) else {}
    raw_conds = status.get("conditions") if isinstance(status.get("conditions"), list) else []

    flags: Dict[str, bool] = {name: False for name in KUEUE_CONDITION_NAMES}
    reasons: Dict[str, str] = {}
    messages: Dict[str, str] = {}

    for cond in raw_conds:
        if not isinstance(cond, dict):
            continue
        ctype = str(cond.get("type") or "").strip()
        cstatus = str(cond.get("status") or "").strip().lower()
        reason = str(cond.get("reason") or "").strip()
        msg = str(cond.get("message") or "").strip()
        is_true = cstatus == "true"

        if ctype:
            if reason:
                reasons[ctype] = reason
            if msg:
                messages[ctype] = msg

        if not is_true:
            continue

        ctype_lo = ctype.lower()
        reason_lo = reason.lower()
        if ctype_lo == "admitted":
            flags["Admitted"] = True
        elif ctype_lo == "evicted":
            flags["Evicted"] = True
            if "preempt" in reason_lo:
                flags["Preempted"] = True
        elif ctype_lo == "preempted":
            flags["Preempted"] = True
            flags["Evicted"] = True
        elif ctype_lo in ("finished", "succeeded", "complete"):
            if "fail" in reason_lo or "error" in reason_lo:
                flags["Failed"] = True
            else:
                flags["Finished"] = True
        elif ctype_lo == "failed":
            flags["Failed"] = True

    if flags["Failed"]:
        state = "FAILED"
    elif flags["Preempted"]:
        state = "PREEMPTED"
    elif flags["Evicted"]:
        state = "EVICTED"
    elif flags["Finished"]:
        state = "SUCCEEDED"
    elif flags["Admitted"]:
        state = "RUNNING"
    else:
        state = "PENDING"

    return {
        "state": state,
        "conditions": flags,
        "reasons": reasons,
        "messages": messages,
        "raw_conditions": raw_conds,
    }


class KueueDriver:
    """Opt-in Kubernetes Kueue 0.21.0 driver using hardened `ClusterBlueprintSpec` & `kubectl`."""

    DRIVER_NAME: str = DRIVER_NAME
    PLUGIN_GROUP: str = PLUGIN_GROUP
    PLUGIN_PROTOCOL_VERSION: str = PLUGIN_PROTOCOL_VERSION

    def __init__(
        self,
        *,
        runner: Optional[Callable[..., Any]] = None,
        kubectl_bin: str = "kubectl",
        context: Optional[str] = None,
        spend_cap_usd: Optional[float] = None,
        price_table: Optional[Dict[str, float]] = None,
        timeout_s: float = 120.0,
    ) -> None:
        if not kubectl_bin or _has_control_chars(kubectl_bin) or _SHELL_META_RE.search(kubectl_bin):
            raise ValueError(f"invalid kubectl_bin {kubectl_bin!r}")
        if context is not None:
            ctx = str(context).strip()
            if not ctx or _has_control_chars(ctx) or _SHELL_META_RE.search(ctx) or ctx.startswith("-"):
                raise ValueError(f"invalid kube context {context!r}")
            context = ctx
        self.runner = runner
        self.kubectl_bin = str(kubectl_bin)
        self.context = context
        self.timeout_s = _validate_finite_nonneg(timeout_s, "timeout_s", allow_zero=False)
        self.spend_cap_usd: Optional[float] = (
            _validate_finite_nonneg(spend_cap_usd, "spend_cap_usd", allow_zero=True)
            if spend_cap_usd is not None
            else None
        )
        self.price_table: Dict[str, float] = dict(DEFAULT_KUEUE_GPU_RATES_USD)
        if price_table:
            for k, v in price_table.items():
                self.price_table[str(k).upper()] = _validate_finite_nonneg(v, f"price_table[{k!r}]")

    def _kubectl_base(self) -> List[str]:
        cmd = [self.kubectl_bin]
        if self.context:
            cmd.extend(["--context", self.context])
        return cmd

    def build_cluster_spec(self, job_spec: Union[Dict[str, Any], Any]) -> Any:
        """Build & validate a hardened `ClusterBlueprintSpec` via `recipes/cluster/cluster_blueprints.py`."""
        cb = _load_cluster_blueprints()
        spec_cls = cb.ClusterBlueprintSpec
        mount_cls = cb.ClusterMount

        if isinstance(job_spec, spec_cls):
            spec = job_spec
        elif isinstance(job_spec, dict):
            raw_mounts = job_spec.get("mounts") or []
            mounts: List[Any] = []
            for m in raw_mounts:
                if isinstance(m, mount_cls):
                    mounts.append(m)
                elif isinstance(m, dict):
                    mounts.append(
                        mount_cls(
                            host_path=str(m.get("host_path") or ""),
                            container_path=str(m.get("container_path") or ""),
                            read_only=bool(m.get("read_only", True)),
                        )
                    )
                else:
                    raise ValueError(f"unsupported mount entry {m!r}")

            raw_cap = job_spec.get("spend_cap_usd")
            if raw_cap is None:
                raw_cap = self.spend_cap_usd
            if raw_cap is None:
                raise ValueError("spend_cap_usd is required (fail-closed)")
            cap_val = _validate_finite_nonneg(raw_cap, "spend_cap_usd", allow_zero=True)

            kw: Dict[str, Any] = {
                "spend_cap_usd": cap_val,
                "mounts": mounts,
            }
            pass_fields = (
                "name", "namespace", "queue_name", "cohort", "image",
                "nodes", "gpus_per_node", "cpus_per_node", "memory_gi_per_node",
                "gpu_type", "topology_key", "enable_tas", "enable_partial_preemption",
                "nvidia_container_toolkit_version", "iac_engine", "opentofu_version",
                "state_encryption", "runlog_dir", "command", "run_as_root",
                "run_as_user", "run_as_group", "privileged", "allow_privilege_escalation",
                "read_only_root", "host_network", "host_pid", "add_capabilities", "air_gapped",
            )
            for fld in pass_fields:
                if fld in job_spec and job_spec[fld] is not None:
                    kw[fld] = job_spec[fld]
            spec = spec_cls(**kw)
        else:
            raise ValueError(f"job_spec must be a dict or ClusterBlueprintSpec, got {type(job_spec).__name__}")

        errs = cb.validate_cluster_spec(spec)
        if errs:
            raise ValueError("invalid Kueue ClusterBlueprintSpec: " + "; ".join(errs))
        return spec

    def _lookup_rate(self, gpu_type: str) -> float:
        gu = str(gpu_type or "").upper()
        if gu in self.price_table:
            return self.price_table[gu]
        for k, v in self.price_table.items():
            if k in gu or gu in k:
                return v
        return 3.50

    # ------------------------------------------------------------------ Uniform Driver Protocol
    def cost_estimate(self, job_spec: Union[Dict[str, Any], Any], *, hours: float = 1.0) -> Dict[str, Any]:
        """Estimate multi-node Kueue `TrainJob` GPU cost (USD) and verify spend cap."""
        hrs = _validate_finite_nonneg(hours, "hours", allow_zero=True)
        spec = self.build_cluster_spec(job_spec)
        total_gpus = int(spec.nodes) * int(spec.gpus_per_node)
        hourly_override = job_spec.get("hourly_rate_usd") if isinstance(job_spec, dict) else None
        if hourly_override is not None:
            per_gpu_hr = _validate_finite_nonneg(hourly_override, "hourly_rate_usd", allow_zero=True)
        else:
            per_gpu_hr = self._lookup_rate(spec.gpu_type)
        hourly_total = per_gpu_hr * float(total_gpus)
        est_usd = hourly_total * hrs
        cap = _validate_finite_nonneg(spec.spend_cap_usd, "spend_cap_usd", allow_zero=True)

        return {
            "driver": self.DRIVER_NAME,
            "gpu_type": spec.gpu_type,
            "nodes": int(spec.nodes),
            "gpus_per_node": int(spec.gpus_per_node),
            "gpu_count": total_gpus,
            "hours": round(hrs, 4),
            "hourly_rate_usd": round(hourly_total, 4),
            "estimated_cost_usd": round(est_usd, 4),
            "spend_cap_usd": round(cap, 4),
            "within_spend_cap": est_usd <= (cap + 1e-9),
            "currency": "USD",
        }

    def submit(self, job_spec: Union[Dict[str, Any], Any], *, dry_run: bool = False) -> Dict[str, Any]:
        """Validate `ClusterBlueprintSpec`, enforce spend cap, render Kueue YAML, and apply via `kubectl`."""
        hours_raw = job_spec.get("hours", 1.0) if isinstance(job_spec, dict) else 1.0
        hours = _validate_finite_nonneg(hours_raw, "hours", allow_zero=False)
        spec = self.build_cluster_spec(job_spec)
        est = self.cost_estimate(job_spec, hours=hours)
        est_usd = float(est["estimated_cost_usd"])
        cap = float(est["spend_cap_usd"])
        if not math.isfinite(est_usd) or est_usd > (cap + 1e-9):
            raise ValueError(
                f"kueue: estimated cost ${est_usd:.4f} exceeds spend_cap_usd ${cap:.4f}"
            )

        yaml_text = render_kueue_yaml(spec)
        argv = self._kubectl_base() + ["apply", "-n", spec.namespace, "-f", "-"]

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "driver": self.DRIVER_NAME,
                "job_id": spec.name,
                "name": spec.name,
                "namespace": spec.namespace,
                "queue_name": spec.queue_name,
                "runlog_dir": spec.runlog_dir,
                "spend_cap_usd": cap,
                "cost_estimate": est,
                "yaml": yaml_text,
                "cmd": argv + ["--dry-run=client"],
            }

        res = _invoke_runner(self.runner, argv, stdin_text=yaml_text, timeout_s=self.timeout_s)
        return {
            "ok": res["ok"],
            "dry_run": False,
            "driver": self.DRIVER_NAME,
            "job_id": spec.name,
            "name": spec.name,
            "namespace": spec.namespace,
            "queue_name": spec.queue_name,
            "runlog_dir": spec.runlog_dir,
            "spend_cap_usd": cap,
            "cost_estimate": est,
            "yaml": yaml_text,
            "cmd": res["cmd"],
            "stdout": res["stdout"],
            "stderr": res["stderr"],
            "error": None if res["ok"] else (res["stderr"] or res["stdout"] or f"kubectl exited {res['returncode']}"),
        }

    @staticmethod
    def _extract_handle(handle: Any) -> Tuple[str, str, Dict[str, Any]]:
        if isinstance(handle, str):
            name = handle.strip()
            namespace = "ml-training"
            meta: Dict[str, Any] = {"name": name, "namespace": namespace}
        elif isinstance(handle, dict):
            name = str(handle.get("name") or handle.get("job_id") or "").strip()
            namespace = str(handle.get("namespace") or "ml-training").strip()
            meta = dict(handle)
        else:
            raise ValueError(f"unsupported handle type {type(handle).__name__}")
        if not name or _has_control_chars(name) or not _DNS_LABEL_RE.fullmatch(name):
            raise ValueError(f"invalid Kueue TrainJob name {name!r}")
        if not namespace or _has_control_chars(namespace) or not _DNS_LABEL_RE.fullmatch(namespace):
            raise ValueError(f"invalid Kubernetes namespace {namespace!r}")
        return name, namespace, meta

    def poll(self, handle: Any) -> Dict[str, Any]:
        """Poll Kueue Workload / TrainJob status and parse Admitted/Evicted/Preempted/Finished/Failed conditions."""
        name, namespace, _ = self._extract_handle(handle)
        argv = self._kubectl_base() + [
            "get",
            "workload",
            "-n",
            namespace,
            "-l",
            f"kueue.x-k8s.io/job-name={name}",
            "-o",
            "json",
        ]
        res = _invoke_runner(self.runner, argv, timeout_s=self.timeout_s)
        parsed = parse_kueue_conditions(res["stdout"])
        return {
            "ok": res["ok"],
            "driver": self.DRIVER_NAME,
            "job_id": name,
            "name": name,
            "namespace": namespace,
            "state": parsed["state"],
            "conditions": parsed["conditions"],
            "reasons": parsed["reasons"],
            "messages": parsed["messages"],
            "cmd": res["cmd"],
            "stderr": res["stderr"],
        }

    def logs(self, handle: Any, *, tail: int = 200, container: str = "node") -> Dict[str, Any]:
        """Fetch pod logs for the Kueue TrainJob via `kubectl logs`."""
        name, namespace, _ = self._extract_handle(handle)
        n_tail = _validate_positive_int(tail, "tail", minimum=1, maximum=100000)
        if not container or _has_control_chars(container) or not _DNS_LABEL_RE.fullmatch(container):
            raise ValueError(f"invalid container name {container!r}")
        argv = self._kubectl_base() + [
            "logs",
            "-n",
            namespace,
            "-l",
            f"jobset.sigs.k8s.io/jobset-name={name}",
            "-c",
            container,
            f"--tail={n_tail}",
        ]
        res = _invoke_runner(self.runner, argv, timeout_s=self.timeout_s)
        lines = res["stdout"].splitlines()[-n_tail:]
        return {
            "ok": res["ok"],
            "driver": self.DRIVER_NAME,
            "job_id": name,
            "namespace": namespace,
            "container": container,
            "tail": n_tail,
            "lines": lines,
            "logs": "\n".join(lines),
            "cmd": res["cmd"],
            "stderr": res["stderr"],
        }

    def stream_logs(self, handle: Any, *, tail: int = 200, container: str = "node") -> Iterator[str]:
        """Yield pod log lines for streaming consumption."""
        res = self.logs(handle, tail=tail, container=container)
        for line in res["lines"]:
            yield line

    def cancel(self, handle: Any) -> Dict[str, Any]:
        """Delete the Kueue `TrainJob` via `kubectl delete trainjob`."""
        name, namespace, _ = self._extract_handle(handle)
        argv = self._kubectl_base() + [
            "delete",
            "trainjob",
            "--ignore-not-found=true",
            "-n",
            namespace,
            "--",
            name,
        ]
        res = _invoke_runner(self.runner, argv, timeout_s=self.timeout_s)
        return {
            "ok": res["ok"],
            "driver": self.DRIVER_NAME,
            "job_id": name,
            "namespace": namespace,
            "cancelled": res["ok"],
            "cmd": res["cmd"],
            "stdout": res["stdout"],
            "stderr": res["stderr"],
        }

    def pull(self, handle: Any, dest_dir: Union[str, Path], *, container: str = "node") -> Dict[str, Any]:
        """Copy run artifacts from rank-0 pod's `runlog_dir` into `dest_dir` via `kubectl cp`."""
        name, namespace, meta = self._extract_handle(handle)
        if not container or _has_control_chars(container) or not _DNS_LABEL_RE.fullmatch(container):
            raise ValueError(f"invalid container name {container!r}")
        raw_dest = str(dest_dir if dest_dir is not None else "").strip()
        _check_sensitive_dest_path(raw_dest, label="dest_dir")
        dest_path = Path(raw_dest).resolve()
        dest_path.mkdir(parents=True, exist_ok=True)

        pod_name = str(meta.get("pod_name") or "").strip()
        if not pod_name:
            probe_argv = self._kubectl_base() + [
                "get",
                "pods",
                "-n",
                namespace,
                "-l",
                f"jobset.sigs.k8s.io/jobset-name={name}",
                "-o",
                "jsonpath={.items[0].metadata.name}",
            ]
            probe = _invoke_runner(self.runner, probe_argv, timeout_s=self.timeout_s)
            pod_name = probe["stdout"].strip()
        if not pod_name or _has_control_chars(pod_name) or not _POD_NAME_RE.fullmatch(pod_name):
            raise ValueError(f"could not resolve valid rank-0 pod name for TrainJob {name!r}: {pod_name!r}")

        runlog_dir = str(meta.get("runlog_dir") or "/workspace/runs").strip().rstrip("/")
        if not runlog_dir.startswith("/") or ".." in runlog_dir.split("/") or _SHELL_META_RE.search(runlog_dir):
            raise ValueError(f"invalid runlog_dir {runlog_dir!r}")
        remote_sub = f"{runlog_dir}/{name}"

        argv = self._kubectl_base() + [
            "cp",
            "-n",
            namespace,
            "-c",
            container,
            f"{pod_name}:{remote_sub}",
            str(dest_path),
        ]
        res = _invoke_runner(self.runner, argv, timeout_s=self.timeout_s)
        return {
            "ok": res["ok"],
            "driver": self.DRIVER_NAME,
            "job_id": name,
            "namespace": namespace,
            "pod_name": pod_name,
            "remote_path": remote_sub,
            "dest_dir": str(dest_path),
            "cmd": res["cmd"],
            "stdout": res["stdout"],
            "stderr": res["stderr"],
        }
