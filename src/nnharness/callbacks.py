"""One-line lazy-imported framework callbacks and lightweight training pathology probes (`nnharness.callbacks`).

100% pure Python 3.8+ stdlib at import time — ZERO required third-party dependencies.
Optional frameworks (`torch`, `transformers`, `trl`, `lightning`, `jax`, `mlx`) are imported
lazily only inside the specific adapter function when invoked, with clean duck-typed base
fallback so adapters work both in live trainer loops and lightweight unit harnesses.

Adapters:
  - `hf_callback(rl)`: HuggingFace `transformers.Trainer` callback (`grad_norm`, `lr`, `tokens_per_sec`,
    `timing_split`, healthy checkpoint SHA registration, `should_stop()`).
  - `trl_callback(rl)`: HuggingFace TRL (`GRPOTrainer` / `DPOTrainer` / `SFTTrainer`) callback logging
    reward mean/std, `zero_adv_group_frac`, KL, completion length, `clip_frac`, and checkpoints.
  - `lightning_callback(rl)`: PyTorch Lightning callback logging `grad_norm`, `lr`, `tokens_per_sec`,
    `timing_split`, and healthy checkpoint SHAs.
  - `torchtitan_metrics_hook(rl)`: Distributed straggler collector (`per_rank_step_ms`) + healthy
    checkpoint SHA registration.
  - `jax_host_callback(rl)`: Non-blocking async host-thread metric logger safe for `jax.debug.callback`.
  - `mlx_callback(rl)`: Apple Silicon Metal unified memory + tokens/sec logger.
  - `TorchPathologyProbe`: Low-overhead every-N-steps probe collecting layerwise `||dW||/||W||`,
    activation RMS, MoE router load histograms, and FP8 amax underflow/saturation fractions.
"""
from __future__ import annotations

import math
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Tuple

__all__ = [
    "hf_callback",
    "trl_callback",
    "lightning_callback",
    "torchtitan_metrics_hook",
    "jax_host_callback",
    "mlx_callback",
    "TorchPathologyProbe",
]


def _to_float(v: Any) -> Optional[float]:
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


def _resolve_ckpt_file(path: Any) -> Optional[Path]:
    if not path:
        return None
    p = Path(str(path))
    if p.is_file():
        return p
    if p.is_dir():
        for pat in (
            "model.safetensors",
            "adapter_model.safetensors",
            "pytorch_model.bin",
            "*.safetensors",
            "*.pt",
            "*.ckpt",
        ):
            hits = sorted(p.glob(pat))
            if hits and hits[0].is_file():
                return hits[0]
    return None


def _try_register_healthy_ckpt(rl: Any, path: Any, *, step: Optional[int] = None, grad_norm: Optional[float] = None) -> None:
    rec_fn = getattr(rl, "record_healthy_checkpoint", None)
    if not callable(rec_fn):
        return
    if getattr(rl, "nonfinite", None):
        return
    fp = _resolve_ckpt_file(path)
    if fp is None:
        return
    try:
        rec_fn(fp, step=step, grad_norm=grad_norm)
    except OSError:
        pass


def _hf_base_class() -> type:
    try:
        from transformers import TrainerCallback  # type: ignore

        return TrainerCallback
    except ImportError:
        return object


def _lightning_base_class() -> type:
    try:
        from lightning.pytorch.callbacks import Callback  # type: ignore

        return Callback
    except ImportError:
        try:
            from pytorch_lightning.callbacks import Callback  # type: ignore

            return Callback
        except ImportError:
            return object


