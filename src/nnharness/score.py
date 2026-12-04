"""Independent frozen-evaluator scoring (`expctl score RUN`) with Harbor-style artifact handoff
and hard constraint gates (FLoRa + Auto-Research Arena feasibility checks).

The trainer's own `result.json` can never overwrite or fabricate an independent `score.json`:
`score_run()` launches the configured frozen evaluator in a fresh isolated subprocess (or
opt-in air-gapped container), hashes the checkpoint artifact and evaluator, parses the
independent score, checks hard resource/lossless constraints, and anchors the receipt in
`.claude/state/integrity.jsonl`.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .integrity import append_integrity_event, read_tamper, sha256_file
from .version import VERSION

SCHEMA_SCORE = "expctl.score/v1"

SECRET_ENV_RE = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH|CREDENTIAL|COOKIE|PRIVATE)", re.I,
)


def _iso(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() if ts is None else ts))


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _hash_path(p: Path) -> Optional[str]:
    """SHA-256 of a checkpoint file or deterministic directory tree."""
    if p.is_file():
        return sha256_file(p)
    if p.is_dir():
        h = hashlib.sha256()
        for f in sorted(x for x in p.rglob("*") if x.is_file()):
            rel = f.relative_to(p).as_posix()
            h.update(f"{rel}\0{sha256_file(f)}\n".encode("utf-8"))
        return h.hexdigest()
    return None


def _resolve_checkpoint(root: Path, run_dir: Path, res: Dict[str, Any], hb: Dict[str, Any]) -> Optional[Path]:
    src = res or hb or {}
    cands: List[str] = []
    for k in ("best", "last_ckpt"):
        sub = src.get(k)
        if isinstance(sub, dict):
            for ck in ("ckpt", "path"):
                if sub.get(ck):
                    cands.append(str(sub[ck]))
    for raw in cands:
        p = Path(raw)
        if p.is_absolute() and p.exists():
            return p
        for base in (run_dir, root):
            if (base / p).exists():
                return (base / p).resolve()
    # Fallback well-known artifact names inside run_dir
    for fallback in ("model.ts", "adapter", "ckpt/best.pt", "best.pt", "checkpoint.pt", "artifact.json"):
        if (run_dir / fallback).exists():
            return (run_dir / fallback).resolve()
    return None


def _parse_evaluator_output(stdout: str, metric_name: Optional[str] = None) -> Tuple[Optional[float], Dict[str, Any]]:
    """Parse independent evaluator stdout: JSON object, `METRIC k=v`, or bare float line."""
    text = (stdout or "").strip()
    if not text:
        return None, {}
    # 1. Try last JSON object line or whole JSON payload
    for chunk in [text] + list(reversed(text.splitlines())):
        chunk = chunk.strip()
        if chunk.startswith("{") and chunk.endswith("}"):
            try:
                obj = json.loads(chunk)
                if isinstance(obj, dict):
                    val = None
                    if metric_name and isinstance(obj.get(metric_name), (int, float)):
                        val = float(obj[metric_name])
                    elif isinstance(obj.get("score"), (int, float)):
                        val = float(obj["score"])
                    elif isinstance(obj.get("value"), (int, float)):
                        val = float(obj["value"])
                    elif isinstance(obj.get("metrics"), dict) and metric_name and isinstance(obj["metrics"].get(metric_name), (int, float)):
                        val = float(obj["metrics"][metric_name])
                    if val is not None:
                        return val, obj
            except ValueError:
                pass
    # 2. METRIC key=val pattern (pi-autoresearch / autoresearch compatible)
    for line in reversed(text.splitlines()):
        m = re.search(r"METRIC\s+([\w./-]+)\s*=\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)", line)
        if m:
            return float(m.group(2)), {"metric_key": m.group(1)}
        m2 = re.search(r"(?:val_bpb|score|loss|acc|exact)\s*[:=]\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)", line, re.I)
        if m2:
            return float(m2.group(1)), {}
    # 3. Bare float on last line (matches charlm/finetune evaluate.py)
    last = text.splitlines()[-1].strip()
    try:
        return float(last), {}
    except ValueError:
        return None, {}


def check_constraints(constraints_cfg: Dict[str, Any], measured: Dict[str, Any]) -> Tuple[bool, List[Dict[str, Any]]]:
    """Evaluate hard feasibility gates (VRAM, latency, params, lossless parity, fidelity)."""
    if not constraints_cfg:
        return True, []
    verdicts: List[Dict[str, Any]] = []
    all_ok = True
    rules = (
        ("max_vram_gb", "vram_gb", "<="),
        ("max_latency_ms", "latency_ms", "<="),
        ("max_params", "params", "<="),
        ("max_wall_s", "wall_s", "<="),
        ("lossless_max_diff", "max_abs_diff", "<="),
        ("min_fidelity", "fidelity", ">="),
        ("min_quality", "score", ">="),
        ("max_quality", "score", "<="),
    )
    for limit_key, meas_key, op in rules:
        if limit_key not in constraints_cfg or constraints_cfg[limit_key] is None:
            continue
        limit = float(constraints_cfg[limit_key])
        actual = measured.get(meas_key)
        if actual is None:
            ok = False
            detail = f"required constraint metric {meas_key!r} missing"
        else:
            val = float(actual)
            ok = (val <= limit) if op == "<=" else (val >= limit)
            detail = f"{meas_key}={val:g} {op} {limit:g}"
        verdicts.append({"constraint": limit_key, "ok": ok, "detail": detail})
        if not ok:
            all_ok = False
    return all_ok, verdicts


def _sanitize_env(extra: Dict[str, str]) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not SECRET_ENV_RE.search(k)}
    env.update(extra)
    return env


def _prepare_handoff_dir(ckpt: Optional[Path], run_dir: Path) -> Path:
    """Create a read-scoped Harbor-style artifact handoff directory containing ONLY the artifact."""
    hdir = Path(tempfile.mkdtemp(prefix="nn-handoff-"))
    if ckpt and ckpt.exists():
        dest = hdir / ckpt.name
        if ckpt.is_dir():
            shutil.copytree(ckpt, dest)
        else:
            shutil.copy2(ckpt, dest)
    # Also copy minimal manifest metadata (never trainer's result.json!)
    man = run_dir / "manifest.json"
    if man.is_file():
        shutil.copy2(man, hdir / "manifest.json")
    return hdir


def score_run(
    root: Path,
    cfg: Dict[str, Any],
    run_dir: Path,
    *,
    eval_cmd: Optional[List[str]] = None,
    timeout_s: float = 300.0,
    split: str = "val",
    isolate_handoff: bool = False,
    allow_tampered: bool = False,
    lock_fn=None,
) -> Dict[str, Any]:
    """Independently score RUN with the frozen evaluator and write `runs/<id>/score.json`."""
    root = Path(root).resolve()
    run_dir = Path(run_dir).resolve()
    if not allow_tampered and read_tamper(root) is not None:
        return {
            "ok": False,
            "status": "tampered",
            "error": "Project is marked TAMPERED (a frozen/kit file changed). Inspect changes and run `expctl freeze` first.",
        }

    man = _read_json(run_dir / "manifest.json") or {}
    res = _read_json(run_dir / "result.json") or {}
    hb = _read_json(run_dir / "heartbeat.json") or {}
    metric_cfg = cfg.get("metric") or {}
    metric_name = metric_cfg.get("name")
    direction = metric_cfg.get("direction")

    # Resolve evaluator command: CLI override -> cfg.evaluator.command -> cfg.loop.eval_command
    ev_cfg = cfg.get("evaluator") if isinstance(cfg.get("evaluator"), dict) else {}
    cmd_tpl = eval_cmd or ev_cfg.get("command") or (cfg.get("loop") or {}).get("eval_command")
    if isinstance(cmd_tpl, str):
        cmd_tpl = shlex.split(cmd_tpl)
    if not cmd_tpl:
        return {
            "ok": False,
            "status": "no_evaluator",
            "error": "No frozen evaluator configured. Set `evaluator.command` or `loop.eval_command` in .claude/nn-training.json, or pass `--eval-cmd`.",
        }

    py = cfg.get("python") or sys.executable
    ckpt = _resolve_checkpoint(root, run_dir, res, hb)
    ckpt_sha = _hash_path(ckpt) if ckpt else None
    require_ckpt = bool(ev_cfg.get("require_checkpoint", False))
    if require_ckpt and ckpt is None:
        rec = {
            "schema": SCHEMA_SCORE,
            "ok": False,
            "status": "missing_artifact",
            "run_id": man.get("run_id") or run_dir.name,
            "metric": metric_name,
            "direction": direction,
            "split": split,
            "scored_at": _iso(),
            "scored_ts": round(time.time(), 3),
            "error": "Required checkpoint artifact not found in run directory.",
        }
        (run_dir / "score.json").write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")
        return rec

    handoff_dir: Optional[Path] = None
    try:
        if isolate_handoff:
            handoff_dir = _prepare_handoff_dir(ckpt, run_dir)
        target_dir = handoff_dir if handoff_dir else run_dir
        ckpt_arg = str((handoff_dir / ckpt.name) if (handoff_dir and ckpt) else (ckpt or ""))
        cmd = [
            str(tok)
            .replace("{python}", py)
            .replace("{run_dir}", str(target_dir))
            .replace("{artifact_dir}", str(target_dir))
            .replace("{ckpt}", ckpt_arg)
            .replace("{split}", split)
            for tok in cmd_tpl
        ]
        env = _sanitize_env({
            "EXP_RUN_DIR": str(target_dir),
            "EXP_ARTIFACT_DIR": str(target_dir),
            "EXP_CKPT": ckpt_arg,
            "EXP_SCORE_MODE": "independent",
            "EXP_SPLIT": split,
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "HF_DATASETS_OFFLINE": "1",
        })
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd, cwd=str(root), env=env, capture_output=True, text=True, timeout=float(timeout_s),
            )
            elapsed = round(time.monotonic() - t0, 3)
            timed_out = False
        except subprocess.TimeoutExpired:
            elapsed = round(time.monotonic() - t0, 3)
            proc = None
            timed_out = True
    finally:
        if handoff_dir is not None:
            shutil.rmtree(handoff_dir, ignore_errors=True)

    # Extract trainer's self-reported metric for discrepancy check
    trainer_val = None
    if isinstance(res.get("best"), dict) and isinstance(res["best"].get("value"), (int, float)):
        trainer_val = float(res["best"]["value"])
    elif isinstance(res.get("metrics"), dict) and metric_name and isinstance(res["metrics"].get(metric_name), (int, float)):
        trainer_val = float(res["metrics"][metric_name])

    # Frozen evaluator file hash (if command references a local script)
    eval_script_sha = None
    for tok in cmd[1:]:
        cand = root / tok
        if cand.is_file():
            eval_script_sha = sha256_file(cand)
            break

    status = "ok"
    err = None
    score_val: Optional[float] = None
    extra_metrics: Dict[str, Any] = {}
    if timed_out:
        status = "timeout"
        err = f"Independent evaluator timed out after {timeout_s:g}s"
    elif proc is not None and proc.returncode != 0:
        status = "error"
        err = f"Evaluator exited with code {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:300]}"
    elif proc is not None:
        score_val, extra_metrics = _parse_evaluator_output(proc.stdout, metric_name)
        if score_val is None:
            status = "error"
            err = f"Could not parse numeric score from evaluator output: {proc.stdout.strip()[:200]!r}"

    # Hard constraints gate (merge evaluator-reported + RunLog-recorded constraints)
    measured_constraints: Dict[str, Any] = {}
    if isinstance(res.get("constraints"), dict):
        measured_constraints.update(res["constraints"])
    if isinstance(extra_metrics.get("constraints"), dict):
        measured_constraints.update(extra_metrics["constraints"])
    for k in ("vram_gb", "latency_ms", "params", "wall_s", "max_abs_diff", "fidelity"):
        if k in extra_metrics and k not in measured_constraints:
            measured_constraints[k] = extra_metrics[k]
    if score_val is not None:
        measured_constraints["score"] = score_val

    constraints_ok, constraint_verdicts = check_constraints(cfg.get("constraints") or {}, measured_constraints)
    if status == "ok" and not constraints_ok:
        status = "constraint_failed"

    discrepancy = None
    if score_val is not None and trainer_val is not None:
        discrepancy = round(score_val - trainer_val, 8)

    score_rec: Dict[str, Any] = {
        "schema": SCHEMA_SCORE,
        "ok": status == "ok",
        "status": status,
        "harness_version": VERSION,
        "run_id": man.get("run_id") or run_dir.name,
        "metric": metric_name,
        "direction": direction,
        "split": split,
        "source": "evaluator",
        "value": score_val,
        "trainer_reported_value": trainer_val,
        "discrepancy": discrepancy,
        "checkpoint": str(ckpt) if ckpt else None,
        "checkpoint_sha256": ckpt_sha,
        "evaluator_cmd": cmd,
        "evaluator_sha256": eval_script_sha,
        "isolated_handoff": bool(isolate_handoff),
        "frozen_hash": man.get("frozen_hash"),
        "source_hash": ((man.get("snapshot") or {}).get("source_hash") or man.get("source_hash")),
        "budget_unit": (cfg.get("budget") or {}).get("unit") or "wall_s",
        "hardware": {"platform": platform.platform(), "machine": platform.machine()},
        "elapsed_s": elapsed,
        "constraints_ok": constraints_ok,
        "constraints": constraint_verdicts,
        "extra": extra_metrics or None,
        "error": err,
        "scored_at": _iso(),
        "scored_ts": round(time.time(), 3),
    }

    score_path = run_dir / "score.json"
    tmp = score_path.with_name(f".score.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(score_rec, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, score_path)

    append_integrity_event(
        root,
        "score",
        {
            "run_id": score_rec["run_id"],
            "status": status,
            "metric": metric_name,
            "value": score_val,
            "trainer_reported_value": trainer_val,
            "checkpoint_sha256": ckpt_sha,
            "score_file": score_path.relative_to(root).as_posix(),
            "score_sha256": sha256_file(score_path),
            "constraints_ok": constraints_ok,
        },
        lock_fn=lock_fn,
    )
    return score_rec
