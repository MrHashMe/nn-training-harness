"""runlog - tiny run logger for the nn-training harness (stdlib only; torch optional).

Copy this single file into the project (for example tools/runlog.py) and import it
from the training entry point. It writes the run-directory contract that
`expctl status`, the SessionStart hook and the status line read:

    heartbeat.json  liveness, step/epoch, latest metrics, best + last checkpoint
    metrics.jsonl   append-only metric events (one JSON object per line)
    env.json        interpreter / framework / device facts
    config.json     the resolved configuration you pass in
    result.json     final state: completed | failed | pruned | timeout | interrupted | incomplete

Plain PyTorch loop:

    from runlog import RunLog
    with RunLog(config=cfg, seed=cfg["seed"], total_steps=total, metric="val/acc", direction="maximize") as rl:
        for step in range(start_step, total):
            loss = train_step()                       # log Python floats; .item() every step forces a GPU sync
            if step % 50 == 0:
                rl.log(step, epoch=epoch, **{"train/loss": loss, "lr": lr})
            if step % eval_every == 0:
                acc = evaluate()
                rl.log(step, epoch=epoch, **{"val/acc": acc})
                save_checkpoint(rl.path("ckpt", "last.pt")); rl.checkpoint(rl.path("ckpt", "last.pt"), step=step)
                if acc > best:
                    best = acc; save_checkpoint(rl.path("ckpt", "best.pt"))
                    rl.checkpoint(rl.path("ckpt", "best.pt"), step=step, value=acc, is_best=True)
            if rl.should_stop():                      # `expctl stop` or EXP_DEADLINE reached
                save_checkpoint(rl.path("ckpt", "last.pt")); rl.checkpoint(rl.path("ckpt", "last.pt"), step=step)
                break
    # Leaving the block -> "completed"; "interrupted"/"timeout" if the loop stopped because should_stop()
    # returned True; "failed" (with the exception) if one escaped; "pruned" for optuna.TrialPruned.

Optuna objective (one sibling run directory per trial, visible to `expctl status`):

    def objective(trial):
        with RunLog.for_trial(trial, metric="val/acc", direction="maximize", config=params) as rl:
            ...                                       # report() / should_prune() as usual
            return rl.best["value"]                   # the score of the checkpoint you selected

When launched by `expctl launch`, the run directory comes from $EXP_RUN_DIR and the deadline from
$EXP_DEADLINE. Otherwise a new directory is created under <project>/<runs_dir>/.
Adapters (verify in your environment): hf_callback(rl) for transformers.Trainer,
lightning_callback(rl) for Lightning.
"""
from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import math
import os
import platform
import shutil
import signal
import socket
import sys
import threading
import time
from pathlib import Path

__all__ = ["RunLog", "hf_callback", "lightning_callback", "preflight_check", "stateful_resume_check"]
_RESULT_STATES = ("completed", "failed", "pruned", "timeout", "interrupted", "incomplete")
_RESERVED = ("t", "step", "epoch")

# Process-wide state shared by all RunLog instances (one SIGTERM handler, one excepthook, one atexit).
_STOP = {"signal": None, "installed": False, "terms": 0}
_HOOKS = {"installed": False, "uncaught": None}
_LIVE = set()
_STRAY = set()  # temporary files of writes that gave up: removed at once, or with a later write


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts))


def _write_json(path, obj, default=str, tries=1):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=1, default=str)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        for attempt in range(tries):
            try:
                return os.replace(tmp, path)
            except PermissionError:  # Windows: a status poll or a virus scan holds the file for a moment
                if attempt == tries - 1:
                    raise
                time.sleep(0.05)
    except BaseException:
        # the rename was refused to the end, or the write itself failed (a full disk): else every such heartbeat
        # left its temporary file in the run directory
        _STRAY.add(tmp)
        raise
    finally:
        for old in list(_STRAY):
            try:
                os.unlink(old)
            except FileNotFoundError:
                pass
            except OSError:
                continue  # whoever kept the rename from happening still holds it: the next write tries again
            _STRAY.discard(old)