def _extract_numeric_logs(logs: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in (logs or {}).items():
        if k == "timing_split" and isinstance(v, dict):
            out["timing_split"] = v
            continue
        fv = _to_float(v)
        if fv is not None:
            out[str(k)] = fv
    if "learning_rate" in out and "lr" not in out:
        out["lr"] = out["learning_rate"]
    for tkey in ("train_tokens_per_second", "tokens_per_second", "tok_per_s"):
        if tkey in out and "tokens_per_sec" not in out:
            out["tokens_per_sec"] = out[tkey]
    return out


# ---------------------------------------------------------------------- HuggingFace & TRL callbacks

def hf_callback(rl: Any) -> Any:
    """Return a HuggingFace `transformers.TrainerCallback` wired to `rl` (lazy-imports `transformers`)."""
    base_cls = _hf_base_class()

    class _RunLogHFCallback(base_cls):  # type: ignore[misc,valid-type]
        def __init__(self) -> None:
            self._step_t0: Optional[float] = None
            self._last_step_ms: Optional[float] = None
            self._last_grad_norm: Optional[float] = None

        def on_train_begin(self, args: Any, state: Any, control: Any, **kwargs: Any) -> None:
            if getattr(state, "max_steps", 0):
                rl.total_steps = state.max_steps

        def on_step_begin(self, args: Any, state: Any, control: Any, **kwargs: Any) -> None:
            self._step_t0 = time.perf_counter()

        def on_log(self, args: Any, state: Any, control: Any, logs: Optional[Dict[str, Any]] = None, **kwargs: Any) -> None:
            vals = _extract_numeric_logs(logs)
            if "grad_norm" in vals and math.isfinite(float(vals["grad_norm"])):
                self._last_grad_norm = float(vals["grad_norm"])
            if self._last_step_ms is not None and "timing_split" not in vals:
                vals["timing_split"] = {"step_ms": round(self._last_step_ms, 4)}
            if vals:
                rl.log_dict(getattr(state, "global_step", 0), vals, epoch=getattr(state, "epoch", None))

        def on_evaluate(self, args: Any, state: Any, control: Any, metrics: Optional[Dict[str, Any]] = None, **kwargs: Any) -> None:
            vals = _extract_numeric_logs(metrics)
            if vals:
                rl.log_dict(getattr(state, "global_step", 0), vals, epoch=getattr(state, "epoch", None))

        def on_save(self, args: Any, state: Any, control: Any, **kwargs: Any) -> None:
            gstep = getattr(state, "global_step", 0)
            out_dir = getattr(args, "output_dir", ".")
            path = os.path.join(str(out_dir), f"checkpoint-{gstep}")
            best = getattr(state, "best_model_checkpoint", None)
            is_best = bool(best) and os.path.normpath(str(best)) == os.path.normpath(path)
            metric = getattr(args, "metric_for_best_model", None)
            if metric and not str(metric).startswith("eval_"):
                metric = "eval_" + str(metric)
            rl.checkpoint(
                path,
                step=gstep,
                value=getattr(state, "best_metric", None) if is_best else None,
                is_best=is_best,
                metric=metric,
            )
            _try_register_healthy_ckpt(rl, path, step=gstep, grad_norm=self._last_grad_norm)

        def on_step_end(self, args: Any, state: Any, control: Any, **kwargs: Any) -> None:
            if self._step_t0 is not None:
                self._last_step_ms = max(0.0, (time.perf_counter() - self._step_t0) * 1000.0)
                self._step_t0 = None
            if rl.should_stop():
                control.should_save = True
                control.should_training_stop = True

    return _RunLogHFCallback()


_TRL_ALIASES: Dict[str, Sequence[str]] = {
    "reward_mean": ("reward", "rewards/mean", "rewards/chosen", "train/reward"),
    "reward_std": ("reward_std", "rewards/std", "train/reward_std"),
    "zero_adv_group_frac": ("frac_reward_zero_std", "zero_adv_group_frac", "grpo/zero_adv_group_frac"),
    "kl": ("kl", "objective/kl", "kl_div", "train/kl"),
    "completion_length": ("completion_length", "completions/mean_length", "mean_completion_length", "response_length"),
    "clip_frac": ("clip_ratio", "clip_frac", "clip_ratio/region_mean", "ppo/clipfrac", "ppo/policy/clipfrac"),
}


def trl_callback(rl: Any) -> Any:
    """Return a TRL (`GRPOTrainer`/`DPOTrainer`/`SFTTrainer`) callback normalizing RLVR metrics into `rl`."""
    inner = hf_callback(rl)
    base_cls = _hf_base_class()

    class _RunLogTRLCallback(base_cls):  # type: ignore[misc,valid-type]
        def on_train_begin(self, args: Any, state: Any, control: Any, **kwargs: Any) -> None:
            inner.on_train_begin(args, state, control, **kwargs)

        def on_step_begin(self, args: Any, state: Any, control: Any, **kwargs: Any) -> None:
            inner.on_step_begin(args, state, control, **kwargs)

        def on_log(self, args: Any, state: Any, control: Any, logs: Optional[Dict[str, Any]] = None, **kwargs: Any) -> None:
            raw = dict(logs or {})
            enriched = dict(raw)
            for canonical, aliases in _TRL_ALIASES.items():
                if canonical in enriched:
                    continue
                for alias in aliases:
                    if alias in raw and _to_float(raw[alias]) is not None:
                        enriched[canonical] = raw[alias]
                        break
            inner.on_log(args, state, control, logs=enriched, **kwargs)

        def on_evaluate(self, args: Any, state: Any, control: Any, metrics: Optional[Dict[str, Any]] = None, **kwargs: Any) -> None:
            inner.on_evaluate(args, state, control, metrics=metrics, **kwargs)

        def on_save(self, args: Any, state: Any, control: Any, **kwargs: Any) -> None:
            inner.on_save(args, state, control, **kwargs)

        def on_step_end(self, args: Any, state: Any, control: Any, **kwargs: Any) -> None:
            inner.on_step_end(args, state, control, **kwargs)

    return _RunLogTRLCallback()


# ---------------------------------------------------------------------- PyTorch Lightning callback

def lightning_callback(rl: Any, every_n_steps: int = 50) -> Any:
    """Return a PyTorch Lightning callback wired to `rl` (lazy-imports `lightning`/`pytorch_lightning`)."""
    base_cls = _lightning_base_class()

    def _collect(trainer: Any, step_ms: Optional[float] = None) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for k, v in dict(getattr(trainer, "callback_metrics", {}) or {}).items():
            fv = _to_float(v)
            if fv is not None:
                out[str(k)] = fv
        if "lr" not in out:
            try:
                opts = getattr(trainer, "optimizers", None) or []
                if opts and getattr(opts[0], "param_groups", None):
                    lr_val = _to_float(opts[0].param_groups[0].get("lr"))
                    if lr_val is not None and math.isfinite(lr_val):
                        out["lr"] = lr_val
            except (AttributeError, IndexError, TypeError, ValueError):
                pass
        if step_ms is not None and math.isfinite(step_ms):
            out["timing_split"] = {"step_ms": round(step_ms, 4)}
        return out

    def _sync_ckpts(trainer: Any, last_grad_norm: Optional[float] = None) -> None:
        gstep = getattr(trainer, "global_step", 0)
        for cb in getattr(trainer, "checkpoint_callbacks", []) or []:
            best = getattr(cb, "best_model_path", "")
            if best:
                rl.checkpoint(
                    best,
                    step=gstep,
                    value=_to_float(getattr(cb, "best_model_score", None)),
                    is_best=True,
                    metric=getattr(cb, "monitor", None),
                )
                _try_register_healthy_ckpt(rl, best, step=gstep, grad_norm=last_grad_norm)
            last = getattr(cb, "last_model_path", "")
            if last:
                rl.last_ckpt = {"path": last, "step": gstep, "ts": round(time.time(), 3)}

    class _RunLogLightningCallback(base_cls):  # type: ignore[misc,valid-type]
        def __init__(self) -> None:
            self._batch_t0: Optional[float] = None
            self._last_grad_norm: Optional[float] = None

        def on_fit_start(self, trainer: Any, pl_module: Any) -> None:
            try:
                est = trainer.estimated_stepping_batches
                if est and math.isfinite(float(est)):
                    rl.total_steps = int(est)
            except Exception:  # noqa: BLE001
                pass

        def on_train_batch_start(self, trainer: Any, pl_module: Any, batch: Any, batch_idx: int) -> None:
            self._batch_t0 = time.perf_counter()

        def on_train_batch_end(self, trainer: Any, pl_module: Any, outputs: Any, batch: Any, batch_idx: int) -> None:
            step_ms = max(0.0, (time.perf_counter() - self._batch_t0) * 1000.0) if self._batch_t0 is not None else None
            self._batch_t0 = None
            gstep = getattr(trainer, "global_step", 0)
            if gstep % max(1, int(every_n_steps)) == 0:
                m = _collect(trainer, step_ms=step_ms)
                if "grad_norm" in m and math.isfinite(float(m["grad_norm"])):
                    self._last_grad_norm = float(m["grad_norm"])
                rl.log_dict(gstep, m, epoch=getattr(trainer, "current_epoch", None))
            if rl.should_stop():
                trainer.should_stop = True

        def on_validation_end(self, trainer: Any, pl_module: Any) -> None:
            if getattr(trainer, "sanity_checking", False):
                return
            rl.log_dict(getattr(trainer, "global_step", 0), _collect(trainer), epoch=getattr(trainer, "current_epoch", None))
            _sync_ckpts(trainer, last_grad_norm=self._last_grad_norm)

        def on_train_epoch_start(self, trainer: Any, pl_module: Any) -> None:
            _sync_ckpts(trainer, last_grad_norm=self._last_grad_norm)

        def on_fit_end(self, trainer: Any, pl_module: Any) -> None:
            _sync_ckpts(trainer, last_grad_norm=self._last_grad_norm)

    return _RunLogLightningCallback()


# ---------------------------------------------------------------------- TorchTitan distributed metrics hook

def torchtitan_metrics_hook(rl: Any, *, gather_ranks: bool = True) -> Any:
    """Return a TorchTitan / distributed trainer hook collecting `per_rank_step_ms` stragglers + healthy ckpt SHAs."""

    class _TorchTitanMetricsHook:
        def __init__(self) -> None:
            self._last_grad_norm: Optional[float] = None

        def _maybe_gather_step_ms(self, local_step_ms: float) -> Any:
            if not gather_ranks:
                return [round(local_step_ms, 4)]
            torch = sys.modules.get("torch")
            dist = getattr(torch, "distributed", None) if torch is not None else None
            if dist is not None and getattr(dist, "is_available", lambda: False)() and getattr(dist, "is_initialized", lambda: False)():
                try:
                    ws = int(dist.get_world_size())
                    gathered: List[Any] = [None] * ws
                    dist.all_gather_object(gathered, round(float(local_step_ms), 4))
                    return [float(x) for x in gathered if _to_float(x) is not None]
                except Exception:  # noqa: BLE001
                    pass
            return [round(local_step_ms, 4)]

        def log_step(
            self,
            step: int,
            metrics: Dict[str, Any],
            *,
            local_step_ms: Optional[float] = None,
            per_rank_step_ms: Any = None,
            timing_split: Optional[Dict[str, float]] = None,
            epoch: Optional[int] = None,
        ) -> Dict[str, Any]:
            payload = _extract_numeric_logs(metrics)
            if "grad_norm" in payload and math.isfinite(float(payload["grad_norm"])):
                self._last_grad_norm = float(payload["grad_norm"])
            if per_rank_step_ms is not None:
                payload["per_rank_step_ms"] = per_rank_step_ms
            elif local_step_ms is not None:
                fv = _to_float(local_step_ms)
                if fv is not None and math.isfinite(fv):
                    payload["per_rank_step_ms"] = self._maybe_gather_step_ms(fv)
            if timing_split:
                payload["timing_split"] = timing_split
            rl.log(step, epoch=epoch, **payload)
            return payload

        def on_checkpoint(
            self,
            path: Any,
            *,
            step: Optional[int] = None,
            grad_norm: Optional[float] = None,
            is_best: bool = False,
            value: Optional[float] = None,
            metric: Optional[str] = None,
        ) -> None:
            gn = grad_norm if grad_norm is not None else self._last_grad_norm
            rl.checkpoint(path, step=step, value=value, is_best=is_best, metric=metric)
            _try_register_healthy_ckpt(rl, path, step=step, grad_norm=gn)

        def should_stop(self) -> bool:
            return bool(rl.should_stop())

    return _TorchTitanMetricsHook()


# ---------------------------------------------------------------------- JAX async non-blocking host callback

def jax_host_callback(rl: Any, *, max_queue: int = 256) -> Any:
    """Return a non-blocking async host-thread metric logger safe for `jax.debug.callback`."""

    class _JaxHostCallback:
        def __init__(self) -> None:
            self._q: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue(maxsize=max(1, int(max_queue)))
            self._closed = False
            self.dropped = 0
            self.logged = 0
            self._worker = threading.Thread(target=self._run, name="nnharness-jax-logger", daemon=True)
            self._worker.start()

        def _run(self) -> None:
            while True:
                item = self._q.get()
                try:
                    if item is None:
                        return
                    rl.log(
                        item["step"],
                        epoch=item.get("epoch"),
                        **item["metrics"],
                    )
                    self.logged += 1
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    self._q.task_done()

        def enqueue(
            self,
            step: Any,
            metrics: Dict[str, Any],
            *,
            epoch: Optional[Any] = None,
            timing_split: Optional[Dict[str, float]] = None,
        ) -> bool:
            """Non-blocking enqueue of host-side scalars (drops if queue is full so device step never stalls)."""
            if self._closed:
                return False
            st_f = _to_float(step)
            st_i = int(st_f) if (st_f is not None and math.isfinite(st_f)) else None
            payload = _extract_numeric_logs(metrics)
            if timing_split:
                payload["timing_split"] = dict(timing_split)
            ep_f = _to_float(epoch)
            rec = {"step": st_i, "epoch": ep_f, "metrics": payload}
            try:
                self._q.put_nowait(rec)
                return True
            except queue.Full:
                self.dropped += 1
                return False

        def tap_fn(self) -> Callable[[Any, Dict[str, Any]], None]:
            """Return a callable suitable for `jax.debug.callback(cb.tap_fn(), step, metrics)`."""
            def _tap(step: Any, metrics: Dict[str, Any]) -> None:
                self.enqueue(step, metrics)
            return _tap

        def flush(self, timeout_s: float = 5.0) -> bool:
            deadline = time.monotonic() + max(0.05, float(timeout_s))
            while not self._q.empty() and time.monotonic() < deadline:
                time.sleep(0.005)
            # Wait for any in-flight item to finish writing
            done = threading.Event()

            def _joiner() -> None:
                self._q.join()
                done.set()

            t = threading.Thread(target=_joiner, daemon=True)
            t.start()
            return done.wait(timeout=max(0.05, deadline - time.monotonic()))

        def close(self, timeout_s: float = 5.0) -> None:
            if self._closed:
                return
            self._closed = True
            self.flush(timeout_s=timeout_s)
            try:
                self._q.put_nowait(None)
            except queue.Full:
                pass
            self._worker.join(timeout=max(0.1, float(timeout_s)))

        def __enter__(self) -> "_JaxHostCallback":
            return self

        def __exit__(self, et: Any, ev: Any, tb: Any) -> Literal[False]:
            self.close()
            return False

    return _JaxHostCallback()


# ---------------------------------------------------------------------- Apple Silicon MLX callback

def mlx_callback(rl: Any, *, mlx_mod: Any = None) -> Any:
    """Return an Apple Silicon MLX step callback logging Metal unified memory & tokens/sec."""

    class _MlxCallback:
        def __init__(self) -> None:
            self._step_t0: Optional[float] = None
            self._mlx = mlx_mod

        def _get_mlx(self) -> Any:
            if self._mlx is not None:
                return self._mlx
            mx = sys.modules.get("mlx.core")
            if mx is None:
                try:
                    import mlx.core as mx  # type: ignore
                except ImportError:
                    return None
            self._mlx = mx
            return mx

        def start_step(self) -> None:
            self._step_t0 = time.perf_counter()

        def end_step(
            self,
            step: int,
            *,
            loss: Optional[Any] = None,
            tokens: Optional[int] = None,
            lr: Optional[Any] = None,
            grad_norm: Optional[Any] = None,
            epoch: Optional[int] = None,
            extra: Optional[Dict[str, Any]] = None,
        ) -> Dict[str, Any]:
            mx = self._get_mlx()
            if mx is not None and hasattr(mx, "synchronize"):
                try:
                    mx.synchronize()
                except Exception:  # noqa: BLE001
                    pass
            dt_s = max(1e-9, time.perf_counter() - self._step_t0) if self._step_t0 is not None else None
            self._step_t0 = None
            payload: Dict[str, Any] = _extract_numeric_logs(extra)
            if loss is not None:
                lv = _to_float(loss)
                if lv is not None:
                    payload["train/loss"] = lv
            if lr is not None:
                lrv = _to_float(lr)
                if lrv is not None:
                    payload["lr"] = lrv
            if grad_norm is not None:
                gv = _to_float(grad_norm)
                if gv is not None:
                    payload["grad_norm"] = gv
            if dt_s is not None:
                payload["timing_split"] = {"step_ms": round(dt_s * 1000.0, 4)}
                if tokens is not None and int(tokens) > 0:
                    payload["tokens_per_sec"] = round(float(tokens) / dt_s, 2)
            if mx is not None:
                try:
                    if hasattr(mx, "get_active_memory"):
                        payload["metal_active_gb"] = round(float(mx.get_active_memory()) / 1e9, 4)
                    if hasattr(mx, "get_peak_memory"):
                        payload["metal_peak_gb"] = round(float(mx.get_peak_memory()) / 1e9, 4)
                    if hasattr(mx, "get_cache_memory"):
                        payload["metal_cache_gb"] = round(float(mx.get_cache_memory()) / 1e9, 4)
                except Exception:  # noqa: BLE001
                    pass
            rl.log(step, epoch=epoch, **payload)
            return payload

    return _MlxCallback()


# ---------------------------------------------------------------------- Lightweight TorchPathologyProbe

def _tensor_l2_norm(t: Any) -> Optional[float]:
    """Compute L2 norm of a PyTorch tensor or nested Python list/sequence with zero graph allocation."""
    if t is None:
        return None
    norm_fn = getattr(t, "norm", None)
    if callable(norm_fn):
        try:
            src = t.detach() if hasattr(t, "detach") else t
            torch_mod = sys.modules.get("torch")
            f32 = getattr(torch_mod, "float32", None) if torch_mod is not None else None
            if f32 is not None:
                try:
                    val = _to_float(src.norm(dtype=f32))
                    if val is not None and math.isfinite(val):
                        return val
                except TypeError:
                    pass
            if hasattr(src, "float"):
                src = src.float()
            val = _to_float(src.norm())
            if val is not None and math.isfinite(val):
                return val
        except Exception:  # noqa: BLE001
            pass
    # Pure-Python fallback for lightweight mock tensors
    vals: List[float] = []

    def _walk(x: Any) -> None:
        if isinstance(x, (list, tuple)):
            for el in x:
                _walk(el)
        else:
            fv = _to_float(x)
            if fv is not None and math.isfinite(fv):
                vals.append(fv)

    _walk(t)
    if not vals:
        return None
    return math.sqrt(sum(v * v for v in vals))


def _tensor_diff_norm(a: Any, b: Any) -> Optional[float]:
    try:
        sa = a.detach() if hasattr(a, "detach") else a
        sb = b.detach() if hasattr(b, "detach") else b
        if hasattr(sa, "float") and hasattr(sb, "float"):
            return _tensor_l2_norm(sa.float() - sb.float())
        return _tensor_l2_norm(sa - sb)
    except Exception:  # noqa: BLE001
        pass
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)) and len(a) == len(b):
        sq = 0.0
        for x, y in zip(a, b):
            fx, fy = _to_float(x), _to_float(y)
            if fx is None or fy is None:
                return None
            d = fx - fy
            sq += d * d
        return math.sqrt(sq)
    return None


