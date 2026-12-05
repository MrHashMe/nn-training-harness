"""4-Stage FLoRa Lifecycle (`Plan -> Train -> Eval -> Export`), zero-edit metric readers (`wrap`),
fast indexed `ls`, standalone Markdown/HTML `report`, and comprehensive `doctor` diagnostics.

Stdlib only, Python 3.8+.
"""
from __future__ import annotations

import csv
import datetime
import hashlib
import html
import importlib.util
import inspect
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ._common import is_finite_real, is_reparse_or_symlink, load_config
from . import protection as _protection_mod
from .decide import mde_power, optimal_seed_panel
from .integrity import append_integrity_event, sha256_file, verify_integrity
from .protection import detect_protection_level, platform_capabilities, protection_banner
from .score import check_constraints
from .version import MIN_PYTHON, VERIFIED_AGENTS, VERSION

SCHEMA_PLAN = "expctl.plan/v1"
SCHEMA_EXPORT = "expctl.export/v1"
RUN_INDEX_REL = ".claude/state/run-index.json"
DEFAULT_WRAP_MAX_STDOUT_BYTES = 8 * 1024 * 1024  # 8 MiB bounded stdout cap


def _iso(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() if ts is None else ts))


def _md_cell(val: Any) -> str:
    """Escape Markdown table delimiters and newlines so untrusted strings cannot inject rows/columns."""
    s = str(val if val is not None else "-")
    return s.replace("\\", "\\\\").replace("|", "\\|").replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


# ------------------------------------------------------------------ Stage 1: Plan
def create_plan(
    root: Path,
    cfg: Dict[str, Any],
    *,
    task: str,
    metric: str,
    direction: str,
    budget: str = "5m",
    seeds: Optional[List[int]] = None,
    baseline_sd: Optional[float] = None,
    target_mde: Optional[float] = None,
    seed_corr: float = 0.0,
    paired: bool = False,
    objective_mode: str = "quality_at_budget",
    target_quality: Optional[float] = None,
    constraints: Optional[Dict[str, Any]] = None,
    export_contract: Optional[str] = None,
) -> Dict[str, Any]:
    """Generate and persist Stage 1 4-Stage Plan (`experiments/PLAN.json` + `experiments/PLAN.md`)."""
    root = Path(root).resolve()
    seeds = list(seeds or [1, 2, 3])
    mde = (
        mde_power(float(baseline_sd), len(seeds), alpha=0.05, power=0.80, paired=paired)
        if (baseline_sd is not None and is_finite_real(baseline_sd) and float(baseline_sd) > 0.0)
        else None
    )
    seed_panel: Optional[Dict[str, Any]] = None
    if baseline_sd is not None and is_finite_real(baseline_sd) and float(baseline_sd) > 0.0:
        eff_target_mde = (
            float(target_mde)
            if (target_mde is not None and is_finite_real(target_mde) and float(target_mde) > 0.0)
            else (float(mde["mde"]) if isinstance(mde, dict) and is_finite_real(mde.get("mde")) else None)
        )
        if eff_target_mde is not None and eff_target_mde > 0.0:
            try:
                eff_corr = float(seed_corr) if is_finite_real(seed_corr) else 0.0
                eff_corr = max(-0.99, min(0.99, eff_corr))
                seed_panel = optimal_seed_panel(
                    float(baseline_sd) ** 2,
                    eff_corr,
                    eff_target_mde,
                    alpha=0.05,
                    power=0.80,
                )
            except (ValueError, ZeroDivisionError):
                seed_panel = None

    plan: Dict[str, Any] = {
        "schema": SCHEMA_PLAN,
        "harness_version": VERSION,
        "created_at": _iso(),
        "task": task,
        "objective_mode": objective_mode,
        "target_quality": target_quality,
        "metric": {"name": metric, "direction": direction},
        "budget": budget,
        "seeds": seeds,
        "constraints": constraints or (cfg.get("constraints") or {}),
        "export_contract": export_contract or "reload in fresh process + numerical parity <= 1e-4",
        "power_analysis": mde,
        "seed_panel_recommendation": seed_panel,
        "stages": {
            "1_plan": "Protocol frozen, constraints declared, MDE computed",
            "2_train": "Throughput profile first (`nn profile`), preflight weight-mutation check, tracked runs",
            "3_eval": "Independent frozen evaluator (`nn score --isolate`), unified `nn decide`, verifiable `--claim`",
            "4_export": "Fresh-process reload + numerical parity + constraint gate (`nn export-check`)",
        },
    }
    exp_dir = root / "experiments"
    exp_dir.mkdir(parents=True, exist_ok=True)
    jpath = exp_dir / "PLAN.json"
    mpath = exp_dir / "PLAN.md"
    jpath.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")

    lines = [
        f"# Experiment Plan: {task}",
        "",
        f"- **Created:** {plan['created_at']} (harness v{VERSION})",
        f"- **Objective:** `{objective_mode}` | Metric: `{metric}` ({direction})"
        + (f" | Target: `{target_quality}`" if target_quality is not None else ""),
        f"- **Budget:** `{budget}` | **Seeds:** `{seeds}`",
        f"- **Hard Constraints:** `{json.dumps(plan['constraints'])}`",
        f"- **Stage 4 Export Contract:** {plan['export_contract']}",
    ]
    if mde:
        lines.append(
            f"- **Pre-campaign Power (80% @ alpha=0.05):** MDE = `{mde['mde']}` ({mde['mde_in_sd']} SDs on {len(seeds)} seeds)"
        )
    if isinstance(seed_panel, dict) and seed_panel.get("recommended_n") is not None:
        lines.append(
            f"- **Optimal Seed Panel:** `n={seed_panel.get('recommended_n')}` "
            f"(paired={seed_panel.get('paired')}, target_mde={seed_panel.get('target_mde')})"
        )
    lines += ["", "## 4-Stage Lifecycle Gates"]
    for k, v in plan["stages"].items():
        lines.append(f"1. **{k}**: {v}")
    mpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"ok": True, "plan_json": jpath.relative_to(root).as_posix(),
            "plan_md": mpath.relative_to(root).as_posix(), "plan": plan}


