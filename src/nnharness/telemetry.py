"""Pure-stdlib Frontier MFU/HFU/Goodput telemetry, bottleneck classifier, and pre-spike rollback (`nn mfu`, `nn rollback`).

Key invariants:
- Pure Python 3.8+ standard library only (zero mandatory dependencies).
- Always normalizes MFU/HFU against dense base-clock Tensor Core peaks (NEVER 2:4 sparse specs).
- Distinguishes true Model FLOPs Utilization (MFU) from Hardware FLOPs Utilization (HFU with activation
  checkpointing) and end-to-end cluster Goodput.
- Detects pre-divergence gradient-norm spikes via rolling robust median/MAD before loss explodes,
  selecting the latest verified-healthy checkpoint strictly before `spike_step - k_steps` and
  quarantining anomalous `batch_id`s into `quarantined_batches.jsonl`.
"""
from __future__ import annotations

import argparse
import hmac
import json
import math
import os
import re
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ._common import (
    atomic_write_json as _atomic_write_json,
    is_finite_num as _is_finite_num,
    iso_now as _iso,
    load_config,
    read_json_dict as _read_json_dict,
    sha256_file as _sha256_file,
)

# Built-in DENSE base-clock Tensor Core peak TFLOPS catalog (NEVER 2:4 sparse specs).
DENSE_PEAK_TFLOPS: Dict[str, Dict[str, float]] = {
    "H100_SXM5": {"bf16": 989.5, "fp16": 989.5, "fp8": 1979.0, "tf32": 494.75, "fp32": 67.0},
    "H100_PCIE": {"bf16": 756.5, "fp16": 756.5, "fp8": 1513.0, "tf32": 378.25, "fp32": 51.0},
    "H200_SXM": {"bf16": 989.5, "fp16": 989.5, "fp8": 1979.0, "tf32": 494.75, "fp32": 67.0},
    "B200": {"bf16": 2250.0, "fp16": 2250.0, "fp8": 4500.0, "fp4": 9000.0, "tf32": 1125.0, "fp32": 80.0},
    "GB200": {"bf16": 2500.0, "fp16": 2500.0, "fp8": 5000.0, "fp4": 10000.0, "tf32": 1250.0, "fp32": 90.0},
    "RTX_5090": {"bf16": 209.5, "fp16": 209.5, "fp8": 419.0, "fp4": 838.0, "tf32": 209.5, "fp32": 104.8},
    "RTX_4090": {"bf16": 165.2, "fp16": 165.2, "fp8": 330.3, "tf32": 165.2, "fp32": 82.6},
    "A100_SXM": {"bf16": 312.0, "fp16": 312.0, "tf32": 156.0, "fp32": 19.5},
    "MI300X": {"bf16": 1307.0, "fp16": 1307.0, "fp8": 2614.0, "fp32": 163.4},
    "MI355X": {"bf16": 2500.0, "fp16": 2500.0, "fp8": 5000.0, "fp4": 10000.0},
}

_GPU_ALIASES: Dict[str, str] = {
    "H100": "H100_SXM5",
    "H100_SXM": "H100_SXM5",
    "NVIDIA_H100_80GB_HBM3": "H100_SXM5",
    "NVIDIA_H100_PCIE": "H100_PCIE",
    "H200": "H200_SXM",
    "NVIDIA_H200": "H200_SXM",
    "NVIDIA_B200": "B200",
    "NVIDIA_GB200": "GB200",
    "NVIDIA_GEFORCE_RTX_5090": "RTX_5090",
    "GEFORCE_RTX_5090": "RTX_5090",
    "RTX5090": "RTX_5090",
    "NVIDIA_GEFORCE_RTX_4090": "RTX_4090",
    "GEFORCE_RTX_4090": "RTX_4090",
    "RTX4090": "RTX_4090",
    "A100": "A100_SXM",
    "A100_80GB": "A100_SXM",
    "AMD_INSTINCT_MI300X": "MI300X",
    "AMD_INSTINCT_MI355X": "MI355X",
}

_CKPT_MULTIPLIERS: Dict[str, float] = {
    "none": 1.0,
    "off": 1.0,
    "false": 1.0,
    "selective": 1.12,
    "full": 4.0 / 3.0,
}

SPARSE_SPEC_ERROR = "Normalize against dense base-clock peak, never 2:4 sparse peak!"
GRAD_NORM_KEY_RE = re.compile(r"(?:^|[/_-])grad(?:[/_-]?norm)$|^gnorm$", re.I)


def normalize_gpu_model(gpu_model: str) -> str:
    """Normalize free-form GPU strings (e.g. 'NVIDIA GeForce RTX 5090') to a canonical key."""
    key = re.sub(r"[^A-Za-z0-9]+", "_", str(gpu_model or "").strip().upper()).strip("_")
    if key in DENSE_PEAK_TFLOPS:
        return key
    if key in _GPU_ALIASES:
        return _GPU_ALIASES[key]
    for cand in DENSE_PEAK_TFLOPS:
        if cand in key:
            return cand
    return key


def project_gpu_hour_savings(current_mfu: float, target_mfu: float) -> Dict[str, Any]:
    """Compute GPU-hour reduction when improving MFU from `current_mfu` to `target_mfu`."""
    if not (_is_finite_num(current_mfu) and float(current_mfu) > 0.0):
        return {"ok": False, "error": "current_mfu must be a positive finite number"}
    if not (_is_finite_num(target_mfu) and float(target_mfu) > 0.0):
        return {"ok": False, "error": "target_mfu must be a positive finite number"}
    cur = float(current_mfu)
    tgt = float(target_mfu)
    savings_ratio = 1.0 - (cur / tgt)
    speedup = tgt / cur
    return {
        "ok": True,
        "current_mfu": round(cur, 6),
        "target_mfu": round(tgt, 6),
        "speedup_factor": round(speedup, 4),
        "gpu_hour_savings_ratio": round(savings_ratio, 6),
        "gpu_hour_savings_pct": round(savings_ratio * 100.0, 2),
        "gpu_hour_delta_pct": round(-savings_ratio * 100.0, 2),
    }