def _to_float(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    item = getattr(v, "item", None)
    if callable(item):
        try:
            return float(item())
        except Exception:  # noqa: BLE001
            return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _jsonable(obj, depth=0):
    if depth > 8:
        return str(obj)
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, dict):
        return {str(k): _jsonable(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_jsonable(v, depth + 1) for v in obj]
    for attr in ("to_dict", "_asdict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            try:
                return _jsonable(fn(), depth + 1)
            except Exception:  # noqa: BLE001
                pass
    if hasattr(obj, "__dataclass_fields__"):
        return {k: _jsonable(getattr(obj, k), depth + 1) for k in obj.__dataclass_fields__}
    if hasattr(obj, "__dict__") and not isinstance(obj, type):
        return {k: _jsonable(v, depth + 1) for k, v in vars(obj).items() if not k.startswith("_")}
    return str(obj)


def _proc_start_time(pid):
    try:
        import psutil  # type: ignore

        return psutil.Process(pid).create_time()
    except Exception:  # noqa: BLE001
        pass
    try:
        if os.name == "nt":  # as expctl reads it without psutil: the creation time the system records
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return None
            t = [wintypes.FILETIME() for _ in range(4)]
            ok = k32.GetProcessTimes(h, *[ctypes.byref(x) for x in t])
            k32.CloseHandle(h)
            return ((t[0].dwHighDateTime << 32) | t[0].dwLowDateTime) / 1e7 - 11644473600 if ok else None  # 100 ns from 1601
        if not sys.platform.startswith("linux"):  # macOS has no /proc: ask ps, as expctl._ps_start does
            import calendar
            import subprocess

            out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True, timeout=10,
                                 env=dict(os.environ, LC_ALL="C", TZ="UTC")).stdout
            _, mon, day, hms, year = out.split()  # Sat Nov 14 10:23:45 2026
            h, m, s = (int(x) for x in hms.split(":"))
            return float(calendar.timegm((int(year), "JanFebMarAprMayJunJulAugSepOctNovDec".index(mon) // 3 + 1, int(day), h, m, s)))
        with open(f"/proc/{pid}/stat", "r") as f:
            data = f.read()
        ticks = int(data[data.rfind(")") + 2:].split()[19])
        with open("/proc/stat", "r") as f:
            btime = next(int(ln.split()[1]) for ln in f if ln.startswith("btime"))
        return btime + ticks / os.sysconf("SC_CLK_TCK")
    except Exception:  # noqa: BLE001
        return None


def _proc_key(pid):
    """As expctl.proc_key: on Linux the boot's id and the start in ticks since that boot, which stay when the system
    clock is set; the start time above moves with it there. None elsewhere."""
    try:
        with open(f"/proc/{pid}/stat", "r") as f:
            data = f.read()
        with open("/proc/sys/kernel/random/boot_id", "r") as f:
            return f.read().strip() + ":" + data[data.rfind(")") + 2:].split()[19]
    except Exception:  # noqa: BLE001
        return None


_SELF = {}


def _self_ident():
    """This process's number with its start time and key, read once per process (again in a forked child). Every
    heartbeat carries them, as pid.json does for a launched command: expctl takes the number in a heartbeat for the
    run's only while the process that holds it is the one that wrote it (was: the number alone, and on Windows a
    killed run read as running once its number had gone to another program)."""
    pid = os.getpid()
    if _SELF.get("pid") != pid:
        _SELF.update(pid=pid, proc_start=_proc_start_time(pid), proc_key=_proc_key(pid))
    return _SELF


def _project_root(root=None) -> Path:
    return Path(root or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())


def _runs_dir(root: Path) -> str:
    try:
        with open(root / ".claude" / "nn-training.json", "r", encoding="utf-8") as f:
            return json.load(f).get("runs_dir") or "runs"
    except (OSError, ValueError):
        return "runs"


def _slug(s):
    out = "".join(c if c.isalnum() or c in "._-" else "-" for c in (s or "run")).strip("-.")
    return (out or "run")[:40]


def _install_process_hooks(handle_signals):
    if not _HOOKS["installed"]:
        _HOOKS["installed"] = True
        prev_hook = sys.excepthook

        def hook(et, ev, tb):
            _HOOKS["uncaught"] = f"{et.__name__}: {ev}"[:500]
            prev_hook(et, ev, tb)

        sys.excepthook = hook
        atexit.register(_finalize_all)
    if handle_signals and not _STOP["installed"] and threading.current_thread() is threading.main_thread():
        prev = signal.getsignal(signal.SIGTERM)

        def on_term(signum, frame):
            # First SIGTERM: request a graceful stop (the loop sees should_stop() == True).
            # Second SIGTERM: fall back to the previous/default behaviour (terminate).
            # Counted apart from the flag: `expctl stop` writes stop.json and then signals, and a loop that saw
            # the file first must not take that signal for the second one.
            _STOP["terms"] += 1
            if _STOP["terms"] == 1:
                _STOP["signal"] = _STOP["signal"] or "SIGTERM"
                return
            if callable(prev):
                prev(signum, frame)
            else:
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
                os.kill(os.getpid(), signal.SIGTERM)

        try:
            signal.signal(signal.SIGTERM, on_term)
            if hasattr(signal, "SIGBREAK"):  # Windows: Ctrl+Break in the trainer's own console
                signal.signal(signal.SIGBREAK, on_term)
            _STOP["installed"] = True
        except (ValueError, OSError):
            pass


def _default_enabled():
    """Only the global rank-0 process writes run files in distributed jobs (torchrun, Slurm, MPI, and Lightning's own
    launcher, which gives no RANK: there the rank on the node and the node's rank must both be 0)."""
    def rank(var):
        try:
            return int(os.environ.get(var) or "")
        except ValueError:
            return None

    if rank("RANK") is not None:  # torchrun's global rank decides, whatever an enclosing Slurm step left behind
        return rank("RANK") == 0
    if rank("LOCAL_RANK") or rank("NODE_RANK"):
        return False
    for var in ("SLURM_PROCID", "OMPI_COMM_WORLD_RANK", "PMI_RANK"):
        if rank(var) is not None:
            return rank(var) == 0
    return True


def _finalize_all():
    for rl in list(_LIVE):
        if not rl._finished:
            if _HOOKS["uncaught"]:
                rl.finish("failed", reason=_HOOKS["uncaught"])
            else:
                rl.finish("incomplete",
                          reason="process exited without RunLog.finish() and outside a `with RunLog(...)` block")


class RunLog:
    """Writes heartbeat/metrics/result files for one training run (or one Optuna trial)."""

    def __init__(self, run_dir=None, *, name=None, config=None, seed=None, total_steps=None, metric=None,
                 direction=None, heartbeat_every=15.0, deadline=None, root=None, study=None, trial=None,
                 handle_signals=True, extra=None, enabled=None):
        """enabled=None writes files only on global rank 0; other ranks get a no-op logger whose should_stop()
        still works (all-reduce that flag across ranks so every rank stops at the same step)."""
        self.t0 = time.time()
        self.enabled = _default_enabled() if enabled is None else bool(enabled)
        if seed is None and os.environ.get("EXP_SEED") not in (None, ""):
            try:
                seed = int(os.environ["EXP_SEED"])
            except ValueError:
                seed = os.environ["EXP_SEED"]
        root = _project_root(root)
        env_dir = os.environ.get("EXP_RUN_DIR")
        rd = run_dir or env_dir
        if not rd:
            rid = f"{time.strftime('%Y%m%d-%H%M%S')}-{_slug(name or Path(sys.argv[0] or 'run').stem)}-{os.urandom(2).hex()}"
            rd = root / _runs_dir(root) / rid
        self.dir = Path(rd)
        if self.enabled:
            self.dir.mkdir(parents=True, exist_ok=True)
        same_as_env = bool(env_dir) and Path(env_dir).resolve() == self.dir.resolve()
        self._runner_dir = Path(env_dir) if (env_dir and not same_as_env) else None
        self.run_id = (os.environ.get("EXP_RUN_ID") if same_as_env else None) or self.dir.name
        self.metric = metric
        self.direction = (direction or "").lower() or None
        self.total_steps = total_steps
        self.heartbeat_every = float(heartbeat_every)
        dl = deadline if deadline is not None else os.environ.get("EXP_DEADLINE")
        try:
            self.deadline = float(dl) if dl not in (None, "") else None
        except ValueError:
            self.deadline = None
        self.meta = {"seed": seed, "study": study, "trial": trial, "metric": metric, "direction": self.direction}
        rf = os.environ.get("EXP_RESUME_FROM")  # set by `expctl resume` / `nnremote resume`
        self.resume_from = Path(rf) if rf else None  # run directory to load the last checkpoint from, or None
        if rf:
            self.meta["resume_of"] = Path(rf).name
        self.step = None
        self.epoch = None
        self.latest = {}
        self.best = None
        self.best_seen = None
        self.last_ckpt = None
        self.last_healthy_ckpt = None
        self.last_timing_split = None
        self.nonfinite = []
        self.constraints = {}
        self.loader_state = None
        self.extra = dict(extra or {})
        self._finished = False
        self._write_error = None
        self._write_error_count = 0
        self._phase_totals = {}
        self._pending_timing_split = None
        self._stop_observed = False
        self._stop_poll = 0.0
        try:  # a stop.json older than this launch (an earlier life of the directory) is not a request to stop
            self._life = float(os.environ["EXP_LAUNCH_TS"]) if env_dir else self.t0
        except (KeyError, ValueError):
            self._life = self.t0
        # The folder of a launch is that launch's own, so a request in it is taken whatever its time says, as the
        # launch's supervisor takes it. (Was until 2 December 2026: compared with the launch's time like any other.
        # After a clock that was set back since the launch, a stop that comes by the file alone, as every stop does on
        # Windows, read as older than the launch and was not seen here: the loop went on, and the supervisor killed
        # the run after the wait, without its last save.) A folder of the script's own under a launch, and a folder
        # that was named by hand without a launch, can hold a request of an earlier life: there the time decides. (A
        # script under a launch that names another folder in EXP_RUN_DIR by hand is taken for the launch's own: the
        # launch's time is still set, and nothing tells the two apart)
        self._own_dir = (self._runner_dir or self.dir) if env_dir and "EXP_LAUNCH_TS" in os.environ else None
        self._last_hb = 0.0
        self._rate = []
        self._lock = threading.Lock()
        if not self.enabled:
            self._mfile = None
            _install_process_hooks(handle_signals)
            return
        archived = []
        for fname in ("result.json", "exit.json"):  # resuming in place: keep the old record, but not as current
            old = self.dir / fname
            if old.exists():
                dest = self.dir / f"{old.stem}.prev-{int(self.t0)}.json"
                try:
                    os.replace(old, dest)
                    archived.append(dest.name)
                except OSError:
                    pass
        if archived:
            self.meta["resumed_in_place"] = archived
        self._mfile = open(self.dir / "metrics.jsonl", "a", encoding="utf-8")
        man = self.dir / "manifest.json"
        # tries: a run must not fail to start because a reader (a virus scan, the mirror of a remote run on a
        # Windows target) holds one of these files, or its temporary file, for a moment
        if not man.exists():
            pid = os.getpid()
            _write_json(man, {"schema": "expctl.manifest/v1", "run_id": self.run_id, "name": name,
                              "created_at": _iso(self.t0), "created_ts": self.t0, "pid": pid,
                              "proc_start": _proc_start_time(pid), "proc_key": _proc_key(pid),
                              "host": socket.gethostname(),
                              "cmd": list(sys.argv), "cwd": os.getcwd(), "seed": seed, "study": study,
                              "trial": trial, "launched_by": "runlog"}, tries=40)
        if config is not None:
            _write_json(self.dir / "config.json", _jsonable(config), tries=40)
        _write_json(self.dir / "env.json", self._env(), tries=40)
        _LIVE.add(self)
        _install_process_hooks(handle_signals)
        self.heartbeat(phase="start")

    @classmethod
    def for_trial(cls, trial, *, study_name=None, root=None, **kw):
        """RunLog for one Optuna trial, in a sibling directory '<runs_dir>/<study>-tNNNN'."""
        study_name = study_name or getattr(getattr(trial, "study", None), "study_name", None) or "study"
        env_dir = os.environ.get("EXP_RUN_DIR")
        if env_dir:
            parent = Path(env_dir).parent
        else:
            r = _project_root(root)
            parent = r / _runs_dir(r)
        run_dir = parent / f"{_slug(study_name)}-t{int(trial.number):04d}"
        kw.setdefault("study", study_name)
        kw.setdefault("trial", int(trial.number))
        rl = cls(run_dir=run_dir, root=root, **kw)
        try:
            trial.set_user_attr("run_dir", str(run_dir))
        except Exception:  # noqa: BLE001
            pass
        return rl

    def path(self, *parts):
        """Per-run artifact path inside the run directory (parents created), e.g. rl.path("ckpt", "best.pt").
        Use it for checkpoints so concurrent runs never overwrite each other's files."""
        p = self.dir.joinpath(*parts)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    # ------------------------------------------------------------------ phase timers
    @staticmethod
    def _sync_accelerator(sync_value=None):
        torch = sys.modules.get("torch")
        if torch is not None:
            try:
                if getattr(torch, "cuda", None) is not None and torch.cuda.is_available() and torch.cuda.is_initialized():
                    torch.cuda.synchronize()
                elif getattr(getattr(torch, "backends", None), "mps", None) is not None and torch.backends.mps.is_available():
                    mps_mod = getattr(torch, "mps", None)
                    if mps_mod is not None and hasattr(mps_mod, "synchronize"):
                        mps_mod.synchronize()
                elif getattr(torch, "xpu", None) is not None and torch.xpu.is_available():
                    torch.xpu.synchronize()
            except Exception:  # noqa: BLE001
                pass
        if sync_value is not None:
            jax = sys.modules.get("jax")
            if jax is not None and hasattr(jax, "block_until_ready"):
                try:
                    jax.block_until_ready(sync_value)
                except Exception:  # noqa: BLE001
                    pass

    @contextlib.contextmanager
    def phase(self, name, *, sync=False, use_cuda_events=False):
        """Time a training step phase (`data`, `compute`, `comm`, `stall`, ...) into `timing_split`."""
        pname = str(name or "phase")
        ev_start = ev_end = None
        torch = sys.modules.get("torch") if use_cuda_events else None
        if use_cuda_events and torch is not None:
            try:
                if torch.cuda.is_available() and torch.cuda.is_initialized():
                    ev_start = torch.cuda.Event(enable_timing=True)
                    ev_end = torch.cuda.Event(enable_timing=True)
                    ev_start.record()
            except Exception:  # noqa: BLE001
                ev_start = ev_end = None
        if sync and ev_start is None:
            self._sync_accelerator()
        t0 = time.perf_counter()
        try:
            yield
        finally:
            if ev_start is not None and ev_end is not None:
                try:
                    ev_end.record()
                    torch.cuda.synchronize()
                    dt_ms = float(ev_start.elapsed_time(ev_end))
                except Exception:  # noqa: BLE001
                    dt_ms = (time.perf_counter() - t0) * 1000.0
            else:
                if sync:
                    self._sync_accelerator()
                dt_ms = (time.perf_counter() - t0) * 1000.0
            if math.isfinite(dt_ms) and dt_ms >= 0.0:
                with self._lock:
                    self._phase_totals[pname] = round(self._phase_totals.get(pname, 0.0) + dt_ms, 4)

    def consume_timing_split(self):
        """Pop accumulated `phase()` / `step_timer()` durations (ms) as a clean dict, or None."""
        with self._lock:
            if self._pending_timing_split:
                out = dict(self._pending_timing_split)
                self._pending_timing_split = None
                if self._phase_totals:
                    for k, v in self._phase_totals.items():
                        out[k] = round(out.get(k, 0.0) + v, 4)
                    self._phase_totals.clear()
                return out
            if self._phase_totals:
                out = dict(self._phase_totals)
                self._phase_totals.clear()
                return out
        return None

    def step_timer(self, *, step=None, sync=False, use_cuda_events=False, auto_log=False):
        """Context manager grouping per-step phases (`data`/`compute`/`comm`/`stall`) into `timing_split`."""
        rl = self

        class _StepTimer:
            def __init__(self):
                self._t0 = 0.0
                self._phases = {}
                self.total_ms = 0.0

            def __enter__(self):
                if sync:
                    rl._sync_accelerator()
                self._t0 = time.perf_counter()
                return self

            @contextlib.contextmanager
            def phase(self, name):
                pname = str(name or "phase")
                ev_s = ev_e = None
                torch = sys.modules.get("torch") if use_cuda_events else None
                if use_cuda_events and torch is not None:
                    try:
                        if torch.cuda.is_available() and torch.cuda.is_initialized():
                            ev_s = torch.cuda.Event(enable_timing=True)
                            ev_e = torch.cuda.Event(enable_timing=True)
                            ev_s.record()
                    except Exception:  # noqa: BLE001
                        ev_s = ev_e = None
                if sync and ev_s is None:
                    rl._sync_accelerator()
                pt0 = time.perf_counter()
                try:
                    yield
                finally:
                    if ev_s is not None and ev_e is not None:
                        try:
                            ev_e.record()
                            torch.cuda.synchronize()
                            dt = float(ev_s.elapsed_time(ev_e))
                        except Exception:  # noqa: BLE001
                            dt = (time.perf_counter() - pt0) * 1000.0
                    else:
                        if sync:
                            rl._sync_accelerator()
                        dt = (time.perf_counter() - pt0) * 1000.0
                    if math.isfinite(dt) and dt >= 0.0:
                        self._phases[pname] = round(self._phases.get(pname, 0.0) + dt, 4)

            def split(self):
                out = dict(self._phases)
                if self.total_ms > 0.0 and "total_ms" not in out:
                    out["total_ms"] = round(self.total_ms, 4)
                return out

            def __exit__(self, et, ev, tb):
                if sync:
                    rl._sync_accelerator()
                self.total_ms = max(0.0, (time.perf_counter() - self._t0) * 1000.0)
                split = self.split()
                if split:
                    with rl._lock:
                        rl._pending_timing_split = split
                        rl.last_timing_split = split
                    if auto_log and step is not None and et is None:
                        rl.log(step, timing_split=split)
                return False

        return _StepTimer()

    # ------------------------------------------------------------------ logging
    def log(self, step=None, epoch=None, **metrics):
        """Record metrics at a step. Keys like 'train/loss', 'val/acc'. Values: numbers or 0-d tensors."""
        if not self.enabled:
            return
        if step is not None and not isinstance(step, int):
            fs = _to_float(step)
            step = int(fs) if fs is not None and math.isfinite(fs) else None
        t = time.time()
        rec = {"t": round(t, 3), "step": step}
        if epoch is not None:
            rec["epoch"] = epoch if isinstance(epoch, int) else _to_float(epoch)
        is_eval = False
        parsed_nums = {}
        clean_split = None
        for k, v in metrics.items():
            if k in _RESERVED:
                continue
            if k == "batch_id":
                if v is not None and not isinstance(v, bool):
                    rec["batch_id"] = str(v)
                continue
            if k == "timing_split":
                if isinstance(v, dict):
                    tmp_split = {}
                    for tk, tv in v.items():
                        ftv = _to_float(tv)
                        if ftv is not None and math.isfinite(ftv):
                            tmp_split[str(tk)] = ftv
                    if tmp_split:
                        clean_split = tmp_split
                        rec["timing_split"] = clean_split
                continue
            if k == "per_rank_step_ms":
                if isinstance(v, (list, tuple)):
                    clean_ranks = [_to_float(x) for x in v]
                    clean_ranks = [x for x in clean_ranks if x is not None and math.isfinite(x)]
                    if clean_ranks:
                        rec["per_rank_step_ms"] = clean_ranks
                elif isinstance(v, dict):
                    clean_rmap = {}
                    for rk, rv in v.items():
                        frv = _to_float(rv)
                        if frv is not None and math.isfinite(frv):
                            clean_rmap[str(rk)] = frv
                    if clean_rmap:
                        rec["per_rank_step_ms"] = clean_rmap
                continue
            if k in ("moe", "layers", "attn", "logits", "quant", "fp8", "fp4", "nvfp4", "rlvr", "rl") and isinstance(v, dict):
                def _clean_struct(obj, depth=0):
                    if depth > 4:
                        return None
                    if isinstance(obj, bool):
                        return obj
                    if isinstance(obj, (int, float)):
                        return obj if math.isfinite(float(obj)) else None
                    if isinstance(obj, str):
                        return obj[:256]
                    if isinstance(obj, (list, tuple)):
                        items = [_clean_struct(el, depth + 1) for el in obj[:256]]
                        return [el for el in items if el is not None]
                    if isinstance(obj, dict):
                        out_d = {}
                        for sk, sv in list(obj.items())[:128]:
                            cv = _clean_struct(sv, depth + 1)
                            if cv is not None:
                                out_d[str(sk)[:128]] = cv
                        return out_d
                    fv_el = _to_float(obj)
                    if fv_el is not None and math.isfinite(fv_el):
                        return fv_el
                    return None

                cleaned_struct = _clean_struct(v)
                if cleaned_struct:
                    rec[k] = cleaned_struct
                continue
            fv = _to_float(v)
            if fv is None:
                continue
            rec[k] = fv
            parsed_nums[k] = fv
            if k.lower().startswith(("val", "eval", "valid", "dev")):
                is_eval = True

        with self._lock:
            if clean_split is None:
                auto_split = None
                if self._pending_timing_split:
                    auto_split = dict(self._pending_timing_split)
                    self._pending_timing_split = None
                if self._phase_totals:
                    auto_split = auto_split or {}
                    for pk, pv in self._phase_totals.items():
                        auto_split[pk] = round(auto_split.get(pk, 0.0) + pv, 4)
                    self._phase_totals.clear()
                if auto_split:
                    clean_split = auto_split
                    rec["timing_split"] = clean_split
            if clean_split is not None:
                self.last_timing_split = clean_split
            for k, fv in parsed_nums.items():
                self.latest[k] = fv
                if not math.isfinite(fv) and k not in self.nonfinite:
                    self.nonfinite.append(k)
                if k == self.metric and math.isfinite(fv) and self.direction in ("maximize", "minimize"):
                    prev = self.best_seen["value"] if self.best_seen else None
                    if prev is None or (fv > prev if self.direction == "maximize" else fv < prev):
                        self.best_seen = {"value": fv, "step": step}
            if step is not None:
                self.step = step
                self._rate.append((t, step))
                if len(self._rate) > 64:
                    self._rate = self._rate[-64:]
            if epoch is not None:
                self.epoch = rec.get("epoch")
            if self._mfile is not None and not self._mfile.closed:
                try:
                    self._mfile.write(json.dumps(rec, default=str) + "\n")
                    self._mfile.flush()
                except OSError as e:
                    self._write_error_count += 1
                    first_err = self._write_error is None
                    self._write_error = f"{type(e).__name__}: {e}"
                    if first_err:
                        try:
                            sys.stderr.write(f"runlog: warning: metrics.jsonl write failed ({self._write_error}); continuing training\n")
                        except OSError:
                            pass
        if is_eval or (t - self._last_hb) >= self.heartbeat_every:
            self.heartbeat()

    def log_dict(self, step, metrics, epoch=None):
        """Like log() but takes a dict (framework logs often contain 'epoch'/'step' keys, which are used/ignored)."""
        metrics = dict(metrics or {})
        if epoch is None:
            epoch = metrics.get("epoch")
        self.log(step, epoch=epoch, **{k: v for k, v in metrics.items() if k not in _RESERVED})

    def checkpoint(self, path, *, step=None, value=None, is_best=False, metric=None):
        """Record a saved checkpoint. With is_best=True it becomes the run's selected checkpoint."""
        if not self.enabled:
            return
        step = self.step if step is None else step
        self.last_ckpt = {"path": str(path), "step": step, "ts": round(time.time(), 3)}
        if is_best:
            self.best = {"metric": metric or self.metric, "value": _to_float(value), "step": step, "ckpt": str(path)}
        self.heartbeat(phase="checkpoint")

    def record_healthy_checkpoint(self, path, *, step=None, sha256=None, grad_norm=None):
        """Append a verified-healthy pre-spike checkpoint entry to `healthy_checkpoints.jsonl` (fsynced)."""
        if not self.enabled:
            return None
        p = Path(path)
        digest = str(sha256).strip() if sha256 else None
        if not digest and p.is_file():
            h = hashlib.sha256()
            with open(p, "rb") as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    h.update(chunk)
            digest = h.hexdigest()
        t = time.time()
        st = self.step if step is None else int(step)
        gn = _to_float(grad_norm)
        rec = {
            "schema": "nnharness.healthy_checkpoint/v1",
            "run_id": self.run_id,
            "path": str(path),
            "step": st,
            "sha256": digest,
            "grad_norm": gn if (gn is not None and math.isfinite(gn)) else None,
            "ts": round(t, 3),
            "at": _iso(t),
        }
        hc_path = self.dir / "healthy_checkpoints.jsonl"
        line = (json.dumps(rec, sort_keys=True) + "\n").encode("utf-8")
        with self._lock:
            with open(hc_path, "ab") as f:
                f.write(line)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
        self.last_healthy_ckpt = rec
        return rec

    def quarantine_batch(self, batch_id, *, step=None, reason="grad_norm_spike"):
        """Append a toxic `batch_id` to `quarantined_batches.jsonl` for poison-aware rollback replay."""
        if not self.enabled:
            return None
        t = time.time()
        rec = {
            "schema": "nnharness.quarantined_batch/v1",
            "run_id": self.run_id,
            "batch_id": str(batch_id),
            "step": self.step if step is None else int(step),
            "reason": str(reason or "grad_norm_spike"),
            "ts": round(t, 3),
            "at": _iso(t),
        }
        q_path = self.dir / "quarantined_batches.jsonl"
        line = (json.dumps(rec, sort_keys=True) + "\n").encode("utf-8")
        with self._lock:
            with open(q_path, "ab") as f:
                f.write(line)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
        return rec

    def set_best(self, value, *, step=None, ckpt=None, metric=None):
        if not self.enabled:
            return
        self.best = {"metric": metric or self.metric, "value": _to_float(value),
                     "step": self.step if step is None else step, "ckpt": str(ckpt) if ckpt else None}
        self.heartbeat()

    def record_constraints(self, **metrics):
        """Record hard resource/deployment constraint values (vram_gb, latency_ms, params, max_abs_diff, fidelity)."""
        if not self.enabled:
            return
        for k, v in metrics.items():
            fv = _to_float(v)
            if fv is not None:
                self.constraints[str(k)] = fv

    def record_loader_state(self, *, next_sample_ids=None, step=None, optimizer_digest=None, mode="exact_replay"):
        """Record mid-epoch DataLoader/optimizer continuity metadata for Codex Rank 8 stateful recovery verification."""
        if not self.enabled:
            return
        self.loader_state = {
            "mode": str(mode),
            "step": self.step if step is None else int(step),
            "next_sample_ids": list(next_sample_ids)[:32] if next_sample_ids is not None else None,
            "optimizer_digest": str(optimizer_digest) if optimizer_digest is not None else None,
            "ts": round(time.time(), 3),
        }

    def heartbeat(self, phase=None, **extra):
        if not self.enabled:
            return
        t = time.time()
        self._last_hb = t
        with self._lock:
            latest = dict(list(self.latest.items())[:40])
            if self.metric in self.latest:
                latest[self.metric] = self.latest[self.metric]
            step_now = self.step
            epoch_now = self.epoch
            best_seen = dict(self.best_seen) if isinstance(self.best_seen, dict) else self.best_seen
            nonfinite = list(self.nonfinite)
            throughput = self._throughput()
            write_err = self._write_error
        me = _self_ident()
        hb = {"ts": round(t, 3), "run_id": self.run_id, "pid": me["pid"], "proc_start": me["proc_start"],
              "proc_key": me["proc_key"], "started_ts": self.t0,
              "step": step_now, "epoch": epoch_now, "total_steps": self.total_steps, "phase": phase or "train",
              "latest": latest, "best": self.best, "best_seen": best_seen,
              "last_ckpt": self.last_ckpt, "throughput_steps_per_s": throughput,
              "nonfinite": nonfinite, "deadline": self.deadline,
              "stop_requested": _STOP["signal"] is not None, "meta": self.meta}
        if write_err:
            hb["write_error"] = write_err
        if self.total_steps and isinstance(step_now, (int, float)):
            hb["progress"] = round(min(1.0, step_now / float(self.total_steps)), 4)
        mem = self._gpu_mem()
        if mem:
            hb["gpu_mem_gb"] = mem
        if extra or self.extra:
            hb["extra"] = _jsonable({**self.extra, **extra})
        try:
            _write_json(self.dir / "heartbeat.json", hb, default=str)
        except OSError:
            pass
        if self._runner_dir is not None and self._runner_dir.is_dir():
            # keep the launched study runner visibly alive while its trials log to sibling directories
            try:
                _write_json(self._runner_dir / "study_heartbeat.json",
                            {"ts": round(t, 3), "pid": os.getpid(), "study": self.meta.get("study"),
                             "current_trial": self.meta.get("trial"), "trial_run_dir": str(self.dir)})
            except OSError:
                pass

    # ------------------------------------------------------------------ stopping
    def deadline_passed(self):
        return self.deadline is not None and time.time() >= self.deadline

    def _stop_file(self):
        """True when `expctl stop` left a request in the run directory (stop.json) since this launch."""
        for d in filter(None, (self.dir, self._runner_dir)):
            try:
                with open(d / "stop.json", encoding="utf-8") as f:
                    if float(json.load(f).get("requested_ts")) >= (float("-inf") if d is self._own_dir else self._life):
                        return True
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        return False

    def should_stop(self):
        """True after a stop request (`expctl stop`: stop.json in the run directory, read about once a second, and
        SIGTERM where the platform has it) or once EXP_DEADLINE has passed. Check it every step. A request holds for
        the process, like the signal it stands in for: the runs that follow in it (the trials of a search) stop too."""
        t = time.time()
        if _STOP["signal"] is None and t - self._stop_poll >= 1.0:
            self._stop_poll = t
            if self._stop_file():
                _STOP["signal"] = "stop request"
        stop = _STOP["signal"] is not None or self.deadline_passed()
        if stop:
            self._stop_observed = True
        return stop

    def stop_reason(self):
        if _STOP["signal"]:
            return f"received {_STOP['signal']}"
        if self.deadline_passed():
            return "deadline reached"
        return None

    def finish(self, state="completed", reason=None, metrics=None, **extra):
        """Write result.json once. state: completed|failed|pruned|timeout|interrupted|incomplete."""
        if self._finished or not self.enabled:
            self._finished = True
            return
        self._finished = True
        _LIVE.discard(self)
        state = str(state).lower()
        if state not in _RESULT_STATES:
            reason = f"(unrecognised state {state!r}) {reason or ''}".strip()
            state = "incomplete"
        final = dict(self.latest)
        for k, v in (metrics or {}).items():
            fv = _to_float(v)
            if fv is not None:
                final[k] = fv
                if not math.isfinite(fv) and k not in self.nonfinite:
                    self.nonfinite.append(k)
        t = time.time()
        res = {"state": state, "reason": reason, "ended_ts": round(t, 3), "ended_at": _iso(t),
               "duration_s": round(t - self.t0, 1), "final_step": self.step, "epoch": self.epoch,
               "metrics": final, "best": self.best, "best_seen": self.best_seen, "last_ckpt": self.last_ckpt,
               "nonfinite": self.nonfinite, "meta": self.meta}
        if self.constraints:
            res["constraints"] = dict(self.constraints)
        if self.loader_state is not None:
            res["loader_state"] = dict(self.loader_state)
        if extra:
            res["extra"] = _jsonable(extra)
        _write_json(self.dir / "result.json", res, tries=40)  # a run must not lose its result to a busy file
        self.heartbeat(phase="finished")
        with self._lock:
            try:
                self._mfile.close()
            except OSError:
                pass

    # ------------------------------------------------------------------ context manager
    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        if self._finished:
            return False
        if et is None:
            if self._stop_observed and _STOP["signal"]:
                self.finish("interrupted", reason=self.stop_reason())
            elif self._stop_observed and self.deadline_passed():
                self.finish("timeout", reason="deadline reached")
            else:
                self.finish("completed")
        elif issubclass(et, KeyboardInterrupt):
            self.finish("interrupted", reason="KeyboardInterrupt")
        elif et.__name__ == "TrialPruned":
            self.finish("pruned", reason=str(ev)[:300] or "pruned by Optuna")
        elif self._stop_observed and _STOP["signal"]:
            self.finish("interrupted", reason=f"{self.stop_reason()}; then {et.__name__}: {ev}"[:500])
        elif self._stop_observed and self.deadline_passed():
            self.finish("timeout", reason=f"deadline reached; then {et.__name__}: {ev}"[:500])
        else:
            self.finish("failed", reason=f"{et.__name__}: {ev}"[:500])
        return False

    # ------------------------------------------------------------------ internals
    def _throughput(self):
        if len(self._rate) < 2:
            return None
        (t0, s0), (t1, s1) = self._rate[0], self._rate[-1]
        try:
            if t1 > t0 and s1 > s0:
                return round((s1 - s0) / (t1 - t0), 4)
        except TypeError:
            return None
        return None

    @staticmethod
    def _gpu_mem():
        torch = sys.modules.get("torch")
        if torch is not None:
            try:
                if getattr(torch, "cuda", None) is not None and torch.cuda.is_available() and torch.cuda.is_initialized():
                    return {"max_allocated": round(torch.cuda.max_memory_allocated() / 1e9, 2),
                            "reserved": round(torch.cuda.memory_reserved() / 1e9, 2)}
            except Exception:  # noqa: BLE001
                pass
            try:
                mps_be = getattr(getattr(torch, "backends", None), "mps", None)
                mps_mod = getattr(torch, "mps", None)
                if mps_be is not None and mps_be.is_available() and mps_mod is not None and hasattr(mps_mod, "current_allocated_memory"):
                    out = {"backend": "mps", "allocated": round(float(mps_mod.current_allocated_memory()) / 1e9, 3)}
                    if hasattr(mps_mod, "driver_allocated_memory"):
                        out["driver_allocated"] = round(float(mps_mod.driver_allocated_memory()) / 1e9, 3)
                    return out
            except Exception:  # noqa: BLE001
                pass
            try:
                xpu = getattr(torch, "xpu", None)
                if xpu is not None and xpu.is_available():
                    return {"backend": "xpu",
                            "max_allocated": round(float(xpu.max_memory_allocated()) / 1e9, 2),
                            "reserved": round(float(xpu.memory_reserved()) / 1e9, 2)}
            except Exception:  # noqa: BLE001
                pass
        mlx_core = sys.modules.get("mlx.core")
        if mlx_core is not None:
            try:
                out = {"backend": "mlx"}
                if hasattr(mlx_core, "get_active_memory"):
                    out["allocated"] = round(float(mlx_core.get_active_memory()) / 1e9, 3)
                if hasattr(mlx_core, "get_peak_memory"):
                    out["max_allocated"] = round(float(mlx_core.get_peak_memory()) / 1e9, 3)
                if hasattr(mlx_core, "get_cache_memory"):
                    out["reserved"] = round(float(mlx_core.get_cache_memory()) / 1e9, 3)
                if len(out) > 1:
                    return out
            except Exception:  # noqa: BLE001
                pass
        jax = sys.modules.get("jax")
        if jax is not None:
            try:
                devs = jax.local_devices()
                if devs and hasattr(devs[0], "memory_stats"):
                    ms = devs[0].memory_stats()
                    if isinstance(ms, dict) and ms:
                        out = {"backend": "jax"}
                        if "bytes_in_use" in ms:
                            out["allocated"] = round(float(ms["bytes_in_use"]) / 1e9, 3)
                        if "peak_bytes_in_use" in ms:
                            out["max_allocated"] = round(float(ms["peak_bytes_in_use"]) / 1e9, 3)
                        if len(out) > 1:
                            return out
            except Exception:  # noqa: BLE001
                pass
        return None

    def _env(self):
        env = {"python": sys.version.split()[0], "executable": sys.executable, "platform": platform.platform(),
               "host": socket.gethostname(), "pid": os.getpid(), "argv": list(sys.argv),
               "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
               "rocr_visible_devices": os.environ.get("ROCR_VISIBLE_DEVICES"),
               "hip_visible_devices": os.environ.get("HIP_VISIBLE_DEVICES"),
               "source_hash": os.environ.get("EXP_SOURCE_HASH")}
        torch = sys.modules.get("torch")
        if torch is not None:
            try:
                hip_ver = getattr(getattr(torch, "version", None), "hip", None)
                xpu_mod = getattr(torch, "xpu", None)
                xpu_avail = bool(xpu_mod is not None and getattr(xpu_mod, "is_available", lambda: False)())
                mps_avail = bool(getattr(getattr(torch, "backends", None), "mps", None)
                                 and torch.backends.mps.is_available())
                env["torch"] = {"version": torch.__version__, "cuda": torch.version.cuda,
                                "hip": hip_ver, "rocm": bool(hip_ver),
                                "cuda_available": torch.cuda.is_available(),
                                "mps_available": mps_avail,
                                "xpu_available": xpu_avail,
                                "cudnn": torch.backends.cudnn.version() if torch.backends.cudnn.is_available() else None,
                                "deterministic_algorithms": torch.are_deterministic_algorithms_enabled(),
                                "cudnn_benchmark": bool(torch.backends.cudnn.benchmark),
                                "float32_matmul_precision": torch.get_float32_matmul_precision()}
                if torch.cuda.is_available():
                    env["torch"]["devices"] = [torch.cuda.get_device_name(i) for i in range(torch.cuda.device_count())]
                elif xpu_avail and hasattr(xpu_mod, "device_count") and hasattr(xpu_mod, "get_device_name"):
                    env["torch"]["devices"] = [xpu_mod.get_device_name(i) for i in range(xpu_mod.device_count())]
                elif mps_avail:
                    env["torch"]["devices"] = ["apple-mps"]
            except Exception as e:  # noqa: BLE001
                env["torch_error"] = f"{type(e).__name__}: {e}"
        mlx_core = sys.modules.get("mlx.core")
        if mlx_core is not None:
            try:
                metal = getattr(mlx_core, "metal", None)
                env["mlx"] = {
                    "default_device": str(mlx_core.default_device()) if hasattr(mlx_core, "default_device") else None,
                    "metal_available": bool(metal is not None and getattr(metal, "is_available", lambda: False)()),
                }
            except Exception as e:  # noqa: BLE001
                env["mlx_error"] = f"{type(e).__name__}: {e}"
        jax = sys.modules.get("jax")
        if jax is not None:
            try:
                env["jax"] = {
                    "version": getattr(jax, "__version__", None),
                    "default_backend": jax.default_backend() if hasattr(jax, "default_backend") else None,
                    "devices": [str(d) for d in jax.local_devices()] if hasattr(jax, "local_devices") else [],
                }
            except Exception as e:  # noqa: BLE001
                env["jax_error"] = f"{type(e).__name__}: {e}"
        return env


# ---------------------------------------------------------------------- framework adapters (verify in your env)

def _resolve_healthy_ckpt_file(path):
    """Return a concrete weight file path inside a checkpoint dir (or the file itself) for SHA-256 registration."""
    p = Path(path)
    if p.is_file():
        return p
    if p.is_dir():
        for pat in ("model.safetensors", "adapter_model.safetensors", "pytorch_model.bin", "*.safetensors", "*.pt", "*.ckpt"):
            found = sorted(p.glob(pat))
            if found and found[0].is_file():
                return found[0]
    return None


def hf_callback(rl):
    """transformers.Trainer callback: logs train/eval metrics (incl. grad_norm, lr, tokens_per_sec,
    timing_split), records healthy checkpoint SHAs, and honours should_stop()."""
    from transformers import TrainerCallback  # type: ignore

    def nums(d):
        out = {}
        for k, v in (d or {}).items():
            fv = _to_float(v)
            if fv is not None:
                out[k] = fv
        if "learning_rate" in out and "lr" not in out:
            out["lr"] = out["learning_rate"]
        for tkey in ("train_tokens_per_second", "tokens_per_second"):
            if tkey in out and "tokens_per_sec" not in out:
                out["tokens_per_sec"] = out[tkey]
        return out

    class RunLogCallback(TrainerCallback):
        def __init__(self):
            self._step_t0 = None
            self._last_step_ms = None
            self._last_grad_norm = None

        def on_train_begin(self, args, state, control, **kwargs):
            if getattr(state, "max_steps", 0):
                rl.total_steps = state.max_steps

        def on_step_begin(self, args, state, control, **kwargs):
            self._step_t0 = time.perf_counter()

        def on_log(self, args, state, control, logs=None, **kwargs):
            vals = nums(logs)
            if "grad_norm" in vals and math.isfinite(vals["grad_norm"]):
                self._last_grad_norm = vals["grad_norm"]
            if self._last_step_ms is not None and "timing_split" not in (logs or {}):
                vals["timing_split"] = {"step_ms": round(self._last_step_ms, 4)}
            if vals:
                rl.log_dict(state.global_step, vals, epoch=state.epoch)

        def on_evaluate(self, args, state, control, metrics=None, **kwargs):
            vals = nums(metrics)
            if vals:
                rl.log_dict(state.global_step, vals, epoch=state.epoch)

        def on_save(self, args, state, control, **kwargs):
            path = os.path.join(args.output_dir, f"checkpoint-{state.global_step}")
            best = getattr(state, "best_model_checkpoint", None)
            is_best = bool(best) and os.path.normpath(best) == os.path.normpath(path)
            metric = getattr(args, "metric_for_best_model", None)
            if metric and not metric.startswith("eval_"):
                metric = "eval_" + metric
            rl.checkpoint(path, step=state.global_step, value=getattr(state, "best_metric", None) if is_best else None,
                          is_best=is_best, metric=metric)
            ckpt_file = _resolve_healthy_ckpt_file(path)
            if ckpt_file is not None and not rl.nonfinite:
                try:
                    rl.record_healthy_checkpoint(ckpt_file, step=state.global_step, grad_norm=self._last_grad_norm)
                except OSError:
                    pass

        def on_step_end(self, args, state, control, **kwargs):
            if self._step_t0 is not None:
                self._last_step_ms = max(0.0, (time.perf_counter() - self._step_t0) * 1000.0)
                self._step_t0 = None
            if rl.should_stop():
                control.should_save = True
                control.should_training_stop = True

    return RunLogCallback()


def lightning_callback(rl, every_n_steps=50):
    """Lightning callback: logs callback_metrics (incl. grad_norm, lr, tokens_per_sec, timing_split),
    mirrors ModelCheckpoint paths + healthy checkpoint SHAs, and requests graceful stop on should_stop()."""
    try:
        from lightning.pytorch.callbacks import Callback  # type: ignore
    except ImportError:
        from pytorch_lightning.callbacks import Callback  # type: ignore

    def metrics(trainer, step_ms=None):
        out = {}
        for k, v in dict(getattr(trainer, "callback_metrics", {}) or {}).items():
            fv = _to_float(v)
            if fv is not None:
                out[k] = fv
        if "lr" not in out:
            try:
                opts = getattr(trainer, "optimizers", None) or []
                if opts and getattr(opts[0], "param_groups", None):
                    lr_val = _to_float(opts[0].param_groups[0].get("lr"))
                    if lr_val is not None and math.isfinite(lr_val):
                        out["lr"] = lr_val
            except Exception:  # noqa: BLE001
                pass
        if step_ms is not None and math.isfinite(step_ms):
            out["timing_split"] = {"step_ms": round(step_ms, 4)}
        return out

    def sync_ckpts(trainer, last_grad_norm=None):
        for cb in getattr(trainer, "checkpoint_callbacks", []) or []:
            best = getattr(cb, "best_model_path", "")
            if best:
                rl.checkpoint(best, step=trainer.global_step, value=_to_float(getattr(cb, "best_model_score", None)),
                              is_best=True, metric=getattr(cb, "monitor", None))
                ckpt_file = _resolve_healthy_ckpt_file(best)
                if ckpt_file is not None and not rl.nonfinite:
                    try:
                        rl.record_healthy_checkpoint(ckpt_file, step=trainer.global_step, grad_norm=last_grad_norm)
                    except OSError:
                        pass
            last = getattr(cb, "last_model_path", "")
            if last:
                rl.last_ckpt = {"path": last, "step": trainer.global_step, "ts": round(time.time(), 3)}

    class RunLogCallback(Callback):
        def __init__(self):
            self._batch_t0 = None
            self._last_grad_norm = None

        def on_fit_start(self, trainer, pl_module):
            try:
                est = trainer.estimated_stepping_batches
                if est and math.isfinite(float(est)):
                    rl.total_steps = int(est)
            except Exception:  # noqa: BLE001
                pass

        def on_train_batch_start(self, trainer, pl_module, batch, batch_idx):
            self._batch_t0 = time.perf_counter()

        def on_train_batch_end(self, trainer, pl_module, outputs, batch, batch_idx):
            step_ms = max(0.0, (time.perf_counter() - self._batch_t0) * 1000.0) if self._batch_t0 is not None else None
            self._batch_t0 = None
            if trainer.global_step % max(1, every_n_steps) == 0:
                m = metrics(trainer, step_ms=step_ms)
                if "grad_norm" in m and math.isfinite(m["grad_norm"]):
                    self._last_grad_norm = m["grad_norm"]
                rl.log_dict(trainer.global_step, m, epoch=trainer.current_epoch)
            if rl.should_stop():
                trainer.should_stop = True

        def on_validation_end(self, trainer, pl_module):
            if getattr(trainer, "sanity_checking", False):
                return
            rl.log_dict(trainer.global_step, metrics(trainer), epoch=trainer.current_epoch)
            sync_ckpts(trainer, last_grad_norm=self._last_grad_norm)

        def on_train_epoch_start(self, trainer, pl_module):
            sync_ckpts(trainer, last_grad_norm=self._last_grad_norm)

        def on_fit_end(self, trainer, pl_module):
            sync_ckpts(trainer, last_grad_norm=self._last_grad_norm)

    return RunLogCallback()


# ---------------------------------------------------------------------- preflight & stateful resume checks (2026 SOTA)

def _flatten_int_values(obj):
    """Best-effort pure-stdlib extraction of flat integer label values from lists, tuples, or tensors."""
    if obj is None:
        return []
    val = obj
    detach = getattr(val, "detach", None)
    if callable(detach):
        try:
            val = detach()
        except Exception:  # noqa: BLE001
            pass
    cpu = getattr(val, "cpu", None)
    if callable(cpu):
        try:
            val = cpu()
        except Exception:  # noqa: BLE001
            pass
    tolist = getattr(val, "tolist", None)
    if callable(tolist):
        try:
            val = tolist()
        except Exception:  # noqa: BLE001
            pass
    out = []

    def _walk(x):
        if isinstance(x, bool) or x is None:
            return
        if isinstance(x, int):
            out.append(int(x))
            return
        if isinstance(x, float) and math.isfinite(x):
            out.append(int(x))
            return
        if isinstance(x, (list, tuple)):
            for el in x:
                _walk(el)

    _walk(val)
    return out


def _probe_ckpt_dir_and_disk(ckpt_dir, min_free_disk_gb):
    """Verify checkpoint directory writeability and optional free disk headroom."""
    writable = True
    ckpt_err = None
    probe_dir = None
    if ckpt_dir is not None:
        p = Path(ckpt_dir)
        probe_dir = p
        if p.exists() and not p.is_dir():
            writable = False
            ckpt_err = f"ckpt_dir is not a directory: {p}"
        else:
            try:
                p.mkdir(parents=True, exist_ok=True)
                probe = p / f".preflight_write_probe.{os.getpid()}.{os.urandom(3).hex()}.tmp"
                with open(probe, "wb") as f:
                    f.write(b"ok")
                    f.flush()
                try:
                    probe.unlink()
                except OSError:
                    pass
            except OSError as e:
                writable = False
                ckpt_err = f"ckpt_dir not writable ({p}): {e}"

    free_gb = None
    disk_ok = True
    min_gb = float(min_free_disk_gb or 0.0)
    if min_gb > 0.0:
        du_target = probe_dir if (probe_dir is not None and probe_dir.exists()) else Path.cwd()
        try:
            usage = shutil.disk_usage(str(du_target))
            free_gb = round(usage.free / float(1024 ** 3), 4)
            disk_ok = free_gb >= min_gb
        except OSError:
            disk_ok = False
    return writable, ckpt_err, free_gb, disk_ok


def preflight_check(model, optimizer, loss_fn, sample_batch, *, unigram_floor=None,
                    allow_unused_prefixes=(), strict=True, vocab_size=None,
                    check_overfit_steps=0, ckpt_dir=None, min_free_disk_gb=0.0,
                    labels=None, pad_id=None, eos_id=None):
    """Pre-flight weight-mutation, numerical, label-mask, overfit, and storage gate (v7.0.0).

    Runs 1 forward + backward + optimizer step on `sample_batch` and verifies:
      1. Loss is finite (no NaN/Inf on step 0).
      2. 100% of `requires_grad` parameters (excluding `allow_unused_prefixes`) are wired to the
         optimizer and ACTUALLY MUTATE after step 1 (catches silently frozen or detached layers!).
      3. Optional LM `unigram_floor` and step-0 cross-entropy vs `-ln(1/V)` (`vocab_size`).
      4. Optional all-`-100` label mask detection (`labels` or `sample_batch['labels']`).
      5. Optional `pad_id == eos_id` tokenizer collision warning.
      6. Optional single-tiny-batch overfit check (`check_overfit_steps > 0`: loss must drop strictly).
      7. Optional checkpoint directory writeability (`ckpt_dir`) + free disk headroom (`min_free_disk_gb`).
    Works with PyTorch models (or any object exposing `.named_parameters()` and `.detach().clone()`).
    """
    warnings_list = []

    # Pre-step label & tokenizer hygiene checks
    eff_labels = labels
    if eff_labels is None and isinstance(sample_batch, dict) and "labels" in sample_batch:
        eff_labels = sample_batch["labels"]
    labels_ok = True
    labels_reason = None
    if eff_labels is not None:
        flat_labels = _flatten_int_values(eff_labels)
        if flat_labels and all(v == -100 for v in flat_labels):
            labels_ok = False
            labels_reason = "all labels are masked (-100); zero supervised tokens in batch"

    pad_eos_equal = None
    pad_eos_ok = True
    if pad_id is not None and eos_id is not None:
        pad_eos_equal = int(pad_id) == int(eos_id)
        if pad_eos_equal:
            pad_eos_ok = False
            warnings_list.append(
                f"pad_id ({pad_id}) == eos_id ({eos_id}): ensure loss mask preserves true EOS token while masking padding"
            )

    ckpt_dir_writable, ckpt_dir_error, free_disk_gb, disk_ok = _probe_ckpt_dir_and_disk(ckpt_dir, min_free_disk_gb)

    before = {}
    total_params = 0
    trainable_params = 0
    for name, p in model.named_parameters():
        n = p.numel() if hasattr(p, "numel") else len(p)
        total_params += int(n)
        if getattr(p, "requires_grad", False):
            trainable_params += int(n)
            if not any(name.startswith(pref) for pref in allow_unused_prefixes):
                before[name] = p.detach().clone()

    def _forward_loss():
        out = model(sample_batch) if not isinstance(sample_batch, tuple) else model(*sample_batch)
        return loss_fn(out, sample_batch) if callable(loss_fn) else out

    optimizer.zero_grad()
    loss = _forward_loss()
    loss_val = _to_float(loss)
    finite_ok = loss_val is not None and math.isfinite(loss_val)
    if not finite_ok:
        report = {
            "ok": False,
            "reason": f"non-finite initial loss: {loss_val}",
            "loss": loss_val,
            "finite_ok": False,
            "total_params": total_params,
            "trainable_params": trainable_params,
            "frozen_names": [],
            "labels_ok": labels_ok,
            "labels_reason": labels_reason,
            "pad_eos_equal": pad_eos_equal,
            "pad_eos_ok": pad_eos_ok,
            "ckpt_dir_writable": ckpt_dir_writable,
            "ckpt_dir_error": ckpt_dir_error,
            "free_disk_gb": free_disk_gb,
            "disk_ok": disk_ok,
            "warnings": warnings_list,
        }
        if strict:
            raise AssertionError(report["reason"])
        return report

    loss.backward()
    optimizer.step()

    unchanged = []
    for name, p in model.named_parameters():
        if name not in before:
            continue
        diff = (p.detach() - before[name]).abs().max()
        if (_to_float(diff) or 0.0) == 0.0:
            unchanged.append(name)

    floor_ok = True
    if unigram_floor is not None and loss_val is not None:
        floor_ok = loss_val <= float(unigram_floor)

    expected_step0_ce = None
    vocab_ce_ok = True
    vocab_ce_ratio = None
    if vocab_size is not None and int(vocab_size) > 1 and loss_val is not None:
        expected_step0_ce = round(math.log(float(vocab_size)), 6)
        vocab_ce_ratio = round(loss_val / expected_step0_ce, 4) if expected_step0_ce > 0 else None
        # Healthy random-init step-0 CE should lie near -ln(1/V) = ln(V) (0.5x..2.5x band)
        vocab_ce_ok = (0.5 * expected_step0_ce) <= loss_val <= (2.5 * expected_step0_ce)

    overfit_steps = max(0, int(check_overfit_steps or 0))
    overfit_ok = True
    overfit_final_loss = None
    if overfit_steps > 0:
        cur_loss_val = loss_val
        for _ in range(overfit_steps):
            optimizer.zero_grad()
            ov_loss = _forward_loss()
            cur_loss_val = _to_float(ov_loss)
            if cur_loss_val is None or not math.isfinite(cur_loss_val):
                overfit_ok = False
                overfit_final_loss = cur_loss_val
                break
            ov_loss.backward()
            optimizer.step()
        if overfit_ok:
            post_loss = _forward_loss()
            overfit_final_loss = _to_float(post_loss)
            overfit_ok = (
                overfit_final_loss is not None
                and math.isfinite(overfit_final_loss)
                and overfit_final_loss < loss_val
            )

    ok = (
        finite_ok
        and (len(unchanged) == 0)
        and floor_ok
        and labels_ok
        and vocab_ce_ok
        and overfit_ok
        and ckpt_dir_writable
        and disk_ok
    )
    report = {
        "ok": ok,
        "loss": loss_val,
        "finite_ok": finite_ok,
        "total_params": total_params,
        "trainable_params": trainable_params,
        "checked_tensors": len(before),
        "mutated_tensors": len(before) - len(unchanged),
        "unchanged_names": unchanged,
        "unigram_floor": unigram_floor,
        "unigram_floor_ok": floor_ok,
        "vocab_size": int(vocab_size) if vocab_size is not None else None,
        "expected_step0_ce": expected_step0_ce,
        "vocab_ce_ratio": vocab_ce_ratio,
        "vocab_ce_ok": vocab_ce_ok,
        "labels_ok": labels_ok,
        "labels_reason": labels_reason,
        "pad_eos_equal": pad_eos_equal,
        "pad_eos_ok": pad_eos_ok,
        "overfit_steps": overfit_steps,
        "overfit_ok": overfit_ok,
        "overfit_initial_loss": loss_val if overfit_steps > 0 else None,
        "overfit_final_loss": overfit_final_loss,
        "ckpt_dir_writable": ckpt_dir_writable,
        "ckpt_dir_error": ckpt_dir_error,
        "free_disk_gb": free_disk_gb,
        "min_free_disk_gb": float(min_free_disk_gb or 0.0),
        "disk_ok": disk_ok,
        "warnings": warnings_list,
    }
    if strict and not ok:
        raise AssertionError(
            f"preflight_check failed: unchanged_tensors={unchanged[:5]}, loss={loss_val}, "
            f"floor_ok={floor_ok}, vocab_ce_ok={vocab_ce_ok}, labels_ok={labels_ok}, "
            f"overfit_ok={overfit_ok}, ckpt_dir_writable={ckpt_dir_writable}, disk_ok={disk_ok}"
        )
    return report


def stateful_resume_check(expected_sample_ids, resumed_sample_ids, *,
                          expected_step=None, resumed_step=None,
                          expected_opt_digest=None, resumed_opt_digest=None):
    """Distinguish exact mid-epoch replay (TorchData StatefulDataLoader) from approximate restart (Codex Rank 8)."""
    ids_match = list(expected_sample_ids) == list(resumed_sample_ids)
    step_match = (expected_step is None or resumed_step is None or int(expected_step) == int(resumed_step))
    opt_match = (expected_opt_digest is None or resumed_opt_digest is None or str(expected_opt_digest) == str(resumed_opt_digest))
    exact = ids_match and step_match and opt_match
    return {
        "ok": exact,
        "mode": "exact_replay" if exact else "approximate_restart",
        "sample_ids_match": ids_match,
        "step_match": step_match,
        "optimizer_match": opt_match,
    }