# ------------------------------------------------------------------ Stage 2: Profile
def _extract_timing_split(text: str, metrics_path: Optional[Path] = None) -> Dict[str, Any]:
    """Extract latest `timing_split` (and optional GPU/rank telemetry) from metrics.jsonl or stdout JSON lines."""
    found: Dict[str, Any] = {}
    sources: List[str] = []
    if metrics_path is not None and Path(metrics_path).is_file():
        try:
            sources.extend(Path(metrics_path).read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            pass
    sources.extend(str(text or "").splitlines())
    for raw_ln in reversed(sources):
        ln = raw_ln.strip()
        if not ln or not (ln.startswith("{") and ln.endswith("}")):
            continue
        try:
            obj = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        ts = obj.get("timing_split")
        if isinstance(ts, dict) and ts:
            found["timing_split"] = ts
            for extra_k in ("gpu_util_pct", "tensor_active_pct", "per_rank_step_ms"):
                if extra_k in obj and obj[extra_k] is not None:
                    found[extra_k] = obj[extra_k]
            break
    return found


def run_profile(
    root: Path,
    cmd: List[str],
    *,
    steps: int = 100,
    timeout_s: float = 180.0,
    metrics_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Throughput-first profiling wrapper (consumes real `timing_split` + `telemetry.classify_bottleneck` when available)."""
    root = Path(root).resolve()
    t0 = time.perf_counter()
    try:
        r = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=timeout_s)
        wall_s = round(time.perf_counter() - t0, 4)
        ok = r.returncode == 0
        combined = (r.stdout + "\n" + r.stderr).strip()
        tail = combined[-1000:]
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"profile command timed out after {timeout_s:g}s"}
    except OSError as e:
        return {"ok": False, "error": f"could not start profile command: {e}"}

    steps_per_s = round(steps / wall_s, 3) if wall_s > 0 and steps > 0 else None
    ms_per_step = round((wall_s / steps) * 1000.0, 3) if steps > 0 else None
    recs = [
        "1. Benchmark eager vs torch.compile(model, mode='max-autotune') before architecture tweaks.",
        "2. Check BF16/MXFP8/NVFP4 Tensor Core utilization (Hopper SM90: FP8; Blackwell SM100/120: MXFP8/NVFP4).",
        "3. Fuse QKV and Gate/Up projections and use Liger-Kernel fused chunked cross-entropy if VRAM-bound.",
        "4. Measure data-loader wait time (pin_memory, non_blocking, num_workers, prefetch_factor).",
    ]

    timing_info = _extract_timing_split(combined, metrics_path=metrics_path)
    bottleneck: Optional[Dict[str, Any]] = None
    if timing_info.get("timing_split"):
        try:
            from . import telemetry as _telemetry_mod

            bottleneck = _telemetry_mod.classify_bottleneck(
                timing_info["timing_split"],
                gpu_util_pct=timing_info.get("gpu_util_pct"),
                tensor_active_pct=timing_info.get("tensor_active_pct"),
                per_rank_step_ms=timing_info.get("per_rank_step_ms"),
            )
            b_rec = bottleneck.get("recommendation") if isinstance(bottleneck, dict) else None
            if isinstance(b_rec, str) and b_rec.strip():
                recs = [f"0. [Bottleneck={bottleneck.get('bottleneck')}] {b_rec.strip()}"] + recs
        except Exception:  # noqa: BLE001
            bottleneck = None

    out: Dict[str, Any] = {
        "ok": ok,
        "returncode": r.returncode,
        "cmd": cmd,
        "wall_s": wall_s,
        "assumed_steps": steps,
        "steps_per_s": steps_per_s,
        "ms_per_step": ms_per_step,
        "recommendations": recs,
        "output_tail": tail,
    }
    if timing_info.get("timing_split"):
        out["timing_split"] = timing_info["timing_split"]
    if bottleneck is not None:
        out["bottleneck"] = bottleneck
    return out


# ------------------------------------------------------------------ Stage 4: Export-Check
def export_check(
    root: Path,
    cfg: Dict[str, Any],
    run_dir: Path,
    *,
    verify_cmd: Optional[List[str]] = None,
    artifact_path: Optional[str] = None,
    tol: float = 1e-4,
    timeout_s: float = 180.0,
    lock_fn=None,
) -> Dict[str, Any]:
    """FLoRa Stage 4 Export & Deployment Integrity Gate.

    Verifies:
    1. Exported artifact exists and hashes deterministically.
    2. Fresh-process reload & numerical parity check (`max_abs_diff <= tol`).
    3. Hard deployment constraints (`max_latency_ms`, `max_vram_gb`, `lossless_max_diff`, `min_fidelity`).
    4. Anchors `export_check` receipt in `.claude/state/integrity.jsonl`.
    """
    root = Path(root).resolve()
    run_dir = Path(run_dir).resolve()
    art: Optional[Path] = None
    if artifact_path:
        p = Path(artifact_path)
        art = p if p.is_absolute() else (run_dir / p if (run_dir / p).exists() else root / p)
    else:
        for cand in ("artifact.json", "model.ts", "model.onnx", "model.safetensors", "adapter", "ckpt/best.pt"):
            if (run_dir / cand).exists():
                art = run_dir / cand
                break

    if art is None or not art.exists():
        return {"ok": False, "status": "missing_artifact", "error": f"No exported artifact found in {run_dir}"}
    if is_reparse_or_symlink(art):
        return {"ok": False, "status": "unsafe_artifact_link", "error": f"Refusing symlink/reparse artifact: {art}"}

    skipped_links: List[str] = []
    if art.is_file():
        size_mb = round(art.stat().st_size / (1024 * 1024), 4)
        art_sha = sha256_file(art)
    else:
        files: List[Path] = []
        for walk_root, walk_dirs, walk_files in os.walk(art, followlinks=False):
            wr_p = Path(walk_root)
            kept_d: List[str] = []
            for dname in sorted(walk_dirs):
                dp = wr_p / dname
                if is_reparse_or_symlink(dp):
                    skipped_links.append(dp.relative_to(art).as_posix())
                    continue
                kept_d.append(dname)
            walk_dirs[:] = kept_d
            for fname in sorted(walk_files):
                fp = wr_p / fname
                if is_reparse_or_symlink(fp):
                    skipped_links.append(fp.relative_to(art).as_posix())
                    continue
                if fp.is_file():
                    files.append(fp)
        files.sort()
        size_mb = round(sum(f.stat().st_size for f in files) / (1024 * 1024), 4)
        h = hashlib.sha256()
        for f in files:
            h.update(f"{f.relative_to(art).as_posix()}\0{sha256_file(f)}\n".encode("utf-8"))
        art_sha = h.hexdigest()

    measured: Dict[str, Any] = {"size_mb": size_mb}
    reload_ok = True
    err = None
    t0 = time.perf_counter()
    if verify_cmd:
        py = cfg.get("python") or sys.executable
        cmd = [
            str(tok).replace("{python}", py).replace("{run_dir}", str(run_dir)).replace("{artifact}", str(art))
            for tok in verify_cmd
        ]
        try:
            r = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=timeout_s)
            if r.returncode != 0:
                reload_ok = False
                err = f"export verifier exited {r.returncode}: {(r.stderr or r.stdout).strip()[:300]}"
            else:
                out_s = r.stdout.strip()
                for ln in reversed(out_s.splitlines()):
                    ln = ln.strip()
                    if ln.startswith("{") and ln.endswith("}"):
                        try:
                            measured.update(json.loads(ln))
                            break
                        except ValueError:
                            pass
        except subprocess.TimeoutExpired:
            reload_ok = False
            err = f"export verifier timed out after {timeout_s:g}s"
        except OSError as e:
            reload_ok = False
            err = f"could not start export verifier: {e}"
    else:
        # Built-in JSON artifact structural check ONLY: never fabricate max_abs_diff=0.0 when no verifier ran!
        if art.suffix == ".json":
            try:
                obj = json.loads(art.read_text(encoding="utf-8"))
                if not isinstance(obj, dict):
                    reload_ok = False
                    err = "JSON artifact is not an object"
            except ValueError as e:
                reload_ok = False
                err = f"JSON artifact unreadable: {e}"
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    measured.setdefault("reload_ms", elapsed_ms)

    parity_measured = "max_abs_diff" in measured and measured["max_abs_diff"] is not None
    parity_ok: Optional[bool] = None
    if parity_measured:
        raw_diff = measured["max_abs_diff"]
        if is_finite_real(raw_diff) and float(raw_diff) >= 0.0:
            parity_ok = float(raw_diff) <= float(tol)
        else:
            parity_ok = False
            err = err or f"invalid non-finite max_abs_diff: {raw_diff!r}"

    constraints_cfg = dict(cfg.get("constraints") or {})
    if parity_measured and "lossless_max_diff" not in constraints_cfg:
        constraints_cfg["lossless_max_diff"] = float(tol)
    constraints_ok, verdicts = check_constraints(constraints_cfg, measured)

    parity_pass = (parity_ok is not False)
    ok = reload_ok and parity_pass and constraints_ok
    warning = None if parity_measured else "numerical parity not measured (pass --verify-cmd to run fresh-process parity check)"
    rec = {
        "schema": SCHEMA_EXPORT,
        "ok": ok,
        "status": "ok" if ok else ("parity_failed" if parity_ok is False else ("constraint_failed" if not constraints_ok else "reload_failed")),
        "run_id": run_dir.name,
        "artifact": str(art),
        "artifact_sha256": art_sha,
        "size_mb": size_mb,
        "tol": tol,
        "reload_ok": reload_ok,
        "parity_measured": parity_measured,
        "parity_ok": parity_ok,
        "constraints_ok": constraints_ok,
        "constraints": verdicts,
        "measured": measured,
        "skipped_links": skipped_links,
        "warning": warning,
        "error": err,
        "checked_at": _iso(),
    }
    ep = run_dir / "export_check.json"
    ep.write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")
    append_integrity_event(
        root,
        "export_check",
        {"run_id": run_dir.name, "ok": ok, "status": rec["status"], "artifact_sha256": art_sha,
         "max_abs_diff": measured.get("max_abs_diff")},
        lock_fn=lock_fn,
    )
    return rec


# ------------------------------------------------------------------ Zero-Edit Metric Readers (`wrap`)
def parse_hf_trainer_state(path: Path) -> List[Dict[str, Any]]:
    """Read Hugging Face `trainer_state.json` log_history into RunLog metric rows."""
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    rows: List[Dict[str, Any]] = []
    for item in data.get("log_history") or []:
        if not isinstance(item, dict):
            continue
        row: Dict[str, Any] = {"step": int(item.get("step", 0))}
        if "epoch" in item and isinstance(item["epoch"], (int, float)):
            row["epoch"] = float(item["epoch"])
        for k, v in item.items():
            if k in ("step", "epoch"):
                continue
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                row[k] = float(v)
        if len(row) > 1:
            rows.append(row)
    return rows


def parse_lightning_csv(path: Path) -> List[Dict[str, Any]]:
    """Read PyTorch Lightning `metrics.csv` into RunLog metric rows."""
    if not path.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    with open(path, encoding="utf-8", newline="") as f:
        for rec in csv.DictReader(f):
            row: Dict[str, Any] = {}
            for k, v in rec.items():
                if v is None or v == "":
                    continue
                try:
                    fv = float(v)
                except ValueError:
                    continue
                if math.isfinite(fv):
                    row[k] = int(fv) if k == "step" else fv
            if "step" in row and len(row) > 1:
                rows.append(row)
    return rows


def parse_stdout_regex(text: str, pattern: str) -> List[Dict[str, Any]]:
    """Extract metric rows from raw stdout using a named-group regex, e.g. `step=(?P<step>\\d+).*loss=(?P<loss>[0-9.]+)`."""
    rx = re.compile(pattern)
    rows: List[Dict[str, Any]] = []
    for idx, line in enumerate(text.splitlines(), 1):
        m = rx.search(line)
        if not m:
            continue
        gd = m.groupdict()
        row: Dict[str, Any] = {}
        for k, v in gd.items():
            if v is None:
                continue
            try:
                fv = float(v)
                row[k] = int(fv) if k == "step" else fv
            except ValueError:
                pass
        if "step" not in row:
            row["step"] = idx
        if len(row) > 1:
            rows.append(row)
    return rows


def wrap_run(
    root: Path,
    cfg: Dict[str, Any],
    *,
    name: str,
    cmd: List[str],
    fmt: str,
    log_path: Optional[str] = None,
    pattern: Optional[str] = None,
    metric: Optional[str] = None,
    direction: Optional[str] = None,
    seed: Optional[int] = None,
    timeout_s: Optional[float] = None,
    max_stdout_bytes: int = DEFAULT_WRAP_MAX_STDOUT_BYTES,
    heartbeat_interval_s: float = 5.0,
    wandb_shim: bool = False,
) -> Dict[str, Any]:
    """Run an unmodified training script with timeout, bounded stdout cap, live heartbeat, and metric ingestion."""
    root = Path(root).resolve()
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    rid = f"{time.strftime('%Y%m%d-%H%M%S')}-{re.sub(r'[^a-zA-Z0-9._-]+', '-', name)[:32]}-{os.urandom(2).hex()}"
    rdir = runs_dir / rid
    rdir.mkdir(parents=True, exist_ok=True)
    mname = metric or (cfg.get("metric") or {}).get("name")
    mdir = direction or (cfg.get("metric") or {}).get("direction") or "minimize"

    cap_bytes = max(1024, int(max_stdout_bytes))
    hb_interval = max(0.5, float(heartbeat_interval_s))
    hb_path = rdir / "heartbeat.json"

    def _write_heartbeat(state_str: str, lines_seen: int, bytes_seen: int) -> None:
        try:
            hb_path.write_text(
                json.dumps({
                    "run_id": rid,
                    "state": state_str,
                    "ts": round(time.time(), 3),
                    "at": _iso(),
                    "lines_seen": lines_seen,
                    "bytes_seen": bytes_seen,
                }) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass

    t0 = time.time()
    env = dict(os.environ, EXP_RUN_DIR=str(rdir), EXP_RUN_ID=rid)
    if seed is not None:
        env["EXP_SEED"] = str(seed)
    shim_tmp_dir: Optional[Path] = None
    if wandb_shim or fmt == "wandb":
        import tempfile as _tf

        shim_tmp_dir = Path(_tf.mkdtemp(prefix="nn-wandb-shim-"))
        (shim_tmp_dir / "wandb.py").write_text(
            "import sys as _sys\n"
            "import nnharness.wandb_shim as _s\n"
            "_sys.modules[__name__] = _s\n",
            encoding="utf-8",
        )
        pkg_parent = str(Path(__file__).resolve().parent.parent)
        old_pp = env.get("PYTHONPATH", "")
        parts_pp = [str(shim_tmp_dir), pkg_parent] + ([old_pp] if old_pp else [])
        env["PYTHONPATH"] = os.pathsep.join(parts_pp)
        env["NN_WANDB_SHIM_RUN_DIR"] = str(rdir)
        env["WANDB_MODE"] = "offline"

    timed_out = False
    stdout_truncated = False
    chunks: List[str] = []
    state_lock = threading.Lock()
    stats = {"kept_bytes": 0, "total_bytes": 0, "lines_seen": 0, "truncated": False}

    sys_collector: Optional[Any] = None
    if os.environ.get("NN_DISABLE_SYSMETRICS", "").strip().lower() not in ("1", "true", "yes"):
        try:
            from .sysmetrics import SystemMetricsCollector

            sys_collector = SystemMetricsCollector(rdir, interval_s=5.0).start()
        except Exception:  # noqa: BLE001
            sys_collector = None

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        _write_heartbeat("running", 0, 0)
        assert proc.stdout is not None

        def _drain_stdout() -> None:
            try:
                for line in proc.stdout:  # type: ignore[union-attr]
                    b_len = len(line.encode("utf-8", errors="replace"))
                    with state_lock:
                        stats["lines_seen"] += 1
                        stats["total_bytes"] += b_len
                        if stats["kept_bytes"] < cap_bytes:
                            rem = cap_bytes - stats["kept_bytes"]
                            if b_len <= rem:
                                chunks.append(line)
                                stats["kept_bytes"] += b_len
                            else:
                                chunks.append(line[:max(0, rem)] + "\n[...stdout truncated at cap...]\n")
                                stats["kept_bytes"] = cap_bytes
                                stats["truncated"] = True
                        else:
                            stats["truncated"] = True
            except (OSError, ValueError):
                pass

        reader = threading.Thread(target=_drain_stdout, daemon=True)
        reader.start()

        deadline = (t0 + float(timeout_s)) if (timeout_s is not None and float(timeout_s) > 0) else None
        last_hb = time.time()
        rc = 0
        while True:
            now = time.time()
            if (now - last_hb) >= hb_interval:
                with state_lock:
                    _write_heartbeat("running", stats["lines_seen"], stats["total_bytes"])
                last_hb = now
            wait_step = hb_interval
            if deadline is not None:
                rem_t = deadline - now
                if rem_t <= 0:
                    timed_out = True
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                            proc.wait(timeout=3.0)
                        except (OSError, subprocess.SubprocessError):
                            pass
                    rc = 124
                    break
                wait_step = min(wait_step, max(0.05, rem_t))
            try:
                rc = proc.wait(timeout=wait_step)
                break
            except subprocess.TimeoutExpired:
                continue

        reader.join(timeout=2.0)
        try:
            proc.stdout.close()
        except OSError:
            pass
        with state_lock:
            lines_seen = stats["lines_seen"]
            total_bytes = stats["total_bytes"]
            stdout_truncated = bool(stats["truncated"])
            combined = "".join(chunks)
    except OSError as e:
        rc = 127
        lines_seen = 0
        total_bytes = 0
        combined = f"could not start wrapped command: {e}\n"
    finally:
        if sys_collector is not None:
            try:
                sys_collector.stop(timeout_s=1.0)
            except Exception:  # noqa: BLE001
                pass
        if shim_tmp_dir is not None:
            shutil.rmtree(shim_tmp_dir, ignore_errors=True)
    t1 = time.time()
    (rdir / "stdout.log").write_text(combined, encoding="utf-8")

    if fmt == "hf":
        lp = Path(log_path) if log_path else (rdir / "trainer_state.json")
        if not lp.is_absolute():
            lp = root / lp
        rows = parse_hf_trainer_state(lp)
    elif fmt == "lightning":
        lp = Path(log_path) if log_path else (rdir / "metrics.csv")
        if not lp.is_absolute():
            lp = root / lp
        rows = parse_lightning_csv(lp)
    elif fmt == "regex":
        if not pattern:
            raise ValueError("--pattern is required for --format regex")
        rows = parse_stdout_regex(combined, pattern)
    elif fmt == "wandb":
        rows = []
        mp_existing = rdir / "metrics.jsonl"
        if mp_existing.is_file():
            for raw_ln in mp_existing.read_text(encoding="utf-8", errors="replace").splitlines():
                s_ln = raw_ln.strip()
                if not s_ln:
                    continue
                try:
                    obj = json.loads(s_ln)
                    if isinstance(obj, dict):
                        rows.append(obj)
                except ValueError:
                    pass
    else:
        raise ValueError(f"Unsupported wrap format: {fmt}")

    # Write RunLog contract files without requiring the training script to import runlog.py
    latest: Dict[str, float] = {}
    best = None
    if fmt == "wandb":
        for row in rows:
            for k, v in row.items():
                if k not in ("step", "epoch", "t") and is_finite_real(v):
                    latest[k] = float(v)
                    if mname and k == mname:
                        if best is None or (v > best["value"] if mdir == "maximize" else v < best["value"]):
                            best = {"metric": mname, "value": float(v), "step": row.get("step"), "ckpt": None}
    else:
        with open(rdir / "metrics.jsonl", "w", encoding="utf-8") as mf:
            for row in rows:
                rec = dict(row, t=round(t1, 3))
                mf.write(json.dumps(rec) + "\n")
                for k, v in row.items():
                    if k not in ("step", "epoch", "t") and is_finite_real(v):
                        latest[k] = float(v)
                        if mname and k == mname:
                            if best is None or (v > best["value"] if mdir == "maximize" else v < best["value"]):
                                best = {"metric": mname, "value": float(v), "step": row.get("step"), "ckpt": None}

    freeze_p = root / ".claude" / "state" / "frozen-hashes.json"
    frozen_bh = None
    if freeze_p.is_file():
        try:
            frozen_bh = json.loads(freeze_p.read_text(encoding="utf-8")).get("bundle_hash")
        except (OSError, ValueError):
            pass
    (rdir / "manifest.json").write_text(json.dumps({
        "schema": "expctl.manifest/v1", "run_id": rid, "name": name, "seed": seed,
        "cmd": cmd, "cwd": str(root), "created_ts": t0, "created_at": _iso(t0),
        "frozen_hash": frozen_bh, "launched_by": f"expctl-wrap:{fmt}",
    }, indent=2) + "\n", encoding="utf-8")
    (rdir / "exit.json").write_text(json.dumps({
        "returncode": rc, "ended_ts": round(t1, 3), "ended_at": _iso(t1), "duration_s": round(t1 - t0, 2),
        "timed_out": timed_out,
    }, indent=2) + "\n", encoding="utf-8")
    state = "timeout" if timed_out else ("completed" if rc == 0 else "failed")
    _write_heartbeat(state, lines_seen, total_bytes)
    (rdir / "result.json").write_text(json.dumps({
        "state": state,
        "reason": (f"timed out after {timeout_s:g}s" if timed_out else (None if rc == 0 else f"exit code {rc}")),
        "ended_ts": round(t1, 3), "ended_at": _iso(t1), "duration_s": round(t1 - t0, 2),
        "final_step": rows[-1].get("step") if rows else None,
        "metrics": latest, "best": best,
        "meta": {"seed": seed, "wrap_format": fmt, "stdout_truncated": stdout_truncated},
    }, indent=2) + "\n", encoding="utf-8")
    if (root / ".claude" / "state" / "integrity.jsonl").is_file() or freeze_p.is_file():
        append_integrity_event(root, "launch", {"run_id": rid, "name": name, "seed": seed, "via": f"wrap:{fmt}"})

    live_alerts: List[Dict[str, Any]] = []
    try:
        from .alerts import scan_alerts

        al = scan_alerts(root, run_id=rid)
        if isinstance(al, dict) and isinstance(al.get("alerts"), list):
            live_alerts = list(al["alerts"])
    except Exception:  # noqa: BLE001
        pass

    return {
        "ok": (rc == 0 and not timed_out),
        "run_id": rid,
        "run_dir": rdir.relative_to(root).as_posix(),
        "state": state,
        "timed_out": timed_out,
        "stdout_truncated": stdout_truncated,
        "rows_ingested": len(rows),
        "latest": latest,
        "best": best,
        "alerts": live_alerts,
    }


# ------------------------------------------------------------------ Indexed O(1) `ls` (D12)
def list_runs_filtered(
    root: Path,
    cfg: Dict[str, Any],
    load_run_fn,
    *,
    tag: Optional[str] = None,
    state: Optional[str] = None,
    metric_min: Optional[float] = None,
    metric_max: Optional[float] = None,
    where: Optional[str] = None,
    sort_by: str = "created",
    limit: int = 50,
) -> Dict[str, Any]:
    """Fast run listing using `.claude/state/run-index.json` cache for ended runs (D12 scalability)."""
    root = Path(root).resolve()
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    idx_path = root / RUN_INDEX_REL
    cache: Dict[str, Any] = {}
    if idx_path.is_file():
        try:
            cache = json.loads(idx_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cache = {}
    _entries = cache.get("runs")
    entries: Dict[str, Any] = _entries if isinstance(_entries, dict) else {}

    t_now = time.time()
    dirs = [d for d in runs_dir.iterdir() if d.is_dir() and not d.name.startswith((".", "_"))] if runs_dir.is_dir() else []
    loaded: List[Dict[str, Any]] = []
    dirty = False
    for d in dirs:
        rid = d.name
        res_f = d / "result.json"
        sc_f = d / "score.json"
        # Cache key: exact (mtime_ns, size) of result.json + score.json for terminal runs
        def _stat_pair(p: Path) -> List[int]:
            try:
                st = p.stat()
                return [int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))), int(st.st_size)]
            except OSError:
                return [0, 0]

        sig = _stat_pair(res_f) + _stat_pair(sc_f)
        cached = entries.get(rid)
        if cached and cached.get("_sig") == sig and cached.get("state") in ("completed", "failed", "pruned", "timeout", "interrupted"):
            r = cached
        else:
            r = load_run_fn(root, d, cfg, t_now)
            if r.get("state") in ("completed", "failed", "pruned", "timeout", "interrupted"):
                rec_c = {k: r.get(k) for k in ("run_id", "name", "state", "seed", "tags", "metric", "duration_s", "created_at", "_created", "source_hash")}
                rec_c["_sig"] = sig
                entries[rid] = rec_c
                dirty = True
        loaded.append(r)

    live_ids = {d.name for d in dirs}
    stale = [k for k in list(entries.keys()) if k not in live_ids]
    for k in stale:
        del entries[k]
        dirty = True

    if dirty:
        idx_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_idx = idx_path.with_name(f".{idx_path.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
        tmp_idx.write_text(json.dumps({"schema": "expctl.run_index/v1", "runs": entries}, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp_idx, idx_path)

    # Apply filters
    out = loaded
    if state:
        out = [r for r in out if r.get("state") == state]
    if tag:
        tk, _, tv = tag.partition("=")
        out = [
            r for r in out
            if isinstance(r.get("tags"), dict) and (str(r["tags"].get(tk)) == tv if tv else tk in r["tags"])
        ]
    if metric_min is not None:
        out = [r for r in out if isinstance((r.get("metric") or {}).get("value"), (int, float)) and r["metric"]["value"] >= metric_min]
    if metric_max is not None:
        out = [r for r in out if isinstance((r.get("metric") or {}).get("value"), (int, float)) and r["metric"]["value"] <= metric_max]
    if where and str(where).strip():
        from .query import eval_ast, parse_query

        parsed_w = parse_query(str(where).strip())
        if parsed_w.get("filter") is not None:
            def _to_qrow(r: Dict[str, Any]) -> Dict[str, Any]:
                _m_obj = r.get("metric")
                m_obj: Dict[str, Any] = _m_obj if isinstance(_m_obj, dict) else {}
                mv = m_obj.get("value")
                mn = m_obj.get("name") or (cfg.get("metric") or {}).get("name")
                qrow = dict(r)
                qrow["metric_value"] = mv
                qrow["metric_name"] = mn
                qrow["metric_source"] = m_obj.get("source")
                qrow["metrics"] = {str(mn): mv} if (mn and isinstance(mv, (int, float))) else {}
                return qrow
            out = [r for r in out if eval_ast(parsed_w["filter"], _to_qrow(r))]

    if sort_by == "metric":
        rev = (cfg.get("metric") or {}).get("direction") == "maximize"
        out.sort(key=lambda r: (
            (r.get("metric") or {}).get("value") is None,
            -(r["metric"]["value"]) if (rev and isinstance((r.get("metric") or {}).get("value"), (int, float)))
            else ((r.get("metric") or {}).get("value") or 0.0),
        ))
    else:
        out.sort(key=lambda r: r.get("_created") or 0.0, reverse=True)

    return {
        "ok": True,
        "total_matched": len(out),
        "cached_ended": len(entries),
        "runs": [
            {
                "run_id": r.get("run_id"),
                "name": r.get("name"),
                "state": r.get("state"),
                "seed": r.get("seed"),
                "metric": (r.get("metric") or {}).get("value"),
                "source": (r.get("metric") or {}).get("source"),
                "duration_s": r.get("duration_s"),
                "tags": r.get("tags"),
            }
            for r in out[:max(1, limit)]
        ],
    }


# ------------------------------------------------------------------ Standalone Report (MD + HTML)
def generate_report(
    root: Path,
    cfg: Dict[str, Any],
    status_obj: Dict[str, Any],
    *,
    rich: bool = False,
) -> Dict[str, Any]:
    """Generate standalone `experiments/REPORT.md` and self-contained `experiments/REPORT.html` (or rich WebUI snapshot via `rich=True`)."""
    root = Path(root).resolve()
    pinfo = detect_protection_level(root, cfg)
    vinfo = verify_integrity(root, cfg)
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    claims_dir = runs_dir / "_claims"
    claims = []
    if claims_dir.is_dir():
        for cp in sorted(claims_dir.glob("claim-*.json")):
            try:
                claims.append(json.loads(cp.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                pass

    exp_dir = root / "experiments"
    exp_dir.mkdir(parents=True, exist_ok=True)
    md_path = exp_dir / "REPORT.md"
    html_path = exp_dir / "REPORT.html"

    metric_name = (cfg.get("metric") or {}).get("name") or "unconfigured"
    direction = (cfg.get("metric") or {}).get("direction") or "?"
    runs = (status_obj.get("top") or []) + [
        r for r in (status_obj.get("recent") or [])
        if r.get("run_id") not in {x.get("run_id") for x in (status_obj.get("top") or [])}
    ]

    md_lines = [
        "# Training Experiment Report",
        "",
        f"- **Generated:** {_iso()} (nn-training-harness v{VERSION})",
        f"- **Protection:** {protection_banner(pinfo)}",
        f"- **Integrity Verification:** `{'PASS' if vinfo['ok'] else 'FAIL'}` ({vinfo['events']} chain event(s), {vinfo['claims_checked']} claim(s))",
        f"- **Metric:** `{metric_name}` ({direction}) | **Total runs:** {status_obj.get('total_runs', 0)}",
        "",
        "## Runs Summary",
        "",
        "| Run ID | Name | State | Seed | Metric | Provenance | Duration (s) |",
        "|---|---|---|---:|---:|---|---:|",
    ]
    for r in runs[:30]:
        m = r.get("metric") or {}
        val = f"{m['value']:.5g}" if is_finite_real(m.get("value")) else "-"
        md_lines.append(
            f"| `{_md_cell(r.get('run_id'))}` | {_md_cell(r.get('name') or '-')} | `{_md_cell(r.get('state'))}` "
            f"| {_md_cell(r.get('seed') if r.get('seed') is not None else '-')} "
            f"| {_md_cell(val)} | `{_md_cell(m.get('source') or '-')}` "
            f"| {_md_cell(r.get('duration_s') if r.get('duration_s') is not None else '-')} |"
        )
    if claims:
        md_lines += ["", "## Verified Comparisons & Claims", ""]
        for c in claims[-10:]:
            md_lines.append(
                f"- **{_md_cell(c.get('claim_id'))}**: better=`{_md_cell(c.get('better'))}` | {_md_cell(c.get('verdict'))} "
                f"(evaluator_only=`{(c.get('score_provenance') or {}).get('independently_scored')}`)"
            )
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    if rich:
        from . import webui as _webui_mod

        _webui_mod.export_static_html(root, html_path)
        return {
            "ok": True,
            "rich": True,
            "report_md": md_path.relative_to(root).as_posix(),
            "report_html": html_path.relative_to(root).as_posix(),
            "integrity_ok": vinfo["ok"],
            "protection_level": pinfo["level"],
        }

    # Accessible self-contained HTML (zero external scripts/fonts/stylesheets; text labels never rely on color alone)
    e = html.escape

    def _mval(r: Dict[str, Any]) -> str:
        mv = (r.get("metric") or {}).get("value")
        return f"{mv:.5g}" if isinstance(mv, (int, float)) else "-"

    rows_html = "\n".join(
        f"<tr><td><code>{e(str(r.get('run_id')))}</code></td><td>{e(str(r.get('name') or '-'))}</td>"
        f"<td><strong>[{e(str(r.get('state')))}]</strong></td>"
        f"<td>{e(str(r.get('seed') if r.get('seed') is not None else '-'))}</td>"
        f"<td>{e(_mval(r))}</td>"
        f"<td>{e(str((r.get('metric') or {}).get('source') or '-'))}</td>"
        f"<td>{e(str(r.get('duration_s') if r.get('duration_s') is not None else '-'))}</td></tr>"
        for r in runs[:50]
    )
    claims_html = "".join(
        f"<li><strong>{e(str(c.get('claim_id')))}</strong> — Winner: <code>{e(str(c.get('better')))}</code> — "
        f"{e(str(c.get('verdict')))}</li>"
        for c in claims[-10:]
    ) or "<li>No claim files recorded yet (run <code>expctl compare --claim</code>).</li>"

    html_doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>nn-training-harness Report</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 1080px; margin: 2rem auto; padding: 0 1rem; color: #111; background: #fff; line-height: 1.5; }}
  h1, h2 {{ border-bottom: 1px solid #d1d5db; padding-bottom: 0.3rem; }}
  .meta {{ background: #f9fafb; border: 1px solid #e5e7eb; padding: 1rem; border-radius: 6px; }}
  table {{ border-collapse: collapse; width: 100%; margin-top: 0.8rem; font-size: 0.92rem; }}
  th, td {{ border: 1px solid #d1d5db; padding: 0.45rem 0.6rem; text-align: left; }}
  th {{ background: #f3f4f6; }}
  code {{ background: #f3f4f6; padding: 0.1rem 0.3rem; border-radius: 3px; }}
</style>
</head>
<body>
<h1>nn-training-harness Experiment Report</h1>
<div class="meta">
  <p><strong>Generated:</strong> {e(_iso())} (v{e(VERSION)})</p>
  <p><strong>Protection:</strong> {e(protection_banner(pinfo))}</p>
  <p><strong>Integrity Chain:</strong> {'[PASS]' if vinfo['ok'] else '[FAIL]'} ({vinfo['events']} events, {vinfo['claims_checked']} claims)</p>
  <p><strong>Metric:</strong> <code>{e(metric_name)}</code> ({e(direction)}) | <strong>Total runs:</strong> {status_obj.get('total_runs', 0)}</p>
</div>
<h2>Runs</h2>
<table>
<thead><tr><th>Run ID</th><th>Name</th><th>State</th><th>Seed</th><th>Metric</th><th>Provenance</th><th>Duration (s)</th></tr></thead>
<tbody>{rows_html}</tbody>
</table>
<h2>Verified Claims</h2>
<ul>{claims_html}</ul>
</body>
</html>
"""
    html_path.write_text(html_doc, encoding="utf-8")
    return {
        "ok": True,
        "report_md": md_path.relative_to(root).as_posix(),
        "report_html": html_path.relative_to(root).as_posix(),
        "integrity_ok": vinfo["ok"],
        "protection_level": pinfo["level"],
    }


# ------------------------------------------------------------------ Comprehensive Doctor (Multi-Silicon + Drift Canary)
def detect_accelerators() -> Dict[str, Any]:
    """Detect NVIDIA CUDA, AMD ROCm (`amd-smi`/`rocm-smi`), Apple Silicon (`sysctl`/MLX/MPS), Intel XPU, and JAX/TPU."""
    acc: Dict[str, Any] = {
        "nvidia_cuda": None,
        "amd_rocm": None,
        "apple_mps": False,
        "apple_silicon": None,
        "intel_xpu": False,
        "tpu": False,
        "jax_devices": [],
    }
    if shutil.which("nvidia-smi"):
        try:
            r = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,memory.total,compute_cap", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=8,
            )
            if r.returncode == 0 and r.stdout.strip():
                acc["nvidia_cuda"] = [ln.strip() for ln in r.stdout.strip().splitlines()]
        except (OSError, subprocess.SubprocessError):
            pass

    if shutil.which("amd-smi"):
        try:
            r = subprocess.run(["amd-smi", "list"], capture_output=True, text=True, timeout=8)
            if r.returncode == 0 and r.stdout.strip():
                acc["amd_rocm"] = [ln.strip() for ln in r.stdout.strip().splitlines() if ln.strip()][:16]
            else:
                acc["amd_rocm"] = "amd-smi detected"
        except (OSError, subprocess.SubprocessError):
            acc["amd_rocm"] = "amd-smi detected"
    elif shutil.which("rocm-smi"):
        try:
            r = subprocess.run(["rocm-smi", "--showproductname"], capture_output=True, text=True, timeout=8)
            if r.returncode == 0 and r.stdout.strip():
                acc["amd_rocm"] = [ln.strip() for ln in r.stdout.strip().splitlines() if ln.strip()][:16]
            else:
                acc["amd_rocm"] = "rocm-smi detected"
        except (OSError, subprocess.SubprocessError):
            acc["amd_rocm"] = "rocm-smi detected"

    if platform.system() == "Darwin" and platform.machine().lower() in ("arm64", "aarch64"):
        acc["apple_mps"] = True
        chip: Optional[str] = None
        mem_gb: Optional[float] = None
        try:
            rc_c = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=4)
            if rc_c.returncode == 0 and rc_c.stdout.strip():
                chip = rc_c.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            rc_m = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=4)
            if rc_m.returncode == 0 and rc_m.stdout.strip().isdigit():
                mem_gb = round(int(rc_m.stdout.strip()) / (1024.0 ** 3), 1)
        except (OSError, subprocess.SubprocessError):
            pass
        mlx_avail = importlib.util.find_spec("mlx") is not None
        torch_mps_avail: Optional[bool] = None
        if importlib.util.find_spec("torch") is not None:
            try:
                r_mps = subprocess.run(
                    [sys.executable, "-c", "import torch; print(bool(getattr(torch.backends, 'mps', None) and torch.backends.mps.is_available()))"],
                    capture_output=True, text=True, timeout=8,
                )
                if r_mps.returncode == 0:
                    torch_mps_avail = r_mps.stdout.strip().lower() == "true"
            except (OSError, subprocess.SubprocessError):
                pass
        acc["apple_silicon"] = {
            "chip": chip,
            "unified_ram_gb": mem_gb,
            "mlx_available": mlx_avail,
            "torch_mps_available": torch_mps_avail,
        }

    if shutil.which("xpu-smi"):
        acc["intel_xpu"] = True
    elif importlib.util.find_spec("torch") is not None:
        try:
            r_xpu = subprocess.run(
                [sys.executable, "-c", "import torch; print(bool(getattr(torch, 'xpu', None) and torch.xpu.is_available()))"],
                capture_output=True, text=True, timeout=8,
            )
            if r_xpu.returncode == 0 and r_xpu.stdout.strip().lower() == "true":
                acc["intel_xpu"] = True
        except (OSError, subprocess.SubprocessError):
            pass

    if importlib.util.find_spec("jax") is not None:
        try:
            r_jax = subprocess.run(
                [sys.executable, "-c", "import jax, json; print(json.dumps([f'{d.platform}:{d.device_kind}' for d in jax.devices()]))"],
                capture_output=True, text=True, timeout=10,
            )
            if r_jax.returncode == 0 and r_jax.stdout.strip():
                jdevs = json.loads(r_jax.stdout.strip().splitlines()[-1])
                if isinstance(jdevs, list):
                    acc["jax_devices"] = [str(x) for x in jdevs]
                    if any("tpu" in str(x).lower() for x in jdevs):
                        acc["tpu"] = True
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    if os.environ.get("TPU_NAME") or os.environ.get("PJRT_DEVICE") == "TPU":
        acc["tpu"] = True
    return acc