def _tensor_l2_norm_scalar(t: Any) -> Any:
    """Return a 0-D PyTorch tensor (no GPU->CPU sync) when possible, else a Python float or None."""
    if t is None:
        return None
    norm_fn = getattr(t, "norm", None)
    if callable(norm_fn):
        try:
            src = t.detach() if hasattr(t, "detach") else t
            torch_mod = sys.modules.get("torch")
            f32 = getattr(torch_mod, "float32", None) if torch_mod is not None else None
            if f32 is not None:
                try:
                    return src.norm(dtype=f32)
                except TypeError:
                    pass
            if hasattr(src, "float"):
                src = src.float()
            return src.norm()
        except Exception:  # noqa: BLE001
            pass
    return _tensor_l2_norm(t)


def _tensor_diff_norm_scalar(a: Any, b: Any) -> Any:
    try:
        sa = a.detach() if hasattr(a, "detach") else a
        sb = b.detach() if hasattr(b, "detach") else b
        torch_mod = sys.modules.get("torch")
        f32 = getattr(torch_mod, "float32", None) if torch_mod is not None else None
        diff = sa - sb
        if f32 is not None and hasattr(diff, "norm"):
            try:
                return diff.norm(dtype=f32)
            except TypeError:
                pass
        if hasattr(sa, "float") and hasattr(sb, "float"):
            return (sa.float() - sb.float()).norm()
        return _tensor_l2_norm_scalar(diff)
    except Exception:  # noqa: BLE001
        return _tensor_diff_norm(a, b)


