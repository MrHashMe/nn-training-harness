"""Canonical pure-stdlib shared primitives for `nnharness` (Python 3.8+, zero external deps).

Consolidates common utilities previously duplicated across modules so security-sensitive
path normalization, symlink/reparse-point containment, glob matching, git invocation,
Windows-safe atomic writes, numeric validation, and fast guard config/run readers
behave identically everywhere.
"""
from __future__ import annotations

import calendar
import fnmatch
import functools
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

ACTIVE_RUN_STATES = ("starting", "running", "stalled")
_RUNS_READ_LIMIT = 2000

_DEFAULT_CONFIG_FAST: Dict[str, Any] = {
    "version": 1,
    "runs_dir": "runs",
    "journal": "experiments/JOURNAL.md",
    "metric": {"name": None, "direction": None, "select": "best"},
    "heartbeat_stale_seconds": 900,
    "min_free_disk_gb": 20,
    "kill_after_s": 120,
    "snapshot": {"mode": "copy", "max_file_mb": 50},
    "sealed_paths": [],
    "sealed_tokens": [],
    "frozen_paths": [],
    "region_locked_paths": [],
    "final_eval_commands": [],
    "splits": {},
    "harness_paths": [
        ".claude/hooks/**",
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".claude/nn-training.json",
        ".claude/skills/nn-training/**",
        ".claude/agents/**",
        ".mcp.json",
        "CLAUDE.md",
        "AGENTS.md",
        ".codex/**",
        ".cursor/**",
        ".agents/skills/nn-training/**",
        ".claude/state/remote-ledger.jsonl",
        ".claude/state/final-eval/**",
        ".claude/state/frozen-hashes.json",
        ".claude/state/sweeps.sqlite*",
        ".claude/state/team_sync/**",
        ".claude/state/pii_vault/**",
        ".claude/state/eval_quarantine.json",
        ".claude/nnharness_thin_pin.json",
        ".nnharness/cas/**",
        "experiments/prompts/*/v*.json",
    ],
    "python": None,
    "external_jobs": [],
    "optuna": {"storage": None, "studies": []},
    "limits": {"top_k": 5, "failures": 5, "active": 10, "recent": 5, "alerts": 12},
}

_STATE_ALIASES_FAST: Dict[str, str] = {
    "complete": "completed",
    "success": "completed",
    "succeeded": "completed",
    "done": "completed",
    "fail": "failed",
    "error": "failed",
    "crashed": "failed",
    "prune": "pruned",
    "deadline": "timeout",
    "timed_out": "timeout",
    "killed": "interrupted",
    "stopped": "interrupted",
    "cancelled": "interrupted",
    "canceled": "interrupted",
}


def is_finite_real(v: Any) -> bool:
    """Return True if `v` is a real finite int/float (strictly rejects bool, NaN, +/-Inf, non-numbers)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def is_finite_num(v: Any) -> bool:
    """Backwards-compatible alias for `is_finite_real()`."""
    return is_finite_real(v)


def iso_now(ts: Optional[float] = None) -> str:
    """Return local ISO-8601 timestamp with timezone offset."""
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() if ts is None else ts))


def sha256_file(path: Path) -> str:
    """Compute streaming SHA-256 hex digest of a file (1 MiB chunks)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def safe_json_loads(
    raw: Any,
    *,
    reject_duplicate_keys: bool = False,
    max_bytes: Optional[int] = None,
) -> Any:
    """Safely parse UTF-8 JSON bytes/str, catching UnicodeDecodeError/RecursionError as clean ValueError.

    When `reject_duplicate_keys=True`, raises `ValueError` on duplicate keys inside any JSON object.
    """
    if isinstance(raw, (bytes, bytearray)):
        if max_bytes is not None and len(raw) > int(max_bytes):
            raise ValueError(f"JSON payload exceeds {int(max_bytes)} bytes")
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Invalid UTF-8 JSON: {exc}") from exc
    elif isinstance(raw, str):
        if max_bytes is not None and len(raw.encode("utf-8")) > int(max_bytes):
            raise ValueError(f"JSON payload exceeds {int(max_bytes)} bytes")
        text = raw
    else:
        raise ValueError(f"Expected str or bytes for JSON parsing, got {type(raw).__name__}")

    def _no_dup_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"Duplicate JSON object key: {k!r}")
            out[k] = v
        return out

    try:
        if reject_duplicate_keys:
            return json.loads(text, object_pairs_hook=_no_dup_pairs)
        return json.loads(text)
    except ValueError:
        raise
    except (RecursionError, TypeError) as exc:
        raise ValueError(f"Malformed or excessively nested JSON: {exc}") from exc