def _percentile_sorted(sorted_vals: List[float], q: float) -> Optional[float]:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, float(q))) * float(len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - float(lo)
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


def _summarize_guard_telemetry(root: Path, *, max_lines: int = 500, max_bytes: int = 262144) -> Dict[str, Any]:
    """Read tail of `.claude/state/guard.log` for Watchman Hook Meta-Telemetry (`p50_ms`, `p95_ms`, asks, blocks)."""
    log_p = root / ".claude" / "state" / "guard.log"
    if not log_p.is_file():
        return {
            "present": False,
            "ok": True,
            "events": 0,
            "p50_ms": None,
            "p95_ms": None,
            "ask_count": 0,
            "block_count": 0,
            "allow_count": 0,
            "override_count": 0,
            "high_latency": False,
            "alert_fatigue": False,
            "warnings": [],
        }
    try:
        sz = log_p.stat().st_size
        with open(log_p, "rb") as fh:
            if sz > max_bytes:
                fh.seek(sz - max_bytes)
                fh.readline()  # discard partial leading line
            raw = fh.read().decode("utf-8", errors="replace")
    except OSError as exc:
        return {
            "present": True,
            "ok": False,
            "error": str(exc),
            "events": 0,
            "p50_ms": None,
            "p95_ms": None,
            "ask_count": 0,
            "block_count": 0,
            "allow_count": 0,
            "override_count": 0,
            "high_latency": False,
            "alert_fatigue": False,
            "warnings": [f"unreadable guard.log: {exc}"],
        }

    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()][-max_lines:]
    latencies: List[float] = []
    ask_count = 0
    block_count = 0
    allow_count = 0
    override_count = 0
    events = 0
    for ln in lines:
        try:
            obj = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        events += 1
        ems = obj.get("elapsed_ms")
        if ems is not None and is_finite_real(ems) and float(ems) >= 0.0:
            latencies.append(float(ems))
        dec = str(obj.get("decision") or "").strip().lower()
        if dec == "ask":
            ask_count += 1
        elif dec in ("deny", "block"):
            block_count += 1
        elif dec == "allow":
            allow_count += 1
        if obj.get("override") or obj.get("user_override") or "override" in dec:
            override_count += 1

    latencies.sort()
    p50_raw = _percentile_sorted(latencies, 0.50)
    p95_raw = _percentile_sorted(latencies, 0.95)
    p50_ms = round(p50_raw, 2) if p50_raw is not None else None
    p95_ms = round(p95_raw, 2) if p95_raw is not None else None
    high_latency = bool(p95_ms is not None and p95_ms > 50.0)
    ask_ratio = round(ask_count / float(events), 4) if events > 0 else 0.0
    alert_fatigue = bool((ask_count >= 20 and ask_ratio >= 0.5) or override_count >= 5)
    warnings: List[str] = []
    if high_latency:
        warnings.append(f"guard hook p95 latency {p95_ms} ms exceeds 50 ms threshold")
    if alert_fatigue:
        warnings.append(
            f"alert-fatigue risk: ask_count={ask_count}/{events} (ratio={ask_ratio:.2f}), overrides={override_count}"
        )
    return {
        "present": True,
        "ok": not (high_latency or alert_fatigue),
        "events": events,
        "p50_ms": p50_ms,
        "p95_ms": p95_ms,
        "ask_count": ask_count,
        "block_count": block_count,
        "allow_count": allow_count,
        "override_count": override_count,
        "ask_ratio": ask_ratio,
        "high_latency": high_latency,
        "alert_fatigue": alert_fatigue,
        "warnings": warnings,
    }


