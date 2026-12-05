"""Zero-dependency 1-line `wandb` drop-in compatibility shim backed by `RunLog` (`nnharness.wandb_shim`).

Drop-in adoption wedge (100% pure Python 3.8+ stdlib, zero network calls):

    import nnharness.wandb_shim as wandb

    with wandb.init(project="charlm", name="norm-v2", config={"lr": 3e-4, "batch_size": 64}) as run:
        for step in range(100):
            wandb.log({"train/loss": loss, "val/bpb": bpb}, step=step)
        run.summary["best_bpb"] = best_bpb

Every call writes directly into `RunLog` (`metrics.jsonl`, `config.json`, `result.json`,
`heartbeat.json`), registers checkpoints/visual artifacts cleanly for `nn score --visual-artifact`
and `nn ui`, scrubs secrets mechanically via `nnharness._scrub`, and never phones home.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from ._common import atomic_write_json, is_finite_real, is_reparse_or_symlink, iso_now
from ._scrub import scrub_obj, scrub_text

SCHEMA_WANDB_ARTIFACT = "nnharness.wandb_artifact/v1"
_MAX_TABLE_ROWS = 2000
_MAX_VISUAL_BYTES = 10 * 1024 * 1024
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_LOCK = threading.RLock()

# Module-level active W&B globals (mirrors `wandb.run`, `wandb.config`, `wandb.summary`)
run: Optional["WandbRun"] = None
config: "AttrDict" = None  # type: ignore[assignment]
summary: "AttrDict" = None  # type: ignore[assignment]


class AttrDict(dict):
    """Dict with attribute access matching `wandb.config` and `wandb.summary`."""

    def __init__(self, initial: Optional[Dict[str, Any]] = None, *, on_change: Optional[Callable[[], None]] = None):
        super().__init__()
        object.__setattr__(self, "_on_change", on_change)
        if isinstance(initial, dict):
            for k, v in initial.items():
                super().__setitem__(str(k), v)

    def _notify(self) -> None:
        cb = object.__getattribute__(self, "_on_change")
        if callable(cb):
            cb()

    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key: str, value: Any) -> None:
        if key == "_on_change":
            object.__setattr__(self, key, value)
            return
        self[str(key)] = value

    def __setitem__(self, key: str, value: Any) -> None:
        super().__setitem__(str(key), value)
        self._notify()

    def update(self, *args: Any, **kwargs: Any) -> None:  # type: ignore[override]
        super().update(*args, **kwargs)
        self._notify()

    def setdefaults(self, d: Dict[str, Any]) -> None:
        changed = False
        for k, v in (d or {}).items():
            if str(k) not in self:
                super().__setitem__(str(k), v)
                changed = True
        if changed:
            self._notify()

    def as_dict(self) -> Dict[str, Any]:
        return dict(self)


class Table:
    """Bounded pure-stdlib replacement for `wandb.Table`."""

    def __init__(self, columns: Sequence[str], data: Optional[Sequence[Sequence[Any]]] = None) -> None:
        self.columns: List[str] = [str(c) for c in (columns or ())]
        self.data: List[List[Any]] = []
        if data:
            for row in data:
                self.add_data(*row)

    def add_data(self, *args: Any) -> None:
        if len(self.data) >= _MAX_TABLE_ROWS:
            return
        self.data.append(list(args))

    def to_records(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for row in self.data:
            rec: Dict[str, Any] = {}
            for idx, col in enumerate(self.columns):
                rec[col] = row[idx] if idx < len(row) else None
            out.append(rec)
        return out


class Image:
    """Zero-dep replacement for `wandb.Image` wrapping a local PNG/SVG/JPG path."""

    def __init__(self, data_or_path: Any, caption: Optional[str] = None) -> None:
        self.source = data_or_path
        self.caption = str(caption) if caption is not None else None
        self.path: Optional[Path] = None
        if isinstance(data_or_path, (str, Path)):
            p = Path(data_or_path)
            if p.is_file() and not is_reparse_or_symlink(p):
                self.path = p


class Artifact:
    """Zero-dep replacement for `wandb.Artifact`."""

    def __init__(
        self,
        name: str,
        type: str = "model",  # noqa: A002
        description: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.name = _SAFE_NAME_RE.sub("_", str(name or "artifact")).strip("_") or "artifact"
        self.type = str(type or "model")
        self.description = str(description) if description is not None else ""
        self.metadata: Dict[str, Any] = dict(metadata) if isinstance(metadata, dict) else {}
        self.files: List[Dict[str, Any]] = []
        self.references: List[str] = []

    def add_file(self, local_path: Union[str, Path], name: Optional[str] = None) -> Dict[str, Any]:
        p = Path(local_path)
        entry: Dict[str, Any] = {
            "path": str(p),
            "name": str(name or p.name),
            "exists": False,
            "sha256": None,
            "size": 0,
        }
        if p.is_file() and not is_reparse_or_symlink(p):
            h = hashlib.sha256()
            sz = 0
            try:
                with open(p, "rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        sz += len(chunk)
                        h.update(chunk)
                entry["exists"] = True
                entry["sha256"] = h.hexdigest()
                entry["size"] = sz
            except OSError:
                pass
        self.files.append(entry)
        return entry

    def add_dir(self, local_path: Union[str, Path], name: Optional[str] = None) -> int:
        base = Path(local_path)
        if not base.is_dir() or is_reparse_or_symlink(base):
            return 0
        added = 0
        for child in sorted(base.rglob("*")):
            if child.is_file() and not is_reparse_or_symlink(child):
                rel = child.relative_to(base).as_posix()
                pref = f"{name}/{rel}" if name else rel
                self.add_file(child, name=pref)
                added += 1
        return added

    def add_reference(self, uri: str, name: Optional[str] = None) -> None:
        self.references.append(scrub_text(str(uri or ""), cfg={}, redact_paths=False))


def _load_runlog_class() -> Optional[Any]:
    """Locate `RunLog` from installed repo, vendored `.claude/`, or wheel `_kit_data`."""
    here = Path(__file__).resolve()
    candidates = [
        here.parent / "_kit_data" / ".claude" / "skills" / "nn-training" / "scripts" / "runlog.py",
        here.parents[2] / ".claude" / "skills" / "nn-training" / "scripts" / "runlog.py",
        Path.cwd() / ".claude" / "skills" / "nn-training" / "scripts" / "runlog.py",
    ]
    for cand in candidates:
        if cand.is_file():
            try:
                spec = importlib.util.spec_from_file_location("_nnharness_runlog_shim", str(cand))
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    cls = getattr(mod, "RunLog", None)
                    if cls is not None:
                        return cls
            except Exception:  # noqa: BLE001
                continue
    return None


def _safe_float(v: Any) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        fv = float(v)
        return fv if math.isfinite(fv) else None
    item = getattr(v, "item", None)
    if callable(item):
        try:
            fv = float(item())
            return fv if math.isfinite(fv) else None
        except Exception:  # noqa: BLE001
            return None
    return None


class _FallbackRunLog:
    """Minimal self-contained RunLog fallback when `runlog.py` cannot be imported."""

    def __init__(self, run_dir: Path, config_dict: Dict[str, Any], *, metric: Optional[str] = None) -> None:
        self.dir = Path(run_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.enabled = True
        self.metric = metric
        self.step = 0
        self.latest: Dict[str, float] = {}
        self.t0 = time.time()
        atomic_write_json(self.dir / "config.json", scrub_obj(config_dict, cfg={}, redact_paths=False))
        atomic_write_json(
            self.dir / "manifest.json",
            {
                "run_id": self.dir.name,
                "name": self.dir.name,
                "created_at": iso_now(),
                "created_ts": round(self.t0, 3),
                "source": "nnharness.wandb_shim",
            },
        )

    def log(self, step: Optional[int] = None, **metrics: Any) -> None:
        if step is not None:
            self.step = int(step)
        rec: Dict[str, Any] = {"t": round(time.time(), 3), "step": self.step}
        for k, v in metrics.items():
            fv = _safe_float(v)
            if fv is not None:
                rec[k] = fv
                self.latest[k] = fv
            elif isinstance(v, dict):
                rec[k] = scrub_obj(v, cfg={}, redact_paths=False)
        with open(self.dir / "metrics.jsonl", "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")

    def checkpoint(self, path: Union[str, Path], *, step: Optional[int] = None, value: Optional[float] = None, is_best: bool = False) -> None:
        p = Path(path)
        meta = {"path": str(p), "step": self.step if step is None else int(step), "value": value, "is_best": bool(is_best)}
        with open(self.dir / "healthy_checkpoints.jsonl", "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(meta, sort_keys=True) + "\n")

    def finish(self, state: str = "completed", reason: Optional[str] = None, metrics: Optional[Dict[str, Any]] = None) -> None:
        final = dict(self.latest)
        for k, v in (metrics or {}).items():
            fv = _safe_float(v)
            if fv is not None:
                final[k] = fv
        atomic_write_json(
            self.dir / "result.json",
            {
                "state": state,
                "reason": reason,
                "ended_at": iso_now(),
                "duration_s": round(time.time() - self.t0, 3),
                "final_step": self.step,
                "metrics": final,
            },
        )


class WandbRun:
    """Active run object returned by `wandb_shim.init(...)`."""

    def __init__(
        self,
        *,
        project: Optional[str] = None,
        name: Optional[str] = None,
        config_dict: Optional[Dict[str, Any]] = None,
        tags: Optional[Sequence[str]] = None,
        dir: Optional[Union[str, Path]] = None,  # noqa: A002
        mode: str = "offline",
        id: Optional[str] = None,  # noqa: A002
        notes: Optional[str] = None,
        group: Optional[str] = None,
        metric: Optional[str] = None,
    ) -> None:
        self.project = str(project or "default")
        self.name = str(name or id or f"run-{int(time.time())}")
        self.id = str(id or _SAFE_NAME_RE.sub("-", self.name).strip("-") or f"run-{int(time.time())}")
        self.tags: Tuple[str, ...] = tuple(str(t) for t in (tags or ()))
        self.notes = str(notes or "")
        self.group = str(group or "")
        self.mode = str(mode or "offline").lower()
        self.disabled = self.mode == "disabled"
        self._step = 0
        self._finished = False
        self._defined_metrics: Dict[str, Dict[str, Any]] = {}
        self._pending_log: Dict[str, Any] = {}
        self._alerts: List[Dict[str, Any]] = []
        self._probe: Optional[Any] = None

        base_cfg = scrub_obj(dict(config_dict or {}), cfg={}, redact_paths=False)
        if not isinstance(base_cfg, dict):
            base_cfg = {}
        self.config = AttrDict(base_cfg, on_change=self._persist_config)
        self.summary = AttrDict({}, on_change=self._persist_summary)

        # Resolve target run_dir: EXP_RUN_DIR (set by expctl launch) > NN_WANDB_SHIM_RUN_DIR > dir/runs/<id>
        env_run_dir = os.environ.get("EXP_RUN_DIR") or os.environ.get("NN_WANDB_SHIM_RUN_DIR")
        if env_run_dir:
            self.dir = Path(env_run_dir).resolve()
        else:
            root_base = Path(dir).resolve() if dir else Path.cwd().resolve()
            ts_tag = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
            slug = _SAFE_NAME_RE.sub("-", self.id).strip("-")[:48] or "run"
            self.dir = root_base / "runs" / f"{ts_tag}-{slug}"

        self._rl: Any = None
        if not self.disabled:
            self.dir.mkdir(parents=True, exist_ok=True)
            rl_cls = _load_runlog_class()
            if rl_cls is not None:
                try:
                    self._rl = rl_cls(
                        run_dir=self.dir,
                        config=self.config.as_dict(),
                        metric=metric,
                    )
                except Exception:  # noqa: BLE001
                    self._rl = _FallbackRunLog(self.dir, self.config.as_dict(), metric=metric)
            else:
                self._rl = _FallbackRunLog(self.dir, self.config.as_dict(), metric=metric)
            self._write_manifest_tags()

    def _write_manifest_tags(self) -> None:
        if self.disabled:
            return
        mp = self.dir / "manifest.json"
        existing: Dict[str, Any] = {}
        if mp.is_file():
            try:
                loaded = json.loads(mp.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except (OSError, ValueError):
                existing = {}
        tags_map = dict(existing.get("tags") or {}) if isinstance(existing.get("tags"), dict) else {}
        tags_map.setdefault("project", self.project)
        if self.group:
            tags_map.setdefault("group", self.group)
        for idx, t in enumerate(self.tags):
            if "=" in t:
                tk, tv = t.split("=", 1)
                tags_map[tk.strip()] = tv.strip()
            else:
                tags_map[f"tag_{idx}"] = t
        existing.setdefault("run_id", self.dir.name)
        existing["name"] = self.name
        existing["tags"] = scrub_obj(tags_map, cfg={}, redact_paths=False)
        existing.setdefault("created_at", iso_now())
        existing.setdefault("created_ts", round(time.time(), 3))
        if self.notes:
            existing["notes"] = scrub_text(self.notes, cfg={}, redact_paths=False)[:512]
        existing["wandb_shim"] = True
        atomic_write_json(mp, existing)

    def _persist_config(self) -> None:
        if self.disabled or not hasattr(self, "dir"):
            return
        try:
            atomic_write_json(self.dir / "config.json", scrub_obj(self.config.as_dict(), cfg={}, redact_paths=False))
        except OSError:
            pass

    def _persist_summary(self) -> None:
        if self.disabled or not hasattr(self, "dir"):
            return
        try:
            atomic_write_json(self.dir / "wandb_summary.json", scrub_obj(self.summary.as_dict(), cfg={}, redact_paths=False))
        except OSError:
            pass

    @property
    def step(self) -> int:
        return self._step

    def define_metric(
        self,
        name: str,
        step_metric: Optional[str] = None,
        summary: Optional[str] = None,  # noqa: A002
        goal: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        spec = {
            "name": str(name),
            "step_metric": str(step_metric) if step_metric else None,
            "summary": str(summary) if summary else None,
            "goal": str(goal) if goal else None,
        }
        self._defined_metrics[str(name)] = spec
        return spec

    def watch(self, models: Any, *, log_freq: int = 20, **kwargs: Any) -> None:
        """Attach lightweight `TorchPathologyProbe` when a PyTorch-like model is passed."""
        if self.disabled:
            return
        target = models[0] if isinstance(models, (list, tuple)) and models else models
        if target is None or not hasattr(target, "named_parameters"):
            return
        try:
            from .callbacks import TorchPathologyProbe
            self._probe = TorchPathologyProbe(target, every_n_steps=max(1, int(log_freq)), rl=self._rl)
        except Exception:  # noqa: BLE001
            self._probe = None

    def _handle_table(self, key: str, tbl: Table, step: int) -> None:
        if self.disabled:
            return
        tdir = self.dir / "tables"
        tdir.mkdir(parents=True, exist_ok=True)
        safe_k = _SAFE_NAME_RE.sub("_", str(key)).strip("_") or "table"
        out_p = tdir / f"{safe_k}_step_{step}.jsonl"
        recs = scrub_obj(tbl.to_records(), cfg={}, redact_paths=False)
        with open(out_p, "w", encoding="utf-8", newline="\n") as fh:
            for row in recs:
                fh.write(json.dumps(row, sort_keys=True) + "\n")

    def _handle_image(self, key: str, img: Image, step: int) -> None:
        if self.disabled or img.path is None:
            return
        try:
            if img.path.stat().st_size > _MAX_VISUAL_BYTES:
                return
        except OSError:
            return
        vdir = self.dir / "visual_artifacts"
        vdir.mkdir(parents=True, exist_ok=True)
        safe_k = _SAFE_NAME_RE.sub("_", str(key)).strip("_") or "image"
        ext = img.path.suffix.lower() if img.path.suffix.lower() in (".png", ".svg", ".jpg", ".jpeg", ".webp") else ".png"
        dest = vdir / f"{safe_k}_step_{step}{ext}"
        try:
            shutil.copy2(str(img.path), str(dest))
        except OSError:
            return

    def log(self, data: Dict[str, Any], step: Optional[int] = None, commit: bool = True) -> None:
        if self.disabled or not isinstance(data, dict):
            return
        if step is not None:
            self._step = int(step)
        elif commit:
            self._step += 1

        self._pending_log.update(data)
        if not commit:
            return

        payload = dict(self._pending_log)
        self._pending_log.clear()
        clean_metrics: Dict[str, Any] = {}
        for k, v in payload.items():
            ks = str(k)
            if isinstance(v, Table):
                self._handle_table(ks, v, self._step)
                continue
            if isinstance(v, Image):
                self._handle_image(ks, v, self._step)
                continue
            if isinstance(v, dict) and ks in ("timing_split", "moe", "layers", "attn", "logits", "quant", "fp8", "fp4", "nvfp4", "rlvr", "rl"):
                clean_metrics[ks] = scrub_obj(v, cfg={}, redact_paths=False)
                continue
            fv = _safe_float(v)
            if fv is not None:
                clean_metrics[ks] = fv
                super(AttrDict, self.summary).__setitem__(ks, fv)

        if self._rl is not None and clean_metrics:
            self._rl.log(self._step, **clean_metrics)
        if self._probe is not None:
            try:
                self._probe.step(self._step, log=True)
            except Exception:  # noqa: BLE001
                pass

    def alert(self, title: str, text: str, level: str = "INFO", **kwargs: Any) -> Dict[str, Any]:
        rec = {
            "ts": round(time.time(), 3),
            "at": iso_now(),
            "step": self._step,
            "level": str(level or "INFO").upper(),
            "title": scrub_text(str(title or ""), cfg={}, redact_paths=False)[:200],
            "text": scrub_text(str(text or ""), cfg={}, redact_paths=False)[:1000],
        }
        self._alerts.append(rec)
        if not self.disabled:
            try:
                with open(self.dir / "wandb_alerts.jsonl", "a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(rec, sort_keys=True) + "\n")
            except OSError:
                pass
        return rec

    def save(self, glob_str: Union[str, Path], base_path: Optional[Union[str, Path]] = None, **kwargs: Any) -> List[str]:
        if self.disabled:
            return []
        saved: List[str] = []
        p = Path(glob_str)
        dest_dir = self.dir / "files"
        dest_dir.mkdir(parents=True, exist_ok=True)
        if p.is_file() and not is_reparse_or_symlink(p):
            dest = dest_dir / p.name
            try:
                shutil.copy2(str(p), str(dest))
                saved.append(str(dest))
            except OSError:
                pass
        return saved

    def log_artifact(self, artifact_or_path: Union[Artifact, str, Path], name: Optional[str] = None, type: Optional[str] = None, aliases: Optional[Sequence[str]] = None) -> Dict[str, Any]:  # noqa: A002
        art = artifact_or_path if isinstance(artifact_or_path, Artifact) else Artifact(name or Path(artifact_or_path).stem, type=type or "model")
        if not isinstance(artifact_or_path, Artifact):
            p = Path(artifact_or_path)
            if p.is_dir():
                art.add_dir(p)
            else:
                art.add_file(p)
        rec = {
            "schema": SCHEMA_WANDB_ARTIFACT,
            "run_id": self.dir.name,
            "step": self._step,
            "name": art.name,
            "type": art.type,
            "aliases": [str(a) for a in (aliases or ())],
            "description": scrub_text(art.description, cfg={}, redact_paths=False)[:400],
            "metadata": scrub_obj(art.metadata, cfg={}, redact_paths=False),
            "files": art.files,
            "references": art.references,
            "recorded_at": iso_now(),
        }
        if not self.disabled:
            try:
                with open(self.dir / "artifacts_manifest.jsonl", "a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(rec, sort_keys=True) + "\n")
            except OSError:
                pass
            if art.type in ("model", "checkpoint") and art.files and self._rl is not None:
                is_best = any(str(a).lower() in ("best", "latest") for a in (aliases or ()))
                first_ok = next((f for f in art.files if f.get("exists")), None)
                if first_ok:
                    try:
                        self._rl.checkpoint(first_ok["path"], step=self._step, is_best=is_best)
                    except Exception:  # noqa: BLE001
                        pass
        return rec

    def finish(self, exit_code: Optional[int] = 0, quiet: Optional[bool] = None) -> None:
        if self._finished:
            return
        self._finished = True
        if self._pending_log and not self.disabled:
            self.log({}, step=self._step, commit=True)
        if not self.disabled:
            self._persist_config()
            self._persist_summary()
            if self._rl is not None:
                state = "completed" if (exit_code is None or int(exit_code) == 0) else "failed"
                reason = None if state == "completed" else f"wandb.finish(exit_code={exit_code})"
                num_summary = {k: v for k, v in self.summary.items() if is_finite_real(v)}
                try:
                    self._rl.finish(state=state, reason=reason, metrics=num_summary)
                except Exception:  # noqa: BLE001
                    pass
        with _LOCK:
            global run, config, summary
            if run is self:
                run = None
                config = AttrDict({})
                summary = AttrDict({})

    def __enter__(self) -> "WandbRun":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        self.finish(exit_code=0 if exc_type is None else 1)
        return False


config = AttrDict({})
summary = AttrDict({})


def login(*args: Any, **kwargs: Any) -> bool:
    """Offline/local-first no-op matching `wandb.login()` (never contacts external servers)."""
    return True


def init(
    project: Optional[str] = None,
    name: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,  # noqa: A002
    tags: Optional[Sequence[str]] = None,
    dir: Optional[Union[str, Path]] = None,  # noqa: A002
    mode: str = "offline",
    reinit: bool = False,
    id: Optional[str] = None,  # noqa: A002
    notes: Optional[str] = None,
    group: Optional[str] = None,
    metric: Optional[str] = None,
    **kwargs: Any,
) -> WandbRun:
    """Drop-in replacement for `wandb.init(...)` backed locally by `RunLog`."""
    global run
    with _LOCK:
        if run is not None and not reinit:
            run.finish(exit_code=0)
        new_run = WandbRun(
            project=project,
            name=name,
            config_dict=config,
            tags=tags,
            dir=dir,
            mode=mode,
            id=id,
            notes=notes,
            group=group,
            metric=metric,
        )
        run = new_run
        globals()["config"] = new_run.config
        globals()["summary"] = new_run.summary
        return new_run


def log(data: Dict[str, Any], step: Optional[int] = None, commit: bool = True) -> None:
    if run is None:
        raise RuntimeError("nnharness.wandb_shim: call wandb.init() before wandb.log()")
    run.log(data, step=step, commit=commit)


def define_metric(name: str, **kwargs: Any) -> Dict[str, Any]:
    if run is None:
        return {"name": str(name)}
    return run.define_metric(name, **kwargs)


def watch(models: Any, **kwargs: Any) -> None:
    if run is not None:
        run.watch(models, **kwargs)


def alert(title: str, text: str, level: str = "INFO", **kwargs: Any) -> Dict[str, Any]:
    if run is None:
        return {"title": title, "text": text, "level": level}
    return run.alert(title, text, level=level, **kwargs)


def save(glob_str: Union[str, Path], **kwargs: Any) -> List[str]:
    if run is None:
        return []
    return run.save(glob_str, **kwargs)


def log_artifact(artifact_or_path: Union[Artifact, str, Path], **kwargs: Any) -> Dict[str, Any]:
    if run is None:
        raise RuntimeError("nnharness.wandb_shim: call wandb.init() before wandb.log_artifact()")
    return run.log_artifact(artifact_or_path, **kwargs)


def finish(exit_code: Optional[int] = 0, quiet: Optional[bool] = None) -> None:
    if run is not None:
        run.finish(exit_code=exit_code, quiet=quiet)


__all__ = [
    "SCHEMA_WANDB_ARTIFACT",
    "AttrDict",
    "Artifact",
    "Image",
    "Table",
    "WandbRun",
    "run",
    "config",
    "summary",
    "login",
    "init",
    "log",
    "define_metric",
    "watch",
    "alert",
    "save",
    "log_artifact",
    "finish",
]