def read_json(path: Path, *, default: Any = None, retries: int = 3) -> Any:
    """Read UTF-8 JSON from `path` with bounded Windows PermissionError retries; return `default` on missing/error."""
    p = Path(path)
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        try:
            raw = p.read_bytes()
            return safe_json_loads(raw)
        except FileNotFoundError:
            return default
        except PermissionError:
            if attempt + 1 >= attempts:
                return default
            time.sleep(0.02)
        except (OSError, ValueError):
            return default
    return default


def read_json_dict(path: Path) -> Optional[Dict[str, Any]]:
    """Read a UTF-8 JSON object from `path`, returning None on missing, corrupt, or non-dict."""
    obj = read_json(path, default=None)
    return obj if isinstance(obj, dict) else None


def atomic_write_json(
    path: Path,
    obj: Any,
    *,
    indent: int = 2,
    sort_keys: bool = True,
    tries: int = 20,
    sleep_s: float = 0.025,
) -> None:
    """Atomically write JSON to `path` via sibling temp + fsync + Windows-safe bounded `os.replace()` retry."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    replaced = False
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=indent, sort_keys=sort_keys)
            f.write("\n")
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        max_tries = max(1, int(tries))
        for attempt in range(max_tries):
            try:
                os.replace(tmp, target)
                replaced = True
                break
            except PermissionError:
                if attempt + 1 >= max_tries:
                    raise
                time.sleep(float(sleep_s))
    finally:
        if not replaced:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass


def is_reparse_or_symlink(path: Path) -> bool:
    """Return True if `path` is a POSIX symlink OR a Windows symlink/junction/reparse point (0x400)."""
    p = Path(path)
    try:
        if p.is_symlink():
            return True
    except OSError:
        pass
    try:
        st = os.lstat(p)
        if os.name == "nt":
            attrs = getattr(st, "st_file_attributes", None)
            if attrs is not None:
                return bool(int(attrs) & FILE_ATTRIBUTE_REPARSE_POINT)
    except OSError:
        return False
    if os.name == "nt":
        try:
            import ctypes

            attrs = ctypes.windll.kernel32.GetFileAttributesW(str(p))  # type: ignore[attr-defined]
            if attrs != 0xFFFFFFFF:
                return bool(int(attrs) & FILE_ATTRIBUTE_REPARSE_POINT)
        except Exception:  # noqa: BLE001
            pass
    return False


def safe_resolve_under(
    base: Path,
    target: Path,
    *,
    allow_missing: bool = False,
) -> Optional[Path]:
    """Resolve `target` strictly inside `base`, rejecting `..` escapes and any symlink/reparse point traversal."""
    raw_t = str(target)
    if not raw_t or "\x00" in raw_t:
        return None
    try:
        base_real = Path(base).resolve()
    except (OSError, RuntimeError, ValueError):
        return None

    t_path = Path(target)
    if t_path.is_absolute():
        cand = t_path
        # Check leaf and walk down if lexically under base_real
        if ".." in t_path.parts:
            try:
                lex_norm = Path(os.path.normpath(str(t_path)))
                lex_norm.relative_to(base_real)
            except ValueError:
                return None
        if is_reparse_or_symlink(cand):
            return None
        # Walk every component strictly below base_real (or base) if present
        for anchor_base in (base_real, Path(base)):
            try:
                rel_parts = cand.relative_to(anchor_base).parts
            except ValueError:
                continue
            cur = anchor_base
            for part in rel_parts:
                if part == "..":
                    return None
                cur = cur / part
                if is_reparse_or_symlink(cur):
                    return None
            break
    else:
        # Reject raw `..` traversal or symlinked intermediate segments before collapsing
        cur = base_real
        for part in t_path.parts:
            if part in ("", "."):
                continue
            if part == "..":
                return None
            cur = cur / part
            if is_reparse_or_symlink(cur):
                return None
        cand = cur

    try:
        resolved = cand.resolve(strict=not allow_missing)
    except (OSError, RuntimeError, ValueError):
        return None

    if is_reparse_or_symlink(resolved):
        return None

    try:
        resolved.relative_to(base_real)
    except ValueError:
        return None

    if not allow_missing and not resolved.exists():
        return None
    return resolved


def safe_copytree_no_links(
    src: Path,
    dst: Path,
    *,
    skip_links: bool = False,
) -> List[str]:
    """Recursively copy directory `src` to `dst` via a manual walker rejecting symlinks and Windows reparse points.

    When `skip_links=False` (default, fail-closed), raises `ValueError` on any symlink or reparse point.
    When `skip_links=True`, skips symlinks/reparse points and continues copying regular files/dirs.
    Returns list of copied relative POSIX paths.
    """
    src_p = Path(src)
    dst_p = Path(dst)
    if is_reparse_or_symlink(src_p):
        raise ValueError(f"Refusing symlink/reparse point source directory: {src_p}")
    if not src_p.is_dir():
        raise ValueError(f"Source is not a directory: {src_p}")
    if dst_p.exists() and is_reparse_or_symlink(dst_p):
        raise ValueError(f"Refusing symlink/reparse point destination directory: {dst_p}")

    src_real = src_p.resolve()
    dst_p.mkdir(parents=True, exist_ok=True)
    copied: List[str] = []

    def _walk(cur_src: Path, cur_dst: Path) -> None:
        cur_dst.mkdir(parents=True, exist_ok=True)
        with os.scandir(cur_src) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            ep = Path(entry.path)
            if is_reparse_or_symlink(ep):
                if skip_links:
                    continue
                raise ValueError(f"Refusing symlink/reparse point during copy: {ep}")
            # Belt-and-suspenders containment check
            try:
                ep_real = ep.resolve()
                ep_real.relative_to(src_real)
            except (OSError, RuntimeError, ValueError) as exc:
                if skip_links:
                    continue
                raise ValueError(f"Path escaped source root during copy: {ep}") from exc

            out_child = cur_dst / entry.name
            if entry.is_dir(follow_symlinks=False):
                _walk(ep, out_child)
            elif entry.is_file(follow_symlinks=False):
                shutil.copy2(ep, out_child, follow_symlinks=False)
                copied.append(ep_real.relative_to(src_real).as_posix())
            else:
                if not skip_links:
                    raise ValueError(f"Refusing special non-regular filesystem entry during copy: {ep}")

    _walk(src_p, dst_p)
    return copied


def load_config(root: Path) -> Dict[str, Any]:
    """Read `.claude/nn-training.json` without mutating disk; return `{}` if missing/invalid."""
    return read_json_dict(Path(root) / ".claude" / "nn-training.json") or {}


def _deep_merge_dict(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dict(out[k], v)
        else:
            out[k] = v
    return out


def _in_project_path(root: Path, pat: str) -> str:
    """Normalize a configured path pattern to project-relative POSIX form when inside `root`."""
    s = str(pat or "").strip().replace("\\", "/")
    if not s:
        return s
    head = re.split(r"[*?\[]", s, maxsplit=1)[0]
    p = Path(os.path.expanduser(head)) if head else Path(".")
    if p.is_absolute():
        try:
            rel_head = p.resolve().relative_to(root.resolve()).as_posix()
            tail = s[len(head):]
            return ("" if rel_head == "." else rel_head) + tail
        except (ValueError, OSError):
            return s
    return strip_rel_prefix(s)


def load_config_fast(root: Path) -> Dict[str, Any]:
    """Pure-stdlib config loader matching `expctl.load_config` (ZERO imports of `expctl.py`).

    Merges `.claude/nn-training.json` over defaults and records `_config_error` fail-closed
    if the file exists but is unreadable, corrupt JSON, or not a JSON object.
    """
    root_p = Path(root).resolve()
    cfg_path = root_p / ".claude" / "nn-training.json"
    if not cfg_path.exists():
        return _deep_merge_dict(_DEFAULT_CONFIG_FAST, {})

    raw: Any = None
    err: Optional[str] = None
    for attempt in range(3):
        try:
            raw = safe_json_loads(cfg_path.read_bytes())
            err = None
            break
        except FileNotFoundError:
            return _deep_merge_dict(_DEFAULT_CONFIG_FAST, {})
        except PermissionError as exc:
            err = f"{type(exc).__name__}: {exc}"
            if attempt < 2:
                time.sleep(0.02)
        except (OSError, ValueError) as exc:
            err = f"{type(exc).__name__}: {exc}"
            break

    if err is not None:
        cfg = _deep_merge_dict(_DEFAULT_CONFIG_FAST, {})
        cfg["_config_error"] = err
        return cfg
    if raw is not None and not isinstance(raw, dict):
        cfg = _deep_merge_dict(_DEFAULT_CONFIG_FAST, {})
        cfg["_config_error"] = "the file's JSON is no object: the settings stand between { and }"
        return cfg

    cfg = _deep_merge_dict(_DEFAULT_CONFIG_FAST, raw or {})
    for k in ("sealed_paths", "frozen_paths", "harness_paths", "region_locked_paths"):
        if isinstance(cfg.get(k), list):
            cfg[k] = [_in_project_path(root_p, p) if isinstance(p, str) else p for p in cfg[k]]
    return cfg


def _win_pid_alive_fast(pid: int) -> bool:
    try:
        import ctypes

        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    except Exception:  # noqa: BLE001
        return False


def _pid_alive_fast(pid: Any) -> bool:
    try:
        pid_i = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_i <= 0:
        return False
    if os.name == "nt":
        return _win_pid_alive_fast(pid_i)
    try:
        os.kill(pid_i, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    try:
        data = Path(f"/proc/{pid_i}/stat").read_text(encoding="utf-8", errors="replace")
        if data[data.rfind(")") + 2:].split()[0] == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True


def _proc_start_time_fast(pid: Any) -> Optional[float]:
    try:
        pid_i = int(pid)
    except (TypeError, ValueError):
        return None
    if pid_i <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            h = k32.OpenProcess(0x1000, False, pid_i)
            if not h:
                return None
            ft = [wintypes.FILETIME() for _ in range(4)]
            ok = k32.GetProcessTimes(h, *[ctypes.byref(x) for x in ft])
            k32.CloseHandle(h)
            if not ok:
                return None
            return ((ft[0].dwHighDateTime << 32) | ft[0].dwLowDateTime) / 1e7 - 11644473600.0
        except Exception:  # noqa: BLE001
            return None
    if sys.platform.startswith("linux"):
        try:
            data = Path(f"/proc/{pid_i}/stat").read_text(encoding="utf-8", errors="replace")
            ticks = int(data[data.rfind(")") + 2:].split()[19])
            btime: Optional[int] = None
            with open("/proc/stat", "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("btime "):
                        btime = int(line.split()[1])
                        break
            if btime is None:
                return None
            return btime + ticks / float(os.sysconf("SC_CLK_TCK"))
        except Exception:  # noqa: BLE001
            return None
    # macOS fallback via ps
    try:
        out = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid_i)],
            capture_output=True, text=True, timeout=3,
            env=dict(os.environ, LC_ALL="C", TZ="UTC"),
        ).stdout
        parts = out.split()
        if len(parts) >= 5:
            _, mon, day, hms, year = parts[:5]
            h, m, s = (int(x) for x in hms.split(":"))
            months = "JanFebMarAprMayJunJulAugSepOctNovDec"
            return float(calendar.timegm((int(year), months.index(mon) // 3 + 1, int(day), h, m, s)))
    except Exception:  # noqa: BLE001
        pass
    return None


def _same_process_fast(pid: Any, recorded_start: Any, recorded_ts: Any = None) -> bool:
    cur_start = _proc_start_time_fast(pid)
    if cur_start is None:
        return True
    if is_finite_real(recorded_start) and abs(cur_start - float(recorded_start)) > 5.0:
        return False
    if os.name == "nt" and is_finite_real(recorded_ts):
        if is_finite_real(recorded_start) and abs(cur_start - float(recorded_start)) <= 1.0:
            return True
        if cur_start > float(recorded_ts) + 1.0:
            return False
    return True


def scan_active_runs_fast(
    root: Path,
    cfg: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Fast pure-stdlib active-run scanner matching `expctl.scan()` active detection (ZERO `expctl.py` imports).

    Returns a list of dicts for runs in `ACTIVE_RUN_STATES` (`starting`, `running`, `stalled`) with
    `run_id`, `dir`, `name`, `pid`, `state`, `alive`, `cwd`, `cmd`, and `working_tree` fields.
    """
    root_p = Path(root).resolve()
    cfg_eff = cfg if isinstance(cfg, dict) else load_config_fast(root_p)
    runs_rel = str(cfg_eff.get("runs_dir") or "runs").strip("/")
    rdir = Path(runs_rel) if Path(runs_rel).is_absolute() else (root_p / runs_rel)
    if not rdir.is_dir():
        return []

    stale = float(cfg_eff.get("heartbeat_stale_seconds") or 900)
    now_t = time.time()

    try:
        entries = []
        with os.scandir(rdir) as it:
            for e in it:
                if e.name.startswith((".", "_")):
                    continue
                if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                    continue
                try:
                    mt = e.stat(follow_symlinks=False).st_mtime
                except OSError:
                    mt = 0.0
                entries.append((mt, Path(e.path)))
    except OSError:
        return []

    entries.sort(key=lambda item: item[0], reverse=True)
    active: List[Dict[str, Any]] = []

    for _, d in entries[:_RUNS_READ_LIMIT]:
        res = read_json_dict(d / "result.json")
        ex = read_json_dict(d / "exit.json")
        hb = read_json_dict(d / "heartbeat.json")
        shb = read_json_dict(d / "study_heartbeat.json")
        pidj = read_json_dict(d / "pid.json") or {}
        man = read_json_dict(d / "manifest.json") or {}

        hb_ts_raw = hb.get("ts") if isinstance(hb, dict) else None
        hb_ts: Optional[float] = float(hb_ts_raw) if (hb_ts_raw is not None and is_finite_real(hb_ts_raw)) else None
        hb_ok = hb_ts is not None
        hb_age = (now_t - hb_ts) if hb_ts is not None else None
        if isinstance(shb, dict):
            shb_ts_raw = shb.get("ts")
            if shb_ts_raw is not None and is_finite_real(shb_ts_raw):
                shb_age = now_t - float(shb_ts_raw)
                if hb_age is None or shb_age < hb_age:
                    hb_age = shb_age

        pid = pidj.get("pid") or man.get("pid")
        alive = bool(pid) and _pid_alive_fast(pid) and _same_process_fast(
            pid,
            pidj.get("proc_start") or man.get("proc_start"),
            pidj.get("recorded_ts"),
        )
        if (
            not alive
            and isinstance(hb, dict)
            and hb_ok
            and hb_age is not None
            and hb_age <= stale
            and hb.get("pid")
            and hb.get("pid") != pid
            and not man.get("remote")
            and "--unshare-pid" not in (man.get("cmd") or [])
            and _pid_alive_fast(hb["pid"])
            and _same_process_fast(hb["pid"], hb.get("proc_start"), hb.get("ts"))
        ):
            pid = hb["pid"]
            alive = True

        sup = pidj.get("supervisor_pid")
        ending = False
        if not alive and sup and _pid_alive_fast(sup):
            sup_at = pidj.get("supervisor_start") if is_finite_real(pidj.get("supervisor_start")) else pidj.get("started_at")
            ending = _same_process_fast(sup, sup_at, pidj.get("recorded_ts"))

        res_ended_raw = res.get("ended_ts") if isinstance(res, dict) else None
        resumed_live = (
            isinstance(res, dict)
            and alive
            and hb_ts is not None
            and res_ended_raw is not None
            and is_finite_real(res_ended_raw)
            and hb_ts > float(res_ended_raw) + 1.0
            and not ex
        )

        if isinstance(res, dict) and res.get("state") and not resumed_live:
            raw_st = str(res.get("state") or "").strip().lower()
            state = _STATE_ALIASES_FAST.get(raw_st, raw_st)
        elif isinstance(ex, dict):
            state = "completed" if ex.get("returncode") == 0 else "failed"
        elif pid:
            if alive or ending:
                created = man.get("created_ts") or pidj.get("started_at")
                if hb_age is None:
                    state = (
                        "starting"
                        if (created is not None and is_finite_real(created) and now_t - float(created) < stale)
                        else "stalled"
                    )
                else:
                    state = "running" if hb_age <= stale else "stalled"
            else:
                state = "lost"
        elif hb_ok and hb_age is not None:
            state = "running" if hb_age <= stale else "unknown"
        elif hb_age is not None:
            state = "running" if hb_age <= stale else "unknown"
        else:
            state = "unknown"

        if state not in ACTIVE_RUN_STATES:
            continue

        try:
            rel_dir = d.resolve().relative_to(root_p).as_posix()
        except ValueError:
            rel_dir = d.as_posix()

        snap_raw = man.get("snapshot")
        snap: Dict[str, Any] = snap_raw if isinstance(snap_raw, dict) else {}
        working_tree = snap.get("mode") == "none" or bool(man.get("working_tree"))
        active.append({
            "run_id": man.get("run_id") or d.name,
            "dir": rel_dir,
            "name": man.get("name"),
            "pid": pid,
            "state": state,
            "alive": alive,
            "cwd": man.get("cwd"),
            "cmd": man.get("cmd"),
            "working_tree": working_tree,
        })

    return active