def _check_windows_acl_recovery(root: Path, *, fix_acls: bool = False) -> Dict[str, Any]:
    """Check for (and optionally restore via `fix_acls=True`) orphaned Windows NTFS ACL deny rules."""
    recover_fn = getattr(_protection_mod, "recover_orphaned_windows_acls", None)
    if callable(recover_fn):
        try:
            sig = inspect.signature(recover_fn)
            params = sig.parameters
            kwargs: Dict[str, Any] = {}
            if "fix_acls" in params:
                kwargs["fix_acls"] = bool(fix_acls)
            elif "fix" in params:
                kwargs["fix"] = bool(fix_acls)
            elif "apply" in params:
                kwargs["apply"] = bool(fix_acls)
            elif "restore" in params:
                kwargs["restore"] = bool(fix_acls)
            elif "dry_run" in params:
                kwargs["dry_run"] = not bool(fix_acls)
            res = recover_fn(root, **kwargs)
        except Exception as exc:  # noqa: BLE001
            return {
                "supported": True,
                "ok": False,
                "orphaned_count": 0,
                "restored_count": 0,
                "remaining_count": 0,
                "error": f"{type(exc).__name__}: {exc}",
            }
        if isinstance(res, dict):
            orph_raw = res.get("orphaned_count")
            if orph_raw is None:
                for key in ("orphaned", "orphaned_entries", "pending", "entries"):
                    val = res.get(key)
                    if isinstance(val, list):
                        orph_raw = len(val)
                        break
            orphaned_cnt = int(orph_raw or 0)
            rest_raw = res.get("restored_count")
            if rest_raw is None and isinstance(res.get("restored"), list):
                rest_raw = len(res["restored"])
            restored_cnt = int(rest_raw or 0)
            fail_raw = res.get("failed_count")
            if fail_raw is None:
                for fkey in ("failed", "errors"):
                    fval = res.get(fkey)
                    if isinstance(fval, list):
                        fail_raw = len(fval)
                        break
            failed_cnt = int(fail_raw or 0)
            rem_raw = res.get("remaining_count")
            remaining_cnt = int(rem_raw) if rem_raw is not None else max(0, orphaned_cnt - restored_cnt)
            ok_flag = bool(res.get("ok", True)) and remaining_cnt == 0 and failed_cnt == 0
            return {
                "supported": True,
                "ok": ok_flag,
                "fix_acls": bool(fix_acls),
                "orphaned_count": orphaned_cnt,
                "restored_count": restored_cnt,
                "failed_count": failed_cnt,
                "remaining_count": remaining_cnt,
                "raw": res,
            }

    # Fallback probe when `recover_orphaned_windows_acls` is not present in installed protection module
    for rel in (".claude/state/windows-acl-journal.json", ".claude/state/acl-journal.json"):
        jp = root / rel
        if jp.is_file():
            try:
                jdoc = json.loads(jp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {
                    "supported": False,
                    "ok": False,
                    "orphaned_count": 1,
                    "restored_count": 0,
                    "remaining_count": 1,
                    "journal": rel,
                    "error": f"unreadable ACL journal {rel}",
                }
            entries = (
                jdoc.get("entries")
                if isinstance(jdoc, dict) and isinstance(jdoc.get("entries"), list)
                else (jdoc if isinstance(jdoc, list) else [])
            )
            if entries:
                return {
                    "supported": False,
                    "ok": False,
                    "fix_acls": bool(fix_acls),
                    "orphaned_count": len(entries),
                    "restored_count": 0,
                    "remaining_count": len(entries),
                    "journal": rel,
                }
    return {
        "supported": callable(recover_fn),
        "ok": True,
        "fix_acls": bool(fix_acls),
        "orphaned_count": 0,
        "restored_count": 0,
        "remaining_count": 0,
    }


def run_doctor(
    root: Path,
    cfg: Optional[Dict[str, Any]] = None,
    lock_fn=None,
    *,
    fix_acls: bool = False,
) -> Dict[str, Any]:
    """Diagnose Python, agents, hooks, sandbox, accelerators, git, disk, file locks, ACLs, telemetry, thin-pin & clock."""
    root = Path(root).resolve()
    cfg = cfg if isinstance(cfg, dict) else load_config(root)
    checks: List[Dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, fix: str = "") -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail, "fix": "" if ok else fix})

    # 1. Python floor
    py_ok = sys.version_info >= MIN_PYTHON
    add("python_version", py_ok, f"Python {platform.python_version()}", "Install Python >= 3.8")

    # 2. Protection Level & Hooks & Tamper
    pinfo = detect_protection_level(root, cfg)
    add("guard_hook", pinfo["layers"]["guard"], "nn_guard.py registered" if pinfo["layers"]["guard"] else "missing",
        "Run `python install.py --target .`")
    add("tripwire_hook", pinfo["layers"]["tripwire"],
        "nn_posttool.py registered" if pinfo["layers"]["tripwire"] else "missing",
        "Run `python install.py --target .`")
    add("not_tampered", not pinfo["tampered"], "clean" if not pinfo["tampered"] else "TAMPERED",
        "Inspect git diff of frozen/kit files and run `expctl freeze`")

    # 3. Git repository
    git_ok = (root / ".git").exists()
    add("git_repo", git_ok, "git detected" if git_ok else "not a git repo", "Run `git init` for full commit provenance")

    # 4. Disk space
    try:
        free_gb = round(shutil.disk_usage(root).free / (1024 ** 3), 2)
        min_gb = float(cfg.get("min_free_disk_gb") or 20)
        add("disk_space", free_gb >= min_gb, f"{free_gb} GB free (min {min_gb} GB)", "Free disk space or lower min_free_disk_gb")
    except OSError as e:
        add("disk_space", False, str(e), "Check filesystem mount")

    # 5. File locking test (shared filesystem check)
    lock_ok = True
    lock_detail = "lock acquired cleanly"
    if lock_fn is not None:
        probe = root / ".claude" / "state" / ".doctor-lock-probe"
        try:
            probe.parent.mkdir(parents=True, exist_ok=True)
            with lock_fn(probe, wait=2.0, fail_closed=True):
                pass
            probe.unlink(missing_ok=True)
        except Exception as e:  # noqa: BLE001
            lock_ok = False
            lock_detail = f"fail-closed lock failed: {e}"
    add("file_locking", lock_ok, lock_detail, "Move runs/state off lockless network filesystem (e.g. NFSv2/sshfs)")

    # 6. Sandbox & OS confinement availability (advisory on native Windows)
    layers = pinfo["layers"]
    sb_active = layers.get("sandbox_native_effective") or layers.get("container_airgap_configured")
    sb_detail = (
        "active (Level 3+ confinement)" if sb_active
        else (f"off (bwrap={layers.get('bwrap_available')}, docker/podman={layers.get('container_runtime_available')})")
    )
    add("sandbox_confinement", True, sb_detail,
        "" if sb_active else "Run `python install.py --target . --sandbox auto` (or WSL2/Docker on Windows)")

    # 7. Wall-clock sanity check
    now_year = time.gmtime().tm_year
    add("system_clock", 2024 <= now_year <= 2040, f"UTC {_iso()}", "Synchronize system NTP clock (affects deadlines & receipts)")

    # 8. Optional PyTorch / accelerator runtime check (advisory — harness core needs zero packages)
    py_exe = cfg.get("python") or sys.executable
    torch_detail = "not installed (stdlib core & zero-PyTorch demo still work)"
    try:
        r_t = subprocess.run(
            [py_exe, "-c", "import torch; print(torch.__version__, 'cuda=' + str(torch.cuda.is_available()))"],
            capture_output=True, text=True, timeout=10,
        )
        if r_t.returncode == 0 and r_t.stdout.strip():
            torch_detail = "torch " + r_t.stdout.strip().splitlines()[-1][:80]
    except (OSError, subprocess.SubprocessError):
        pass
    add("pytorch_runtime", True, torch_detail)

    # 9. Agent CLI version drift canary
    for agent_bin, verified in VERIFIED_AGENTS.items():
        exe = shutil.which(agent_bin)
        if exe:
            try:
                r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=5)
                ver_s = (r.stdout or r.stderr).strip().splitlines()[0][:80] if (r.stdout or r.stderr).strip() else "unknown"
            except (OSError, subprocess.SubprocessError):
                ver_s = "unreadable"
            prefix = verified.rstrip(".x")
            m_ver = re.search(r"(\d+\.\d+)", ver_s)
            drifted = bool(m_ver and prefix and m_ver.group(1) != prefix)
            drift_note = f" [DRIFT: newer/different from verified {verified}; run `expctl selftest`]" if drifted else f" (matches verified {verified})"
            add(f"agent_{agent_bin}", True, f"installed={ver_s}{drift_note}")

    # 10. Advisory DB freshness (warn if bundled snapshot_date > 180 days old)
    adv_info: Dict[str, Any] = {"ok": True, "snapshot_date": None, "age_days": None}
    try:
        from .audit_stack import load_advisory_db, parse_iso_date
        db = load_advisory_db()
        snap_s = str(db.get("snapshot_date") or "").strip()
        snap_d = parse_iso_date(snap_s)
        if snap_d is None:
            adv_info = {"ok": False, "snapshot_date": snap_s or None, "age_days": None}
            add("advisory_db_freshness", False, f"invalid snapshot_date {snap_s!r}", "Run `python tools/update_advisories.py`")
        else:
            today_d = datetime.datetime.now(datetime.timezone.utc).date()
            age_days = (today_d - snap_d).days
            fresh = age_days <= 180
            adv_info = {
                "ok": fresh,
                "snapshot_date": snap_s,
                "age_days": age_days,
                "cves": len(db.get("cves") or []),
                "license_rules": len(db.get("license_rules") or []),
            }
            add(
                "advisory_db_freshness",
                fresh,
                f"snapshot_date={snap_s} (age={age_days}d, {adv_info['cves']} CVEs, {adv_info['license_rules']} OSPO rules)"
                + (" [STALE >180d]" if not fresh else ""),
                "Run `python tools/update_advisories.py` or upgrade nn-training-harness to refresh CVEs/licenses",
            )
    except Exception as e:  # noqa: BLE001
        adv_info = {"ok": False, "error": str(e)}
        add("advisory_db_freshness", False, f"advisory DB unavailable: {e}", "Reinstall package with bundled data/advisories_2026_12.json")

    # 11. OSPO / Stack CVE audit state health (if recorded)
    audit_state_info: Dict[str, Any] = {"present": False, "ok": True}
    audit_state_p = root / ".claude" / "state" / "audit-stack.json"
    if audit_state_p.is_file():
        try:
            ast_doc = json.loads(audit_state_p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            ast_doc = None
        if not isinstance(ast_doc, dict):
            audit_state_info = {"present": True, "ok": False, "error": "unreadable"}
            add("audit_stack", False, ".claude/state/audit-stack.json unreadable", "Run `nn audit-stack --tier prod-verified`")
        else:
            _waivers_blk = ast_doc.get("waivers")
            waivers_blk: Dict[str, Any] = _waivers_blk if isinstance(_waivers_blk, dict) else {}
            raw_exp = waivers_blk.get("expired") if isinstance(waivers_blk.get("expired"), list) else ast_doc.get("expired_waivers")
            exp_w = raw_exp if isinstance(raw_exp, list) else []
            _summary_blk = ast_doc.get("summary")
            summary_blk: Dict[str, Any] = _summary_blk if isinstance(_summary_blk, dict) else {}
            raw_blk_cnt = summary_blk.get("blocking_count")
            if raw_blk_cnt is None:
                raw_blk_cnt = ast_doc.get("blocking_count")
            blk_cnt = int(raw_blk_cnt or 0)
            ast_ok = bool(ast_doc.get("ok")) and len(exp_w) == 0
            tier_s = str(ast_doc.get("verification_tier") or "unknown")
            pol_s = str(ast_doc.get("policy") or "unknown")
            audit_state_info = {
                "present": True,
                "ok": ast_ok,
                "policy": pol_s,
                "verification_tier": tier_s,
                "expired_waivers": len(exp_w),
                "blocking_findings": blk_cnt,
            }
            add(
                "audit_stack",
                ast_ok,
                f"ok={ast_ok}, policy={pol_s}, tier={tier_s}, blocking={blk_cnt}, expired_waivers={len(exp_w)}",
                "Remediate CVE/OSPO findings or renew expired waivers and re-run `nn audit-stack --tier prod-verified`",
            )
    else:
        add("audit_stack", True, "not recorded yet (run `nn audit-stack --tier prod-verified`)")

    # 12. Mirror split-brain drift health (if recorded)
    mirror_drift_info: Dict[str, Any] = {"present": False, "ok": True}
    mirror_drift_p = root / ".claude" / "state" / "mirror-drift.json"
    if mirror_drift_p.is_file():
        try:
            md_doc = json.loads(mirror_drift_p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            md_doc = None
        if not isinstance(md_doc, dict):
            mirror_drift_info = {"present": True, "ok": False, "error": "unreadable"}
            add("mirror_drift", False, ".claude/state/mirror-drift.json unreadable", "Run `nn sync --audit-drift`")
        else:
            has_drift = bool(md_doc.get("has_drift")) or (md_doc.get("ok") is False)
            d_cnt = int(md_doc.get("drift_count") or 0)
            mirror_drift_info = {
                "present": True,
                "ok": not has_drift,
                "has_drift": has_drift,
                "drift_count": d_cnt,
                "checked_at": md_doc.get("checked_at"),
            }
            add(
                "mirror_drift",
                not has_drift,
                f"clean (checked {md_doc.get('remote_runs_checked', 0)} remote runs)" if not has_drift
                else f"SPLIT_BRAIN_DRIFT detected ({d_cnt} discrepancy(ies) vs local ledger)",
                "Run `nn sync --audit-drift` to reconcile remote Trackio/MLflow mirror against authoritative local ledger",
            )
    else:
        add("mirror_drift", True, "no mirror drift recorded (run `nn sync --audit-drift` when mirroring)")

    # 13. Allowlisted plugin security registry audit (`nnharness.plugins`)
    plugin_info: Dict[str, Any] = {"ok": True, "allowed_count": 0, "verified_count": 0, "unverified_count": 0}
    try:
        from .plugins import audit_plugins as _audit_plugins

        plugin_info = _audit_plugins(root)
        p_ok = bool(plugin_info.get("ok"))
        add(
            "plugins",
            p_ok,
            (
                f"allowed={plugin_info.get('allowed_count', 0)}, verified={plugin_info.get('verified_count', 0)}, "
                f"unlisted_installed={plugin_info.get('unlisted_installed_count', 0)}"
                if p_ok
                else f"UNVERIFIED plugins ({plugin_info.get('unverified_count', 0)}): "
                     + "; ".join((plugin_info.get("issues") or [])[:3])
            ),
            "Update SHA-256 digests in .claude/nn-training.json['allowed_plugins'] or remove untrusted plugin entries",
        )
    except Exception as e:  # noqa: BLE001
        plugin_info = {"ok": False, "error": str(e)}
        add("plugins", False, f"plugin audit error: {e}", "Inspect allowed_plugins in .claude/nn-training.json")

    # 14. Orphaned Windows ACL recovery check (restores when `fix_acls=True`)
    acl_info = _check_windows_acl_recovery(root, fix_acls=fix_acls)
    if acl_info.get("ok"):
        if acl_info.get("restored_count", 0) > 0:
            acl_detail = f"restored {acl_info['restored_count']} orphaned Windows ACL entry(ies)"
        else:
            acl_detail = "no orphaned Windows NTFS ACL deny rules detected"
    elif acl_info.get("error"):
        acl_detail = str(acl_info["error"])
    else:
        acl_detail = (
            f"orphaned Windows ACL entries detected: {acl_info.get('remaining_count', 0)} remaining "
            f"(restored={acl_info.get('restored_count', 0)})"
        )
    add(
        "windows_acl_recovery",
        bool(acl_info.get("ok")),
        acl_detail,
        "Run `nn doctor --fix-acls` to recover orphaned Windows NTFS ACL deny rules",
    )

    # 15. Watchman Hook Meta-Telemetry summary (`.claude/state/guard.log`)
    guard_tel = _summarize_guard_telemetry(root)
    if not guard_tel.get("present"):
        gt_detail = "no .claude/state/guard.log events yet"
    elif guard_tel.get("error"):
        gt_detail = str(guard_tel["error"])
    else:
        gt_detail = (
            f"events={guard_tel['events']}, p50={guard_tel['p50_ms']}ms, p95={guard_tel['p95_ms']}ms, "
            f"asks={guard_tel['ask_count']}, blocks={guard_tel['block_count']}"
        )
        if guard_tel.get("warnings"):
            gt_detail += " [" + "; ".join(guard_tel["warnings"]) + "]"
    add(
        "guard_telemetry",
        bool(guard_tel.get("ok")),
        gt_detail,
        "Inspect slow guard hook latency (>50ms) or alert-fatigue ask spikes in .claude/state/guard.log",
    )

    # 16. Thin-Mode Pin Verification (`.claude/nnharness_thin_pin.json`)
    thin_pin_info: Dict[str, Any] = {
        "present": False,
        "ok": True,
        "pinned_version": None,
        "installed_version": VERSION,
        "drift": False,
    }
    pin_path = root / ".claude" / "nnharness_thin_pin.json"
    if pin_path.is_file():
        try:
            pin_doc = json.loads(pin_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pin_doc = None
        if not isinstance(pin_doc, dict):
            thin_pin_info = {
                "present": True,
                "ok": False,
                "pinned_version": None,
                "installed_version": VERSION,
                "drift": True,
                "error": "unreadable .claude/nnharness_thin_pin.json",
            }
            add(
                "thin_mode_pin",
                False,
                ".claude/nnharness_thin_pin.json unreadable",
                "Re-run `python install.py --target . --mode thin` to regenerate pin",
            )
        else:
            pinned_ver = str(pin_doc.get("nnharness_version") or pin_doc.get("version") or "").strip()
            pin_ok = bool(pinned_ver and pinned_ver == VERSION)
            thin_pin_info = {
                "present": True,
                "ok": pin_ok,
                "pinned_version": pinned_ver or None,
                "installed_version": VERSION,
                "drift": not pin_ok,
            }
            add(
                "thin_mode_pin",
                pin_ok,
                (
                    f"thin-mode pin matches installed nnharness v{VERSION}"
                    if pin_ok
                    else f"THIN_PIN_DRIFT: pinned={pinned_ver!r} != installed={VERSION!r}"
                ),
                "Upgrade nnharness or re-run `python install.py --target . --mode thin` to reconcile pin",
            )
    else:
        add("thin_mode_pin", True, "standard/vendored install (no .claude/nnharness_thin_pin.json)")

    # 17. Trusted Computing Base (TCB) AST Import Boundary Check (when running inside kit repo)
    tcb_info: Dict[str, Any] = {"checked": False, "ok": True, "detail": "installed target repo (TCB verified at package build time)"}
    if (root / "src" / "nnharness" / "tcb.py").is_file():
        try:
            from .tcb import audit_tcb_boundary

            tcb_res = audit_tcb_boundary(root)
            tcb_ok = bool(tcb_res.get("ok"))
            tcb_info = {
                "checked": True,
                "ok": tcb_ok,
                "tcb_module_count": tcb_res.get("tcb_module_count"),
                "tcb_hook_count": tcb_res.get("tcb_hook_count"),
                "tcb_loc": tcb_res.get("tcb_loc"),
                "violation_count": len(tcb_res.get("violations") or []),
                "manifest_sha256": tcb_res.get("manifest_sha256"),
            }
            add(
                "tcb_boundary",
                tcb_ok,
                f"TCB clean ({tcb_info['tcb_module_count']} modules + {tcb_info['tcb_hook_count']} hooks, {tcb_info['tcb_loc']} LOC)"
                if tcb_ok
                else f"TCB boundary violations: {tcb_info['violation_count']} violation(s)",
                "Run `python tools/check_tcb_boundary.py --json` and remove non-TCB imports from TCB files",
            )
        except Exception as exc:  # noqa: BLE001
            tcb_info = {"checked": True, "ok": False, "error": str(exc)}
            add("tcb_boundary", False, f"TCB audit error: {exc}", "Inspect src/nnharness/tcb.py")
    else:
        add("tcb_boundary", True, tcb_info["detail"])

    acc = detect_accelerators()
    ok_all = all(c["ok"] for c in checks)
    return {
        "ok": ok_all,
        "version": VERSION,
        "protection_level": pinfo["level"],
        "protection_banner": protection_banner(pinfo),
        "accelerators": acc,
        "platform_capabilities": platform_capabilities().get(pinfo["platform"], {}),
        "advisory_db": adv_info,
        "audit_stack": audit_state_info,
        "mirror_drift": mirror_drift_info,
        "plugins": plugin_info,
        "windows_acl_recovery": acl_info,
        "guard_telemetry": guard_tel,
        "thin_mode_pin": thin_pin_info,
        "tcb_boundary": tcb_info,
        "checks": checks,
    }
