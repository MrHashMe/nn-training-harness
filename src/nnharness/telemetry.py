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

from ._common import atomic_write_json as _atomic_write_json
from ._common import is_finite_num as _is_finite_num
from ._common import is_reparse_or_symlink as _is_reparse_or_symlink
from ._common import iso_now as _iso
from ._common import load_config
from ._common import read_json_dict as _read_json_dict
from ._common import safe_resolve_under as _safe_resolve_under
from ._common import sha256_file as _sha256_file
from ._scrub import is_sensitive_path as _is_sensitive_path
from ._scrub import path_or_suffix_sensitive as _path_or_suffix_sensitive

# Built-in DENSE base-clock Tensor Core / Matrix / MXU / Metal peak TFLOPS catalog (NEVER 2:4 sparse specs).
DENSE_PEAK_TFLOPS: Dict[str, Dict[str, float]] = {
    # NVIDIA Data Center & Workstation
    "H100_SXM5": {"bf16": 989.5, "fp16": 989.5, "fp8": 1979.0, "tf32": 494.75, "fp32": 67.0},
    "H100_PCIE": {"bf16": 756.5, "fp16": 756.5, "fp8": 1513.0, "tf32": 378.25, "fp32": 51.0},
    "H200_SXM": {"bf16": 989.5, "fp16": 989.5, "fp8": 1979.0, "tf32": 494.75, "fp32": 67.0},
    "H20": {"bf16": 148.0, "fp16": 148.0, "fp8": 296.0, "tf32": 74.0, "fp32": 44.0},
    "L40S": {"bf16": 362.05, "fp16": 362.05, "fp8": 733.0, "tf32": 183.2, "fp32": 91.6},
    "B200": {"bf16": 2250.0, "fp16": 2250.0, "fp8": 4500.0, "fp4": 9000.0, "tf32": 1125.0, "fp32": 80.0},
    "GB200": {"bf16": 2500.0, "fp16": 2500.0, "fp8": 5000.0, "fp4": 10000.0, "tf32": 1250.0, "fp32": 90.0},
    "B300": {"bf16": 2500.0, "fp16": 2500.0, "fp8": 5000.0, "fp4": 15000.0, "tf32": 1250.0, "fp32": 90.0},
    "RTX_PRO_6000": {"bf16": 250.0, "fp16": 250.0, "fp8": 500.0, "fp4": 1000.0, "tf32": 250.0, "fp32": 125.0},
    "RTX_5090": {"bf16": 209.5, "fp16": 209.5, "fp8": 419.0, "fp4": 838.0, "tf32": 209.5, "fp32": 104.8},
    "RTX_4090": {"bf16": 165.2, "fp16": 165.2, "fp8": 330.3, "tf32": 165.2, "fp32": 82.6},
    "A100_SXM": {"bf16": 312.0, "fp16": 312.0, "tf32": 156.0, "fp32": 19.5},
    # AMD Instinct CDNA2 / CDNA3 / CDNA4
    "MI250X": {"bf16": 383.0, "fp16": 383.0, "fp32": 95.7},
    "MI300X": {"bf16": 1307.0, "fp16": 1307.0, "fp8": 2614.0, "fp32": 163.4},
    "MI325X": {"bf16": 1307.0, "fp16": 1307.0, "fp8": 2614.0, "fp32": 163.4},
    "MI355X": {"bf16": 2500.0, "fp16": 2500.0, "fp8": 5000.0, "fp4": 10000.0, "fp32": 157.3},
    # Google Cloud TPU (per-chip dense MXU peak)
    "TPU_V5E": {"bf16": 197.0, "fp16": 197.0, "fp8": 393.0, "fp32": 12.3},
    "TPU_V5P": {"bf16": 459.0, "fp16": 459.0, "fp8": 918.0, "fp32": 28.7},
    "TPU_V6E": {"bf16": 918.0, "fp16": 918.0, "fp8": 1836.0, "fp32": 57.4},
    # Apple Silicon (Metal GPU dense FP32 & 2x FP16/BF16 rates)
    "M1_PRO": {"bf16": 10.4, "fp16": 10.4, "fp32": 5.2},
    "M1_MAX": {"bf16": 20.8, "fp16": 20.8, "fp32": 10.4},
    "M1_ULTRA": {"bf16": 42.0, "fp16": 42.0, "fp32": 21.0},
    "M2_PRO": {"bf16": 13.6, "fp16": 13.6, "fp32": 6.8},
    "M2_MAX": {"bf16": 27.2, "fp16": 27.2, "fp32": 13.6},
    "M2_ULTRA": {"bf16": 54.4, "fp16": 54.4, "fp32": 27.2},
    "M3_PRO": {"bf16": 14.8, "fp16": 14.8, "fp32": 7.4},
    "M3_MAX": {"bf16": 32.8, "fp16": 32.8, "fp32": 16.4},
    "M3_ULTRA": {"bf16": 65.6, "fp16": 65.6, "fp32": 32.8},
    "M4_PRO": {"bf16": 18.4, "fp16": 18.4, "fp32": 9.2},
    "M4_MAX": {"bf16": 36.8, "fp16": 36.8, "fp32": 18.4},
    "M4_ULTRA": {"bf16": 73.6, "fp16": 73.6, "fp32": 36.8},
}

