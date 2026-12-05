#!/usr/bin/env python3
"""Pluggable sandbox runner & config blueprint generator for Harbor / nn-training tasks (pure stdlib, Python 3.8+).

Supports:
  - `docker`: Local air-gapped Docker container runner (live-executes when Docker daemon is reachable)
  - `modal`: Validated Modal Sandbox config schema + standalone SDK runner script blueprint (zero SDK required in core)
  - `daytona`: Validated Daytona micro-VM config schema + standalone SDK runner script blueprint (zero SDK required in core)

CLI:
    python recipes/harbor/cloud_sandboxes.py probe
    python recipes/harbor/cloud_sandboxes.py blueprint --backend docker|modal|daytona --image IMAGE [--gpus 1] -- CMD...
    python recipes/harbor/cloud_sandboxes.py run --image IMAGE [--dry-run] [--network] -- CMD...
"""
from __future__ import annotations

import argparse
import json
import math
import os
import posixpath
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SUPPORTED_BACKENDS = ("docker", "modal", "daytona")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,255}$")
_USER_RE = re.compile(r"^[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]+)?$")
_SENSITIVE_MOUNT_PREFIXES = frozenset({
    "/etc", "/proc", "/sys", "/dev", "/root", "/var/run", "/run",
    "/private/etc", "/private/var/run", "/private/var/db",
})
_SENSITIVE_MOUNT_EXACT = _SENSITIVE_MOUNT_PREFIXES
_SENSITIVE_MOUNT_SEGMENTS = frozenset({
    ".ssh", ".aws", ".gnupg", ".kube", ".docker", ".git-credentials",
    ".netrc", ".pypirc", ".npmrc", "docker.sock", ".env",
})
_DOCKER_GPU_RE = re.compile(
    r"^(?:all|none|[1-9][0-9]*|count=(?:all|[1-9][0-9]*)|device=(?:[0-9]+|GPU-[0-9A-Fa-f-]+)(?:,(?:[0-9]+|GPU-[0-9A-Fa-f-]+))*|[0-9]+(?:,[0-9]+)*)$",
    re.IGNORECASE,
)
_CLOUD_GPU_RE = re.compile(r"^(?:all|none|[1-9][0-9]*|count=(?:all|[1-9][0-9]*)|[A-Za-z][A-Za-z0-9_.-]{0,31})$", re.IGNORECASE)
_LABEL_KEY_RE = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")


def _has_control_chars(val: Any) -> bool:
    s = str(val or "")
    return any(ch in s for ch in ("\r", "\n", "\x00"))


@dataclass
class SandboxMount:
    host_path: str
    container_path: str
    read_only: bool = True


@dataclass
class SandboxSpec:
    backend: str = "docker"
    image: str = "python:3.11-slim"
    command: List[str] = field(default_factory=lambda: ["python3", "-c", "print('ok')"])
    workdir: str = "/app"
    mounts: List[SandboxMount] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    cpus: float = 2.0
    memory_mb: int = 4096
    storage_mb: int = 10240
    gpus: Optional[str] = None  # e.g. None, "1", "all", "T4", "A100", "H100"
    network_enabled: bool = False  # Fail-closed air-gapped default
    read_only_root: bool = True  # Hardened read-only rootfs default
    user: Optional[str] = "10001:10001"  # Non-root container user default
    pids_limit: int = 256  # Fork-bomb protection default
    timeout_s: float = 600.0
    labels: Dict[str, str] = field(default_factory=dict)
    extra: Dict[str, Any] = field(default_factory=dict)


