"""Zero-code background hardware & energy system metrics collector (`nnharness.sysmetrics`, Python 3.8+ stdlib).

Streams lightweight GPU (`nvidia-smi` filtered strictly by `CUDA_VISIBLE_DEVICES` indices/UUIDs, plus
AMD ROCm `amd-smi`/`rocm-smi` fallback) and host CPU/RAM/disk telemetry (Linux `/proc/meminfo`, macOS
`vm_stat`/`sysctl`, Windows `GlobalMemoryStatusEx` & `GetSystemTimes`) into `runs/<id>/system_metrics.jsonl`
during `nn launch` / `nn wrap`.

Uses `time.monotonic()` for NTP/DST-immune energy integration and adaptive thinning/decimation so multi-day
training runs never hit a hard sample cap.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ._common import is_reparse_or_symlink, iso_now

SCHEMA_SYSTEM_METRICS = "nnharness.system_metrics/v1"
_DEFAULT_MAX_LOAD_BYTES = 16 * 1024 * 1024  # 16 MiB read cap in load_system_metrics()

_WIN_CPU_LOCK = threading.Lock()
_WIN_PREV_CPU_TIMES: Optional[Tuple[int, int, int]] = None


def _parse_visible_gpu_filter(env_val: Optional[str]) -> Optional[Tuple[Set[int], Set[str]]]:
    """Parse `CUDA_VISIBLE_DEVICES` / `ROCR_VISIBLE_DEVICES` into `(allowed_indices, allowed_uuids)`.

    Returns `None` when unset (all GPUs visible), or `(set(), set())` when explicitly empty / `-1` / `NoDevFiles`.
    """
    if env_val is None:
        return None
    s = env_val.strip()
    if not s or s == "-1" or s.lower() == "nodevfiles":
        return set(), set()
    indices: Set[int] = set()
    uuids: Set[str] = set()
    for raw_tok in s.split(","):
        tok = raw_tok.strip()
        if not tok:
            continue
        if tok.isdigit():
            indices.add(int(tok))
        elif tok == "-1":
            return set(), set()
        else:
            uuids.add(tok.lower())
    return indices, uuids


def _gpu_matches_filter(
    idx: int,
    uuid: Optional[str],
    vis_filter: Optional[Tuple[Set[int], Set[str]]],
) -> bool:
    if vis_filter is None:
        return True
    allowed_indices, allowed_uuids = vis_filter
    if idx in allowed_indices:
        return True
    if uuid:
        ul = uuid.strip().lower()
        if ul in allowed_uuids:
            return True
        if any(ul.startswith(pref) or pref.startswith(ul) for pref in allowed_uuids if len(pref) >= 8):
            return True
    return False


def _parse_float_opt(x: Any) -> Optional[float]:
    if isinstance(x, dict):
        x = x.get("value")
    if isinstance(x, bool) or x is None:
        return None
    try:
        v = float(str(x).strip().split()[0])
        return v if v == v and abs(v) != float("inf") else None
    except (ValueError, IndexError):
        return None


def _sample_nvidia_smi(timeout_s: float = 1.5) -> List[Dict[str, Any]]:
    vis_filter = _parse_visible_gpu_filter(os.environ.get("CUDA_VISIBLE_DEVICES"))
    if vis_filter is not None and not vis_filter[0] and not vis_filter[1]:
        return []
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    cmd = [
        exe,
        "--query-gpu=index,uuid,name,utilization.gpu,memory.used,memory.total,power.draw,temperature.gpu",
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
        if len(parts) < 8:
            continue
        idx_f = _parse_float_opt(parts[0])
        gpu_idx = int(idx_f) if idx_f is not None else len(out)
        gpu_uuid = parts[1]
        if not _gpu_matches_filter(gpu_idx, gpu_uuid, vis_filter):
            continue
        out.append({
            "index": gpu_idx,
            "uuid": gpu_uuid,
            "name": parts[2],
            "vendor": "nvidia",
            "util_pct": _parse_float_opt(parts[3]),
            "vram_used_mb": _parse_float_opt(parts[4]),
            "vram_total_mb": _parse_float_opt(parts[5]),
            "power_w": _parse_float_opt(parts[6]),
            "temp_c": _parse_float_opt(parts[7]),
        })
    return out


def _sample_amd_smi(timeout_s: float = 1.5) -> List[Dict[str, Any]]:
    """AMD ROCm fallback via `amd-smi metric --json` or `rocm-smi --json`."""
    vis_env = os.environ.get("ROCR_VISIBLE_DEVICES")
    if vis_env is None:
        vis_env = os.environ.get("HIP_VISIBLE_DEVICES")
    vis_filter = _parse_visible_gpu_filter(vis_env)
    if vis_filter is not None and not vis_filter[0] and not vis_filter[1]:
        return []

    amd_exe = shutil.which("amd-smi")
    if amd_exe:
        try:
            proc = subprocess.run([amd_exe, "metric", "--json"], capture_output=True, text=True, timeout=timeout_s, check=False)
            if proc.returncode == 0 and proc.stdout:
                raw = json.loads(proc.stdout)
                items = raw.get("gpu_data") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
                out: List[Dict[str, Any]] = []
                for pos, it in enumerate(items or []):
                    if not isinstance(it, dict):
                        continue
                    g_idx = int(it.get("gpu", pos)) if str(it.get("gpu", pos)).isdigit() else pos
                    g_uuid = str(it.get("uuid") or "") or None
                    if not _gpu_matches_filter(g_idx, g_uuid, vis_filter):
                        continue
                    raw_usage = it.get("usage")
                    usage: Dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
                    raw_mem = it.get("mem_usage")
                    mem: Dict[str, Any] = raw_mem if isinstance(raw_mem, dict) else {}
                    raw_pwr = it.get("power")
                    pwr: Dict[str, Any] = raw_pwr if isinstance(raw_pwr, dict) else {}
                    raw_tmp = it.get("temperature")
                    tmp: Dict[str, Any] = raw_tmp if isinstance(raw_tmp, dict) else {}
                    out.append({
                        "index": g_idx,
                        "uuid": g_uuid,
                        "name": str(it.get("name") or it.get("asic_name") or "AMD GPU"),
                        "vendor": "amd",
                        "util_pct": _parse_float_opt(usage.get("gfx_activity")),
                        "vram_used_mb": _parse_float_opt(mem.get("used_vram") or mem.get("total_vram_used")),
                        "vram_total_mb": _parse_float_opt(mem.get("total_vram")),
                        "power_w": _parse_float_opt(pwr.get("average_socket_power") or pwr.get("current_socket_power")),
                        "temp_c": _parse_float_opt(tmp.get("edge") or tmp.get("hotspot") or tmp.get("junction")),
                    })
                if out:
                    return out
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    rocm_exe = shutil.which("rocm-smi")
    if rocm_exe:
        try:
            proc = subprocess.run(
                [rocm_exe, "--showuse", "--showmeminfo", "vram", "--showpower", "--showtemp", "--json"],
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                raw = json.loads(proc.stdout)
                if isinstance(raw, dict):
                    out_r: List[Dict[str, Any]] = []
                    for pos, (card_k, card_v) in enumerate(sorted(raw.items())):
                        if not isinstance(card_v, dict):
                            continue
                        m_idx = re.search(r"(\d+)$", str(card_k))
                        g_idx = int(m_idx.group(1)) if m_idx else pos
                        if not _gpu_matches_filter(g_idx, None, vis_filter):
                            continue
                        vram_used_b = _parse_float_opt(card_v.get("VRAM Total Used Memory (B)"))
                        vram_tot_b = _parse_float_opt(card_v.get("VRAM Total Memory (B)"))
                        out_r.append({
                            "index": g_idx,
                            "uuid": None,
                            "name": str(card_v.get("Card series") or card_v.get("Card model") or "AMD GPU"),
                            "vendor": "amd",
                            "util_pct": _parse_float_opt(card_v.get("GPU use (%)")),
                            "vram_used_mb": round(vram_used_b / (1024.0 * 1024.0), 1) if vram_used_b is not None else None,
                            "vram_total_mb": round(vram_tot_b / (1024.0 * 1024.0), 1) if vram_tot_b is not None else None,
                            "power_w": _parse_float_opt(
                                card_v.get("Average Graphics Package Power (W)")
                                or card_v.get("Current Socket Graphics Package Power (W)")
                            ),
                            "temp_c": _parse_float_opt(
                                card_v.get("Temperature (Sensor edge) (C)")
                                or card_v.get("Temperature (Sensor junction) (C)")
                            ),
                        })
                    return out_r
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return []


def _sample_gpus(timeout_s: float = 1.5) -> List[Dict[str, Any]]:
    gpus = _sample_nvidia_smi(timeout_s=timeout_s)
    if gpus:
        return gpus
    return _sample_amd_smi(timeout_s=timeout_s)


def _sample_ram_mb() -> Tuple[Optional[float], Optional[float]]:
    """Return `(used_mb, total_mb)` using pure stdlib (Linux `/proc/meminfo`, macOS `sysctl`/`vm_stat`, Windows ctypes)."""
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
    elif sys.platform == "darwin":
        try:
            tot_p = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=1.5, check=False)
            vm_p = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=1.5, check=False)
            tot_b = int(tot_p.stdout.strip()) if (tot_p.returncode == 0 and tot_p.stdout.strip().isdigit()) else 0
            if tot_b > 0 and vm_p.returncode == 0 and vm_p.stdout:
                page_size = 4096
                m_ps = re.search(r"page size of (\d+) bytes", vm_p.stdout)
                if m_ps:
                    page_size = int(m_ps.group(1))
                pages: Dict[str, int] = {}
                for line in vm_p.stdout.splitlines():
                    if ":" in line:
                        k, rest = line.split(":", 1)
                        val_s = rest.strip().rstrip(".")
                        if val_s.isdigit():
                            pages[k.strip().lower()] = int(val_s)
                used_pages = (
                    pages.get("pages active", 0)
                    + pages.get("pages wired down", 0)
                    + pages.get("pages occupied by compressor", 0)
                )
                used_mb = (used_pages * page_size) / (1024.0 * 1024.0)
                tot_mb = tot_b / (1024.0 * 1024.0)
                return round(min(tot_mb, used_mb), 1), round(tot_mb, 1)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    elif sys.platform == "win32":
        windll = getattr(ctypes, "windll", None)
        if windll is not None:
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
                if windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                    tot = st.ullTotalPhys / (1024.0 * 1024.0)
                    used = (st.ullTotalPhys - st.ullAvailPhys) / (1024.0 * 1024.0)
                    return round(used, 1), round(tot, 1)
            except Exception:  # noqa: BLE001
                pass
    return None, None


def _sample_cpu_load_pct() -> Optional[float]:
    global _WIN_PREV_CPU_TIMES
    if hasattr(os, "getloadavg"):
        try:
            l1 = os.getloadavg()[0]
            ncpu = max(1, os.cpu_count() or 1)
            return round(min(100.0, (l1 / float(ncpu)) * 100.0), 1)
        except OSError:
            return None
    if sys.platform == "win32":
        windll = getattr(ctypes, "windll", None)
        if windll is not None:
            try:
                class _FILETIME(ctypes.Structure):
                    _fields_ = [
                        ("dwLowDateTime", ctypes.c_uint32),
                        ("dwHighDateTime", ctypes.c_uint32),
                    ]
                idle_ft = _FILETIME()
                kern_ft = _FILETIME()
                user_ft = _FILETIME()
                if windll.kernel32.GetSystemTimes(ctypes.byref(idle_ft), ctypes.byref(kern_ft), ctypes.byref(user_ft)):
                    idle = (int(idle_ft.dwHighDateTime) << 32) | int(idle_ft.dwLowDateTime)
                    kern = (int(kern_ft.dwHighDateTime) << 32) | int(kern_ft.dwLowDateTime)
                    user = (int(user_ft.dwHighDateTime) << 32) | int(user_ft.dwLowDateTime)
                    with _WIN_CPU_LOCK:
                        prev = _WIN_PREV_CPU_TIMES
                        _WIN_PREV_CPU_TIMES = (idle, kern, user)
                    if prev is not None:
                        d_idle = max(0, idle - prev[0])
                        d_tot = max(0, (kern - prev[1]) + (user - prev[2]))
                        if d_tot > 0:
                            busy = max(0, d_tot - d_idle)
                            return round(min(100.0, (busy / float(d_tot)) * 100.0), 1)
                    tot_cum = kern + user
                    if tot_cum > 0:
                        busy_cum = max(0, tot_cum - idle)
                        return round(min(100.0, (busy_cum / float(tot_cum)) * 100.0), 1)
            except Exception:  # noqa: BLE001
                return None
    return None


def sample_system_snapshot(
    disk_path: Optional[Path] = None,
    *,
    include_gpu: bool = True,
) -> Dict[str, Any]:
    """Capture one lightweight point-in-time hardware snapshot (pure stdlib, visible-GPU scoped)."""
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
    gpus = _sample_gpus() if include_gpu else []
    rec: Dict[str, Any] = {
        "schema": SCHEMA_SYSTEM_METRICS,
        "t": round(now, 3),
        "at": iso_now(),
        "cpu_load_pct": _sample_cpu_load_pct(),
        "ram_used_mb": ram_used_mb,
        "ram_total_mb": ram_total_mb,
        "disk_free_gb": disk_free_gb,
        "disk_used_pct": disk_used_pct,
        "visible_gpu_count": len(gpus),
        "gpus": gpus,
    }
    cuda_vis = os.environ.get("CUDA_VISIBLE_DEVICES")
    if cuda_vis is not None:
        rec["cuda_visible_devices"] = cuda_vis
    if gpus:
        utils = [float(g["util_pct"]) for g in gpus if isinstance(g.get("util_pct"), (int, float))]
        vram_u = [float(g["vram_used_mb"]) for g in gpus if isinstance(g.get("vram_used_mb"), (int, float))]
        vram_t = [float(g["vram_total_mb"]) for g in gpus if isinstance(g.get("vram_total_mb"), (int, float))]
        pwrs = [float(g["power_w"]) for g in gpus if isinstance(g.get("power_w"), (int, float))]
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
    """Daemon thread writing `system_metrics.jsonl` with monotonic GPU energy integration & adaptive thinning."""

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
        self._effective_interval_s = self.interval_s
        self.include_gpu = bool(include_gpu)
        self.max_samples = max(10, int(max_samples))
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._samples = 0
        self._written_samples = 0
        self._thinning_factor = 1
        self._energy_j = 0.0
        self._last_mono: Optional[float] = None

    def _compact_thin_file(self) -> None:
        """Halve persisted rows (preserving first & last) and double interval so 7-day runs never stop recording."""
        if not self.out_path.is_file() or is_reparse_or_symlink(self.out_path):
            return
        try:
            lines = [ln for ln in self.out_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            if len(lines) <= 2:
                return
            thinned = lines[::2]
            if thinned[-1] != lines[-1]:
                thinned.append(lines[-1])
            fd, tmp_name = tempfile.mkstemp(prefix=".sysmetrics_", suffix=".tmp", dir=str(self.run_dir))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    for ln in thinned:
                        fh.write(ln + "\n")
                os.replace(tmp_name, str(self.out_path))
                self._written_samples = len(thinned)
                self._thinning_factor *= 2
                self._effective_interval_s = min(300.0, self._effective_interval_s * 2.0)
            except OSError:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        except OSError:
            pass

    def _tick(self) -> Optional[Dict[str, Any]]:
        if self._written_samples >= self.max_samples:
            self._compact_thin_file()
        snap = sample_system_snapshot(self.run_dir, include_gpu=self.include_gpu)
        mono_now = time.monotonic()
        if self._last_mono is not None and isinstance(snap.get("gpu_power_w"), (int, float)):
            # Monotonic dt is completely immune to NTP/DST wall-clock adjustments!
            dt = max(0.0, mono_now - self._last_mono)
            self._energy_j += float(snap["gpu_power_w"]) * dt
        self._last_mono = mono_now
        snap["gpu_energy_j"] = round(self._energy_j, 2)
        snap["gpu_energy_kwh"] = round(self._energy_j / 3_600_000.0, 6)
        snap["thinning_factor"] = self._thinning_factor
        try:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            with open(self.out_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(snap, sort_keys=True) + "\n")
            self._samples += 1
            self._written_samples += 1
        except OSError:
            pass
        return snap

    def _loop(self) -> None:
        self._tick()
        while not self._stop.wait(self._effective_interval_s):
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
            "written_samples": self._written_samples,
            "thinning_factor": self._thinning_factor,
            "effective_interval_s": round(self._effective_interval_s, 3),
            "gpu_energy_j": round(self._energy_j, 2),
            "gpu_energy_kwh": round(self._energy_j / 3_600_000.0, 6),
            "path": str(self.out_path),
        }


def load_system_metrics(
    run_dir: Path,
    *,
    max_points: int = 400,
    max_bytes: int = _DEFAULT_MAX_LOAD_BYTES,
) -> Dict[str, Any]:
    """Read and optionally downsample `system_metrics.jsonl` safely (symlink-checked & byte-capped)."""
    rdir = Path(run_dir)
    p = rdir / "system_metrics.jsonl"
    if is_reparse_or_symlink(rdir) or is_reparse_or_symlink(p) or not p.is_file():
        return {"run_id": rdir.name, "count": 0, "points": [], "summary": {}}
    rows: List[Dict[str, Any]] = []
    cap = max(4096, int(max_bytes))
    try:
        file_size = p.stat().st_size
        with open(p, "rb") as fh:
            if file_size > cap:
                fh.seek(file_size - cap)
                raw_bytes = fh.read(cap)
                # Drop potentially truncated leading partial line
                nl_pos = raw_bytes.find(b"\n")
                if nl_pos >= 0:
                    raw_bytes = raw_bytes[nl_pos + 1:]
            else:
                raw_bytes = fh.read(cap)
        for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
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
        return {"run_id": rdir.name, "count": 0, "points": [], "summary": {}}
    if not rows:
        return {"run_id": rdir.name, "count": 0, "points": [], "summary": {}}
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
    return {"run_id": rdir.name, "count": len(rows), "points": sampled, "summary": summary}


__all__ = [
    "SCHEMA_SYSTEM_METRICS",
    "SystemMetricsCollector",
    "sample_system_snapshot",
    "load_system_metrics",
]