def compute_mfu_hfu(
    num_params: float,
    tokens_per_sec: float,
    *,
    gpu_model: str = "H100_SXM5",
    precision: str = "bf16",
    num_gpus: int = 1,
    activation_checkpointing: str = "none",
    num_layers: int = 0,
    seq_len: int = 0,
    hidden_dim: int = 0,
    peak_tflops_override: Optional[float] = None,
    is_sparse_spec: bool = False,
    target_mfu: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute exact dense-peak MFU, HFU (accounting for activation checkpointing), and savings projection.

    Explicitly rejects `is_sparse_spec=True` so marketing 2:4 sparse specs never artificially halve MFU.
    """
    if is_sparse_spec:
        return {
            "ok": False,
            "error": SPARSE_SPEC_ERROR,
            "warning": SPARSE_SPEC_ERROR,
            "is_sparse_spec": True,
        }

    if not (_is_finite_num(num_params) and float(num_params) > 0.0):
        return {"ok": False, "error": f"num_params must be > 0 (got {num_params!r})"}
    if not (_is_finite_num(tokens_per_sec) and float(tokens_per_sec) > 0.0):
        return {"ok": False, "error": f"tokens_per_sec must be > 0 (got {tokens_per_sec!r})"}
    if not (isinstance(num_gpus, int) and not isinstance(num_gpus, bool) and num_gpus >= 1):
        return {"ok": False, "error": f"num_gpus must be an integer >= 1 (got {num_gpus!r})"}

    ckpt_mode = str(activation_checkpointing or "none").strip().lower()
    if ckpt_mode not in _CKPT_MULTIPLIERS:
        return {
            "ok": False,
            "error": f"Unsupported activation_checkpointing={activation_checkpointing!r}; expected none|selective|full",
        }
    recompute_mult = _CKPT_MULTIPLIERS[ckpt_mode]

    norm_gpu = normalize_gpu_model(gpu_model)
    prec = str(precision or "bf16").strip().lower()

    if peak_tflops_override is not None:
        if not (_is_finite_num(peak_tflops_override) and float(peak_tflops_override) > 0.0):
            return {"ok": False, "error": f"peak_tflops_override must be > 0 (got {peak_tflops_override!r})"}
        dense_peak_tflops = float(peak_tflops_override)
        peak_source = "override"
    else:
        spec = DENSE_PEAK_TFLOPS.get(norm_gpu)
        if spec is None:
            return {
                "ok": False,
                "error": f"Unknown gpu_model={gpu_model!r}; known models: {sorted(DENSE_PEAK_TFLOPS)}",
            }
        if prec not in spec:
            return {
                "ok": False,
                "error": f"Precision {prec!r} not in dense catalog for {norm_gpu}; supported: {sorted(spec)}",
            }
        dense_peak_tflops = float(spec[prec])
        peak_source = "catalog_dense_base_clock"

    n_params = float(num_params)
    tok_s = float(tokens_per_sec)
    n_layers = max(0, int(num_layers or 0))
    s_len = max(0, int(seq_len or 0))
    h_dim = max(0, int(hidden_dim or 0))

    base_flops_per_tok = 6.0 * n_params
    attn_flops_per_tok = float(12 * n_layers * s_len * h_dim) if (n_layers > 0 and s_len > 0 and h_dim > 0) else 0.0
    model_flops_per_tok = base_flops_per_tok + attn_flops_per_tok
    hardware_flops_per_tok = model_flops_per_tok * recompute_mult

    achieved_model_tflops = (model_flops_per_tok * tok_s) / 1e12
    achieved_hw_tflops = (hardware_flops_per_tok * tok_s) / 1e12
    cluster_dense_peak_tflops = float(num_gpus) * dense_peak_tflops

    mfu = achieved_model_tflops / cluster_dense_peak_tflops
    hfu = achieved_hw_tflops / cluster_dense_peak_tflops

    tgt = float(target_mfu) if (_is_finite_num(target_mfu) and float(target_mfu) > 0.0) else (
        0.45 if mfu < 0.45 else min(0.65, round(mfu + 0.10, 4))
    )
    proj = project_gpu_hour_savings(mfu, tgt) if mfu > 0.0 else {"ok": False}

    warnings: List[str] = []
    if mfu > 1.0:
        warnings.append(
            f"Computed MFU={mfu:.3f} > 1.0; verify tokens_per_sec, num_gpus, or precision ({prec}) against dense peak"
        )
    if mfu < 0.25:
        warnings.append(
            f"Low MFU ({mfu * 100.0:.1f}%); inspect timing splits / kernel fusion / dataloader starvation"
        )

    return {
        "ok": True,
        "gpu_model": norm_gpu,
        "precision": prec,
        "num_gpus": num_gpus,
        "dense_peak_tflops_per_gpu": dense_peak_tflops,
        "cluster_dense_peak_tflops": round(cluster_dense_peak_tflops, 4),
        "peak_source": peak_source,
        "is_sparse_spec": False,
        "num_params": n_params,
        "tokens_per_sec": tok_s,
        "activation_checkpointing": ckpt_mode,
        "recompute_multiplier": round(recompute_mult, 6),
        "model_flops_per_token": model_flops_per_tok,
        "attention_flops_per_token": attn_flops_per_tok,
        "achieved_model_tflops": round(achieved_model_tflops, 4),
        "achieved_hardware_tflops": round(achieved_hw_tflops, 4),
        "mfu": round(mfu, 6),
        "mfu_pct": round(mfu * 100.0, 2),
        "hfu": round(hfu, 6),
        "hfu_pct": round(hfu * 100.0, 2),
        "hfu_to_mfu_ratio": round(hfu / mfu, 6) if mfu > 0.0 else 1.0,
        "savings_projection": proj,
        "warnings": warnings,
    }


def compute_goodput(
    valid_gpu_hours: float,
    total_gpu_hours: float,
    *,
    restart_events: int = 0,
    rollback_steps: int = 0,
) -> Dict[str, Any]:
    """Compute effective cluster Goodput = valid_gpu_hours / total_gpu_hours and wasted compute."""
    if not (_is_finite_num(valid_gpu_hours) and float(valid_gpu_hours) >= 0.0):
        return {"ok": False, "error": f"valid_gpu_hours must be finite >= 0 (got {valid_gpu_hours!r})"}
    if not (_is_finite_num(total_gpu_hours) and float(total_gpu_hours) >= 0.0):
        return {"ok": False, "error": f"total_gpu_hours must be finite >= 0 (got {total_gpu_hours!r})"}

    valid_h = float(valid_gpu_hours)
    total_h = float(total_gpu_hours)
    if total_h == 0.0:
        if valid_h > 0.0:
            return {"ok": False, "error": "valid_gpu_hours cannot exceed total_gpu_hours (0.0)"}
        return {
            "ok": True,
            "valid_gpu_hours": 0.0,
            "total_gpu_hours": 0.0,
            "goodput_ratio": 0.0,
            "goodput_pct": 0.0,
            "wasted_gpu_hours": 0.0,
            "wasted_pct": 0.0,
            "restart_events": int(restart_events),
            "rollback_steps": int(rollback_steps),
            "status": "idle",
        }
    if valid_h > total_h + 1e-9:
        return {"ok": False, "error": f"valid_gpu_hours ({valid_h}) exceeds total_gpu_hours ({total_h})"}

    ratio = min(1.0, max(0.0, valid_h / total_h))
    wasted = max(0.0, total_h - valid_h)
    if ratio >= 0.90:
        status = "healthy"
    elif ratio >= 0.70:
        status = "degraded"
    else:
        status = "collapsed"

    return {
        "ok": True,
        "valid_gpu_hours": round(valid_h, 6),
        "total_gpu_hours": round(total_h, 6),
        "goodput_ratio": round(ratio, 6),
        "goodput_pct": round(ratio * 100.0, 2),
        "wasted_gpu_hours": round(wasted, 6),
        "wasted_pct": round((1.0 - ratio) * 100.0, 2),
        "restart_events": max(0, int(restart_events)),
        "rollback_steps": max(0, int(rollback_steps)),
        "status": status,
    }


def ingest_gpu_metrics_json(payload: Any) -> Dict[str, Optional[float]]:
    """Extract normalized `gpu_util_pct` and `tensor_active_pct` from `nvidia-smi` / `dcgm` / `nvitop` JSON."""
    if isinstance(payload, list):
        utils: List[float] = []
        tensors: List[float] = []
        for item in payload:
            sub = ingest_gpu_metrics_json(item)
            if sub["gpu_util_pct"] is not None:
                utils.append(sub["gpu_util_pct"])
            if sub["tensor_active_pct"] is not None:
                tensors.append(sub["tensor_active_pct"])
        return {
            "gpu_util_pct": round(statistics.mean(utils), 2) if utils else None,
            "tensor_active_pct": round(statistics.mean(tensors), 2) if tensors else None,
        }
    if not isinstance(payload, dict):
        return {"gpu_util_pct": None, "tensor_active_pct": None}

    gpu_util = None
    for k in ("gpu_util_pct", "gpu_utilization", "utilization_gpu", "DCGM_FI_DEV_GPU_UTIL", "sm_util_pct"):
        if _is_finite_num(payload.get(k)):
            gpu_util = float(payload[k])
            break
    tensor_act = None
    for k in ("tensor_active_pct", "tensor_core_active_pct", "DCGM_FI_PROF_PIPE_TENSOR_ACTIVE", "pipe_tensor_active"):
        if _is_finite_num(payload.get(k)):
            v = float(payload[k])
            tensor_act = v * 100.0 if 0.0 <= v <= 1.0 and "DCGM" in k else v
            break
    return {"gpu_util_pct": gpu_util, "tensor_active_pct": tensor_act}


def classify_bottleneck(
    timing_split: Optional[Dict[str, Any]] = None,
    *,
    gpu_util_pct: Optional[float] = None,
    tensor_active_pct: Optional[float] = None,
    per_rank_step_ms: Optional[Any] = None,
) -> Dict[str, Any]:
    """Classify training bottleneck from timing splits, GPU/Tensor Core activity, and per-rank step times.

    Classes:
      - `comm_straggler_or_hang`: max rank step > 2.0x median rank step, or comm+stall share > 35%
      - `dataloader_starvation`: `data_wait_ms` share > 20%
      - `memory_bound_unfused_ops`: `gpu_util_pct >= 80` and `tensor_active_pct <= 35`
      - `healthy_compute_bound`: compute-dominated without straggler/data/unfused-op bottlenecks
    """
    ts = timing_split if isinstance(timing_split, dict) else {}
    compute_ms = float(ts["compute_ms"]) if _is_finite_num(ts.get("compute_ms")) and float(ts["compute_ms"]) >= 0 else 0.0
    comm_ms = float(ts["comm_ms"]) if _is_finite_num(ts.get("comm_ms")) and float(ts["comm_ms"]) >= 0 else 0.0
    data_wait_ms = float(ts["data_wait_ms"]) if _is_finite_num(ts.get("data_wait_ms")) and float(ts["data_wait_ms"]) >= 0 else 0.0
    stall_ms = float(ts["stall_ms"]) if _is_finite_num(ts.get("stall_ms")) and float(ts["stall_ms"]) >= 0 else 0.0
    other_ms = float(ts["other_ms"]) if _is_finite_num(ts.get("other_ms")) and float(ts["other_ms"]) >= 0 else 0.0
    total_ms = compute_ms + comm_ms + data_wait_ms + stall_ms + other_ms

    shares: Dict[str, float] = {}
    if total_ms > 0.0:
        shares = {
            "compute": round(compute_ms / total_ms, 4),
            "comm": round(comm_ms / total_ms, 4),
            "data_wait": round(data_wait_ms / total_ms, 4),
            "stall": round(stall_ms / total_ms, 4),
        }
    else:
        shares = {"compute": 0.0, "comm": 0.0, "data_wait": 0.0, "stall": 0.0}

    # Parse per-rank step times (list or dict {rank: ms})
    rank_pairs: List[Tuple[str, float]] = []
    if isinstance(per_rank_step_ms, dict):
        for rk, rv in per_rank_step_ms.items():
            if _is_finite_num(rv) and float(rv) > 0.0:
                rank_pairs.append((str(rk), float(rv)))
    elif isinstance(per_rank_step_ms, (list, tuple)):
        for idx, rv in enumerate(per_rank_step_ms):
            if _is_finite_num(rv) and float(rv) > 0.0:
                rank_pairs.append((str(idx), float(rv)))

    straggler_ratio: Optional[float] = None
    straggler_rank: Optional[str] = None
    median_rank_ms: Optional[float] = None
    max_rank_ms: Optional[float] = None
    if len(rank_pairs) >= 2:
        vals = [v for _, v in rank_pairs]
        median_rank_ms = float(statistics.median(vals))
        worst_rk, worst_ms = max(rank_pairs, key=lambda x: x[1])
        max_rank_ms = float(worst_ms)
        if median_rank_ms > 0.0:
            straggler_ratio = max_rank_ms / median_rank_ms
            if straggler_ratio > 2.0:
                straggler_rank = worst_rk

    gpu_u = float(gpu_util_pct) if _is_finite_num(gpu_util_pct) else None
    ten_a = float(tensor_active_pct) if _is_finite_num(tensor_active_pct) else None

    findings: List[str] = []
    is_comm_hang = (
        (straggler_ratio is not None and straggler_ratio > 2.0)
        or (total_ms > 0.0 and (shares["comm"] > 0.35 or shares["stall"] > 0.35 or (shares["comm"] + shares["stall"]) > 0.35))
    )
    is_data_starved = total_ms > 0.0 and shares["data_wait"] > 0.20
    is_mem_bound = (gpu_u is not None and gpu_u >= 80.0 and ten_a is not None and ten_a <= 35.0)

    if is_comm_hang:
        findings.append("comm_straggler_or_hang")
    if is_data_starved:
        findings.append("dataloader_starvation")
    if is_mem_bound:
        findings.append("memory_bound_unfused_ops")

    if is_comm_hang:
        bclass = "comm_straggler_or_hang"
        recs = [
            "Inspect straggler rank / NVLink / InfiniBand fabric health and GPU thermal throttling",
            "Set TORCH_NCCL_HEARTBEAT_TIMEOUT_SEC and enable async all-gather / reduce-scatter overlap",
            "Cordon degraded node if single rank exceeds 2x median step time",
        ]
        summary = (
            f"Communication/straggler bottleneck detected "
            f"(straggler_ratio={round(straggler_ratio, 2)}x on rank {straggler_rank})"
            if (straggler_ratio is not None and straggler_ratio > 2.0)
            else f"Communication/stall dominates step time ({round((shares['comm'] + shares['stall']) * 100.0, 1)}%)"
        )
    elif is_data_starved:
        bclass = "dataloader_starvation"
        recs = [
            "Enable pre-sharded streaming (msc://, Lance/Vortex, or Zephon virtual lanes) with async prefetch",
            "Increase DataLoader num_workers, prefetch_factor, and pin_memory=True; avoid per-sample network reads",
        ]
        summary = f"Dataloader starvation: data_wait_ms consumes {round(shares['data_wait'] * 100.0, 1)}% of step time (>20%)"
    elif is_mem_bound:
        bclass = "memory_bound_unfused_ops"
        recs = [
            "Fuse norm/RoPE/SwiGLU/cross-entropy kernels with Liger-Kernel and enable FlashAttention-4 / FlexAttention",
            "Enable torch.compile(mode='max-autotune') to eliminate HBM-bound elementwise launches",
        ]
        summary = (
            f"Memory-bound unfused ops: GPU_UTIL={gpu_u:.1f}% (>=80%) while Tensor Core active={ten_a:.1f}% (<=35%)"
        )
    else:
        bclass = "healthy_compute_bound"
        recs = ["Training step is compute-bound; tune micro-batch / FP8-NVFP4 / sequence length to push MFU higher"]
        summary = "Healthy compute-bound execution without major straggler, dataloader, or unfused-op stalls"

    return {
        "ok": True,
        "bottleneck": bclass,
        "secondary_findings": [f for f in findings if f != bclass],
        "summary": summary,
        "recommendations": recs,
        "total_step_ms": round(total_ms, 4),
        "shares": shares,
        "gpu_util_pct": gpu_u,
        "tensor_active_pct": ten_a,
        "straggler_ratio": round(straggler_ratio, 4) if straggler_ratio is not None else None,
        "straggler_rank": straggler_rank,
        "median_rank_step_ms": round(median_rank_ms, 4) if median_rank_ms is not None else None,
        "max_rank_step_ms": round(max_rank_ms, 4) if max_rank_ms is not None else None,
    }


def detect_grad_norm_spike(
    grad_norms: Sequence[Any],
    *,
    window: int = 20,
    z_thresh: float = 5.0,
) -> Dict[str, Any]:
    """Rolling robust median/MAD detector catching pre-divergence grad-norm spikes before loss explodes.

    Accepts:
      - `[float, ...]`
      - `[(step, val), ...]`
      - `[{"step": step, "grad_norm": val, ...}, ...]`
    """
    win = max(5, int(window))
    thresh = float(z_thresh)
    min_hist = min(win, 5)

    pts: List[Tuple[int, Any, Optional[float], Optional[str]]] = []
    for idx, item in enumerate(grad_norms or []):
        step: Any = idx
        raw_v: Any = item
        batch_id: Optional[str] = None
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            step = item[0]
            raw_v = item[1]
            if len(item) >= 3 and item[2] is not None:
                batch_id = str(item[2])
        elif isinstance(item, dict):
            step = item.get("step", idx)
            if item.get("batch_id") is not None:
                batch_id = str(item["batch_id"])
            raw_v = None
            for k in ("grad_norm", "grad/norm", "train/grad_norm", "gnorm", "global_grad_norm", "value"):
                if k in item:
                    raw_v = item[k]
                    break
        if isinstance(raw_v, bool) or raw_v is None:
            continue
        if isinstance(raw_v, (int, float)):
            fv = float(raw_v)
            pts.append((idx, step, fv, batch_id))
        elif isinstance(raw_v, str):
            low = raw_v.strip().lower()
            if low in ("nan", "+nan", "-nan"):
                pts.append((idx, step, float("nan"), batch_id))
            elif low in ("inf", "+inf", "infinity", "+infinity"):
                pts.append((idx, step, float("inf"), batch_id))
            elif low in ("-inf", "-infinity"):
                pts.append((idx, step, float("-inf"), batch_id))
            else:
                try:
                    pts.append((idx, step, float(low), batch_id))
                except ValueError:
                    continue

    baseline_hist: List[float] = []
    spikes: List[Dict[str, Any]] = []
    max_z = 0.0

    for idx, step, val, batch_id in pts:
        if val is None or not math.isfinite(val):
            rec: Dict[str, Any] = {
                "index": idx,
                "step": step,
                "grad_norm": str(val),
                "non_finite": True,
                "baseline_median": round(statistics.median(baseline_hist[-win:]), 6) if baseline_hist else None,
                "baseline_mad": None,
                "robust_z": None,
                "ratio": None,
            }
            if batch_id is not None:
                rec["batch_id"] = batch_id
            spikes.append(rec)
            continue

        if len(baseline_hist) >= min_hist:
            tail = baseline_hist[-win:]
            med = float(statistics.median(tail))
            abs_devs = [abs(x - med) for x in tail]
            mad = float(statistics.median(abs_devs))
            # Floor scale at 2% of baseline median (or 1e-6) so zero-variance baselines never divide by zero
            # and tiny benign 2-4% jitter does not false-trigger.
            robust_scale = max(1.4826 * mad, 0.02 * abs(med), 1e-6)
            z = (val - med) / robust_scale
            if z > max_z:
                max_z = z
            if z >= thresh and val > med:
                ratio = val / max(abs(med), 1e-9)
                rec = {
                    "index": idx,
                    "step": step,
                    "grad_norm": round(val, 6),
                    "non_finite": False,
                    "baseline_median": round(med, 6),
                    "baseline_mad": round(mad, 6),
                    "robust_z": round(z, 3),
                    "ratio": round(ratio, 3),
                }
                if batch_id is not None:
                    rec["batch_id"] = batch_id
                spikes.append(rec)
                # Keep spikes out of rolling baseline so sustained spikes do not mask subsequent steps.
                continue

        baseline_hist.append(val)

    return {
        "ok": True,
        "spiked": len(spikes) > 0,
        "spike_count": len(spikes),
        "first_spike": spikes[0] if spikes else None,
        "latest_spike": spikes[-1] if spikes else None,
        "max_z": round(max_z, 3),
        "spikes": spikes[:50],
        "points_analyzed": len(pts),
        "window": win,
        "z_thresh": thresh,
    }


def _verify_ckpt_sha(path: Path, expected_sha: Optional[str]) -> Tuple[bool, Optional[str], str]:
    """Verify checkpoint integrity via `ckpt_guard.verify_checkpoint_integrity` if available, else direct SHA-256."""
    if not path.is_file():
        return False, None, f"checkpoint missing: {path}"
    if expected_sha:
        try:
            from . import ckpt_guard as _cg  # type: ignore
            if hasattr(_cg, "verify_checkpoint_integrity"):
                vres = _cg.verify_checkpoint_integrity(path, str(expected_sha))
                if isinstance(vres, dict):
                    ok = bool(vres.get("ok"))
                    actual = vres.get("actual_sha256") or vres.get("sha256")
                    issues_txt = "; ".join(str(x) for x in (vres.get("issues") or []))
                    reason = vres.get("error") or vres.get("reason") or issues_txt or ("ok" if ok else "sha256_mismatch")
                    return ok, str(actual) if actual else None, str(reason)
        except Exception:  # noqa: BLE001
            pass
    try:
        actual = _sha256_file(path)
    except OSError as e:
        return False, None, f"could not hash checkpoint: {e}"
    if expected_sha:
        exp = str(expected_sha).strip().lower()
        if not hmac.compare_digest(actual.lower(), exp):
            return False, actual, f"sha256 mismatch (expected {exp[:12]}..., got {actual[:12]}...)"
    return True, actual, "ok"


def _resolve_run_dir(root: Path, run_dir: Path) -> Path:
    p = Path(run_dir)
    if p.is_absolute():
        return p.resolve()
    cand = (root / p).resolve()
    if cand.is_dir():
        return cand
    cfg = load_config(root)
    runs_rel = str(cfg.get("runs_dir") or "runs")
    cand2 = (root / runs_rel / p).resolve()
    if cand2.is_dir():
        return cand2
    return cand


def _resolve_ckpt_path(root: Path, run_dir: Path, raw_path: str) -> Optional[Path]:
    raw = str(raw_path or "").strip()
    if not raw or "\x00" in raw:
        return None
    p = Path(raw)
    resolved = p.resolve() if p.is_absolute() else (run_dir / p).resolve()
    # Keep rollback target strictly inside project root or run_dir (never follow traversal outside workspace)
    root_res = root.resolve()
    rdir_res = run_dir.resolve()
    for base in (rdir_res, root_res):
        try:
            resolved.relative_to(base)
            return resolved
        except ValueError:
            continue
    return None


def _load_healthy_checkpoints(run_dir: Path) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    hc_path = run_dir / "healthy_checkpoints.jsonl"
    if hc_path.is_file():
        try:
            for ln in hc_path.read_text(encoding="utf-8", errors="replace").splitlines():
                s = ln.strip()
                if not s:
                    continue
                try:
                    row = json.loads(s)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("path") and _is_finite_num(row.get("step")):
                    records.append({
                        "path": str(row["path"]),
                        "step": int(row["step"]),
                        "sha256": str(row["sha256"]) if row.get("sha256") else None,
                        "grad_norm": float(row["grad_norm"]) if _is_finite_num(row.get("grad_norm")) else None,
                        "source": "healthy_checkpoints.jsonl",
                    })
        except OSError:
            pass

    if not records:
        res = _read_json_dict(run_dir / "result.json") or {}
        for key in ("last_ckpt", "best"):
            item = res.get(key)
            if isinstance(item, dict):
                cp = item.get("path") or item.get("ckpt")
                st = item.get("step")
                if cp and _is_finite_num(st):
                    records.append({
                        "path": str(cp),
                        "step": int(st),
                        "sha256": str(item["sha256"]) if item.get("sha256") else None,
                        "grad_norm": None,
                        "source": f"result.json:{key}",
                    })
        man = _read_json_dict(run_dir / "manifest.json") or {}
        for item in (man.get("checkpoints") or []):
            if isinstance(item, dict) and item.get("path") and _is_finite_num(item.get("step")):
                records.append({
                    "path": str(item["path"]),
                    "step": int(item["step"]),
                    "sha256": str(item["sha256"]) if item.get("sha256") else None,
                    "grad_norm": None,
                    "source": "manifest.json",
                })

    # Sort descending by step so newest eligible checkpoint is considered first
    records.sort(key=lambda r: (int(r["step"]), str(r["path"])), reverse=True)
    return records


def _extract_spike_from_metrics_jsonl(run_dir: Path) -> Tuple[Optional[int], List[str], Optional[Dict[str, Any]]]:
    mpath = run_dir / "metrics.jsonl"
    if not mpath.is_file():
        return None, [], None
    rows: List[Dict[str, Any]] = []
    try:
        for ln in mpath.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    rows.append(obj)
            except ValueError:
                continue
    except OSError:
        return None, [], None

    gn_rows: List[Dict[str, Any]] = []
    for idx, row in enumerate(rows):
        for k, v in row.items():
            if GRAD_NORM_KEY_RE.search(str(k)):
                gn_rows.append({"step": row.get("step", idx), "grad_norm": v, "batch_id": row.get("batch_id")})
                break
    det = detect_grad_norm_spike(gn_rows)
    if not det.get("spiked") or not det.get("first_spike"):
        return None, [], det
    first = det["first_spike"]
    s_step = int(first["step"]) if _is_finite_num(first.get("step")) else None
    t_batches: List[str] = []
    for sp in det.get("spikes") or []:
        bid = sp.get("batch_id")
        if bid and str(bid) not in t_batches:
            t_batches.append(str(bid))
    return s_step, t_batches, det


def _append_quarantined_batches(
    run_dir: Path,
    run_id: str,
    batch_ids: Sequence[str],
    *,
    spike_step: Optional[int],
    rollback_step: int,
    reason: str = "grad_norm_spike",
) -> Tuple[Path, List[Dict[str, Any]]]:
    qpath = run_dir / "quarantined_batches.jsonl"
    existing_ids = set()
    if qpath.is_file():
        try:
            for ln in qpath.read_text(encoding="utf-8", errors="replace").splitlines():
                s = ln.strip()
                if not s:
                    continue
                try:
                    row = json.loads(s)
                    if isinstance(row, dict) and row.get("batch_id") is not None:
                        existing_ids.add(str(row["batch_id"]))
                except ValueError:
                    pass
        except OSError:
            pass

    appended: List[Dict[str, Any]] = []
    now_ts = round(time.time(), 3)
    now_iso = _iso()
    to_write: List[bytes] = []
    for raw_bid in batch_ids:
        bid = str(raw_bid).strip()
        if not bid or bid in existing_ids:
            continue
        existing_ids.add(bid)
        rec = {
            "schema": "nnharness.quarantined_batch/v1",
            "run_id": run_id,
            "batch_id": bid,
            "spike_step": spike_step,
            "rollback_to_step": rollback_step,
            "reason": reason,
            "ts": now_ts,
            "at": now_iso,
        }
        appended.append(rec)
        to_write.append((json.dumps(rec, sort_keys=True) + "\n").encode("utf-8"))

    if to_write:
        qpath.parent.mkdir(parents=True, exist_ok=True)
        with open(qpath, "ab") as f:
            for line_b in to_write:
                f.write(line_b)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
    return qpath, appended


def plan_rollback(
    root: Path,
    run_dir: Path,
    *,
    k_steps: int = 100,
    spike_step: Optional[int] = None,
    toxic_batch_ids: Optional[Sequence[str]] = None,
    execute: bool = False,
) -> Dict[str, Any]:
    """Select the latest verified-healthy pre-spike checkpoint and optionally quarantine toxic batches.

    Never selects a checkpoint at `step >= spike_step` (avoiding spike-poisoned optimizer moments).
    Prefers the latest verified checkpoint with `step <= spike_step - k_steps`, falling back to
    the latest verified checkpoint strictly `< spike_step` if none precedes the full `k_steps` window.
    When `execute=True`, appends toxic `batch_id`s to `run_dir / "quarantined_batches.jsonl"` and
    anchors a `"rollback"` event in `.claude/state/integrity.jsonl`.
    """
    root_p = Path(root).resolve()
    rdir = _resolve_run_dir(root_p, Path(run_dir))
    run_id = rdir.name
    k = max(1, int(k_steps))

    if not rdir.is_dir():
        return {"ok": False, "status": "run_not_found", "error": f"Run directory not found: {rdir}", "run_id": run_id}

    auto_spike_step, auto_batches, spike_det = _extract_spike_from_metrics_jsonl(rdir)
    eff_spike_step: Optional[int] = int(spike_step) if spike_step is not None else auto_spike_step
    batches: List[str] = []
    for b in list(toxic_batch_ids or []) + list(auto_batches):
        bs = str(b).strip()
        if bs and bs not in batches:
            batches.append(bs)

    records = _load_healthy_checkpoints(rdir)
    if not records:
        return {
            "ok": False,
            "status": "no_healthy_checkpoints",
            "error": f"No healthy checkpoints recorded in {rdir}",
            "run_id": run_id,
            "spike_step": eff_spike_step,
        }

    cutoff = (eff_spike_step - k) if eff_spike_step is not None else None
    primary_cands: List[Dict[str, Any]] = []
    fallback_cands: List[Dict[str, Any]] = []
    for rec in records:
        st = int(rec["step"])
        if eff_spike_step is not None and st >= eff_spike_step:
            continue
        if cutoff is not None and st <= cutoff:
            primary_cands.append(rec)
        else:
            fallback_cands.append(rec)

    selected: Optional[Dict[str, Any]] = None
    used_fallback_window = False
    rejected_candidates: List[Dict[str, Any]] = []

    for is_fb, bucket in ((False, primary_cands), (True, fallback_cands)):
        for rec in bucket:
            cpath = _resolve_ckpt_path(root_p, rdir, rec["path"])
            if cpath is None:
                rejected_candidates.append({
                    "path": rec["path"],
                    "step": rec["step"],
                    "reason": "path_outside_workspace",
                })
                continue
            v_ok, actual_sha, v_reason = _verify_ckpt_sha(cpath, rec.get("sha256"))
            if v_ok:
                selected = {
                    "path": str(cpath),
                    "rel_path": rec["path"],
                    "step": int(rec["step"]),
                    "expected_sha256": rec.get("sha256"),
                    "verified_sha256": actual_sha,
                    "source": rec.get("source"),
                    "grad_norm": rec.get("grad_norm"),
                }
                used_fallback_window = is_fb
                break
            rejected_candidates.append({
                "path": rec["path"],
                "step": rec["step"],
                "reason": v_reason,
            })
        if selected is not None:
            break

    if selected is None:
        return {
            "ok": False,
            "status": "no_verified_healthy_checkpoint",
            "error": "No verified-healthy checkpoint found strictly before spike_step",
            "run_id": run_id,
            "spike_step": eff_spike_step,
            "k_steps": k,
            "cutoff_step": cutoff,
            "rejected_candidates": rejected_candidates,
        }

    plan: Dict[str, Any] = {
        "ok": True,
        "schema": "nnharness.rollback_plan/v1",
        "status": "executed" if execute else "planned",
        "run_id": run_id,
        "run_dir": str(rdir),
        "spike_step": eff_spike_step,
        "k_steps": k,
        "cutoff_step": cutoff,
        "fallback_within_k_window": used_fallback_window,
        "selected_checkpoint": selected,
        "rejected_candidates": rejected_candidates,
        "toxic_batch_ids": batches,
        "spike_detection": spike_det,
        "executed": bool(execute),
    }

    if execute:
        qpath, appended = _append_quarantined_batches(
            rdir,
            run_id,
            batches,
            spike_step=eff_spike_step,
            rollback_step=int(selected["step"]),
        )
        plan["quarantined_batches_file"] = str(qpath)
        plan["quarantined_appended"] = appended
        plan_path = rdir / "rollback_plan.json"
        _atomic_write_json(plan_path, plan)
        plan["rollback_plan_file"] = str(plan_path)

        # Anchor rollback event in hash-chained integrity.jsonl
        from .integrity import append_integrity_event
        anchor_row = append_integrity_event(
            root_p,
            "rollback",
            {
                "run_id": run_id,
                "spike_step": eff_spike_step,
                "k_steps": k,
                "selected_step": int(selected["step"]),
                "checkpoint_sha256": selected.get("verified_sha256"),
                "checkpoint_path": selected.get("rel_path"),
                "toxic_batch_ids": batches,
            },
        )
        plan["integrity_event_seq"] = anchor_row.get("seq")
        plan["integrity_event_hash"] = anchor_row.get("hash")

    return plan


def summarize_project_telemetry(
    root: Path,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    max_runs: int = 40,
) -> Dict[str, Any]:
    """Read-only telemetry summary across recent runs for `nn ui` / `nn mfu --root`."""
    root_p = Path(root).resolve()
    cfg_eff = cfg if isinstance(cfg, dict) else load_config(root_p)
    runs_dir = root_p / str(cfg_eff.get("runs_dir") or "runs")

    mfu_vals: List[Tuple[str, float]] = []
    hfu_vals: List[Tuple[str, float]] = []
    goodput_vals: List[Tuple[str, float]] = []
    spike_runs: List[Dict[str, Any]] = []
    latest_bottleneck: Optional[Dict[str, Any]] = None
    runs_scanned = 0

    if runs_dir.is_dir():
        rdirs = sorted(
            [d for d in runs_dir.iterdir() if d.is_dir() and not d.name.startswith((".", "_"))],
            key=lambda d: d.name,
            reverse=True,
        )[:max_runs]
        for rdir in rdirs:
            runs_scanned += 1
            rid = rdir.name
            res = _read_json_dict(rdir / "result.json") or {}
            hb = _read_json_dict(rdir / "heartbeat.json") or {}
            tel = _read_json_dict(rdir / "telemetry.json") or {}

            # Extract MFU / HFU / Goodput from telemetry.json, result.json, or heartbeat.json
            for container in (tel, res.get("extra"), res.get("metrics"), hb.get("extra"), hb.get("latest")):
                if not isinstance(container, dict):
                    continue
                if _is_finite_num(container.get("mfu")) and not any(r == rid for r, _ in mfu_vals):
                    mfu_vals.append((rid, float(container["mfu"])))
                if _is_finite_num(container.get("hfu")) and not any(r == rid for r, _ in hfu_vals):
                    hfu_vals.append((rid, float(container["hfu"])))
                gp = container.get("goodput_ratio") if container.get("goodput_ratio") is not None else container.get("goodput")
                if _is_finite_num(gp) and not any(r == rid for r, _ in goodput_vals):
                    goodput_vals.append((rid, float(gp)))
                if latest_bottleneck is None and isinstance(container.get("timing_split"), dict):
                    latest_bottleneck = classify_bottleneck(
                        container.get("timing_split"),
                        gpu_util_pct=container.get("gpu_util_pct"),
                        tensor_active_pct=container.get("tensor_active_pct"),
                        per_rank_step_ms=container.get("per_rank_step_ms"),
                    )
                    latest_bottleneck["run_id"] = rid

            # Scan metrics.jsonl for grad_norm spikes & fallback mfu/timing_split
            mpath = rdir / "metrics.jsonl"
            if mpath.is_file():
                try:
                    raw_lines = mpath.read_text(encoding="utf-8", errors="replace").splitlines()[-512:]
                except OSError:
                    raw_lines = []
                gn_rows: List[Dict[str, Any]] = []
                last_mfu = None
                last_hfu = None
                last_tsplit = None
                last_gpu_u = None
                last_ten_a = None
                last_ranks = None
                for idx, ln in enumerate(raw_lines):
                    s = ln.strip()
                    if not s:
                        continue
                    try:
                        row = json.loads(s)
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    for k, v in row.items():
                        ks = str(k)
                        if GRAD_NORM_KEY_RE.search(ks):
                            gn_rows.append({"step": row.get("step", idx), "grad_norm": v, "batch_id": row.get("batch_id")})
                        elif ks.lower() == "mfu" and _is_finite_num(v):
                            last_mfu = float(v)
                        elif ks.lower() == "hfu" and _is_finite_num(v):
                            last_hfu = float(v)
                        elif ks.lower() == "gpu_util_pct" and _is_finite_num(v):
                            last_gpu_u = float(v)
                        elif ks.lower() == "tensor_active_pct" and _is_finite_num(v):
                            last_ten_a = float(v)
                    if isinstance(row.get("timing_split"), dict):
                        last_tsplit = row["timing_split"]
                    if row.get("per_rank_step_ms") is not None:
                        last_ranks = row["per_rank_step_ms"]

                if last_mfu is not None and not any(r == rid for r, _ in mfu_vals):
                    mfu_vals.append((rid, last_mfu))
                if last_hfu is not None and not any(r == rid for r, _ in hfu_vals):
                    hfu_vals.append((rid, last_hfu))
                if latest_bottleneck is None and (last_tsplit is not None or last_ranks is not None or (last_gpu_u is not None and last_ten_a is not None)):
                    latest_bottleneck = classify_bottleneck(
                        last_tsplit,
                        gpu_util_pct=last_gpu_u,
                        tensor_active_pct=last_ten_a,
                        per_rank_step_ms=last_ranks,
                    )
                    latest_bottleneck["run_id"] = rid

                if gn_rows:
                    det = detect_grad_norm_spike(gn_rows)
                    if det.get("spiked"):
                        spike_runs.append({
                            "run_id": rid,
                            "spike_count": det["spike_count"],
                            "first_spike": det["first_spike"],
                            "max_z": det["max_z"],
                        })

    latest_mfu = mfu_vals[0][1] if mfu_vals else None
    latest_hfu = hfu_vals[0][1] if hfu_vals else None
    latest_gp = goodput_vals[0][1] if goodput_vals else None
    gp_status = (
        "healthy" if (latest_gp is not None and latest_gp >= 0.90)
        else ("degraded" if (latest_gp is not None and latest_gp >= 0.70)
              else ("collapsed" if latest_gp is not None else "idle"))
    )

    return {
        "ok": True,
        "runs_scanned": runs_scanned,
        "latest_mfu": round(latest_mfu, 6) if latest_mfu is not None else None,
        "latest_mfu_run": mfu_vals[0][0] if mfu_vals else None,
        "latest_hfu": round(latest_hfu, 6) if latest_hfu is not None else None,
        "goodput_ratio": round(latest_gp, 6) if latest_gp is not None else None,
        "goodput_status": gp_status,
        "bottleneck": latest_bottleneck,
        "grad_norm_spike_count": len(spike_runs),
        "grad_norm_spike_runs": spike_runs[:20],
    }


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for `nn mfu`."""
    ap = argparse.ArgumentParser(
        prog="nn mfu",
        description="Compute dense-peak MFU/HFU/Goodput and bottleneck diagnosis (pure stdlib).",
    )
    ap.add_argument("--root", default=".", help="Project root for run telemetry summary when --params is omitted")
    ap.add_argument("--params", type=float, default=None, help="Total non-embedding model parameter count N")
    ap.add_argument("--tokens-per-sec", "--tok-s", dest="tokens_per_sec", type=float, default=None, help="Cluster throughput in tokens/sec")
    ap.add_argument("--gpu", default="H100_SXM5", help="GPU model (e.g. H100_SXM5, B200, RTX_5090, MI300X)")
    ap.add_argument("--precision", default="bf16", help="Compute precision (bf16, fp16, fp8, fp4, tf32, fp32)")
    ap.add_argument("--num-gpus", type=int, default=1, help="Number of GPUs")
    ap.add_argument("--checkpointing", default="none", choices=["none", "selective", "full"], help="Activation checkpointing mode")
    ap.add_argument("--layers", type=int, default=0, help="Number of transformer layers L (for 12*L*seq*D attention term)")
    ap.add_argument("--seq-len", type=int, default=0, help="Sequence length (for 12*L*seq*D attention term)")
    ap.add_argument("--hidden-dim", type=int, default=0, help="Hidden dimension D (for 12*L*seq*D attention term)")
    ap.add_argument("--peak-tflops", type=float, default=None, help="Manual dense base-clock peak TFLOPS per GPU")
    ap.add_argument("--sparse-spec", action="store_true", help="Flag indicating a 2:4 sparse spec (explicitly rejected)")
    ap.add_argument("--target-mfu", type=float, default=None, help="Target MFU for GPU-hour savings projection")
    ap.add_argument("--valid-gpu-hours", type=float, default=None, help="Valid productive GPU-hours for Goodput")
    ap.add_argument("--total-gpu-hours", type=float, default=None, help="Total billed GPU-hours for Goodput")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON")
    args = ap.parse_args(argv)

    if args.params is not None or args.tokens_per_sec is not None or args.sparse_spec:
        res = compute_mfu_hfu(
            args.params if args.params is not None else 0.0,
            args.tokens_per_sec if args.tokens_per_sec is not None else 0.0,
            gpu_model=args.gpu,
            precision=args.precision,
            num_gpus=args.num_gpus,
            activation_checkpointing=args.checkpointing,
            num_layers=args.layers,
            seq_len=args.seq_len,
            hidden_dim=args.hidden_dim,
            peak_tflops_override=args.peak_tflops,
            is_sparse_spec=bool(args.sparse_spec),
            target_mfu=args.target_mfu,
        )
        if res.get("ok") and args.valid_gpu_hours is not None and args.total_gpu_hours is not None:
            res["goodput"] = compute_goodput(args.valid_gpu_hours, args.total_gpu_hours)
    elif args.valid_gpu_hours is not None and args.total_gpu_hours is not None:
        res = compute_goodput(args.valid_gpu_hours, args.total_gpu_hours)
    else:
        res = summarize_project_telemetry(Path(args.root))

    if args.as_json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        if not res.get("ok"):
            sys.stderr.write(f"ERROR: {res.get('error')}\n")
        elif "mfu_pct" in res:
            print(
                f"MFU={res['mfu_pct']:.2f}% | HFU={res['hfu_pct']:.2f}% "
                f"({res['gpu_model']} x{res['num_gpus']} {res['precision']}, dense peak={res['cluster_dense_peak_tflops']:.1f} TFLOPS)"
            )
            proj = res.get("savings_projection") or {}
            if proj.get("ok"):
                print(
                    f"Projection to {proj['target_mfu'] * 100.0:.1f}% MFU: "
                    f"{proj['gpu_hour_delta_pct']:+.2f}% GPU-hours ({proj['speedup_factor']:.2f}x speedup)"
                )
        elif "goodput_pct" in res:
            print(f"Goodput={res['goodput_pct']:.2f}% ({res['status']}), wasted={res['wasted_gpu_hours']:.3f} GPU-h")
        else:
            print(
                f"Telemetry summary ({res['runs_scanned']} run(s)): "
                f"MFU={res['latest_mfu']}, Goodput={res['goodput_ratio']} ({res['goodput_status']}), "
                f"grad_norm spikes={res['grad_norm_spike_count']}"
            )
    return 0 if res.get("ok") else 1


def rollback_main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for `nn rollback`."""
    ap = argparse.ArgumentParser(
        prog="nn rollback",
        description="Plan or execute poison-aware pre-spike K-step checkpoint rollback + toxic batch quarantine.",
    )
    ap.add_argument("run", nargs="?", default=None, help="Run directory or run ID under runs/")
    ap.add_argument("--run", dest="run_opt", default=None, help="Run directory or run ID (alternative to positional)")
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--k-steps", type=int, default=100, help="Minimum steps before spike_step to roll back (default: 100)")
    ap.add_argument("--spike-step", type=int, default=None, help="Explicit spike step (auto-detected from metrics.jsonl if omitted)")
    ap.add_argument("--toxic-batch", action="append", default=[], help="Toxic batch_id to quarantine (repeatable)")
    ap.add_argument("--execute", action="store_true", help="Write quarantined_batches.jsonl, rollback_plan.json & anchor integrity.jsonl")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON")
    args = ap.parse_args(argv)

    target_run = args.run_opt or args.run
    if not target_run:
        err = {"ok": False, "error": "Provide a run ID or run directory path"}
        if args.as_json:
            print(json.dumps(err, indent=2))
        else:
            sys.stderr.write(f"ERROR: {err['error']}\n")
        return 2

    res = plan_rollback(
        Path(args.root),
        Path(target_run),
        k_steps=args.k_steps,
        spike_step=args.spike_step,
        toxic_batch_ids=args.toxic_batch,
        execute=bool(args.execute),
    )
    if args.as_json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        if res.get("ok"):
            sel = res["selected_checkpoint"]
            print(
                f"Rollback ({res['status']}): run={res['run_id']} spike_step={res['spike_step']} -> "
                f"checkpoint step={sel['step']} ({sel['rel_path']}, sha256={str(sel.get('verified_sha256') or '')[:12]})"
            )
            if res.get("toxic_batch_ids"):
                print(f"Quarantined batches: {', '.join(res['toxic_batch_ids'])}")
        else:
            sys.stderr.write(f"ERROR: {res.get('error')}\n")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