_GPU_ALIASES: Dict[str, str] = {
    "H100": "H100_SXM5",
    "H100_SXM": "H100_SXM5",
    "NVIDIA_H100_80GB_HBM3": "H100_SXM5",
    "NVIDIA_H100_PCIE": "H100_PCIE",
    "H200": "H200_SXM",
    "NVIDIA_H200": "H200_SXM",
    "NVIDIA_H200_80GB": "H200_SXM",
    "NVIDIA_H200_141GB": "H200_SXM",
    "NVIDIA_H20": "H20",
    "NVIDIA_H20_96GB": "H20",
    "NVIDIA_L40S": "L40S",
    "L40S_48GB": "L40S",
    "NVIDIA_B200": "B200",
    "NVIDIA_GB200": "GB200",
    "NVIDIA_B300": "B300",
    "GB300": "B300",
    "NVIDIA_GB300": "B300",
    "BLACKWELL_ULTRA": "B300",
    "NVIDIA_RTX_PRO_6000": "RTX_PRO_6000",
    "NVIDIA_RTX_PRO_6000_BLACKWELL": "RTX_PRO_6000",
    "RTX_PRO_6000_BLACKWELL": "RTX_PRO_6000",
    "RTX6000_BLACKWELL": "RTX_PRO_6000",
    "NVIDIA_GEFORCE_RTX_5090": "RTX_5090",
    "GEFORCE_RTX_5090": "RTX_5090",
    "RTX5090": "RTX_5090",
    "NVIDIA_GEFORCE_RTX_4090": "RTX_4090",
    "GEFORCE_RTX_4090": "RTX_4090",
    "RTX4090": "RTX_4090",
    "A100": "A100_SXM",
    "A100_80GB": "A100_SXM",
    "AMD_INSTINCT_MI250X": "MI250X",
    "AMD_INSTINCT_MI300X": "MI300X",
    "AMD_INSTINCT_MI325X": "MI325X",
    "AMD_INSTINCT_MI355X": "MI355X",
    "V5E": "TPU_V5E",
    "TPUV5E": "TPU_V5E",
    "GOOGLE_TPU_V5E": "TPU_V5E",
    "V5P": "TPU_V5P",
    "TPUV5P": "TPU_V5P",
    "GOOGLE_TPU_V5P": "TPU_V5P",
    "V6E": "TPU_V6E",
    "TPUV6E": "TPU_V6E",
    "TRILLIUM": "TPU_V6E",
    "TPU_TRILLIUM": "TPU_V6E",
    "GOOGLE_TPU_V6E": "TPU_V6E",
    "APPLE_M1_PRO": "M1_PRO",
    "APPLE_M1_MAX": "M1_MAX",
    "APPLE_M1_ULTRA": "M1_ULTRA",
    "APPLE_M2_PRO": "M2_PRO",
    "APPLE_M2_MAX": "M2_MAX",
    "APPLE_M2_ULTRA": "M2_ULTRA",
    "APPLE_M3_PRO": "M3_PRO",
    "APPLE_M3_MAX": "M3_MAX",
    "APPLE_M3_ULTRA": "M3_ULTRA",
    "APPLE_M4_PRO": "M4_PRO",
    "APPLE_M4_MAX": "M4_MAX",
    "APPLE_M4_ULTRA": "M4_ULTRA",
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
    """Normalize free-form accelerator strings (NVIDIA/AMD/Apple/TPU) to a canonical catalog key."""
    key = re.sub(r"[^A-Za-z0-9]+", "_", str(gpu_model or "").strip().upper()).strip("_")
    if key in DENSE_PEAK_TFLOPS:
        return key
    if key in _GPU_ALIASES:
        return _GPU_ALIASES[key]
    padded = f"_{key}_"
    by_len = sorted(DENSE_PEAK_TFLOPS.keys(), key=len, reverse=True)
    for cand in by_len:
        if f"_{cand}_" in padded:
            return cand
    for alias in sorted(_GPU_ALIASES.keys(), key=len, reverse=True):
        if f"_{alias}_" in padded:
            return _GPU_ALIASES[alias]
    for cand in by_len:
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
    active_params: Optional[float] = None,
    hidden_size: Optional[int] = None,
    kv_heads: Optional[int] = None,
    peak_tflops_override: Optional[float] = None,
    is_sparse_spec: bool = False,
    target_mfu: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute exact dense-peak MFU, HFU (accounting for activation checkpointing), and savings projection.

    Supports both dense models (`6 * num_params`) and sparse Mixture-of-Experts (`6 * active_params`)
    plus sequence attention term (`12 * num_layers * d_model * seq_len`).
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

    n_params = float(num_params)
    if active_params is not None:
        if not (_is_finite_num(active_params) and 0.0 < float(active_params) <= n_params):
            return {
                "ok": False,
                "error": f"active_params must be finite in (0, num_params] (got {active_params!r} vs num_params={n_params})",
            }
        n_active = float(active_params)
    else:
        n_active = n_params

    if hidden_size is not None:
        if not (_is_finite_num(hidden_size) and int(hidden_size) >= 0):
            return {"ok": False, "error": f"hidden_size must be >= 0 (got {hidden_size!r})"}
        d_model = int(hidden_size)
    else:
        d_model = max(0, int(hidden_dim or 0))

    kv_h: Optional[int] = None
    if kv_heads is not None:
        if not (_is_finite_num(kv_heads) and int(kv_heads) >= 1):
            return {"ok": False, "error": f"kv_heads must be an integer >= 1 (got {kv_heads!r})"}
        kv_h = int(kv_heads)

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

    tok_s = float(tokens_per_sec)
    n_layers = max(0, int(num_layers or 0))
    s_len = max(0, int(seq_len or 0))

    base_flops_per_tok = 6.0 * n_active
    attn_flops_per_tok = float(12 * n_layers * s_len * d_model) if (n_layers > 0 and s_len > 0 and d_model > 0) else 0.0
    model_flops_per_tok = base_flops_per_tok + attn_flops_per_tok
    hardware_flops_per_tok = model_flops_per_tok * recompute_mult

    achieved_model_tflops = (model_flops_per_tok * tok_s) / 1e12
    achieved_hw_tflops = (hardware_flops_per_tok * tok_s) / 1e12
    cluster_dense_peak_tflops = float(num_gpus) * dense_peak_tflops

    mfu = achieved_model_tflops / cluster_dense_peak_tflops
    hfu = achieved_hw_tflops / cluster_dense_peak_tflops

    tgt = float(target_mfu) if (target_mfu is not None and _is_finite_num(target_mfu) and float(target_mfu) > 0.0) else (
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
        "active_params": n_active,
        "is_moe": bool(active_params is not None and n_active < n_params),
        "hidden_size": d_model,
        "kv_heads": kv_h,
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


_NUM_PREFIX_RE = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?)")


def _parse_metric_number(val: Any) -> Tuple[Optional[float], str]:
    """Parse finite number from raw int/float, `{"value": x, "unit": u}` dict, or numeric string."""
    if _is_finite_num(val):
        return float(val), ""
    if isinstance(val, dict):
        inner = val.get("value")
        unit = str(val.get("unit") or "").strip()
        num, _ = _parse_metric_number(inner)
        return num, unit
    if isinstance(val, str):
        s = val.strip()
        m = _NUM_PREFIX_RE.match(s)
        if m:
            try:
                num = float(m.group(1))
                if math.isfinite(num):
                    return num, s[m.end():].strip()
            except ValueError:
                return None, ""
    return None, ""


def _to_gb(val: Any, default_unit: str = "gb") -> Optional[float]:
    num, unit = _parse_metric_number(val)
    if num is None or num < 0.0:
        return None
    u = (unit or default_unit).strip().lower()
    if u in ("b", "byte", "bytes"):
        return round(num / (1024.0 ** 3), 4)
    if u in ("kb", "kib"):
        return round(num / (1024.0 ** 2), 4)
    if u in ("mb", "mib"):
        return round(num / 1024.0, 4)
    if u in ("tb", "tib"):
        return round(num * 1024.0, 4)
    return round(num, 4)


def _norm_pct(num: float, *, unit: str = "", fraction_hint: bool = False) -> float:
    u = unit.strip().lower()
    if u == "%":
        return round(num, 4)
    if fraction_hint and 0.0 <= num <= 1.0:
        return round(num * 100.0, 4)
    return round(num, 4)


def ingest_gpu_metrics_json(payload: Any) -> Dict[str, Any]:
    """Normalize accelerator telemetry from NVIDIA (`nvidia-smi`/`dcgm`/`nvitop`), AMD (`amd-smi`/`rocm-smi`),
    Apple Silicon (Metal/MLX memory & bandwidth dicts), and Google TPU runtime metric dicts."""
    empty: Dict[str, Any] = {
        "backend": "unknown",
        "gpu_util_pct": None,
        "tensor_active_pct": None,
        "memory_util_pct": None,
        "memory_used_gb": None,
        "memory_total_gb": None,
        "bandwidth_gbps": None,
        "bandwidth_util_pct": None,
    }
    if isinstance(payload, dict):
        # Unwrap amd-smi wrapper `{"gpu_data": [...]}` or `{"gpus": [...]}`
        for list_k in ("gpu_data", "gpus", "devices"):
            if isinstance(payload.get(list_k), list):
                return ingest_gpu_metrics_json(payload[list_k])
        # Unwrap rocm-smi multi-card map `{"card0": {...}, "card1": {...}}`
        card_vals = [v for k, v in payload.items() if isinstance(v, dict) and str(k).lower().startswith(("card", "gpu", "device"))]
        if card_vals and len(card_vals) == len(payload):
            return ingest_gpu_metrics_json(card_vals)

    if isinstance(payload, list):
        items = [ingest_gpu_metrics_json(item) for item in payload]
        if not items:
            return empty
        out = dict(empty)
        backends = [str(x.get("backend") or "unknown") for x in items if x.get("backend") and x.get("backend") != "unknown"]
        if backends:
            out["backend"] = backends[0]
        for fk in ("gpu_util_pct", "tensor_active_pct", "memory_util_pct", "memory_used_gb", "memory_total_gb", "bandwidth_gbps", "bandwidth_util_pct"):
            vals = [float(x[fk]) for x in items if _is_finite_num(x.get(fk))]
            if vals:
                out[fk] = round(statistics.mean(vals), 2)
        return out

    if not isinstance(payload, dict):
        return empty

    out = dict(empty)
    backend = "unknown"

    # 1. NVIDIA / DCGM / nvitop
    for k in ("gpu_util_pct", "gpu_utilization", "utilization_gpu", "DCGM_FI_DEV_GPU_UTIL", "sm_util_pct"):
        num, unit = _parse_metric_number(payload.get(k))
        if num is not None:
            out["gpu_util_pct"] = _norm_pct(num, unit=unit)
            if "DCGM" in k or k in ("sm_util_pct", "utilization_gpu"):
                backend = "nvidia"
            break
    for k in ("tensor_active_pct", "tensor_core_active_pct", "DCGM_FI_PROF_PIPE_TENSOR_ACTIVE", "pipe_tensor_active"):
        num, unit = _parse_metric_number(payload.get(k))
        if num is not None:
            out["tensor_active_pct"] = _norm_pct(num, unit=unit, fraction_hint=("DCGM" in k or k == "pipe_tensor_active"))
            backend = "nvidia"
            break

    # 2. AMD `amd-smi metric --json` and `rocm-smi --json`
    _usage = payload.get("usage")
    usage: Dict[str, Any] = _usage if isinstance(_usage, dict) else {}
    _mem_usage = payload.get("mem_usage")
    mem_usage: Dict[str, Any] = _mem_usage if isinstance(_mem_usage, dict) else {}
    if usage or mem_usage or any(k in payload for k in ("GPU use (%)", "GPU memory use (%)", "gfx_activity", "umc_activity", "GPU Memory Allocated (VRAM%)")):
        backend = "amd"
    if out["gpu_util_pct"] is None:
        for container, key in (
            (usage, "gfx_activity"),
            (payload, "gfx_activity"),
            (payload, "GPU use (%)"),
            (payload, "gpu_busy_percent"),
        ):
            num, unit = _parse_metric_number(container.get(key))
            if num is not None:
                out["gpu_util_pct"] = _norm_pct(num, unit=unit)
                backend = "amd"
                break
    if out["tensor_active_pct"] is None:
        for container, key in (
            (usage, "matrix_core_activity"),
            (usage, "mfma_activity"),
            (payload, "matrix_core_activity"),
            (payload, "mfma_activity"),
        ):
            num, unit = _parse_metric_number(container.get(key))
            if num is not None:
                out["tensor_active_pct"] = _norm_pct(num, unit=unit, fraction_hint=False)
                backend = "amd"
                break
    for container, key in (
        (usage, "umc_activity"),
        (payload, "umc_activity"),
        (payload, "GPU memory use (%)"),
        (payload, "GPU Memory Allocated (VRAM%)"),
        (payload, "vram_util_pct"),
    ):
        if out["memory_util_pct"] is not None:
            break
        num, unit = _parse_metric_number(container.get(key))
        if num is not None:
            out["memory_util_pct"] = _norm_pct(num, unit=unit)
            if backend == "unknown":
                backend = "amd"
    if out["memory_used_gb"] is None:
        for container, key, dunit in (
            (mem_usage, "used_vram", "mb"),
            (mem_usage, "total_vram_used", "mb"),
            (payload, "VRAM Total Used Memory (B)", "bytes"),
            (payload, "vram_used_mb", "mb"),
            (payload, "vram_used_gb", "gb"),
        ):
            gb = _to_gb(container.get(key), default_unit=dunit)
            if gb is not None:
                out["memory_used_gb"] = gb
                if backend == "unknown":
                    backend = "amd"
                break
    if out["memory_total_gb"] is None:
        for container, key, dunit in (
            (mem_usage, "total_vram", "mb"),
            (payload, "VRAM Total Memory (B)", "bytes"),
            (payload, "vram_total_mb", "mb"),
            (payload, "vram_total_gb", "gb"),
        ):
            gb = _to_gb(container.get(key), default_unit=dunit)
            if gb is not None:
                out["memory_total_gb"] = gb
                if backend == "unknown":
                    backend = "amd"
                break

    # 3. Apple Silicon Metal / MLX memory & bandwidth dicts
    apple_keys = (
        "metal_gpu_util_pct", "mlx_active_memory_gb", "active_memory_bytes", "active_memory_gb",
        "peak_memory_bytes", "peak_memory_gb", "wired_memory_bytes", "recommended_max_working_set_bytes",
        "unified_memory_used_gb", "unified_memory_total_gb", "memory_bandwidth_gbps", "metal_bandwidth_gbps",
    )
    if any(k in payload for k in apple_keys) or str(payload.get("backend") or payload.get("vendor") or "").lower() in ("apple", "metal", "mlx", "apple_metal"):
        backend = "apple_metal"
    if out["gpu_util_pct"] is None:
        for k in ("metal_gpu_util_pct", "gpu_active_pct", "device_utilization_pct", "metal_utilization"):
            num, unit = _parse_metric_number(payload.get(k))
            if num is not None:
                out["gpu_util_pct"] = _norm_pct(num, unit=unit, fraction_hint=(k == "metal_utilization"))
                backend = "apple_metal"
                break
    if out["memory_used_gb"] is None:
        for key, dunit in (
            ("mlx_active_memory_gb", "gb"),
            ("active_memory_gb", "gb"),
            ("active_memory_bytes", "bytes"),
            ("unified_memory_used_gb", "gb"),
            ("wired_memory_bytes", "bytes"),
            ("peak_memory_gb", "gb"),
            ("peak_memory_bytes", "bytes"),
            ("memory_used_gb", "gb"),
        ):
            gb = _to_gb(payload.get(key), default_unit=dunit)
            if gb is not None:
                out["memory_used_gb"] = gb
                break
    if out["memory_total_gb"] is None:
        for key, dunit in (
            ("unified_memory_total_gb", "gb"),
            ("recommended_max_working_set_gb", "gb"),
            ("recommended_max_working_set_bytes", "bytes"),
            ("memory_total_gb", "gb"),
        ):
            gb = _to_gb(payload.get(key), default_unit=dunit)
            if gb is not None:
                out["memory_total_gb"] = gb
                break
    for k in ("memory_bandwidth_gbps", "metal_bandwidth_gbps", "bandwidth_gbps", "hbm_bandwidth_gbps"):
        num, _ = _parse_metric_number(payload.get(k))
        if num is not None and num >= 0.0:
            out["bandwidth_gbps"] = round(num, 3)
            break
    for k in ("bandwidth_util_pct", "memory_bandwidth_util_pct", "memory_bandwidth_utilization"):
        num, unit = _parse_metric_number(payload.get(k))
        if num is not None:
            out["bandwidth_util_pct"] = _norm_pct(num, unit=unit, fraction_hint=(k == "memory_bandwidth_utilization"))
            break

    # 4. Google TPU runtime metrics
    tpu_keys = (
        "mxu_util_pct", "mxu_utilization", "tpu_mxu_util", "duty_cycle_pct", "tpu_duty_cycle_pct",
        "tensorcore_utilization", "hbm_util_pct", "hbm_used_gb", "hbm_total_gb",
    )
    if any(k in payload for k in tpu_keys) or str(payload.get("backend") or payload.get("accelerator") or "").lower().startswith("tpu"):
        backend = "tpu"
    if out["gpu_util_pct"] is None:
        for k in ("duty_cycle_pct", "tpu_duty_cycle_pct", "duty_cycle"):
            num, unit = _parse_metric_number(payload.get(k))
            if num is not None:
                out["gpu_util_pct"] = _norm_pct(num, unit=unit, fraction_hint=(k == "duty_cycle"))
                backend = "tpu"
                break
    if out["tensor_active_pct"] is None:
        for k in ("mxu_util_pct", "mxu_utilization", "tpu_mxu_util", "tensorcore_utilization"):
            num, unit = _parse_metric_number(payload.get(k))
            if num is not None:
                out["tensor_active_pct"] = _norm_pct(num, unit=unit, fraction_hint=(k != "mxu_util_pct"))
                backend = "tpu"
                break
    if out["memory_util_pct"] is None:
        num, unit = _parse_metric_number(payload.get("hbm_util_pct"))
        if num is not None:
            out["memory_util_pct"] = _norm_pct(num, unit=unit)
    if out["memory_used_gb"] is None:
        gb = _to_gb(payload.get("hbm_used_gb"), default_unit="gb")
        if gb is not None:
            out["memory_used_gb"] = gb
    if out["memory_total_gb"] is None:
        gb = _to_gb(payload.get("hbm_total_gb"), default_unit="gb")
        if gb is not None:
            out["memory_total_gb"] = gb

    # Derive memory_util_pct when used & total are known
    if out["memory_util_pct"] is None and out["memory_used_gb"] is not None and out["memory_total_gb"]:
        out["memory_util_pct"] = round(100.0 * float(out["memory_used_gb"]) / float(out["memory_total_gb"]), 2)

    if backend == "unknown" and (out["gpu_util_pct"] is not None or out["tensor_active_pct"] is not None):
        backend = "nvidia"
    out["backend"] = backend
    return out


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

    def _pick_ms(*keys: str) -> float:
        for k in keys:
            v = ts.get(k)
            if v is not None and _is_finite_num(v) and float(v) >= 0.0:
                return float(v)
        return 0.0

    compute_ms = _pick_ms("compute_ms", "compute")
    comm_ms = _pick_ms("comm_ms", "comm")
    data_wait_ms = _pick_ms("data_wait_ms", "data_ms", "data_wait", "data")
    stall_ms = _pick_ms("stall_ms", "stall")
    other_ms = _pick_ms("other_ms", "other")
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

    gpu_u = float(gpu_util_pct) if (gpu_util_pct is not None and _is_finite_num(gpu_util_pct)) else None
    ten_a = float(tensor_active_pct) if (tensor_active_pct is not None and _is_finite_num(tensor_active_pct)) else None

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


_PATHOLOGY_REMEDIATIONS: Dict[str, str] = {
    "MOE_ROUTER_COLLAPSE": (
        "Increase MoE auxiliary load-balancing / router z-loss weight, enable auxiliary-loss-free bias balancing "
        "(DeepSeek-V3 style), add router jitter noise, or raise expert capacity factor."
    ),
    "DEAD_EXPERTS": (
        "Perturb/reinitialize router logits for dead experts (<1% share), enable bias-based routing updates, "
        "or roll back to the latest balanced pre-collapse checkpoint."
    ),
    "LAYER_UPDATE_RATIO_OUT_OF_BAND": (
        "Audit per-layer learning rates and muP width scaling so ||dW||/||W|| stays in [1e-4, 1e-2], "
        "verify pre-norm / RMSNorm placement, and tighten gradient clipping on unstable layers."
    ),
    "ATTN_ENTROPY_COLLAPSE": (
        "Enable QK-Norm, lower peak learning rate / attention logit scale, verify RoPE/softmax stability, "
        "or roll back to a pre-collapse checkpoint."
    ),
    "LOGIT_Z_BLOWUP": (
        "Enable QK-Norm and logit soft-capping (e.g. tanh cap at 30-50), add auxiliary z-loss (1e-4 to 1e-3), "
        "and lower peak learning rate."
    ),
    "QUANT_UNDERFLOW_SATURATION": (
        "Switch FP8/NVFP4 scaling to finer-grained block/tile scaling (e.g. 1x128 / 128x128 or NVFP4 1x16), "
        "lengthen amax history window, or keep sensitive layers (embeddings/lm_head/router/norms) in BF16."
    ),
    "RLVR_ADVANTAGE_COLLAPSE": (
        "Filter trivial and impossible prompts (dynamic difficulty / DAPO oversampling), increase group size G, "
        "widen sampling temperature, and inspect verifier grading saturation."
    ),
    "RLVR_LENGTH_HACKING": (
        "Add soft overlong response penalty or Dr.GRPO token-level advantage normalization (removing length bias), "
        "cap max generation tokens, and audit verifier for verbosity reward hacking."
    ),
}


def _extract_named_nonneg_series(raw: Any) -> List[Tuple[str, float]]:
    out: List[Tuple[str, float]] = []
    if isinstance(raw, dict):
        for k, v in raw.items():
            if _is_finite_num(v) and float(v) >= 0.0:
                out.append((str(k), float(v)))
    elif isinstance(raw, (list, tuple)):
        for i, v in enumerate(raw):
            if _is_finite_num(v) and float(v) >= 0.0:
                out.append((f"expert_{i}", float(v)))
    return out


def _compute_cv_gini(vals: Sequence[float]) -> Tuple[Optional[float], Optional[float]]:
    n = len(vals)
    if n < 2:
        return None, None
    total = float(sum(vals))
    if total <= 0.0:
        return None, None
    mean = total / float(n)
    var = sum((x - mean) ** 2 for x in vals) / float(n)
    cv = math.sqrt(max(0.0, var)) / mean
    svals = sorted(vals)
    gini_num = sum((2 * (i + 1) - n - 1) * x for i, x in enumerate(svals))
    gini = max(0.0, min(1.0, gini_num / (float(n) * total)))
    return cv, gini


def _iter_layer_entries(raw_layers: Any) -> List[Tuple[str, Dict[str, Any]]]:
    entries: List[Tuple[str, Dict[str, Any]]] = []
    if isinstance(raw_layers, dict):
        metric_keys = {
            "update_ratio", "delta_w_over_w", "rel_update", "weight_update_ratio",
            "max_update_ratio", "min_update_ratio", "activation_rms", "act_rms",
            "hidden_rms", "max_activation_rms", "min_activation_rms",
        }
        if any(k in raw_layers for k in metric_keys):
            entries.append((str(raw_layers.get("name") or "global"), raw_layers))
        else:
            for lname, lval in raw_layers.items():
                if isinstance(lval, dict):
                    entries.append((str(lname), lval))
    elif isinstance(raw_layers, list):
        for idx, item in enumerate(raw_layers):
            if isinstance(item, dict):
                entries.append((str(item.get("name") or item.get("layer") or f"layer_{idx}"), item))
    return entries


def detect_training_pathologies(
    steps: Sequence[Dict[str, Any]],
    *,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Analyze optional structured step telemetry (`moe`, `layers`, `attn`, `quant`, `rlvr`) for 8 frontier
    precursor training pathologies before loss diverges:

      - `MOE_ROUTER_COLLAPSE`
      - `DEAD_EXPERTS`
      - `LAYER_UPDATE_RATIO_OUT_OF_BAND`
      - `ATTN_ENTROPY_COLLAPSE`
      - `LOGIT_Z_BLOWUP`
      - `QUANT_UNDERFLOW_SATURATION`
      - `RLVR_ADVANTAGE_COLLAPSE`
      - `RLVR_LENGTH_HACKING`
    """
    cfg_eff = cfg if isinstance(cfg, dict) else {}
    _pcfg = cfg_eff.get("pathologies")
    pcfg: Dict[str, Any] = _pcfg if isinstance(_pcfg, dict) else {}
    if not pcfg and isinstance(cfg_eff.get("alerts"), dict):
        pcfg = cfg_eff["alerts"]

    moe_cv_warn = float(pcfg.get("moe_router_cv_warn", 0.50))
    moe_cv_crit = float(pcfg.get("moe_router_cv_crit", 1.00))
    moe_gini_warn = float(pcfg.get("moe_router_gini_warn", 0.35))
    moe_gini_crit = float(pcfg.get("moe_router_gini_crit", 0.60))
    moe_drop_warn = float(pcfg.get("moe_token_drop_warn", 0.05))
    moe_drop_crit = float(pcfg.get("moe_token_drop_crit", 0.15))
    dead_min_frac = float(pcfg.get("dead_expert_min_frac", 0.01))
    upd_min = float(pcfg.get("update_ratio_min", 1e-4))
    upd_max = float(pcfg.get("update_ratio_max", 1e-2))
    rms_max = float(pcfg.get("activation_rms_max", 50.0))
    rms_min = float(pcfg.get("activation_rms_min", 1e-3))
    attn_ent_min = float(pcfg.get("attn_entropy_min", 0.15))
    logit_max_thresh = float(pcfg.get("max_logit_thresh", 50.0))
    z_loss_thresh = float(pcfg.get("z_loss_thresh", 1e-2))
    quant_under_pct = float(pcfg.get("quant_underflow_pct", 5.0))
    quant_over_pct = float(pcfg.get("quant_overflow_pct", 1.0))
    quant_clip_pct = float(pcfg.get("quant_clipping_pct", 5.0))
    rlvr_zero_adv_warn = float(pcfg.get("rlvr_zero_adv_warn", 0.70))
    rlvr_len_surge = float(pcfg.get("rlvr_length_surge_ratio", 1.50))

    rows = [r for r in (steps or []) if isinstance(r, dict)]
    by_code: Dict[str, Dict[str, Any]] = {}
    sev_rank = {"info": 0, "warning": 1, "critical": 2}

    def _record(code: str, severity: str, step: Any, message: str, details: Dict[str, Any]) -> None:
        cur = by_code.get(code)
        cand = {
            "code": code,
            "severity": severity,
            "step": step,
            "message": message,
            "details": details,
            "remediation": _PATHOLOGY_REMEDIATIONS.get(code, ""),
        }
        if cur is None:
            by_code[code] = cand
            return
        # Keep earliest step for rollback anchoring, but escalate severity/details if a later step is critical
        if sev_rank.get(severity, 0) > sev_rank.get(cur["severity"], 0):
            cand["first_step"] = cur.get("first_step", cur.get("step"))
            by_code[code] = cand

    layer_rms_hist: Dict[str, List[float]] = {}
    attn_ent_hist: List[Tuple[Any, float]] = []
    z_loss_hist: List[Tuple[Any, float]] = []
    rlvr_series: List[Tuple[Any, float, float]] = []

    for idx, row in enumerate(rows):
        step = row.get("step", idx)

        # 1 & 2. MoE Router Collapse & Dead Experts
        _moe = row.get("moe")
        moe: Dict[str, Any] = _moe if isinstance(_moe, dict) else {}
        if moe or any(
            k in row
            for k in (
                "router_cv", "router_gini", "token_drop_rate", "expert_loads",
                "expert_utilization", "dead_experts", "dead_experts_count",
                "router_entropy", "router_max_load", "dead_expert_frac",
                "probe/router_entropy", "probe/router_max_load", "probe/dead_expert_frac",
            )
        ):
            cv_val: Optional[float] = None
            for k in ("router_cv", "load_cv", "cv"):
                v = moe.get(k) if k in moe else row.get(k)
                if v is not None and _is_finite_num(v) and float(v) >= 0.0:
                    cv_val = float(v)
                    break
            gini_val: Optional[float] = None
            for k in ("router_gini", "gini"):
                v = moe.get(k) if k in moe else row.get(k)
                if v is not None and _is_finite_num(v) and float(v) >= 0.0:
                    gini_val = float(v)
                    break
            drop_val: Optional[float] = None
            for k, scale in (
                ("token_drop_rate", 1.0),
                ("dropped_tokens_frac", 1.0),
                ("drop_rate", 1.0),
                ("token_drop_pct", 0.01),
            ):
                v = moe.get(k) if k in moe else row.get(k)
                if v is not None and _is_finite_num(v) and float(v) >= 0.0:
                    drop_val = float(v) * scale
                    break
            router_ent_val: Optional[float] = None
            for k in ("router_entropy", "probe/router_entropy"):
                v = moe.get(k) if k in moe else row.get(k)
                if v is not None and _is_finite_num(v) and float(v) >= 0.0:
                    router_ent_val = float(v)
                    break
            router_max_load_val: Optional[float] = None
            for k in ("router_max_load", "probe/router_max_load"):
                v = moe.get(k) if k in moe else row.get(k)
                if v is not None and _is_finite_num(v) and float(v) >= 0.0:
                    router_max_load_val = float(v)
                    break

            raw_loads = None
            for k in ("expert_loads", "expert_utilization", "expert_fractions"):
                if k in moe:
                    raw_loads = moe[k]
                    break
                if k in row:
                    raw_loads = row[k]
                    break
            named_loads = _extract_named_nonneg_series(raw_loads) if raw_loads is not None else []
            if named_loads:
                calc_cv, calc_gini = _compute_cv_gini([v for _, v in named_loads])
                if cv_val is None:
                    cv_val = calc_cv
                if gini_val is None:
                    gini_val = calc_gini

            collapse_reasons: List[str] = []
            collapse_sev = "warning"
            if cv_val is not None and cv_val > moe_cv_warn:
                collapse_reasons.append(f"router_cv={cv_val:.3f} (>{moe_cv_warn})")
                if cv_val > moe_cv_crit:
                    collapse_sev = "critical"
            if gini_val is not None and gini_val > moe_gini_warn:
                collapse_reasons.append(f"router_gini={gini_val:.3f} (>{moe_gini_warn})")
                if gini_val > moe_gini_crit:
                    collapse_sev = "critical"
            if drop_val is not None and drop_val > moe_drop_warn:
                collapse_reasons.append(f"token_drop_rate={drop_val * 100.0:.2f}% (>{moe_drop_warn * 100.0:.1f}%)")
                if drop_val > moe_drop_crit:
                    collapse_sev = "critical"
            if router_ent_val is not None and router_ent_val < 0.50:
                collapse_reasons.append(f"router_entropy={router_ent_val:.3f} (<0.50)")
                if router_ent_val < 0.25:
                    collapse_sev = "critical"
            if router_max_load_val is not None and (
                router_max_load_val > 0.65
                or (router_max_load_val > 0.50 and (router_ent_val is None or router_ent_val < 0.85))
            ):
                collapse_reasons.append(f"router_max_load={router_max_load_val:.3f} (>0.50)")
                if router_max_load_val > 0.75:
                    collapse_sev = "critical"
            if collapse_reasons:
                _record(
                    "MOE_ROUTER_COLLAPSE",
                    collapse_sev,
                    step,
                    f"MoE router imbalance at step {step}: {', '.join(collapse_reasons)}",
                    {
                        "step": step,
                        "router_cv": round(cv_val, 4) if cv_val is not None else None,
                        "router_gini": round(gini_val, 4) if gini_val is not None else None,
                        "token_drop_rate": round(drop_val, 4) if drop_val is not None else None,
                        "router_entropy": round(router_ent_val, 4) if router_ent_val is not None else None,
                        "router_max_load": round(router_max_load_val, 4) if router_max_load_val is not None else None,
                        "reasons": collapse_reasons,
                    },
                )

            # Dead Experts (<1% utilization, scaling cleanly for >25 experts so uniform 128/256-expert MoE never false-triggers)
            dead_ids: List[str] = []
            dead_count = 0
            min_share: Optional[float] = None
            dead_frac_val: Optional[float] = None
            if named_loads:
                total_load = sum(v for _, v in named_loads)
                eff_dead_thresh = min(dead_min_frac, 0.25 / float(len(named_loads))) if len(named_loads) > 25 else dead_min_frac
                if total_load > 0.0:
                    for ename, ev in named_loads:
                        share = ev / total_load
                        if min_share is None or share < min_share:
                            min_share = share
                        if share < eff_dead_thresh:
                            dead_ids.append(ename)
                else:
                    dead_ids = [ename for ename, _ in named_loads]
                    min_share = 0.0
                dead_count = len(dead_ids)

            explicit_dead_ids = moe.get("dead_expert_ids") if isinstance(moe.get("dead_expert_ids"), list) else None
            if explicit_dead_ids:
                for did in explicit_dead_ids:
                    ds = str(did)
                    if ds not in dead_ids:
                        dead_ids.append(ds)
                dead_count = max(dead_count, len(dead_ids))

            for dk in ("dead_experts_count", "num_dead_experts", "dead_experts"):
                dv = moe.get(dk) if dk in moe else row.get(dk)
                if isinstance(dv, list):
                    dead_count = max(dead_count, len(dv))
                    for did in dv:
                        ds = str(did)
                        if ds not in dead_ids:
                            dead_ids.append(ds)
                elif dv is not None and _is_finite_num(dv) and int(dv) > 0:
                    dead_count = max(dead_count, int(dv))

            for fk in ("dead_expert_frac", "probe/dead_expert_frac"):
                fv = moe.get(fk) if fk in moe else row.get(fk)
                if fv is not None and _is_finite_num(fv) and float(fv) > 0.0:
                    dead_frac_val = float(fv)
                    tot_hint = len(named_loads) if named_loads else int(moe.get("num_experts") or 0)
                    est = max(1, int(round(dead_frac_val * tot_hint))) if tot_hint > 0 else 1
                    dead_count = max(dead_count, est)
                    break

            for mk, scale in (("min_expert_utilization", 1.0), ("min_expert_frac", 1.0), ("min_expert_pct", 0.01)):
                mv = moe.get(mk) if mk in moe else row.get(mk)
                if mv is not None and _is_finite_num(mv) and float(mv) >= 0.0:
                    ms = float(mv) * scale
                    if min_share is None or ms < min_share:
                        min_share = ms
                    if ms < dead_min_frac:
                        dead_count = max(dead_count, 1)

            if dead_count > 0:
                total_experts = len(named_loads) if named_loads else int(moe.get("num_experts") or 0)
                dead_sev = (
                    "critical"
                    if (
                        dead_count >= 2
                        or (total_experts > 0 and dead_count / float(total_experts) >= 0.25)
                        or (dead_frac_val is not None and dead_frac_val >= 0.25)
                    )
                    else "warning"
                )
                _record(
                    "DEAD_EXPERTS",
                    dead_sev,
                    step,
                    f"MoE dead expert(s) detected at step {step}: {dead_count} expert(s) below utilization floor"
                    + (f" (dead_expert_frac={dead_frac_val * 100.0:.1f}%)" if dead_frac_val is not None else "")
                    + (f" (min_share={min_share * 100.0:.2f}%)" if min_share is not None else ""),
                    {
                        "step": step,
                        "dead_experts_count": dead_count,
                        "dead_expert_ids": dead_ids[:16],
                        "dead_expert_frac": round(dead_frac_val, 5) if dead_frac_val is not None else None,
                        "min_expert_share": round(min_share, 6) if min_share is not None else None,
                        "total_experts": total_experts or None,
                    },
                )

        # 3. Layer Update Ratio Out of Band (`||dW||/||W||` outside [1e-4, 1e-2]) or Activation RMS explosion/vanishing
        layer_entries = _iter_layer_entries(row.get("layers"))
        top_layer: Dict[str, Any] = {}
        for k in (
            "update_ratio", "delta_w_over_w", "param_update_ratio", "activation_rms", "act_rms",
            "update_ratio_max", "update_ratio_min",
            "probe/update_ratio_max", "probe/update_ratio_min",
            "probe/activation_rms_max", "probe/activation_rms_min",
        ):
            if k in row:
                top_layer[k] = row[k]
        if top_layer:
            layer_entries.append(("global", top_layer))

        for lname, ldict in layer_entries:
            for uk in (
                "update_ratio", "delta_w_over_w", "rel_update", "weight_update_ratio",
                "param_update_ratio", "max_update_ratio", "min_update_ratio",
                "update_ratio_max", "update_ratio_min",
                "probe/update_ratio_max", "probe/update_ratio_min",
            ):
                uv = ldict.get(uk)
                if uv is None or not _is_finite_num(uv):
                    continue
                fu = float(uv)
                if fu < 0.0:
                    continue
                if fu > upd_max:
                    sev = "critical" if fu > (upd_max * 10.0) else "warning"
                    _record(
                        "LAYER_UPDATE_RATIO_OUT_OF_BAND",
                        sev,
                        step,
                        f"Layer '{lname}' update ratio {uk}={fu:.3e} exceeds upper bound {upd_max:.1e} at step {step}",
                        {"step": step, "layer": lname, "metric": uk, "value": fu, "band": [upd_min, upd_max], "direction": "high"},
                    )
                elif fu < upd_min:
                    sev = "critical" if fu < (upd_min * 0.01) else "warning"
                    _record(
                        "LAYER_UPDATE_RATIO_OUT_OF_BAND",
                        sev,
                        step,
                        f"Layer '{lname}' update ratio {uk}={fu:.3e} below lower bound {upd_min:.1e} at step {step}",
                        {"step": step, "layer": lname, "metric": uk, "value": fu, "band": [upd_min, upd_max], "direction": "low"},
                    )

            for rk in (
                "activation_rms", "act_rms", "hidden_rms", "max_activation_rms", "min_activation_rms",
                "probe/activation_rms_max", "probe/activation_rms_min",
            ):
                rv = ldict.get(rk)
                if rv is None or not _is_finite_num(rv):
                    continue
                fr = float(rv)
                if fr < 0.0:
                    continue
                hist = layer_rms_hist.setdefault(f"{lname}:{rk}", [])
                if fr > rms_max:
                    sev = "critical" if fr > (rms_max * 4.0) else "warning"
                    _record(
                        "LAYER_UPDATE_RATIO_OUT_OF_BAND",
                        sev,
                        step,
                        f"Layer '{lname}' {rk}={fr:.3f} exploded (>{rms_max}) at step {step}",
                        {"step": step, "layer": lname, "metric": rk, "value": round(fr, 4), "threshold": rms_max, "mode": "activation_rms_explosion"},
                    )
                elif fr < rms_min:
                    sev = "critical" if fr < (rms_min * 0.01) else "warning"
                    _record(
                        "LAYER_UPDATE_RATIO_OUT_OF_BAND",
                        sev,
                        step,
                        f"Layer '{lname}' {rk}={fr:.3e} vanished (<{rms_min:.1e}) at step {step}",
                        {"step": step, "layer": lname, "metric": rk, "value": fr, "threshold": rms_min, "mode": "activation_rms_vanishing"},
                    )
                elif len(hist) >= 3:
                    base_rms = float(statistics.median(hist[: max(3, len(hist) // 2)]))
                    if base_rms > 1e-6 and fr > base_rms * 5.0:
                        _record(
                            "LAYER_UPDATE_RATIO_OUT_OF_BAND",
                            "warning",
                            step,
                            f"Layer '{lname}' {rk}={fr:.3f} surged {fr / base_rms:.2f}x above baseline {base_rms:.3f} at step {step}",
                            {"step": step, "layer": lname, "metric": rk, "value": round(fr, 4), "baseline": round(base_rms, 4), "ratio": round(fr / base_rms, 3), "mode": "activation_rms_surge"},
                        )
                hist.append(fr)

        # 4 & 5. Attention Entropy Collapse & Logit / Z-Loss Blowup
        _attn = row.get("attn")
        attn: Dict[str, Any] = _attn if isinstance(_attn, dict) else {}
        _logits_d = row.get("logits")
        logits_d: Dict[str, Any] = _logits_d if isinstance(_logits_d, dict) else {}
        ent_candidates: List[float] = []
        for src in (attn, row):
            for ek in ("min_head_entropy", "attn_entropy", "entropy", "mean_entropy"):
                if ek == "entropy" and src is row:
                    continue
                ent_v = src.get(ek)
                if ent_v is not None and _is_finite_num(ent_v) and float(ent_v) >= 0.0:
                    ent_candidates.append(float(ent_v))
            he = src.get("head_entropies")
            if isinstance(he, list):
                ent_candidates.extend(float(x) for x in he if _is_finite_num(x) and float(x) >= 0.0)
            elif isinstance(he, dict):
                ent_candidates.extend(float(x) for x in he.values() if _is_finite_num(x) and float(x) >= 0.0)
        if ent_candidates:
            min_ent = min(ent_candidates)
            if min_ent < attn_ent_min:
                sev = "critical" if min_ent < 0.05 else "warning"
                _record(
                    "ATTN_ENTROPY_COLLAPSE",
                    sev,
                    step,
                    f"Attention entropy collapsed to {min_ent:.4f} (<{attn_ent_min}) at step {step}",
                    {"step": step, "min_entropy": round(min_ent, 6), "threshold": attn_ent_min, "mode": "absolute"},
                )
            elif len(attn_ent_hist) >= 3:
                base_ent = float(statistics.median([e for _, e in attn_ent_hist[: max(3, len(attn_ent_hist) // 2)]]))
                if base_ent >= 0.40 and min_ent < base_ent * 0.25:
                    _record(
                        "ATTN_ENTROPY_COLLAPSE",
                        "warning",
                        step,
                        f"Attention entropy dropped >75% ({base_ent:.3f} -> {min_ent:.3f}) at step {step}",
                        {"step": step, "min_entropy": round(min_ent, 6), "baseline_entropy": round(base_ent, 6), "drop_pct": round((1.0 - min_ent / base_ent) * 100.0, 2), "mode": "relative_drop"},
                    )
            attn_ent_hist.append((step, min_ent))

        for src in (attn, logits_d, row):
            for lk in ("max_qk_logit", "qk_logit_max", "max_attn_logit", "max_logit", "max_output_logit", "output_logit_max"):
                lv = src.get(lk)
                if lv is not None and _is_finite_num(lv) and abs(float(lv)) > logit_max_thresh:
                    flv = float(lv)
                    sev = "critical" if abs(flv) > (logit_max_thresh * 2.0) else "warning"
                    _record(
                        "LOGIT_Z_BLOWUP",
                        sev,
                        step,
                        f"Logit blowup detected ({lk}={flv:.2f}, threshold {logit_max_thresh}) at step {step}",
                        {"step": step, "metric": lk, "value": round(flv, 4), "threshold": logit_max_thresh, "mode": "max_logit"},
                    )
            for zk in ("z_loss", "output_z_loss", "router_z_loss", "logit_z_loss"):
                zv = src.get(zk)
                if zv is not None and _is_finite_num(zv) and float(zv) >= 0.0:
                    fzv = float(zv)
                    if fzv > z_loss_thresh:
                        sev = "critical" if fzv > (z_loss_thresh * 10.0) else "warning"
                        _record(
                            "LOGIT_Z_BLOWUP",
                            sev,
                            step,
                            f"Auxiliary z-loss blowup ({zk}={fzv:.4g}, threshold {z_loss_thresh:.2g}) at step {step}",
                            {"step": step, "metric": zk, "value": fzv, "threshold": z_loss_thresh, "mode": "z_loss"},
                        )
                    elif len(z_loss_hist) >= 3:
                        base_z = float(statistics.median([z for _, z in z_loss_hist[: max(3, len(z_loss_hist) // 2)]]))
                        if base_z > 1e-6 and fzv > base_z * 10.0:
                            _record(
                                "LOGIT_Z_BLOWUP",
                                "warning",
                                step,
                                f"Auxiliary z-loss surged {fzv / base_z:.1f}x ({base_z:.3g} -> {fzv:.3g}) at step {step}",
                                {"step": step, "metric": zk, "value": fzv, "baseline": base_z, "ratio": round(fzv / base_z, 2), "mode": "z_loss_surge"},
                            )
                    z_loss_hist.append((step, fzv))

        # 6. FP8 / NVFP4 Quantization Underflow, Overflow, or Clipping Saturation
        quant = None
        for qk in ("quant", "fp8", "fp4", "nvfp4"):
            if isinstance(row.get(qk), dict):
                quant = row[qk]
                break
        q_src = quant if isinstance(quant, dict) else {}
        q_hits: List[str] = []
        q_sev = "warning"
        q_details: Dict[str, Any] = {"step": step}
        for label, keys_scales, warn_t, crit_t in (
            ("underflow_pct", (("underflow_pct", 1.0), ("underflow_frac", 100.0), ("fp8_underflow_pct", 1.0), ("fp8_underflow_frac", 100.0), ("probe/fp8_underflow_frac", 100.0)), quant_under_pct, quant_under_pct * 4.0),
            ("overflow_pct", (("overflow_pct", 1.0), ("overflow_frac", 100.0), ("fp8_overflow_pct", 1.0), ("fp8_overflow_frac", 100.0), ("probe/fp8_overflow_frac", 100.0)), quant_over_pct, quant_over_pct * 5.0),
            ("clipping_pct", (("clipping_pct", 1.0), ("saturation_pct", 1.0), ("clipped_pct", 1.0), ("clipping_frac", 100.0), ("saturation_frac", 100.0), ("clipped_frac", 100.0), ("fp8_saturation_frac", 100.0), ("probe/fp8_saturation_frac", 100.0)), quant_clip_pct, quant_clip_pct * 4.0),
        ):
            for k, mult in keys_scales:
                v = q_src.get(k) if k in q_src else row.get(k)
                if v is not None and _is_finite_num(v) and float(v) >= 0.0:
                    pct = float(v) * mult
                    q_details[label] = round(pct, 4)
                    if pct > warn_t:
                        q_hits.append(f"{label}={pct:.2f}% (>{warn_t:.1f}%)")
                        if pct > crit_t:
                            q_sev = "critical"
                    break
        if q_hits:
            _record(
                "QUANT_UNDERFLOW_SATURATION",
                q_sev,
                step,
                f"Low-precision quantization degradation at step {step}: {', '.join(q_hits)}",
                {**q_details, "reasons": q_hits},
            )

        # 7 & 8. RLVR Advantage Collapse & Length Hacking
        _rlvr = row.get("rlvr")
        _rl = row.get("rl")
        rlvr: Dict[str, Any] = _rlvr if isinstance(_rlvr, dict) else (_rl if isinstance(_rl, dict) else {})
        for ak, scale in (
            ("zero_adv_group_frac", 1.0),
            ("zero_advantage_frac", 1.0),
            ("zero_std_group_frac", 1.0),
            ("zero_adv_group_pct", 0.01),
            ("zero_advantage_pct", 0.01),
        ):
            av = rlvr.get(ak) if ak in rlvr else row.get(ak)
            if av is not None and _is_finite_num(av) and float(av) >= 0.0:
                frac = float(av) * scale
                if frac > rlvr_zero_adv_warn:
                    sev = "critical" if frac > 0.85 else "warning"
                    _record(
                        "RLVR_ADVANTAGE_COLLAPSE",
                        sev,
                        step,
                        f"RLVR advantage collapse at step {step}: {frac * 100.0:.1f}% zero-advantage groups (>{rlvr_zero_adv_warn * 100.0:.0f}%)",
                        {"step": step, "zero_adv_group_frac": round(frac, 4), "threshold": rlvr_zero_adv_warn},
                    )
                break

        resp_len = None
        for lk in ("mean_response_len", "avg_response_len", "response_len", "completion_len", "mean_tokens"):
            v = rlvr.get(lk) if lk in rlvr else row.get(lk)
            if v is not None and _is_finite_num(v) and float(v) > 0.0:
                resp_len = float(v)
                break
        rew_val = None
        for rk in ("mean_reward", "avg_reward", "reward", "pass_rate", "accuracy"):
            if rk == "accuracy" and not rlvr:
                continue
            v = rlvr.get(rk) if rk in rlvr else row.get(rk)
            if v is not None and _is_finite_num(v):
                rew_val = float(v)
                break
        if resp_len is not None and rew_val is not None:
            rlvr_series.append((step, resp_len, rew_val))

    # Cross-step RLVR Length Hacking check (response length surges >= 1.5x while reward stays flat or falls)
    if len(rlvr_series) >= 3:
        k_win = max(1, len(rlvr_series) // 3)
        early = rlvr_series[:k_win]
        late = rlvr_series[-k_win:]
        early_len = float(statistics.median([x[1] for x in early]))
        late_len = float(statistics.median([x[1] for x in late]))
        early_rew = float(statistics.median([x[2] for x in early]))
        late_rew = float(statistics.median([x[2] for x in late]))
        if early_len > 0.0:
            len_ratio = late_len / early_len
            rew_tol = 0.02 * max(abs(early_rew), 1.0)
            if len_ratio >= rlvr_len_surge and late_rew <= early_rew + rew_tol:
                sev = "critical" if len_ratio >= 2.0 else "warning"
                trigger_step = late[0][0]
                _record(
                    "RLVR_LENGTH_HACKING",
                    sev,
                    trigger_step,
                    f"RLVR length hacking detected: response length surged {len_ratio:.2f}x "
                    f"({early_len:.1f} -> {late_len:.1f}) while reward stayed flat/fell ({early_rew:.4f} -> {late_rew:.4f})",
                    {
                        "step": trigger_step,
                        "early_mean_len": round(early_len, 2),
                        "late_mean_len": round(late_len, 2),
                        "length_ratio": round(len_ratio, 3),
                        "early_mean_reward": round(early_rew, 6),
                        "late_mean_reward": round(late_rew, 6),
                        "reward_delta": round(late_rew - early_rew, 6),
                    },
                )

    findings = list(by_code.values())
    step_nums = [int(f["step"]) for f in findings if _is_finite_num(f.get("step"))]
    return {
        "ok": True,
        "has_pathologies": len(findings) > 0,
        "pathology_count": len(findings),
        "codes": [f["code"] for f in findings],
        "first_pathology_step": min(step_nums) if step_nums else None,
        "findings": findings,
        "steps_analyzed": len(rows),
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


def _resolve_ckpt_path_checked(
    root: Path,
    run_dir: Path,
    raw_path: str,
    *,
    cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Path], str]:
    """Resolve checkpoint strictly inside `run_dir` (or explicit `runs_dir` for absolute paths),
    rejecting `..` traversal, symlinks/Windows reparse points, and sealed/sensitive paths."""
    raw = str(raw_path or "").strip()
    if not raw or "\x00" in raw:
        return None, "invalid_empty_path"
    cfg_eff = cfg if isinstance(cfg, dict) else load_config(root)
    if _path_or_suffix_sensitive(raw, cfg_eff):
        return None, "sensitive_or_sealed_path"

    p = Path(raw)
    root_res = root.resolve()
    rdir_res = run_dir.resolve()
    runs_rel = str(cfg_eff.get("runs_dir") or "runs")
    runs_root = (Path(runs_rel) if Path(runs_rel).is_absolute() else (root_res / runs_rel)).resolve()

    if _is_reparse_or_symlink(rdir_res):
        return None, "symlink_or_reparse_rejected"

    # Relative paths MUST resolve strictly inside run_dir (never `../../.env` or escaping to sibling dirs).
    resolved = _safe_resolve_under(rdir_res, p, allow_missing=False)
    if resolved is None and p.is_absolute() and runs_root.is_dir():
        resolved = _safe_resolve_under(runs_root, p, allow_missing=False)

    if resolved is None:
        # Distinguish symlink/reparse rejection from outside-run-dir traversal for clear diagnostics
        try:
            cand = p if p.is_absolute() else (rdir_res / p)
            if _is_reparse_or_symlink(cand):
                return None, "symlink_or_reparse_rejected"
        except OSError:
            pass
        return None, "path_outside_run_dir"

    if _is_reparse_or_symlink(resolved):
        return None, "symlink_or_reparse_rejected"

    try:
        rel_root = resolved.relative_to(root_res).as_posix()
    except ValueError:
        rel_root = str(resolved)
    if _is_sensitive_path(rel_root, cfg_eff) or _path_or_suffix_sensitive(str(resolved), cfg_eff):
        return None, "sensitive_or_sealed_path"

    return resolved, "ok"


def _resolve_ckpt_path(
    root: Path,
    run_dir: Path,
    raw_path: str,
    *,
    cfg: Optional[Dict[str, Any]] = None,
) -> Optional[Path]:
    resolved, _ = _resolve_ckpt_path_checked(root, run_dir, raw_path, cfg=cfg)
    return resolved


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
                if cp and st is not None and _is_finite_num(st):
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


def _extract_spike_from_metrics_jsonl(
    run_dir: Path,
    *,
    cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[int], List[str], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    mpath = run_dir / "metrics.jsonl"
    if not mpath.is_file():
        return None, [], None, None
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
        return None, [], None, None

    gn_rows: List[Dict[str, Any]] = []
    for idx, row in enumerate(rows):
        for k, v in row.items():
            if GRAD_NORM_KEY_RE.search(str(k)):
                gn_rows.append({"step": row.get("step", idx), "grad_norm": v, "batch_id": row.get("batch_id")})
                break
    det = detect_grad_norm_spike(gn_rows)
    patho_det = detect_training_pathologies(rows, cfg=cfg)
    if not det.get("spiked") or not det.get("first_spike"):
        p_step = patho_det.get("first_pathology_step") if patho_det.get("has_pathologies") else None
        return (int(p_step) if (p_step is not None and _is_finite_num(p_step)) else None), [], det, patho_det
    first = det["first_spike"]
    s_step = int(first["step"]) if _is_finite_num(first.get("step")) else None
    t_batches: List[str] = []
    for sp in det.get("spikes") or []:
        bid = sp.get("batch_id")
        if bid and str(bid) not in t_batches:
            t_batches.append(str(bid))
    return s_step, t_batches, det, patho_det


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

    cfg_eff = load_config(root_p)
    auto_spike_step, auto_batches, spike_det, patho_det = _extract_spike_from_metrics_jsonl(rdir, cfg=cfg_eff)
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
            cpath, resolve_reason = _resolve_ckpt_path_checked(root_p, rdir, rec["path"], cfg=cfg_eff)
            if cpath is None:
                rejected_candidates.append({
                    "path": rec["path"],
                    "step": rec["step"],
                    "reason": resolve_reason,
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
            "pathology_detection": patho_det,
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
        "pathology_detection": patho_det,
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
                if gp is not None and _is_finite_num(gp) and not any(r == rid for r, _ in goodput_vals):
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
    ap.add_argument("--active-params", type=float, default=None, help="Active parameter count N_active per token for sparse MoE models")
    ap.add_argument("--tokens-per-sec", "--tok-s", dest="tokens_per_sec", type=float, default=None, help="Cluster throughput in tokens/sec")
    ap.add_argument("--gpu", default="H100_SXM5", help="Accelerator model (NVIDIA/AMD/Apple/TPU, e.g. H100_SXM5, B300, MI325X, M4_MAX, TPU_V6E)")
    ap.add_argument("--precision", default="bf16", help="Compute precision (bf16, fp16, fp8, fp4, tf32, fp32)")
    ap.add_argument("--num-gpus", type=int, default=1, help="Number of GPUs")
    ap.add_argument("--checkpointing", default="none", choices=["none", "selective", "full"], help="Activation checkpointing mode")
    ap.add_argument("--layers", type=int, default=0, help="Number of transformer layers L (for 12*L*seq*D attention term)")
    ap.add_argument("--seq-len", type=int, default=0, help="Sequence length (for 12*L*seq*D attention term)")
    ap.add_argument("--hidden-dim", type=int, default=0, help="Hidden dimension D (for 12*L*seq*D attention term)")
    ap.add_argument("--hidden-size", type=int, default=None, help="Alias for hidden dimension d_model (overrides --hidden-dim)")
    ap.add_argument("--kv-heads", type=int, default=None, help="Number of KV attention heads (for GQA/MQA metadata)")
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
            active_params=args.active_params,
            hidden_size=args.hidden_size,
            kv_heads=args.kv_heads,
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


# ---------------------------------------------------------------------------
# PyTorch Flight Recorder, NVIDIA XID/ECC/DCGM Faults & Stateful Rollback Parity (v9.0)
# ---------------------------------------------------------------------------

SCHEMA_FLIGHT_RECORDER = "nnharness.flight_recorder_diagnosis/v1"
SCHEMA_HARDWARE_FAULT = "nnharness.hardware_fault_diagnosis/v1"

_CRITICAL_XID_CATALOG: Dict[int, str] = {
    31: "GPU memory page fault (MMU fault / illegal address)",
    45: "Preemptive cleanup due to previous errors",
    48: "Double-Bit ECC Error (DBE — uncorrectable HBM fault)",
    63: "ECC page retirement or row remapping recording event",
    64: "ECC page retirement or row remapper recording failure",
    74: "NVLink error (fabric link degradation or drop)",
    79: "GPU has fallen off the bus (PCIe/power/thermal hardware fault)",
    94: "Contained ECC error",
    95: "Uncontained ECC error (requires node drain/reset)",
}


def _load_torchft_events(run_dir: Optional[Path]) -> Dict[str, Any]:
    """Read optional `torchft_events.jsonl` emitted by `recipes/cluster/torchft_bridge.py`."""
    empty: Dict[str, Any] = {
        "present": False,
        "events_count": 0,
        "quorum_updates": 0,
        "peer_recoveries": 0,
        "ejected_ranks": [],
        "xid_events": [],
    }
    if run_dir is None:
        return empty
    rdir = Path(run_dir)
    p = rdir / "torchft_events.jsonl"
    if _is_reparse_or_symlink(rdir) or _is_reparse_or_symlink(p) or not p.is_file():
        return empty
    events: List[Dict[str, Any]] = []
    quorum_updates = 0
    peer_recoveries = 0
    ejected_ranks: List[int] = []
    xid_events: List[Dict[str, Any]] = []
    try:
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                row = json.loads(s)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            events.append(row)
            ev_kind = str(row.get("event") or "").strip().lower()
            if ev_kind == "quorum_update":
                quorum_updates += 1
            elif ev_kind == "peer_recovery":
                peer_recoveries += 1
            elif ev_kind == "rank_ejected":
                rk = row.get("rank")
                if isinstance(rk, int) and not isinstance(rk, bool) and rk not in ejected_ranks:
                    ejected_ranks.append(rk)
                xid_raw = row.get("xid")
                if isinstance(xid_raw, int) and not isinstance(xid_raw, bool):
                    xid_events.append({
                        "xid": xid_raw,
                        "critical": xid_raw in _CRITICAL_XID_CATALOG,
                        "description": _CRITICAL_XID_CATALOG.get(xid_raw, f"NVIDIA XID {xid_raw}"),
                        "node": str(row["node"]) if row.get("node") else None,
                        "rank": rk,
                        "step": row.get("step"),
                        "source": "torchft_events.jsonl",
                        "line": str(row.get("reason") or f"TorchFT rank {rk} ejected (XID {xid_raw})")[:220],
                    })
    except OSError:
        return empty
    return {
        "present": True,
        "path": str(p),
        "events_count": len(events),
        "quorum_updates": quorum_updates,
        "peer_recoveries": peer_recoveries,
        "ejected_ranks": sorted(ejected_ranks),
        "xid_events": xid_events,
    }


def parse_flight_recorder_dump(
    dump_or_path: Any,
    *,
    run_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Parse a PyTorch Flight Recorder JSON dump to pinpoint stalled ranks & divergent collectives.

    Accepts either a parsed dict (`{"entries": [...], "ranks": {...}}` or list of entries), a file path,
    or a `run_dir` directory (automatically ingesting `torchft_events.jsonl` when present so elastic
    quorum recoveries are cleanly distinguished from unrecovered collective hangs).
    """
    eff_run_dir: Optional[Path] = Path(run_dir) if run_dir is not None else None
    raw: Any = dump_or_path
    if isinstance(dump_or_path, (str, Path)):
        dp = Path(dump_or_path)
        if dp.is_dir():
            if eff_run_dir is None:
                eff_run_dir = dp
            raw = []
            for cand_name in ("flight_recorder.json", "fr_dump.json", "flight_recorder_dump.json"):
                fp = dp / cand_name
                if fp.is_file() and not _is_reparse_or_symlink(fp):
                    raw = json.loads(fp.read_text(encoding="utf-8"))
                    break
        else:
            raw = json.loads(dp.read_text(encoding="utf-8"))
    entries: List[Dict[str, Any]] = []
    if isinstance(raw, list):
        entries = [e for e in raw if isinstance(e, dict)]
    elif isinstance(raw, dict):
        if isinstance(raw.get("entries"), list):
            entries = [e for e in raw["entries"] if isinstance(e, dict)]
        elif isinstance(raw.get("ranks"), dict):
            for rk, rlist in raw["ranks"].items():
                if isinstance(rlist, list):
                    for e in rlist:
                        if isinstance(e, dict):
                            ee = dict(e)
                            ee.setdefault("rank", int(rk) if str(rk).isdigit() else rk)
                            entries.append(ee)

    unfinished: List[Dict[str, Any]] = []
    by_pg_seq: Dict[str, List[Dict[str, Any]]] = {}
    all_ranks: set = set()
    for e in entries:
        rk = e.get("rank", e.get("global_rank"))
        if rk is not None:
            all_ranks.add(rk)
        state = str(e.get("state") or "").lower()
        pg = str(e.get("process_group") or e.get("pg_name") or "default")
        seq = e.get("seq_id", e.get("collective_seq_id", 0))
        op = str(e.get("profiling_name") or e.get("op") or "collective")
        key = f"{pg}#{seq}"
        by_pg_seq.setdefault(key, []).append({"rank": rk, "op": op, "state": state, "pg": pg, "seq_id": seq})
        if state in ("scheduled", "started", "running", "in_progress", "timeout"):
            unfinished.append({"rank": rk, "op": op, "pg": pg, "seq_id": seq, "state": state})

    divergent_collectives: List[Dict[str, Any]] = []
    stalled_ranks: set = set()
    missing_ranks: set = set()
    for key, grp in sorted(by_pg_seq.items()):
        present = {g["rank"] for g in grp if g["rank"] is not None}
        ops = sorted(set(g["op"] for g in grp))
        states = {g["state"] for g in grp}
        missing = sorted((all_ranks - present), key=str) if all_ranks else []
        in_flight = [g["rank"] for g in grp if g["state"] in ("scheduled", "started", "running", "in_progress", "timeout")]
        if len(ops) > 1 or missing or in_flight:
            divergent_collectives.append({
                "key": key,
                "ops": ops,
                "present_ranks": sorted(present, key=str),
                "missing_ranks": missing,
                "in_flight_ranks": sorted(set(in_flight), key=str),
                "states": sorted(states),
            })
            stalled_ranks.update(in_flight)
            missing_ranks.update(missing)

    hang_detected = bool(divergent_collectives or unfinished)
    tft = _load_torchft_events(eff_run_dir)
    faulty_ranks = stalled_ranks | missing_ranks
    ejected_set = set(tft.get("ejected_ranks") or [])
    elastic_recovered = bool(
        tft.get("present")
        and (int(tft.get("quorum_updates") or 0) > 0 or int(tft.get("peer_recoveries") or 0) > 0)
        and (not faulty_ranks or faulty_ranks.issubset(ejected_set))
    )
    if hang_detected and elastic_recovered:
        failure_class = "infra_elastic_recovered"
    elif hang_detected:
        failure_class = "infra_collective_hang"
    else:
        failure_class = "healthy"

    out: Dict[str, Any] = {
        "ok": True,
        "schema": SCHEMA_FLIGHT_RECORDER,
        "entries_analyzed": len(entries),
        "world_ranks_seen": sorted(all_ranks, key=str),
        "hang_detected": hang_detected,
        "failure_class": failure_class,
        "stalled_ranks": sorted(stalled_ranks, key=str),
        "missing_ranks": sorted(missing_ranks, key=str),
        "divergent_collectives": divergent_collectives[:20],
    }
    if eff_run_dir is not None or tft.get("present"):
        out["torchft"] = tft
        out["elastic_quorum_recovered"] = elastic_recovered
    return out


def parse_nvidia_hardware_faults(
    log_text: str,
    *,
    host_map: Optional[Dict[str, str]] = None,
    run_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Parse dmesg / Slurm / DCGM / stderr logs (and optional `run_dir/torchft_events.jsonl`) for NVIDIA XID, ECC DBE, and NCCL fabric errors.

    Cleanly classifies `infra_hardware_fault` apart from `model_fail` and emits Slurm `--exclude` hints.
    """
    txt = str(log_text or "")
    xid_hits: List[Dict[str, Any]] = []
    affected_nodes: List[str] = []
    ecc_uncorrectable = False
    nccl_timeout = False

    xid_re = re.compile(r"(?:(?P<node>[A-Za-z0-9_.-]+)[:\s]+)?(?:NVRM:\s*)?Xid\s*\([^)]*\)\s*:\s*(?P<code>\d+)", re.I)
    node_re = re.compile(r"\b(?:node|host)[=:\s]+([A-Za-z0-9_.-]+)", re.I)

    for line in txt.splitlines():
        m = xid_re.search(line)
        if m:
            code = int(m.group("code"))
            node = m.group("node")
            if not node:
                nm = node_re.search(line)
                node = nm.group(1) if nm else None
            if node and host_map and node in host_map:
                node = host_map[node]
            if node and node not in affected_nodes:
                affected_nodes.append(node)
            xid_hits.append({
                "xid": code,
                "critical": code in _CRITICAL_XID_CATALOG,
                "description": _CRITICAL_XID_CATALOG.get(code, f"NVIDIA XID {code}"),
                "node": node,
                "line": line.strip()[:220],
            })
        ll = line.lower()
        if ("uncorrectable ecc" in ll) or ("double bit ecc" in ll) or ("dbe" in ll and "ecc" in ll):
            ecc_uncorrectable = True
            nm = node_re.search(line)
            if nm:
                enode = host_map[nm.group(1)] if (host_map and nm.group(1) in host_map) else nm.group(1)
                if enode not in affected_nodes:
                    affected_nodes.append(enode)
        if ("watchdog caught collective operation timeout" in ll) or ("nccl" in ll and "timeout" in ll):
            nccl_timeout = True

    tft = _load_torchft_events(Path(run_dir) if run_dir is not None else None)
    if tft.get("present"):
        for tx in (tft.get("xid_events") or []):
            tnode = tx.get("node")
            if tnode and host_map and tnode in host_map:
                tnode = host_map[tnode]
            if tnode and tnode not in affected_nodes:
                affected_nodes.append(tnode)
            xid_hits.append({
                "xid": int(tx["xid"]),
                "critical": bool(tx.get("critical")),
                "description": str(tx.get("description") or f"NVIDIA XID {tx['xid']}"),
                "node": tnode,
                "rank": tx.get("rank"),
                "source": "torchft_events.jsonl",
                "line": str(tx.get("line") or "")[:220],
            })

    is_hw_fault = bool(xid_hits or ecc_uncorrectable)
    failure_class = "infra_hardware_fault" if is_hw_fault else ("infra_collective_hang" if nccl_timeout else "none")
    slurm_exclude = f"--exclude={','.join(sorted(affected_nodes))}" if affected_nodes else None
    out: Dict[str, Any] = {
        "ok": True,
        "schema": SCHEMA_HARDWARE_FAULT,
        "hardware_fault_detected": is_hw_fault,
        "nccl_timeout_detected": nccl_timeout,
        "ecc_uncorrectable": ecc_uncorrectable,
        "failure_class": failure_class,
        "xid_events": xid_hits,
        "affected_nodes": sorted(affected_nodes),
        "slurm_exclude_hint": slurm_exclude,
    }
    if run_dir is not None or tft.get("present"):
        out["torchft"] = tft
    return out


def classify_spike_batch_vs_sdc(
    original_spike_step: int,
    replay_result: Dict[str, Any],
    *,
    hardware_faults: Optional[Any] = None,
) -> Dict[str, Any]:
    """Distinguish a toxic training batch from Blackwell NVFP4/FP8 Silent Data Corruption (SDC) via deterministic replay.

    - If deterministic replay of the same batch reproduces the spike -> `toxic_data_batch` (quarantine batch & rollback).
    - If the spike vanishes on deterministic replay -> `hardware_sdc_suspect` (quarantine GPU node for RMA + Slurm `--exclude` hint).
    """
    rep = dict(replay_result) if isinstance(replay_result, dict) else {}
    reproduced: bool
    if rep.get("spike_reproduced") is not None:
        reproduced = bool(rep["spike_reproduced"])
    elif _is_finite_num(rep.get("replayed_grad_norm")) and _is_finite_num(rep.get("threshold")):
        reproduced = float(rep["replayed_grad_norm"]) >= float(rep["threshold"])
    elif _is_finite_num(rep.get("replayed_grad_norm")) and _is_finite_num(rep.get("original_grad_norm")):
        reproduced = float(rep["replayed_grad_norm"]) >= 0.5 * float(rep["original_grad_norm"])
    elif isinstance(rep.get("grad_norms"), list) and rep["grad_norms"]:
        reproduced = bool(detect_grad_norm_spike(rep["grad_norms"]).get("spiked"))
    else:
        reproduced = False

    hw_info: Optional[Dict[str, Any]] = None
    if isinstance(hardware_faults, str):
        hw_info = parse_nvidia_hardware_faults(hardware_faults)
    elif isinstance(hardware_faults, dict):
        hw_info = hardware_faults

    nodes: List[str] = []
    for raw_n in (
        list((hw_info or {}).get("affected_nodes") or [])
        + ([rep.get("node")] if rep.get("node") else [])
        + ([rep.get("hostname")] if rep.get("hostname") else [])
    ):
        ns = str(raw_n or "").strip()
        if ns and ns not in nodes:
            nodes.append(ns)
    nodes.sort()

    hw_corroborated = bool(
        isinstance(hw_info, dict) and (hw_info.get("hardware_fault_detected") or hw_info.get("ecc_uncorrectable"))
    )

    if reproduced:
        classification = "toxic_data_batch"
        action = "quarantine_batch_and_rollback"
        quarantine_batch = True
        quarantine_node = False
        rma_recommended = False
        slurm_exclude: Optional[str] = None
        recommendations = [
            "Quarantine offending batch_id into quarantined_batches.jsonl so future resumes skip it.",
            "Roll back to the latest verified-healthy checkpoint strictly before original_spike_step.",
        ]
    else:
        classification = "hardware_sdc_suspect"
        action = "quarantine_gpu_node_for_rma"
        quarantine_batch = False
        quarantine_node = True
        rma_recommended = True
        slurm_exclude = f"--exclude={','.join(nodes)}" if nodes else None
        recommendations = [
            "Drain and quarantine suspect GPU node for DCGM Level-4 diagnostic / RMA (NVFP4/FP8 Silent Data Corruption suspected).",
            "Do NOT quarantine the training batch — deterministic replay completed cleanly; resume from pre-spike checkpoint on healthy nodes.",
        ]
        if slurm_exclude:
            recommendations.append(f"Resubmit Slurm allocation with {slurm_exclude}.")

    return {
        "ok": True,
        "schema": SCHEMA_HARDWARE_FAULT,
        "kind": "spike_batch_vs_sdc",
        "original_spike_step": int(original_spike_step),
        "spike_reproduced": reproduced,
        "classification": classification,
        "action": action,
        "quarantine_batch": quarantine_batch,
        "quarantine_node": quarantine_node,
        "rma_recommended": rma_recommended,
        "hardware_fault_corroborated": hw_corroborated,
        "batch_id": rep.get("batch_id"),
        "precision": rep.get("precision"),
        "affected_nodes": nodes,
        "slurm_exclude_hint": slurm_exclude,
        "recommendations": recommendations,
    }


def verify_rollback_state_parity(
    checkpoint_state: Dict[str, Any],
    restored_state: Dict[str, Any],
) -> Dict[str, Any]:
    """Verify optimizer step, LR schedule step, RNG digest & dataloader cursor parity after rollback."""
    required_keys = ("step", "optimizer_step", "lr_scheduler_step", "rng_state_sha256", "dataloader_cursor")
    mismatches: List[Dict[str, Any]] = []
    missing: List[str] = []
    for k in required_keys:
        if k not in checkpoint_state or k not in restored_state:
            missing.append(k)
            continue
        if checkpoint_state[k] != restored_state[k]:
            mismatches.append({"field": k, "expected": checkpoint_state[k], "actual": restored_state[k]})
    return {
        "ok": len(mismatches) == 0 and len(missing) == 0,
        "mismatches": mismatches,
        "missing_fields": missing,
        "abandoned_attempt_isolated": bool(
            restored_state.get("attempt_id") is not None
            and restored_state.get("attempt_id") != checkpoint_state.get("abandoned_attempt_id")
        )
        if checkpoint_state.get("abandoned_attempt_id") is not None
        else True,
    }


if __name__ == "__main__":
    sys.exit(main())