def _materialize_scalars(items: Sequence[Any]) -> List[Optional[float]]:
    """Convert a batch of 0-D torch tensors / Python numbers to floats with at most ONE GPU->CPU sync."""
    if not items:
        return []
    torch_mod = sys.modules.get("torch")
    tensor_cls = getattr(torch_mod, "Tensor", None) if torch_mod is not None else None
    if tensor_cls is not None and torch_mod is not None and hasattr(torch_mod, "stack"):
        t_indices = [i for i, x in enumerate(items) if isinstance(x, tensor_cls) and getattr(x, "ndim", -1) == 0]
        if t_indices:
            out: List[Optional[float]] = [None] * len(items)
            try:
                stacked = torch_mod.stack([items[i].float() for i in t_indices]).cpu().tolist()
                for idx, val in zip(t_indices, stacked):
                    fv = float(val)
                    out[idx] = fv if math.isfinite(fv) else None
                t_set = set(t_indices)
                for i, x in enumerate(items):
                    if i not in t_set:
                        fv_opt = _to_float(x)
                        out[i] = fv_opt if (fv_opt is not None and math.isfinite(fv_opt)) else None
                return out
            except Exception:  # noqa: BLE001
                pass
    res: List[Optional[float]] = []
    for x in items:
        fv_opt = _to_float(x)
        res.append(fv_opt if (fv_opt is not None and math.isfinite(fv_opt)) else None)
    return res