def _is_sensitive_host_mount(host_path: str) -> Optional[str]:
    """Return a reason if `host_path` targets root, /etc, /private/etc, ~/.ssh, ~/.aws, .env, docker.sock, etc."""
    raw = str(host_path or "").strip()
    if not raw or raw in ("/", "\\") or re.fullmatch(r"[A-Za-z]:[/\\]?", raw):
        return f"refusing root/empty host mount {raw!r}"
    if _has_control_chars(raw):
        return f"refusing control characters in host mount {raw!r}"
    # Reject ':' in host_path except Windows drive-letter prefix (e.g. C:\data)
    colon_check = raw[2:] if re.match(r"^[A-Za-z]:[/\\]", raw) else raw
    if ":" in colon_check:
        return f"refusing ':' in host mount path {raw!r}"
    candidates = [raw]
    raw_posix = raw.replace("\\", "/")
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
            return f"refusing root/empty host mount {raw!r}"
        norm_lo = norm.lower()
        if norm_lo in _SENSITIVE_MOUNT_PREFIXES or any(
            norm_lo.startswith(p + "/") for p in _SENSITIVE_MOUNT_PREFIXES
        ):
            return f"refusing sensitive host mount {raw!r}"
        parts = [seg.lower() for seg in norm.split("/") if seg]
        for idx, seg in enumerate(parts):
            if (
                seg in _SENSITIVE_MOUNT_SEGMENTS
                or seg.startswith(".env.")
                or seg.endswith(".env")
                or "_ed25519" in seg
                or "signing_key" in seg
            ):
                return f"refusing sensitive host mount {raw!r} (blocked path segment {seg!r})"
            if seg == ".config" and idx + 1 < len(parts) and parts[idx + 1] == "gh":
                return f"refusing sensitive host mount {raw!r} (blocked path segment '.config/gh')"
    return None


def validate_spec(spec: SandboxSpec) -> List[str]:
    """Validate a SandboxSpec and return a list of errors (empty means valid)."""
    errs: List[str] = []
    if spec.backend not in SUPPORTED_BACKENDS:
        errs.append(f"unsupported backend {spec.backend!r} (expected one of {', '.join(SUPPORTED_BACKENDS)})")
    if not spec.image or not _IMAGE_RE.fullmatch(spec.image):
        errs.append(f"invalid container image {spec.image!r}")
    if not spec.command or not all(isinstance(c, str) and c != "" and "\x00" not in c for c in spec.command):
        errs.append("command must be a non-empty list of non-empty strings")
    if not spec.workdir.startswith("/") or ".." in Path(spec.workdir).parts or _has_control_chars(spec.workdir):
        errs.append(f"workdir must be a normalized absolute container path, got {spec.workdir!r}")
    if not (isinstance(spec.cpus, (int, float)) and not isinstance(spec.cpus, bool)
            and math.isfinite(spec.cpus) and spec.cpus > 0):
        errs.append(f"cpus must be a positive finite number, got {spec.cpus!r}")
    if not (isinstance(spec.memory_mb, int) and not isinstance(spec.memory_mb, bool) and spec.memory_mb >= 64):
        errs.append(f"memory_mb must be an integer >= 64, got {spec.memory_mb!r}")
    if not (isinstance(spec.storage_mb, int) and not isinstance(spec.storage_mb, bool) and spec.storage_mb >= 64):
        errs.append(f"storage_mb must be an integer >= 64, got {spec.storage_mb!r}")
    if not (isinstance(spec.timeout_s, (int, float)) and not isinstance(spec.timeout_s, bool)
            and math.isfinite(spec.timeout_s) and spec.timeout_s > 0):
        errs.append(f"timeout_s must be a positive finite number, got {spec.timeout_s!r}")
    if not (isinstance(spec.pids_limit, int) and not isinstance(spec.pids_limit, bool) and spec.pids_limit >= 16):
        errs.append(f"pids_limit must be an integer >= 16, got {spec.pids_limit!r}")
    if spec.user is not None and not _USER_RE.fullmatch(str(spec.user)):
        errs.append(f"invalid container user {spec.user!r}")
    if spec.gpus is not None:
        g = str(spec.gpus).strip()
        gpu_re = _DOCKER_GPU_RE if spec.backend == "docker" else _CLOUD_GPU_RE
        if not g or ":" in g or _has_control_chars(g) or not gpu_re.fullmatch(g):
            errs.append(f"invalid gpus specification {spec.gpus!r} for backend {spec.backend!r}")
    for k, v in spec.env.items():
        if not _ENV_KEY_RE.fullmatch(str(k)):
            errs.append(f"invalid env key {k!r}")
        if "\x00" in str(v):
            errs.append(f"invalid NUL byte in env value for {k!r}")
    for k, v in spec.labels.items():
        ks, vs = str(k), str(v)
        if not _LABEL_KEY_RE.fullmatch(ks) or ":" in ks or _has_control_chars(ks):
            errs.append(f"invalid label key {k!r}")
        if ":" in vs or _has_control_chars(vs):
            errs.append(f"invalid label value for {k!r}: must not contain ':' or control characters")
    for m in spec.mounts:
        hp = str(m.host_path or "").strip()
        cp = str(m.container_path or "").strip()
        bad_host = _is_sensitive_host_mount(hp)
        if bad_host:
            errs.append(bad_host)
        if (
            not cp.startswith("/")
            or cp == "/"
            or ".." in cp.split("/")
            or ":" in cp
            or _has_control_chars(cp)
        ):
            errs.append(f"invalid container mount path {cp!r}")
    return errs


