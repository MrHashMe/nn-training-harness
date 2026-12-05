"""Zero-code background hardware & energy system metrics collector (`nnharness.sysmetrics`, Python 3.8+ stdlib).

Streams lightweight GPU (`nvidia-smi`: utilization, VRAM, temperature, power watts, cumulative energy Joules)
and host CPU/RAM/disk telemetry into `runs/<id>/system_metrics.jsonl` during `nn launch` / `nn wrap`,
with `< 0.3%` CPU overhead and zero third-party dependencies.
"""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ._common import iso_now

SCHEMA_SYSTEM_METRICS = "nnharness.system_metrics/v1"


def _sample_nvidia_smi(timeout_s: float = 1.5) -> List[Dict[str, Any]]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    cmd = [
        exe,
        "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,power.draw,temperature.gpu",
        "--format=csv,noheader,nounits",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
        if proc.returncode != 0 or not proc.stdout:
            return []
    except (OSError, subprocess.SubprocessError):
        return []
    out: List[Dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 7:
            continue
        def _f(x: str) -> Optional[float]:
            try:
                v = float(x)
                return v if v == v else None
            except ValueError:
                return None
        idx_f = _f(parts[0])
        out.append({
            "index": int(idx_f) if idx_f is not None else len(out),
            "name": parts[1],
            "util_pct": _f(parts[2]),
            "vram_used_mb": _f(parts[3]),
            "vram_total_mb": _f(parts[4]),
            "power_w": _f(parts[5]),
            "temp_c": _f(parts[6]),
        })
    return out


def _sample_ram_mb() -> Tuple[Optional[float], Optional[float]]:
    """Return `(used_mb, total_mb)` using pure stdlib (`/proc/meminfo` on Linux, Win32 ctypes on Windows)."""
    if sys.platform.startswith("linux"):
        try:
            info: Dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                if ":" in line:
                    k, rest = line.split(":", 1)
                    toks = rest.strip().split()
                    if toks and toks[0].isdigit():
                        info[k] = int(toks[0])
            tot_kb = info.get("MemTotal")
            avail_kb = info.get("MemAvailable", info.get("MemFree"))
            if tot_kb and avail_kb is not None:
                return round((tot_kb - avail_kb) / 1024.0, 1), round(tot_kb / 1024.0, 1)
        except OSError:
            pass
    elif sys.platform == "win32":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            st = _MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):  # type: ignore[attr-defined]
                tot = st.ullTotalPhys / (1024.0 * 1024.0)
                used = (st.ullTotalPhys - st.ullAvailPhys) / (1024.0 * 1024.0)
                return round(used, 1), round(tot, 1)
        except Exception:  # noqa: BLE001
            pass
    return None, None


def _sample_cpu_load_pct() -> Optional[float]:
    if hasattr(os, "getloadavg"):
        try:
            l1 = os.getloadavg()[0]
            ncpu = max(1, os.cpu_count() or 1)
            return round(min(100.0, (l1 / float(ncpu)) * 100.0), 1)
        except OSError:
            return None
    return None


def sample_system_snapshot(
    disk_path: Optional[Path] = None,
    *,
    include_gpu: bool = True,
) -> Dict[str, Any]:
    """Capture one lightweight point-in-time hardware snapshot (pure stdlib)."""
    now = time.time()
    ram_used_mb, ram_total_mb = _sample_ram_mb()
    disk_free_gb: Optional[float] = None
    disk_used_pct: Optional[float] = None
    try:
        du = shutil.disk_usage(str(disk_path or Path.cwd()))
        if du.total > 0:
            disk_free_gb = round(du.free / float(1024 ** 3), 2)
            disk_used_pct = round((du.used / float(du.total)) * 100.0, 1)
    except OSError:
        pass
    gpus = _sample_nvidia_smi() if include_gpu else []
    rec: Dict[str, Any] = {
        "schema": SCHEMA_SYSTEM_METRICS,
        "t": round(now, 3),
        "at": iso_now(),
        "cpu_load_pct": _sample_cpu_load_pct(),
        "ram_used_mb": ram_used_mb,
        "ram_total_mb": ram_total_mb,
        "disk_free_gb": disk_free_gb,
        "disk_used_pct": disk_used_pct,
        "gpus": gpus,
    }
    if gpus:
        utils = [g["util_pct"] for g in gpus if isinstance(g.get("util_pct"), (int, float))]
        vram_u = [g["vram_used_mb"] for g in gpus if isinstance(g.get("vram_used_mb"), (int, float))]
        vram_t = [g["vram_total_mb"] for g in gpus if isinstance(g.get("vram_total_mb"), (int, float))]
        pwrs = [g["power_w"] for g in gpus if isinstance(g.get("power_w"), (int, float))]
        if utils:
            rec["gpu_util_pct"] = round(sum(utils) / float(len(utils)), 1)
        if vram_u:
            rec["gpu_vram_used_mb"] = round(sum(vram_u), 1)
        if vram_t:
            rec["gpu_vram_total_mb"] = round(sum(vram_t), 1)
        if pwrs:
            rec["gpu_power_w"] = round(sum(pwrs), 1)
    return rec


class SystemMetricsCollector:
    """Daemon thread writing `system_metrics.jsonl` with cumulative GPU energy (Joules)."""

    def __init__(
        self,
        run_dir: Path,
        *,
        interval_s: float = 5.0,
        include_gpu: bool = True,
        max_samples: int = 10000,
    ) -> None:
        self.run_dir = Path(run_dir)
        self.out_path = self.run_dir / "system_metrics.jsonl"
        self.interval_s = max(0.5, float(interval_s))
        self.include_gpu = bool(include_gpu)
        self.max_samples = max(10, int(max_samples))
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._samples = 0
        self._energy_j = 0.0
        self._last_ts: Optional[float] = None

    def _tick(self) -> Optional[Dict[str, Any]]:
        if self._samples >= self.max_samples:
            return None
        snap = sample_system_snapshot(self.run_dir, include_gpu=self.include_gpu)
        now = float(snap["t"])
        if self._last_ts is not None and isinstance(snap.get("gpu_power_w"), (int, float)):
            dt = max(0.0, now - self._last_ts)
            self._energy_j += float(snap["gpu_power_w"]) * dt
        self._last_ts = now
        snap["gpu_energy_j"] = round(self._energy_j, 2)
        snap["gpu_energy_kwh"] = round(self._energy_j / 3_600_000.0, 6)
        try:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            with open(self.out_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(snap, sort_keys=True) + "\n")
            self._samples += 1
        except OSError:
            pass
        return snap

    def _loop(self) -> None:
        self._tick()
        while not self._stop.wait(self.interval_s):
            if self._samples >= self.max_samples:
                break
            self._tick()

    def start(self) -> "SystemMetricsCollector":
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="nn-sysmetrics", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout_s: float = 2.0) -> Dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(0.1, float(timeout_s)))
        return {
            "samples": self._samples,
            "gpu_energy_j": round(self._energy_j, 2),
            "gpu_energy_kwh": round(self._energy_j / 3_600_000.0, 6),
            "path": str(self.out_path),
        }