def _clone_detached(t: Any) -> Any:
    if hasattr(t, "detach") and callable(t.detach):
        d = t.detach()
        if hasattr(d, "clone") and callable(d.clone):
            return d.clone()
        return d
    if isinstance(t, list):
        return list(t)
    if isinstance(t, tuple):
        return list(t)
    return t


class TorchPathologyProbe:
    """Every-N-steps lightweight training pathology probe (`<0.5%` overhead).

    Tracks:
      - Layerwise weight update ratio `||ΔW|| / ||W||` across sampled parameters
      - Activation RMS via optional forward hooks
      - MoE router load histogram / entropy / dead-expert fraction
      - FP8 / NVFP4 amax underflow and saturation fractions
    """

    def __init__(
        self,
        model: Any = None,
        *,
        every_n_steps: int = 10,
        rl: Any = None,
        max_params_sampled: int = 64,
    ) -> None:
        self.model = model
        self.every_n_steps = max(1, int(every_n_steps))
        self.rl = rl
        self.max_params_sampled = max(1, int(max_params_sampled))
        self._prev_weights: Dict[str, Any] = {}
        self._act_rms: Dict[str, float] = {}
        self._pending_act: Dict[str, Tuple[Any, int]] = {}
        self._hooks: List[Any] = []
        self._hook_calls: Dict[str, int] = {}
        self._capture_override: Optional[bool] = None
        self._router_stats: Dict[str, Any] = {}
        self._fp8_stats: Dict[str, float] = {}
        if model is not None:
            self.snapshot_weights()

    def begin_step(self, step_idx: int) -> None:
        """Optional hook cadence aligner: enables activation RMS hooks only on probe steps."""
        self._capture_override = (int(step_idx) % self.every_n_steps == 0)

    def _iter_sampled_params(self) -> List[Any]:
        if self.model is None or not hasattr(self.model, "named_parameters"):
            return []
        params = [
            (str(name), p)
            for name, p in self.model.named_parameters()
            if getattr(p, "requires_grad", True)
        ]
        if len(params) <= self.max_params_sampled:
            return params
        stride = max(1, len(params) // self.max_params_sampled)
        return params[::stride][:self.max_params_sampled]

    def snapshot_weights(self) -> None:
        self._prev_weights = {name: _clone_detached(p) for name, p in self._iter_sampled_params()}

    def attach_activation_hooks(self, named_modules: Optional[Sequence[Any]] = None) -> int:
        """Attach lightweight forward hooks capturing output activation RMS per module on `every_n_steps` cadence."""
        self.remove_hooks()
        self._hook_calls.clear()
        pairs: List[Any] = []
        if named_modules is not None:
            pairs = list(named_modules)
        elif self.model is not None and hasattr(self.model, "named_modules"):
            all_mods = [(n, m) for n, m in self.model.named_modules() if n]
            leaf_mods = [
                (n, m) for n, m in all_mods
                if not (hasattr(m, "children") and callable(m.children) and any(True for _ in m.children()))
            ]
            chosen = leaf_mods if leaf_mods else all_mods
            if len(chosen) > self.max_params_sampled:
                stride = max(1, len(chosen) // self.max_params_sampled)
                chosen = chosen[::stride][:self.max_params_sampled]
            pairs = chosen
        for name, mod in pairs:
            reg = getattr(mod, "register_forward_hook", None)
            if not callable(reg):
                continue

            def _make_hook(lname: str) -> Callable[..., None]:
                def _hook(_mod: Any, _inp: Any, out: Any) -> None:
                    call_idx = self._hook_calls.get(lname, 0)
                    self._hook_calls[lname] = call_idx + 1
                    if self._capture_override is not None:
                        if not self._capture_override:
                            return
                    elif self.every_n_steps > 1 and (call_idx % self.every_n_steps != 0):
                        return
                    tensor = out[0] if isinstance(out, (tuple, list)) and out else out
                    nrm_s = _tensor_l2_norm_scalar(tensor)
                    numel = tensor.numel() if hasattr(tensor, "numel") and callable(tensor.numel) else (len(tensor) if isinstance(tensor, (list, tuple)) else 1)
                    if nrm_s is not None and numel and numel > 0:
                        self._pending_act[lname] = (nrm_s, int(numel))
                        if isinstance(nrm_s, (int, float)) and math.isfinite(float(nrm_s)):
                            self._act_rms[lname] = round(float(nrm_s) / math.sqrt(float(numel)), 6)
                return _hook

            self._hooks.append(reg(_make_hook(str(name))))
        return len(self._hooks)

    def remove_hooks(self) -> None:
        for h in self._hooks:
            rem = getattr(h, "remove", None)
            if callable(rem):
                try:
                    rem()
                except Exception:  # noqa: BLE001
                    pass
        self._hooks.clear()

    def record_router_load(self, counts_or_probs: Sequence[float]) -> Dict[str, Any]:
        """Record MoE expert routing counts or probabilities -> histogram, normalized entropy & dead-expert frac."""
        vals = [_to_float(x) for x in counts_or_probs]
        clean = [max(0.0, float(v)) for v in vals if v is not None and math.isfinite(v)]
        if not clean:
            return {}
        tot = sum(clean)
        n_exp = len(clean)
        probs = [c / tot for c in clean] if tot > 0 else [0.0] * n_exp
        ent = -sum(p * math.log(p) for p in probs if p > 0.0)
        max_ent = math.log(float(n_exp)) if n_exp > 1 else 1.0
        norm_ent = ent / max_ent if max_ent > 0 else 0.0
        dead_thresh = 0.05 / float(max(1, n_exp))
        dead_frac = sum(1 for p in probs if p <= dead_thresh) / float(n_exp)
        self._router_stats = {
            "num_experts": n_exp,
            "router_load_hist": [round(p, 5) for p in probs],
            "router_entropy": round(norm_ent, 5),
            "router_max_load": round(max(probs), 5),
            "dead_expert_frac": round(dead_frac, 5),
        }
        return dict(self._router_stats)

    def record_fp8_amax(
        self,
        *,
        underflow_frac: Optional[float] = None,
        saturation_frac: Optional[float] = None,
        amax: Optional[float] = None,
    ) -> Dict[str, float]:
        """Record FP8 / NVFP4 amax underflow & saturation fractions."""
        out: Dict[str, float] = {}
        for k, raw in (("fp8_underflow_frac", underflow_frac), ("fp8_saturation_frac", saturation_frac), ("fp8_amax", amax)):
            fv = _to_float(raw)
            if fv is not None and math.isfinite(fv):
                out[k] = round(fv, 6)
        self._fp8_stats.update(out)
        return dict(out)

    def step(self, step_idx: int, *, log: bool = True) -> Optional[Dict[str, Any]]:
        """Run probe on every `every_n_steps` step (returns None on skipped steps for minimal overhead)."""
        if int(step_idx) % self.every_n_steps != 0:
            return None
        ratios: Dict[str, float] = {}
        torch = sys.modules.get("torch")
        ctx = torch.no_grad() if (torch is not None and hasattr(torch, "no_grad")) else None
        if ctx is not None:
            ctx.__enter__()
        try:
            ratio_names: List[str] = []
            scalar_bag: List[Any] = []
            for name, p in self._iter_sampled_params():
                prev = self._prev_weights.get(name)
                if prev is not None:
                    w_n = _tensor_l2_norm_scalar(p)
                    dw_n = _tensor_diff_norm_scalar(p, prev)
                    if w_n is not None and dw_n is not None:
                        ratio_names.append(name)
                        scalar_bag.append(w_n)
                        scalar_bag.append(dw_n)
                self._prev_weights[name] = _clone_detached(p)
            act_items = list(self._pending_act.items())
            self._pending_act.clear()
            for _lname, (nrm_s, _numel) in act_items:
                scalar_bag.append(nrm_s)
            materialized = _materialize_scalars(scalar_bag)
            for idx, name in enumerate(ratio_names):
                w_norm = materialized[2 * idx]
                dw_norm = materialized[2 * idx + 1]
                if w_norm is not None and dw_norm is not None and w_norm > 1e-12:
                    ratios[name] = round(dw_norm / w_norm, 8)
            base_act_off = 2 * len(ratio_names)
            for idx, (lname, (_nrm_s, numel)) in enumerate(act_items):
                nrm = materialized[base_act_off + idx]
                if nrm is not None and numel > 0:
                    self._act_rms[lname] = round(nrm / math.sqrt(float(numel)), 6)
        finally:
            if ctx is not None:
                ctx.__exit__(None, None, None)

        summary: Dict[str, Any] = {
            "step": int(step_idx),
            "layer_update_ratios": ratios,
            "activation_rms": dict(self._act_rms),
        }
        if ratios:
            rvals = list(ratios.values())
            summary["update_ratio_max"] = round(max(rvals), 8)
            summary["update_ratio_min"] = round(min(rvals), 8)
            summary["update_ratio_mean"] = round(sum(rvals) / float(len(rvals)), 8)
        if self._act_rms:
            avals = list(self._act_rms.values())
            summary["activation_rms_max"] = round(max(avals), 6)
            summary["activation_rms_min"] = round(min(avals), 6)
        if self._router_stats:
            summary.update(self._router_stats)
        if self._fp8_stats:
            summary.update(self._fp8_stats)

        if log and self.rl is not None:
            flat_log: Dict[str, Any] = {}
            for k in ("update_ratio_max", "update_ratio_min", "update_ratio_mean",
                      "activation_rms_max", "activation_rms_min",
                      "router_entropy", "router_max_load", "dead_expert_frac",
                      "fp8_underflow_frac", "fp8_saturation_frac", "fp8_amax"):
                if k in summary and _to_float(summary[k]) is not None:
                    flat_log[f"probe/{k}"] = summary[k]
            if flat_log:
                self.rl.log(int(step_idx), **flat_log)
        return summary