def _require_valid(spec: SandboxSpec) -> None:
    errs = validate_spec(spec)
    if errs:
        raise ValueError("invalid SandboxSpec: " + "; ".join(errs))


def _docker_exe_argv(docker_exe: Any) -> List[str]:
    if isinstance(docker_exe, (list, tuple)) and docker_exe:
        return [str(x) for x in docker_exe]
    s = str(docker_exe or "docker")
    if s.lower().endswith(".py"):
        return [sys.executable, s]
    return [s]


def build_docker_command(spec: SandboxSpec, *, docker_exe: Any = "docker") -> List[str]:
    """Build a deterministic `docker run` command enforcing resource and air-gap constraints."""
    _require_valid(spec)
    cmd = _docker_exe_argv(docker_exe) + [
        "run", "--rm",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        f"--pids-limit={int(spec.pids_limit)}",
    ]
    if spec.user:
        cmd += ["--user", str(spec.user)]
    if not spec.network_enabled:
        cmd.append("--network=none")
    cmd += [f"--cpus={spec.cpus:g}", f"--memory={spec.memory_mb}m"]
    if spec.gpus:
        g = str(spec.gpus).strip()
        gl = g.lower()
        if gl == "none":
            pass
        elif gl == "all":
            cmd += ["--gpus", "all"]
        elif gl.startswith(("count=", "device=")):
            cmd += ["--gpus", g]
        elif g.isdigit():
            cmd += ["--gpus", g]
        else:
            cmd += ["--gpus", f"device={g}"]
    if spec.read_only_root:
        cmd += ["--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m"]
    cmd += ["-w", spec.workdir]
    for m in spec.mounts:
        mode = "ro" if m.read_only else "rw"
        host_norm = str(Path(m.host_path).resolve()) if os.path.exists(m.host_path) else str(m.host_path)
        cmd += ["-v", f"{host_norm}:{m.container_path}:{mode}"]
    for k in sorted(spec.env):
        cmd += ["-e", f"{k}={spec.env[k]}"]
    for k in sorted(spec.labels):
        cmd += ["--label", f"{k}={spec.labels[k]}"]
    cmd.append(spec.image)
    cmd.extend(spec.command)
    return cmd


def docker_available(docker_exe: Any = "docker", timeout_s: float = 5.0) -> Tuple[bool, str]:
    """Return (available, server_version_or_reason) by probing `docker info`."""
    argv = _docker_exe_argv(docker_exe) + ["info", "--format", "{{.ServerVersion}}"]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=float(timeout_s))
    except FileNotFoundError:
        return False, "docker executable not found on PATH"
    except subprocess.TimeoutExpired:
        return False, f"docker info timed out after {timeout_s}s"
    except OSError as e:
        return False, f"docker probe error: {e}"
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "").strip().splitlines()
        return False, msg[0][:200] if msg else f"docker info exited with code {r.returncode}"
    ver = (r.stdout or "").strip() or "unknown"
    return True, ver