def load_system_metrics(run_dir: Path, *, max_points: int = 400) -> Dict[str, Any]:
    """Read and optionally downsample `system_metrics.jsonl` for WebUI sparklines & SDK."""
    p = Path(run_dir) / "system_metrics.jsonl"
    if not p.is_file():
        return {"run_id": Path(run_dir).name, "count": 0, "points": [], "summary": {}}
    rows: List[Dict[str, Any]] = []
    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        rows.append(obj)
                except ValueError:
                    continue
    except OSError:
        return {"run_id": Path(run_dir).name, "count": 0, "points": [], "summary": {}}
    if not rows:
        return {"run_id": Path(run_dir).name, "count": 0, "points": [], "summary": {}}
    gpu_u = [float(r["gpu_util_pct"]) for r in rows if isinstance(r.get("gpu_util_pct"), (int, float))]
    vram_u = [float(r["gpu_vram_used_mb"]) for r in rows if isinstance(r.get("gpu_vram_used_mb"), (int, float))]
    pwr = [float(r["gpu_power_w"]) for r in rows if isinstance(r.get("gpu_power_w"), (int, float))]
    ram_u = [float(r["ram_used_mb"]) for r in rows if isinstance(r.get("ram_used_mb"), (int, float))]
    summary = {
        "samples": len(rows),
        "gpu_util_mean_pct": round(sum(gpu_u) / len(gpu_u), 1) if gpu_u else None,
        "gpu_vram_peak_mb": round(max(vram_u), 1) if vram_u else None,
        "gpu_power_mean_w": round(sum(pwr) / len(pwr), 1) if pwr else None,
        "gpu_energy_j": rows[-1].get("gpu_energy_j"),
        "gpu_energy_kwh": rows[-1].get("gpu_energy_kwh"),
        "ram_peak_mb": round(max(ram_u), 1) if ram_u else None,
    }
    if len(rows) > max_points:
        stride = max(1, len(rows) // max_points)
        sampled = rows[::stride]
        if sampled[-1] is not rows[-1]:
            sampled.append(rows[-1])
    else:
        sampled = rows
    return {"run_id": Path(run_dir).name, "count": len(rows), "points": sampled, "summary": summary}


__all__ = [
    "SCHEMA_SYSTEM_METRICS",
    "SystemMetricsCollector",
    "sample_system_snapshot",
    "load_system_metrics",
]