def unescape_git_path(raw: str) -> str:
    """Decode Git C-style quoted paths (e.g. `"data/test/caf\\303\\251.csv"` -> `data/test/café.csv`)."""
    s = str(raw or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        out = bytearray()
        i = 0
        n = len(inner)
        esc_map = {
            "a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13,
            '"': 34, "\\": 92,
        }
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if nxt in "01234567" and i + 3 < n and all(c in "01234567" for c in inner[i + 1:i + 4]):
                    out.append(int(inner[i + 1:i + 4], 8) & 0xFF)
                    i += 4
                    continue
                if nxt in esc_map:
                    out.append(esc_map[nxt])
                    i += 2
                    continue
                out.extend(nxt.encode("utf-8"))
                i += 2
                continue
            out.extend(ch.encode("utf-8"))
            i += 1
        return out.decode("utf-8", errors="replace")
    return s


def strip_rel_prefix(path_str: str) -> str:
    """Normalize slashes and strip repeated leading `./` while preserving leading `/` and dotfile `.`."""
    s = str(path_str or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s


@functools.lru_cache(maxsize=512)
def _compile_glob_re(pat: str) -> Any:
    """Compile a POSIX glob pattern supporting `dir/**`, `**/tail`, and `dir/**/tail` accurately."""
    out: List[str] = ["^"]
    i = 0
    n = len(pat)
    while i < n:
        ch = pat[i]
        if pat.startswith("/**/", i):
            out.append("(?:/|/.+/)")
            i += 4
            continue
        if pat.startswith("**/", i):
            out.append("(?:.+/)?")
            i += 3
            continue
        if pat.startswith("/**", i) and i + 3 == n:
            out.append("(?:/.*)?")
            i += 3
            continue
        if pat.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if ch == "*":
            out.append("[^/]*")
            i += 1
            continue
        if ch == "?":
            out.append("[^/]")
            i += 1
            continue
        if ch == "[":
            j = i + 1
            if j < n and pat[j] in ("!", "^"):
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j < n:
                inner = pat[i + 1:j]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                inner = inner.replace("\\", "\\\\")
                out.append("[" + inner + "]")
                i = j + 1
                continue
        out.append(re.escape(ch))
        i += 1
    out.append("$")
    return re.compile("".join(out))


def match_glob(
    rel: str,
    pattern: str,
    *,
    case_insensitive: Optional[bool] = None,
) -> bool:
    """Match a POSIX path against a glob pattern with full `dir/**/tail` prefix preservation.

    Guarantees `src/**/*.py` NEVER matches `other/evil.py`.
    Uses case-insensitive matching on Windows and macOS by default.
    """
    rel_n = strip_rel_prefix(rel)
    pat_n = strip_rel_prefix(pattern)
    if not rel_n or not pat_n:
        return False
    if not pat_n.startswith("/"):
        rel_n = rel_n.lstrip("/")
    ci = (sys.platform in ("win32", "darwin")) if case_insensitive is None else bool(case_insensitive)
    rel_cmp = rel_n.lower() if ci else rel_n
    pat_cmp = pat_n.lower() if ci else pat_n

    lit = pat_cmp.rstrip("/")
    if lit and "*" not in lit and "?" not in lit and "[" not in lit:
        if rel_cmp == lit or rel_cmp.startswith(lit + "/"):
            return True

    if _compile_glob_re(pat_cmp).match(rel_cmp) is not None:
        return True
    if "**" not in pat_cmp and fnmatch.fnmatchcase(rel_cmp, pat_cmp):
        return True
    return False


def path_is_sealed(
    rel_path: str,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    sealed_paths: Optional[Sequence[str]] = None,
    case_insensitive: Optional[bool] = None,
) -> bool:
    """Return True if `rel_path` matches configured `sealed_paths` or any `.env*` secret file."""
    norm = strip_rel_prefix(unescape_git_path(rel_path)).lstrip("/")
    if not norm:
        return False
    parts = [p.lower() for p in norm.split("/") if p]
    for part in parts:
        if part == ".env" or part.startswith(".env.") or part.endswith(".env"):
            return True
    patterns = list(sealed_paths) if sealed_paths is not None else list((cfg or {}).get("sealed_paths") or [])
    for raw_pat in patterns:
        pat = strip_rel_prefix(str(raw_pat or ""))
        if not pat:
            continue
        if match_glob(norm, pat, case_insensitive=case_insensitive):
            return True
    return False


def safe_git_prefix() -> List[str]:
    """Return hardened git command prefix disabling fsmonitor, repo hooks, and ext:: transport."""
    return [
        "git",
        "-c", "core.fsmonitor=",
        "-c", "core.hooksPath=/dev/null",
        "-c", "protocol.ext.allow=never",
    ]


def safe_git(root: Path, *args: str, timeout: float = 15.0) -> Tuple[int, str, str]:
    """Run read-only git with hooks/fsmonitor/ext-protocol disabled, unquoted UTF-8 paths, and stable a/b prefixes."""
    try:
        p = subprocess.run(
            [
                *safe_git_prefix(),
                "-c", "core.quotepath=false",
                "-c", "diff.noprefix=false",
                "-c", "diff.mnemonicPrefix=false",
                "-C", str(root),
                *args,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return p.returncode, p.stdout or "", p.stderr or ""
    except (OSError, subprocess.SubprocessError) as e:
        return 1, "", str(e)