def run_docker_sandbox(
    spec: SandboxSpec,
    *,
    docker_exe: Any = "docker",
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Validate and execute (or dry-run) a Harbor/nn-training command inside a Docker container."""
    cmd = build_docker_command(spec, docker_exe=docker_exe)
    if dry_run:
        return {
            "ok": True,
            "backend": "docker",
            "executed": False,
            "dry_run": True,
            "cmd": cmd,
            "network_enabled": spec.network_enabled,
        }
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=float(spec.timeout_s))
        elapsed_s = round(time.monotonic() - t0, 3)
        return {
            "ok": proc.returncode == 0,
            "backend": "docker",
            "executed": True,
            "returncode": proc.returncode,
            "timed_out": False,
            "elapsed_s": elapsed_s,
            "cmd": cmd,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }
    except subprocess.TimeoutExpired as e:
        elapsed_s = round(time.monotonic() - t0, 3)
        return {
            "ok": False,
            "backend": "docker",
            "executed": True,
            "returncode": -1,
            "timed_out": True,
            "elapsed_s": elapsed_s,
            "cmd": cmd,
            "stdout": str(e.stdout or ""),
            "stderr": str(e.stderr or ""),
        }
    except OSError as e:
        return {
            "ok": False,
            "backend": "docker",
            "executed": False,
            "returncode": None,
            "timed_out": False,
            "elapsed_s": round(time.monotonic() - t0, 3),
            "cmd": cmd,
            "error": f"{type(e).__name__}: {e}",
        }


def generate_modal_blueprint(spec: SandboxSpec, *, app_name: str = "nn-harbor-sandbox") -> Dict[str, Any]:
    """Generate a validated Modal Sandbox config & standalone Python SDK runner (no modal pkg required)."""
    _require_valid(spec)
    gpu_val = spec.gpus if spec.gpus else None
    mounts_meta = [
        {"host_path": m.host_path, "container_path": m.container_path, "read_only": bool(m.read_only)}
        for m in spec.mounts
    ]
    config: Dict[str, Any] = {
        "schema": "nnharness.sandbox.modal/v1",
        "backend": "modal",
        "app_name": app_name,
        "image": spec.image,
        "command": list(spec.command),
        "workdir": spec.workdir,
        "mounts": mounts_meta,
        "cpu": float(spec.cpus),
        "memory_mb": int(spec.memory_mb),
        "gpu": gpu_val,
        "timeout_s": int(math.ceil(spec.timeout_s)),
        "block_network": not spec.network_enabled,
        "env_keys": sorted(spec.env.keys()),
        "uses_modal_secret": bool(spec.env),
        "labels": dict(spec.labels),
        "sdk_package": "modal>=1.0.0",
    }
    script_lines = [
        "#!/usr/bin/env python3",
        '"""Generated Modal Sandbox runner (install via: uv pip install modal)."""',
        "import json, os, sys",
        "from pathlib import Path",
        "import modal",
        "",
        f"app = modal.App.lookup({app_name!r}, create_if_missing=True)",
        f"image = modal.Image.from_registry({spec.image!r})",
    ]
    for m in spec.mounts:
        script_lines += [
            f"_hp = Path({m.host_path!r}).expanduser().resolve()",
            f"image = image.add_local_file(str(_hp), remote_path={m.container_path!r}) if _hp.is_file() else image.add_local_dir(str(_hp), remote_path={m.container_path!r})",
        ]
    if spec.env:
        script_lines.append(
            f"secrets = [modal.Secret.from_dict({{k: os.environ.get(k, v) for k, v in {dict(spec.env)!r}.items()}})]"
        )
    else:
        script_lines.append("secrets = []")
    script_lines += [
        "sb = modal.Sandbox.create(",
        f"    *{list(spec.command)!r},",
        "    app=app,",
        "    image=image,",
        f"    workdir={spec.workdir!r},",
        f"    cpu={float(spec.cpus)!r},",
        f"    memory={int(spec.memory_mb)!r},",
        f"    gpu={gpu_val!r},",
        f"    timeout={int(math.ceil(spec.timeout_s))!r},",
        f"    block_network={not spec.network_enabled!r},",
        "    secrets=secrets,",
        ")",
        "sb.wait()",
        'out = {"backend": "modal", "returncode": sb.returncode, "stdout": sb.stdout.read(), "stderr": sb.stderr.read()}',
        "print(json.dumps(out))",
        "sys.exit(sb.returncode or 0)",
        "",
    ]
    return {"ok": True, "backend": "modal", "config": config, "python_script": "\n".join(script_lines)}


def generate_daytona_blueprint(spec: SandboxSpec, *, workspace_name: str = "nn-harbor-sandbox") -> Dict[str, Any]:
    """Generate a validated Daytona micro-VM config & standalone Python SDK runner (active `daytona` SDK)."""
    _require_valid(spec)
    mem_gb = max(1, int(math.ceil(spec.memory_mb / 1024.0)))
    disk_gb = max(1, int(math.ceil(spec.storage_mb / 1024.0)))
    gpu_count = 0
    if spec.gpus:
        g = str(spec.gpus).strip()
        gpu_count = int(g) if g.isdigit() else 1
    mounts_meta = [
        {"host_path": m.host_path, "container_path": m.container_path, "read_only": bool(m.read_only)}
        for m in spec.mounts
    ]
    config: Dict[str, Any] = {
        "schema": "nnharness.sandbox.daytona/v2",
        "backend": "daytona",
        "workspace_name": workspace_name,
        "image": spec.image,
        "workdir": spec.workdir,
        "mounts": mounts_meta,
        "command": list(spec.command),
        "resources": {
            "cpu": max(1, int(math.ceil(spec.cpus))),
            "memory_gb": mem_gb,
            "disk_gb": disk_gb,
            "gpu": gpu_count,
        },
        "network_block_all": not spec.network_enabled,
        "auto_stop_interval_min": max(1, int(math.ceil(spec.timeout_s / 60.0))),
        "env_vars": dict(spec.env),
        "labels": dict(spec.labels),
        "sdk_package": "daytona>=0.20.0",
    }
    cmd_joined = " ".join(shlex.quote(str(c)) for c in spec.command)
    config["command_shell"] = cmd_joined
    script_lines = [
        "#!/usr/bin/env python3",
        '"""Generated Daytona Sandbox runner (install via: uv pip install daytona)."""',
        "import json, sys",
        "from pathlib import Path",
        "from daytona import Daytona, CreateSandboxFromImageParams, Resources",
        "",
        "client = Daytona()",
        "params = CreateSandboxFromImageParams(",
        f"    image={spec.image!r},",
        f"    env_vars={dict(spec.env)!r},",
        f"    labels={dict(spec.labels)!r},",
        f"    network_block_all={not spec.network_enabled!r},",
        f"    auto_stop_interval={config['auto_stop_interval_min']!r},",
        "    resources=Resources(",
        f"        cpu={config['resources']['cpu']!r},",
        f"        memory={mem_gb!r},",
        f"        disk={disk_gb!r},",
        f"        gpu={gpu_count!r},",
        "    ),",
        ")",
        "sandbox = client.create(params)",
        "try:",
    ]
    for m in spec.mounts:
        script_lines += [
            f"    _src = Path({m.host_path!r}).expanduser().resolve()",
            "    if _src.is_file():",
            f"        sandbox.fs.upload_file(_src.read_bytes(), {m.container_path!r})",
            "    elif _src.is_dir():",
            "        for _f in sorted(p for p in _src.rglob('*') if p.is_file()):",
            f"            sandbox.fs.upload_file(_f.read_bytes(), {m.container_path.rstrip('/')!r} + '/' + _f.relative_to(_src).as_posix())",
        ]
    script_lines += [
        f"    res = sandbox.process.exec({cmd_joined!r}, cwd={spec.workdir!r}, timeout={int(math.ceil(spec.timeout_s))!r})",
        '    print(json.dumps({"backend": "daytona", "returncode": res.exit_code, "stdout": res.result}))',
        "    sys.exit(res.exit_code)",
        "finally:",
        "    client.delete(sandbox)",
        "",
    ]
    return {"ok": True, "backend": "daytona", "config": config, "python_script": "\n".join(script_lines)}


def generate_sandbox_blueprint(spec: SandboxSpec, *, docker_exe: Any = "docker") -> Dict[str, Any]:
    """Generate a validated runner blueprint for `docker`, `modal`, or `daytona`."""
    _require_valid(spec)
    if spec.backend == "docker":
        cmd = build_docker_command(spec, docker_exe=docker_exe)
        return {
            "ok": True,
            "backend": "docker",
            "config": {
                "schema": "nnharness.sandbox.docker/v1",
                "backend": "docker",
                "image": spec.image,
                "command": list(spec.command),
                "workdir": spec.workdir,
                "cpus": spec.cpus,
                "memory_mb": spec.memory_mb,
                "gpus": spec.gpus,
                "network_enabled": spec.network_enabled,
                "read_only_root": spec.read_only_root,
                "user": spec.user,
                "pids_limit": int(spec.pids_limit),
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges"],
                "timeout_s": spec.timeout_s,
            },
            "cmd": cmd,
        }
    if spec.backend == "modal":
        return generate_modal_blueprint(spec)
    if spec.backend == "daytona":
        return generate_daytona_blueprint(spec)
    raise ValueError(f"unsupported backend: {spec.backend!r}")


def run_sandbox(spec: SandboxSpec, *, execute: bool = False, docker_exe: Any = "docker") -> Dict[str, Any]:
    """Dispatch execution (live Docker if execute=True) or validated blueprint generation."""
    if spec.backend == "docker":
        return run_docker_sandbox(spec, docker_exe=docker_exe, dry_run=not execute)
    bp = generate_sandbox_blueprint(spec, docker_exe=docker_exe)
    bp["executed"] = False
    if execute:
        bp["note"] = (
            f"remote cloud backend {spec.backend!r} requires opt-in SDK ({bp['config']['sdk_package']}); "
            "run the generated python_script inside your isolated uv environment"
        )
    return bp


# --------------------------------------------------------------------------- CLI

def _spec_from_args(a: argparse.Namespace, backend: str) -> SandboxSpec:
    cmd = list(a.cmd or [])
    if cmd[:1] == ["--"]:
        cmd = cmd[1:]
    if not cmd:
        cmd = ["python3", "-c", "print('ok')"]
    env: Dict[str, str] = {}
    for kv in (a.env or []):
        if "=" in kv:
            k, v = kv.split("=", 1)
            env[k] = v
    mounts: List[SandboxMount] = []
    for raw in (a.mount or []):
        parts = raw.rsplit(":", 2)
        if len(parts) == 3 and parts[2] in ("ro", "rw"):
            mounts.append(SandboxMount(parts[0], parts[1], read_only=(parts[2] == "ro")))
        elif ":" in raw:
            h, c = raw.rsplit(":", 1)
            mounts.append(SandboxMount(h, c, read_only=True))
    return SandboxSpec(
        backend=backend,
        image=a.image,
        command=cmd,
        workdir=a.workdir,
        mounts=mounts,
        env=env,
        cpus=a.cpus,
        memory_mb=a.memory_mb,
        gpus=a.gpus,
        network_enabled=bool(a.network),
        read_only_root=not bool(getattr(a, "writable_root", False)),
        user=a.user,
        pids_limit=int(a.pids_limit),
        timeout_s=a.timeout,
    )


def _add_common_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--image", default="python:3.11-slim")
    p.add_argument("--workdir", default="/app")
    p.add_argument("--cpus", type=float, default=2.0)
    p.add_argument("--memory-mb", type=int, default=4096)
    p.add_argument("--gpus", default=None)
    p.add_argument("--network", action="store_true", help="Enable container network (default: air-gapped)")
    p.add_argument("--read-only-root", action="store_true", default=True, help="Mount rootfs read-only (default)")
    p.add_argument("--writable-root", action="store_true", help="Allow writable container rootfs")
    p.add_argument("--user", default="10001:10001", help="Container user:group (default: 10001:10001)")
    p.add_argument("--pids-limit", type=int, default=256, help="Container PIDs limit (default: 256)")
    p.add_argument("--timeout", type=float, default=600.0)
    p.add_argument("--env", action="append", help="KEY=VAL (repeatable)")
    p.add_argument("--mount", action="append", help="HOST:CONTAINER[:ro|rw] (repeatable)")
    p.add_argument("cmd", nargs=argparse.REMAINDER)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Harbor / nn-training pluggable sandbox runner & blueprint generator.")
    sub = ap.add_subparsers(dest="command")

    sub.add_parser("probe", help="Check local Docker availability and supported sandbox backends.")

    p_bp = sub.add_parser("blueprint", help="Generate validated sandbox config/script for docker, modal, or daytona.")
    p_bp.add_argument("--backend", choices=SUPPORTED_BACKENDS, default="docker")
    p_bp.add_argument("--out", help="Optional path to write JSON blueprint")
    _add_common_flags(p_bp)

    p_run = sub.add_parser("run", help="Run a command in a local Docker sandbox (air-gapped by default).")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--docker-exe", default="docker")
    _add_common_flags(p_run)

    a = ap.parse_args(argv)
    if not a.command:
        ap.print_help()
        return 2

    if a.command == "probe":
        avail, detail = docker_available()
        print(json.dumps({
            "ok": True,
            "supported_backends": list(SUPPORTED_BACKENDS),
            "docker_available": avail,
            "docker_detail": detail,
        }, indent=2))
        return 0

    try:
        if a.command == "blueprint":
            spec = _spec_from_args(a, a.backend)
            res = generate_sandbox_blueprint(spec)
            text = json.dumps(res, indent=2) + "\n"
            if a.out:
                Path(a.out).write_text(text, encoding="utf-8")
            print(text, end="")
            return 0
        if a.command == "run":
            spec = _spec_from_args(a, "docker")
            res = run_docker_sandbox(spec, docker_exe=a.docker_exe, dry_run=a.dry_run)
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 1
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, indent=2))
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
