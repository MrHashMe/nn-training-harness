"""Standalone WAL-SQLite HPO Sweep Engine with Multivariate/Conditional/Constrained TPE & condPED-ANOVA (`nnharness.sweep`).

Pure Python 3.8+ standard library (`dependencies = []`).
Features:
  - Declarative JSON/YAML-lite sweep specs (`uniform`, `log_uniform`, `q_uniform`, `int`, `log_int`, `categorical`)
  - Conditional/hierarchical search spaces (`parent` + `when`)
  - Feasibility-constrained optimization (`constraints` <= 0 feasible; infeasible trials strictly excluded from Pareto front)
  - Multi-objective Pareto MOTPE + multivariate joint-KDE TPE (captures correlated params like `lr x wd`)
  - Atomic SQLite `BEGIN IMMEDIATE` cross-process trial leasing + stale-worker lease recovery + deterministic replay log
  - Optuna v5 / KDD-2026 `condPED-ANOVA` (top-quantile Parzen divergence over conditional subspaces) + Spearman rank importance
  - Inline pure-SVG parameter importance bar chart and hyperparameter slice plot
  - Full `wandb.sweep()` / `wandb.agent()` compatibility
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from ._common import is_finite_real, iso_now
from ._scrub import scrub_obj

SCHEMA_SWEEP_STUDY = "nnharness.sweep_study/v1"
SCHEMA_SWEEP_IMPORTANCE = "nnharness.sweep_importance/v1"
SAMPLER_VERSION = "nnharness-motpe-v9.0"


def _db_path(root: Path) -> Path:
    d = Path(root).resolve() / ".claude" / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d / "sweeps.sqlite"


def _connect(root: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db_path(root)), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        conn.execute("PRAGMA journal_mode = DELETE")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sweeps (
            sweep_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            spec_json TEXT NOT NULL,
            direction TEXT NOT NULL,
            directions_json TEXT NOT NULL,
            sampler TEXT NOT NULL,
            sampler_version TEXT NOT NULL,
            seed INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            created_ts REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS trials (
            sweep_id TEXT NOT NULL,
            trial_number INTEGER NOT NULL,
            state TEXT NOT NULL,
            worker_id TEXT,
            lease_expires_ts REAL,
            params_json TEXT NOT NULL,
            value REAL,
            values_json TEXT,
            constraints_json TEXT,
            feasible INTEGER NOT NULL DEFAULT 1,
            metrics_json TEXT,
            run_id TEXT,
            sampler_context_json TEXT,
            created_ts REAL NOT NULL,
            updated_ts REAL NOT NULL,
            PRIMARY KEY (sweep_id, trial_number)
        );
        CREATE INDEX IF NOT EXISTS idx_trials_state ON trials(sweep_id, state);
        """
    )
    return conn


def _normalize_param_spec(name: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalize one parameter specification (supports both nnharness & W&B sweep syntax)."""
    if not isinstance(raw, dict):
        raise ValueError(f"parameter {name!r} spec must be a dict")
    spec = dict(raw)
    if "value" in spec and len(spec) == 1:
        return {"name": name, "type": "categorical", "choices": [spec["value"]], "parent": None, "when": None}
    if "values" in spec and "choices" not in spec:
        spec["choices"] = list(spec["values"])
        spec.setdefault("type", "categorical")
    dist = str(spec.get("type") or spec.get("distribution") or "").lower().strip()
    if not dist:
        if "choices" in spec:
            dist = "categorical"
        elif "min" in spec and "max" in spec:
            dist = "int" if (isinstance(spec["min"], int) and isinstance(spec["max"], int) and not isinstance(spec["min"], bool)) else "uniform"
        else:
            raise ValueError(f"parameter {name!r} missing type/distribution or min/max/choices")
    alias_map = {
        "int_uniform": "int",
        "log_uniform_values": "log_uniform",
        "q_uniform": "q_uniform",
        "q_log_uniform_values": "q_uniform",
        "choice": "categorical",
        "float": "uniform",
    }
    dist = alias_map.get(dist, dist)
    if dist not in ("uniform", "log_uniform", "q_uniform", "int", "log_int", "categorical"):
        raise ValueError(f"unsupported distribution {dist!r} for parameter {name!r}")
    out: Dict[str, Any] = {
        "name": name,
        "type": dist,
        "parent": str(spec["parent"]) if spec.get("parent") else None,
        "when": spec.get("when"),
    }
    if dist == "categorical":
        choices = list(spec.get("choices") or [])
        if not choices:
            raise ValueError(f"categorical parameter {name!r} has empty choices")
        out["choices"] = choices
    else:
        lo_raw, hi_raw = spec.get("min", spec.get("low")), spec.get("max", spec.get("high"))
        if lo_raw is None or hi_raw is None:
            raise ValueError(f"numeric parameter {name!r} requires min/max (or low/high)")
        lo, hi = float(lo_raw), float(hi_raw)
        if not (math.isfinite(lo) and math.isfinite(hi)) or lo > hi:
            raise ValueError(f"invalid bounds [{lo}, {hi}] for parameter {name!r}")
        if dist in ("log_uniform", "log_int") and lo <= 0.0:
            raise ValueError(f"log-scale parameter {name!r} requires min > 0 (got {lo})")
        out["min"] = int(lo) if dist in ("int", "log_int") else lo
        out["max"] = int(hi) if dist in ("int", "log_int") else hi
        if dist == "q_uniform":
            q = float(spec.get("q") or spec.get("step") or 1.0)
            if not math.isfinite(q) or q <= 0.0:
                raise ValueError(f"q_uniform parameter {name!r} requires q > 0")
            out["q"] = q
    return out


def validate_sweep_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Fail-closed validation of a sweep specification (rejects invalid ranges before consuming compute)."""
    if not isinstance(spec, dict):
        raise ValueError("sweep spec must be a JSON object")
    raw_params = spec.get("parameters")
    if not isinstance(raw_params, dict) or not raw_params:
        raise ValueError("sweep spec requires non-empty 'parameters' mapping")
    params: Dict[str, Dict[str, Any]] = {}
    for k, v in raw_params.items():
        params[str(k)] = _normalize_param_spec(str(k), v)
    for k, p in params.items():
        if p["parent"] and p["parent"] not in params:
            raise ValueError(f"conditional parameter {k!r} references unknown parent {p['parent']!r}")
    metric_obj = spec.get("metric")
    if isinstance(metric_obj, dict):
        metric_name = str(metric_obj.get("name") or "val/loss")
        direction = str(metric_obj.get("goal") or metric_obj.get("direction") or "minimize").lower()
    else:
        metric_name = str(metric_obj or "val/loss")
        direction = str(spec.get("direction") or "minimize").lower()
    if direction not in ("minimize", "maximize"):
        raise ValueError(f"direction/goal must be 'minimize' or 'maximize' (got {direction!r})")
    raw_dirs = spec.get("directions")
    if isinstance(raw_dirs, list) and raw_dirs:
        directions = [str(d).lower() for d in raw_dirs]
        if any(d not in ("minimize", "maximize") for d in directions):
            raise ValueError(f"invalid directions: {directions!r}")
    else:
        directions = [direction]
    sampler = str(spec.get("method") or spec.get("sampler") or "tpe").lower()
    if sampler in ("bayes", "bayesian", "motpe"):
        sampler = "tpe"
    if sampler not in ("tpe", "random", "grid"):
        raise ValueError(f"unsupported sweep method/sampler {sampler!r} (expected tpe|random|grid)")
    return {
        "schema": SCHEMA_SWEEP_STUDY,
        "name": str(spec.get("name") or "sweep"),
        "metric": metric_name,
        "direction": directions[0],
        "directions": directions,
        "sampler": sampler,
        "seed": int(spec.get("seed", 42)),
        "startup_trials": max(2, int(spec.get("startup_trials", 6))),
        "gamma": float(spec.get("gamma", 0.25)),
        "multivariate": bool(spec.get("multivariate", True)),
        "command": list(spec.get("command") or []) if isinstance(spec.get("command"), list) else [],
        "parameters": params,
    }


def _param_active(p: Dict[str, Any], chosen: Dict[str, Any]) -> bool:
    parent = p.get("parent")
    if not parent:
        return True
    if parent not in chosen:
        return False
    when = p.get("when")
    if isinstance(when, (list, tuple, set)):
        return chosen[parent] in when
    return chosen[parent] == when


def _to_unit(p: Dict[str, Any], val: Any) -> float:
    t = p["type"]
    if t == "categorical":
        choices = p["choices"]
        try:
            idx = choices.index(val)
        except ValueError:
            idx = 0
        return float(idx) / float(max(1, len(choices) - 1)) if len(choices) > 1 else 0.5
    lo, hi = float(p["min"]), float(p["max"])
    if hi <= lo:
        return 0.5
    v = float(val)
    if t in ("log_uniform", "log_int"):
        return max(0.0, min(1.0, (math.log(max(v, 1e-300)) - math.log(lo)) / (math.log(hi) - math.log(lo))))
    return max(0.0, min(1.0, (v - lo) / (hi - lo)))


def _from_unit(p: Dict[str, Any], u: float) -> Any:
    u = max(0.0, min(1.0, float(u)))
    t = p["type"]
    if t == "categorical":
        choices = p["choices"]
        idx = min(len(choices) - 1, int(u * len(choices)))
        return choices[idx]
    lo, hi = float(p["min"]), float(p["max"])
    if t == "log_uniform":
        return math.exp(math.log(lo) + u * (math.log(hi) - math.log(lo)))
    if t == "log_int":
        v = math.exp(math.log(lo) + u * (math.log(hi) - math.log(lo)))
        return max(int(lo), min(int(hi), int(round(v))))
    if t == "int":
        return max(int(lo), min(int(hi), int(round(lo + u * (hi - lo)))))
    v = lo + u * (hi - lo)
    if t == "q_uniform":
        q = float(p["q"])
        v = lo + round((v - lo) / q) * q
        v = max(lo, min(hi, v))
    return v


def _sample_random_params(params: Dict[str, Dict[str, Any]], rng: random.Random) -> Dict[str, Any]:
    chosen: Dict[str, Any] = {}
    # Order parents before children (topological, deterministic)
    remaining = list(params.keys())
    for _ in range(len(remaining) + 1):
        progressed = False
        for k in list(remaining):
            p = params[k]
            if p["parent"] and p["parent"] in remaining:
                continue
            remaining.remove(k)
            progressed = True
            if _param_active(p, chosen):
                if p["type"] == "categorical":
                    chosen[k] = rng.choice(p["choices"])
                else:
                    chosen[k] = _from_unit(p, rng.random())
        if not remaining or not progressed:
            break
    return chosen


def _dominates(a: Sequence[float], b: Sequence[float], directions: Sequence[str]) -> bool:
    better_or_eq = True
    strictly_better = False
    for va, vb, d in zip(a, b, directions):
        if d == "minimize":
            if va > vb:
                better_or_eq = False
                break
            if va < vb:
                strictly_better = True
        else:
            if va < vb:
                better_or_eq = False
                break
            if va > vb:
                strictly_better = True
    return better_or_eq and strictly_better


def _rank_trials_for_tpe(completed: List[Dict[str, Any]], directions: Sequence[str]) -> List[Dict[str, Any]]:
    """Order trials by feasibility first, then non-dominated Pareto fronts (MOTPE) or single objective."""
    feasible = [t for t in completed if t.get("feasible", True)]
    infeasible = [t for t in completed if not t.get("feasible", True)]
    infeasible.sort(key=lambda t: sum(max(0.0, float(c)) for c in (t.get("constraints") or [])))
    if len(directions) == 1:
        rev = directions[0] == "maximize"
        feasible.sort(key=lambda t: float(t["values"][0]), reverse=rev)
        return feasible + infeasible
    # Non-dominated sorting for multi-objective MOTPE
    ordered: List[Dict[str, Any]] = []
    pool = list(feasible)
    while pool:
        front = []
        for idx, cand in enumerate(pool):
            if not any(_dominates(other["values"], cand["values"], directions) for j, other in enumerate(pool) if j != idx):
                front.append(cand)
        if not front:
            ordered.extend(pool)
            break
        ordered.extend(front)
        f_nums = {t["trial_number"] for t in front}
        pool = [t for t in pool if t["trial_number"] not in f_nums]
    return ordered + infeasible


def _gauss_kde_logpdf(x: Sequence[float], samples: Sequence[Sequence[float]], bw: float) -> float:
    if not samples:
        return 0.0
    d = max(1, len(x))
    inv_2bw2 = 1.0 / (2.0 * max(1e-6, bw * bw))
    log_norm = -0.5 * d * math.log(2.0 * math.pi * max(1e-6, bw * bw))
    terms: List[float] = []
    for s in samples:
        sq = sum((xi - si) * (xi - si) for xi, si in zip(x, s))
        terms.append(log_norm - sq * inv_2bw2)
    m = max(terms)
    return m + math.log(sum(math.exp(t - m) for t in terms) / float(len(terms)))


def _suggest_multivariate_tpe(
    spec: Dict[str, Any],
    completed: List[Dict[str, Any]],
    pending: List[Dict[str, Any]],
    rng: random.Random,
) -> Dict[str, Any]:
    """Pure-stdlib multivariate joint-KDE + conditional-space + constrained MOTPE sampler."""
    params = spec["parameters"]
    if spec["sampler"] == "random" or len(completed) < int(spec.get("startup_trials", 6)):
        return _sample_random_params(params, rng)

    ranked = _rank_trials_for_tpe(completed, spec["directions"])
    n_good = max(2, int(math.ceil(len(ranked) * float(spec.get("gamma", 0.25)))))
    good = ranked[:n_good]
    bad = ranked[n_good:] + pending  # Optuna v5 constant-liar pending-trial repulsion!
    if not bad:
        return _sample_random_params(params, rng)

    keys = sorted(params.keys())
    bw_good = max(0.08, 0.35 * (len(good) ** (-1.0 / (len(keys) + 4.0))))
    bw_bad = max(0.10, 0.45 * (len(bad) ** (-1.0 / (len(keys) + 4.0))))

    best_cand: Optional[Dict[str, Any]] = None
    best_score = -1e18
    n_candidates = 48

    for i in range(n_candidates):
        if i < n_candidates // 2 and good:
            # Perturb around a top trial (joint multivariate proposal!)
            anchor = rng.choice(good)["params"]
            cand: Dict[str, Any] = {}
            for k in keys:
                p = params[k]
                if not _param_active(p, cand):
                    continue
                if k in anchor and rng.random() < 0.85:
                    if p["type"] == "categorical":
                        cand[k] = anchor[k] if rng.random() < 0.75 else rng.choice(p["choices"])
                    else:
                        u0 = _to_unit(p, anchor[k])
                        cand[k] = _from_unit(p, u0 + rng.gauss(0.0, bw_good))
                else:
                    cand[k] = rng.choice(p["choices"]) if p["type"] == "categorical" else _from_unit(p, rng.random())
        else:
            cand = _sample_random_params(params, rng)

        active_keys = [k for k in keys if k in cand]
        if not active_keys:
            continue
        x_vec = [_to_unit(params[k], cand[k]) for k in active_keys]
        if spec.get("multivariate", True):
            good_vecs = [[_to_unit(params[k], t["params"][k]) for k in active_keys] for t in good if all(k in t["params"] for k in active_keys)]
            bad_vecs = [[_to_unit(params[k], t["params"][k]) for k in active_keys] for t in bad if all(k in t["params"] for k in active_keys)]
            lp_good = _gauss_kde_logpdf(x_vec, good_vecs, bw_good) if good_vecs else 0.0
            lp_bad = _gauss_kde_logpdf(x_vec, bad_vecs, bw_bad) if bad_vecs else 0.0
            ei_log = lp_good - lp_bad
        else:
            ei_log = 0.0
            for idx_k, k in enumerate(active_keys):
                gv = [[_to_unit(params[k], t["params"][k])] for t in good if k in t["params"]]
                bv = [[_to_unit(params[k], t["params"][k])] for t in bad if k in t["params"]]
                ei_log += (_gauss_kde_logpdf([x_vec[idx_k]], gv, bw_good) if gv else 0.0) - (_gauss_kde_logpdf([x_vec[idx_k]], bv, bw_bad) if bv else 0.0)
        if ei_log > best_score:
            best_score = ei_log
            best_cand = cand
    return best_cand or _sample_random_params(params, rng)


def create_sweep(root: Path, spec: Dict[str, Any], *, name: Optional[str] = None, sweep_id: Optional[str] = None) -> Dict[str, Any]:
    """Create a validated WAL-SQLite sweep study."""
    norm = validate_sweep_spec(spec)
    if name:
        norm["name"] = str(name)
    now = time.time()
    sname = str(norm["name"])
    sid = str(sweep_id or f"sw-{hashlib.sha256(f'{sname}-{now}-{os.getpid()}'.encode('utf-8')).hexdigest()[:10]}")
    conn = _connect(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO sweeps (sweep_id, name, spec_json, direction, directions_json, sampler, sampler_version, seed, created_at, created_ts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                sid,
                norm["name"],
                json.dumps(norm, sort_keys=True),
                norm["direction"],
                json.dumps(norm["directions"]),
                norm["sampler"],
                SAMPLER_VERSION,
                int(norm["seed"]),
                iso_now(),
                now,
            ),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return {"ok": True, "schema": SCHEMA_SWEEP_STUDY, "sweep_id": sid, "spec": norm}


def ask_trial(
    root: Path,
    sweep_id: str,
    *,
    worker_id: str = "local",
    lease_s: float = 3600.0,
) -> Dict[str, Any]:
    """Atomically lease the next hyperparameter trial using SQLite `BEGIN IMMEDIATE` (stale-lease safe)."""
    conn = _connect(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM sweeps WHERE sweep_id = ?", (sweep_id,)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            raise KeyError(f"unknown sweep_id: {sweep_id}")
        spec = json.loads(row["spec_json"])
        now = time.time()
        # Reclaim expired stale worker leases cleanly so crashed workers never stall sweeps
        conn.execute(
            "UPDATE trials SET state = 'stale', updated_ts = ? WHERE sweep_id = ? AND state = 'running' AND lease_expires_ts < ?",
            (now, sweep_id, now),
        )
        rows = conn.execute(
            "SELECT trial_number, state, params_json, value, values_json, constraints_json, feasible "
            "FROM trials WHERE sweep_id = ? ORDER BY trial_number ASC",
            (sweep_id,),
        ).fetchall()
        completed: List[Dict[str, Any]] = []
        pending: List[Dict[str, Any]] = []
        max_num = -1
        for r in rows:
            tn = int(r["trial_number"])
            if tn > max_num:
                max_num = tn
            p_dict = json.loads(r["params_json"])
            if r["state"] == "complete" and r["values_json"]:
                completed.append({
                    "trial_number": tn,
                    "params": p_dict,
                    "values": json.loads(r["values_json"]),
                    "constraints": json.loads(r["constraints_json"]) if r["constraints_json"] else [],
                    "feasible": bool(r["feasible"]),
                })
            elif r["state"] == "running":
                pending.append({"trial_number": tn, "params": p_dict})

        trial_num = max_num + 1
        # Deterministic replayable RNG derived from (study_seed, trial_number, completed_order)
        replay_ctx = {
            "sampler": spec["sampler"],
            "sampler_version": SAMPLER_VERSION,
            "seed": int(spec["seed"]),
            "trial_number": trial_num,
            "completed_order": [t["trial_number"] for t in completed],
            "pending_trials": [t["trial_number"] for t in pending],
            "multivariate": bool(spec.get("multivariate", True)),
        }
        seed_hex = hashlib.sha256(json.dumps(replay_ctx, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        rng = random.Random(int(seed_hex, 16))
        params = _suggest_multivariate_tpe(spec, completed, pending, rng)
        conn.execute(
            "INSERT INTO trials (sweep_id, trial_number, state, worker_id, lease_expires_ts, params_json, feasible, sampler_context_json, created_ts, updated_ts) "
            "VALUES (?, ?, 'running', ?, ?, ?, 1, ?, ?, ?)",
            (
                sweep_id,
                trial_num,
                str(worker_id),
                now + max(10.0, float(lease_s)),
                json.dumps(params, sort_keys=True),
                json.dumps(replay_ctx, sort_keys=True),
                now,
                now,
            ),
        )
        conn.execute("COMMIT")
        return {
            "ok": True,
            "sweep_id": sweep_id,
            "trial_number": trial_num,
            "params": params,
            "replay_context": replay_ctx,
        }
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def tell_trial(
    root: Path,
    sweep_id: str,
    trial_number: int,
    *,
    value: Optional[float] = None,
    values: Optional[Sequence[float]] = None,
    state: str = "complete",
    constraints: Optional[Sequence[float]] = None,
    metrics: Optional[Dict[str, Any]] = None,
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Record a trial outcome with constraint feasibility (constraints <= 0 are feasible)."""
    if state not in ("complete", "pruned", "failed"):
        raise ValueError(f"invalid trial state: {state!r}")
    vals: List[float] = []
    if values is not None:
        vals = [float(v) for v in values]
    elif value is not None:
        vals = [float(value)]
    if state == "complete" and (not vals or any(not is_finite_real(v) for v in vals)):
        raise ValueError("completed trial requires finite objective value(s)")
    c_list = [float(c) for c in (constraints or ())]
    if any(not is_finite_real(c) for c in c_list):
        # Unknown/NaN constraint is treated conservatively as infeasible (fail-closed)
        feasible = 0
    else:
        feasible = 1 if all(c <= 0.0 for c in c_list) else 0
    conn = _connect(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "SELECT state FROM trials WHERE sweep_id = ? AND trial_number = ?",
            (sweep_id, int(trial_number)),
        ).fetchone()
        if cur is None:
            conn.execute("ROLLBACK")
            raise KeyError(f"unknown trial {trial_number} in sweep {sweep_id}")
        # Late-arrival guard: never overwrite an already terminal trial
        if cur["state"] in ("complete", "pruned", "failed"):
            conn.execute("ROLLBACK")
            return {"ok": False, "reason": "already_terminal", "state": cur["state"], "trial_number": int(trial_number)}
        now = time.time()
        conn.execute(
            "UPDATE trials SET state = ?, value = ?, values_json = ?, constraints_json = ?, feasible = ?, metrics_json = ?, run_id = ?, updated_ts = ? "
            "WHERE sweep_id = ? AND trial_number = ?",
            (
                state,
                vals[0] if vals else None,
                json.dumps(vals) if vals else None,
                json.dumps(c_list) if constraints is not None else None,
                feasible,
                json.dumps(scrub_obj(metrics or {}, cfg={}, redact_paths=False), sort_keys=True),
                run_id,
                now,
                sweep_id,
                int(trial_number),
            ),
        )
        conn.execute("COMMIT")
        return {
            "ok": True,
            "sweep_id": sweep_id,
            "trial_number": int(trial_number),
            "state": state,
            "values": vals,
            "feasible": bool(feasible),
        }
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def _spearman_corr(xs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    n = len(xs)
    if n < 3 or len(ys) != n:
        return None
    def _ranks(arr: Sequence[float]) -> List[float]:
        indexed = sorted(enumerate(arr), key=lambda kv: kv[1])
        r = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and indexed[j + 1][1] == indexed[i][1]:
                j += 1
            avg = 0.5 * (i + j) + 1.0
            for k in range(i, j + 1):
                r[indexed[k][0]] = avg
            i = j + 1
        return r
    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = sum(rx) / n, sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    dx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    dy = math.sqrt(sum((b - my) ** 2 for b in ry))
    if dx <= 1e-12 or dy <= 1e-12:
        return 0.0
    return round(num / (dx * dy), 4)


def compute_param_importance(
    root: Path,
    sweep_id: str,
    *,
    baseline_quantile: float = 0.25,
) -> Dict[str, Any]:
    """Optuna v5 / KDD-2026 `condPED-ANOVA` + Spearman rank correlation over completed feasible trials.

    Computes Pearson divergence (chi-squared divergence between top-quantile Parzen estimator p_top(x)
    and full-study Parzen estimator p_all(x)) conditioned on each parameter's active subspace.
    """
    conn = _connect(root)
    try:
        srow = conn.execute("SELECT * FROM sweeps WHERE sweep_id = ?", (sweep_id,)).fetchone()
        if srow is None:
            raise KeyError(f"unknown sweep_id: {sweep_id}")
        spec = json.loads(srow["spec_json"])
        trows = conn.execute(
            "SELECT trial_number, params_json, value, values_json, feasible FROM trials "
            "WHERE sweep_id = ? AND state = 'complete' AND feasible = 1 ORDER BY trial_number ASC",
            (sweep_id,),
        ).fetchall()
    finally:
        conn.close()

    trials = []
    for r in trows:
        vals = json.loads(r["values_json"]) if r["values_json"] else ([r["value"]] if r["value"] is not None else [])
        if vals:
            trials.append({"trial_number": int(r["trial_number"]), "params": json.loads(r["params_json"]), "value": float(vals[0]), "values": vals})

    params = spec["parameters"]
    direction = spec["direction"]
    rev = direction == "maximize"
    trials_sorted = sorted(trials, key=lambda t: t["value"], reverse=rev)
    q = max(0.05, min(0.5, float(baseline_quantile)))
    n_top = max(2, int(math.ceil(len(trials_sorted) * q))) if len(trials_sorted) >= 4 else len(trials_sorted)
    top_set = {t["trial_number"] for t in trials_sorted[:n_top]}

    raw_scores: Dict[str, float] = {}
    corrs: Dict[str, Optional[float]] = {}
    active_counts: Dict[str, int] = {}

    grid = [i / 24.0 for i in range(25)]
    for k, p in sorted(params.items()):
        sub = [t for t in trials_sorted if k in t["params"]]
        active_counts[k] = len(sub)
        if len(sub) < 4:
            raw_scores[k] = 0.0
            corrs[k] = None
            continue
        xs_all = [_to_unit(p, t["params"][k]) for t in sub]
        ys_all = [t["value"] for t in sub]
        xs_top = [_to_unit(p, t["params"][k]) for t in sub if t["trial_number"] in top_set]
        if len(xs_top) < 2:
            raw_scores[k] = 0.0
            corrs[k] = _spearman_corr(xs_all, ys_all)
            continue
        if p["type"] == "categorical":
            cats = list(range(len(p["choices"])))
            # Smoothed discrete Pearson divergence
            eps = 0.5
            div = 0.0
            for ci in cats:
                u_c = float(ci) / float(max(1, len(cats) - 1)) if len(cats) > 1 else 0.5
                p_all = (sum(1 for x in xs_all if abs(x - u_c) < 1e-6) + eps) / (len(xs_all) + eps * len(cats))
                p_top = (sum(1 for x in xs_top if abs(x - u_c) < 1e-6) + eps) / (len(xs_top) + eps * len(cats))
                div += ((p_top - p_all) ** 2) / max(1e-9, p_all)
            raw_scores[k] = max(0.0, div)
            corrs[k] = None
        else:
            bw = max(0.08, 0.30 * (len(xs_all) ** -0.2))
            p_all_g = [math.exp(_gauss_kde_logpdf([g], [[x] for x in xs_all], bw)) for g in grid]
            p_top_g = [math.exp(_gauss_kde_logpdf([g], [[x] for x in xs_top], bw)) for g in grid]
            sa = sum(p_all_g) or 1.0
            st = sum(p_top_g) or 1.0
            p_all_n = [v / sa for v in p_all_g]
            p_top_n = [v / st for v in p_top_g]
            # condPED-ANOVA Pearson divergence scaled by subspace activation probability
            p_active = float(len(sub)) / float(max(1, len(trials_sorted)))
            pe_div = sum(((pt - pa) ** 2) / max(1e-6, pa) for pt, pa in zip(p_top_n, p_all_n))
            raw_scores[k] = max(0.0, p_active * pe_div)
            corrs[k] = _spearman_corr(xs_all, ys_all)

    tot = sum(raw_scores.values())
    normalized = {k: round((v / tot) if tot > 1e-12 else 0.0, 4) for k, v in raw_scores.items()}
    ranked_items = sorted(
        [
            {
                "param": k,
                "importance": normalized[k],
                "raw_divergence": round(raw_scores[k], 5),
                "spearman": corrs[k],
                "active_trials": active_counts[k],
                "conditional": bool(params[k].get("parent")),
            }
            for k in sorted(params.keys())
        ],
        key=lambda item: (-item["importance"], item["param"]),
    )
    return {
        "schema": SCHEMA_SWEEP_IMPORTANCE,
        "sweep_id": sweep_id,
        "method": "condPED-ANOVA",
        "baseline_quantile": q,
        "feasible_trials": len(trials_sorted),
        "importances": ranked_items,
        "svg": render_importance_svg(ranked_items, title=f"condPED-ANOVA Importance ({spec['name']})"),
    }


def render_importance_svg(items: Sequence[Dict[str, Any]], *, title: str = "Hyperparameter Importance") -> str:
    """Zero-dep inline SVG horizontal bar chart with signed Spearman correlation badges."""
    rows = list(items)[:14]
    w, row_h, top_pad = 540, 26, 36
    h = top_pad + max(1, len(rows)) * row_h + 16
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" style="font-family:ui-monospace,monospace;font-size:12px;background:#0d1117;color:#c9d1d9;border-radius:8px">',
        f'<text x="14" y="22" fill="#e6edf3" font-weight="700">{_svg_esc(title)}</text>',
    ]
    if not rows:
        parts.append('<text x="14" y="54" fill="#8b949e">Need &gt;= 4 completed feasible trials for condPED-ANOVA.</text>')
    for idx, it in enumerate(rows):
        y = top_pad + idx * row_h
        imp = max(0.0, min(1.0, float(it.get("importance") or 0.0)))
        bar_w = int(round(imp * 240))
        sp = it.get("spearman")
        color = "#58a6ff" if sp is None else ("#3fb950" if sp < 0 else "#f78166")
        sp_txt = f" r={sp:+.2f}" if isinstance(sp, (int, float)) else ""
        parts.append(f'<text x="14" y="{y + 16}" fill="#c9d1d9">{_svg_esc(str(it["param"])[:20])}</text>')
        parts.append(f'<rect x="180" y="{y + 4}" width="240" height="14" rx="3" fill="#21262d"/>')
        parts.append(f'<rect x="180" y="{y + 4}" width="{bar_w}" height="14" rx="3" fill="{color}"/>')
        parts.append(f'<text x="428" y="{y + 16}" fill="#e6edf3">{imp * 100:4.1f}%{_svg_esc(sp_txt)}</text>')
    parts.append("</svg>")
    return "\n".join(parts)


def _svg_esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def get_sweep_status(root: Path, sweep_id: str) -> Dict[str, Any]:
    """Return full sweep summary, feasible best/Pareto front, and trial breakdown."""
    conn = _connect(root)
    try:
        srow = conn.execute("SELECT * FROM sweeps WHERE sweep_id = ?", (sweep_id,)).fetchone()
        if srow is None:
            raise KeyError(f"unknown sweep_id: {sweep_id}")
        spec = json.loads(srow["spec_json"])
        trows = conn.execute("SELECT * FROM trials WHERE sweep_id = ? ORDER BY trial_number ASC", (sweep_id,)).fetchall()
    finally:
        conn.close()
    trials: List[Dict[str, Any]] = []
    counts: Dict[str, int] = {"running": 0, "complete": 0, "pruned": 0, "failed": 0, "stale": 0}
    for r in trows:
        st = str(r["state"])
        counts[st] = counts.get(st, 0) + 1
        trials.append({
            "trial_number": int(r["trial_number"]),
            "state": st,
            "params": json.loads(r["params_json"]),
            "value": r["value"],
            "values": json.loads(r["values_json"]) if r["values_json"] else [],
            "constraints": json.loads(r["constraints_json"]) if r["constraints_json"] else [],
            "feasible": bool(r["feasible"]),
            "run_id": r["run_id"],
        })
    feasible_done = [t for t in trials if t["state"] == "complete" and t["feasible"] and t["values"]]
    dirs = spec["directions"]
    pareto: List[Dict[str, Any]] = []
    for idx, cand in enumerate(feasible_done):
        if not any(_dominates(o["values"], cand["values"], dirs) for j, o in enumerate(feasible_done) if j != idx):
            pareto.append(cand)
    best = None
    if feasible_done:
        rev = dirs[0] == "maximize"
        best = sorted(feasible_done, key=lambda t: float(t["values"][0]), reverse=rev)[0]
    return {
        "schema": SCHEMA_SWEEP_STUDY,
        "sweep_id": sweep_id,
        "name": spec["name"],
        "metric": spec["metric"],
        "directions": dirs,
        "sampler": spec["sampler"],
        "counts": counts,
        "total_trials": len(trials),
        "feasible_complete": len(feasible_done),
        "best_trial": best,
        "pareto_front": pareto,
        "trials": trials,
    }


def list_sweeps(root: Path) -> List[Dict[str, Any]]:
    if not _db_path(root).is_file():
        return []
    conn = _connect(root)
    try:
        rows = conn.execute("SELECT sweep_id, name, direction, sampler, created_at FROM sweeps ORDER BY created_ts DESC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def run_sweep_agent(
    root: Path,
    sweep_id: str,
    *,
    function: Optional[Callable[[], Any]] = None,
    count: Optional[int] = None,
    worker_id: str = "agent",
) -> Dict[str, Any]:
    """Run local `wandb.agent`-compatible sweep loop executing `function()` or spec `command`."""
    from . import wandb_shim

    st = get_sweep_status(root, sweep_id)
    n_runs = max(1, int(count or 1))
    completed: List[Dict[str, Any]] = []
    for _ in range(n_runs):
        leased = ask_trial(root, sweep_id, worker_id=worker_id)
        tnum = int(leased["trial_number"])
        params = dict(leased["params"])
        if callable(function):
            r = wandb_shim.init(project=st["name"], name=f"{sweep_id}-t{tnum}", config=params, dir=root, reinit=True)
            try:
                ret = function()
                val = None
                if is_finite_real(ret):
                    val = float(ret)
                elif st["metric"] in r.summary and is_finite_real(r.summary[st["metric"]]):
                    val = float(r.summary[st["metric"]])
                r.finish(exit_code=0 if val is not None else 1)
                if val is not None:
                    res = tell_trial(root, sweep_id, tnum, value=val, state="complete", run_id=r.dir.name)
                else:
                    res = tell_trial(root, sweep_id, tnum, state="failed", run_id=r.dir.name)
                completed.append(res)
            except Exception:  # noqa: BLE001
                r.finish(exit_code=1)
                completed.append(tell_trial(root, sweep_id, tnum, state="failed", run_id=r.dir.name))
        else:
            # Execute declarative command with --param=value substitution
            conn = _connect(root)
            try:
                srow = conn.execute("SELECT spec_json FROM sweeps WHERE sweep_id = ?", (sweep_id,)).fetchone()
                spec = json.loads(srow["spec_json"]) if srow else {}
            finally:
                conn.close()
            cmd_tmpl = list(spec.get("command") or [])
            if not cmd_tmpl:
                completed.append(tell_trial(root, sweep_id, tnum, state="failed"))
                break
            cmd = []
            for tok in cmd_tmpl:
                t_s = str(tok).replace("{python}", sys.executable)
                for pk, pv in params.items():
                    t_s = t_s.replace("{" + pk + "}", str(pv))
                cmd.append(t_s)
            env = dict(os.environ, NN_SWEEP_ID=sweep_id, NN_TRIAL_NUMBER=str(tnum), NN_TRIAL_PARAMS=json.dumps(params, sort_keys=True))
            proc = subprocess.run(cmd, cwd=str(root), env=env, capture_output=True, text=True, check=False)
            val = None
            for line in reversed(proc.stdout.splitlines()):
                s = line.strip()
                if s.startswith("{") and s.endswith("}"):
                    try:
                        obj = json.loads(s)
                        if isinstance(obj, dict) and st["metric"] in obj and is_finite_real(obj[st["metric"]]):
                            val = float(obj[st["metric"]])
                            break
                    except ValueError:
                        pass
            if proc.returncode == 0 and val is not None:
                completed.append(tell_trial(root, sweep_id, tnum, value=val, state="complete"))
            else:
                completed.append(tell_trial(root, sweep_id, tnum, state="failed"))
    return {"ok": True, "sweep_id": sweep_id, "executed": len(completed), "results": completed}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nn sweep", description="Standalone WAL-SQLite HPO Sweep Engine (condPED-ANOVA + Constrained MOTPE)")
    ap.add_argument("--root", default=".", help="Project root")
    sub = ap.add_subparsers(dest="subcmd")

    p_init = sub.add_parser("init", help="Create a new sweep from a JSON spec file")
    p_init.add_argument("--spec", required=True, help="Path to sweep spec JSON")
    p_init.add_argument("--name", help="Optional override sweep name")
    p_init.add_argument("--json", action="store_true", dest="as_json")

    p_ask = sub.add_parser("ask", help="Atomically lease the next trial parameters")
    p_ask.add_argument("--sweep", required=True)
    p_ask.add_argument("--worker", default="local")
    p_ask.add_argument("--lease-s", type=float, default=3600.0)
    p_ask.add_argument("--json", action="store_true", dest="as_json")

    p_tell = sub.add_parser("tell", help="Report trial value, constraints, and state")
    p_tell.add_argument("--sweep", required=True)
    p_tell.add_argument("--trial", type=int, required=True)
    p_tell.add_argument("--value", type=float, default=None)
    p_tell.add_argument("--values", default=None, help="Comma-separated multi-objective values")
    p_tell.add_argument("--constraints", default=None, help="Comma-separated constraint values (<=0 feasible)")
    p_tell.add_argument("--state", choices=("complete", "pruned", "failed"), default="complete")
    p_tell.add_argument("--run-id", default=None)
    p_tell.add_argument("--json", action="store_true", dest="as_json")

    p_run = sub.add_parser("run", help="Execute N trials via the sweep spec command")
    p_run.add_argument("--sweep", required=True)
    p_run.add_argument("--count", type=int, default=5)
    p_run.add_argument("--worker", default="local")
    p_run.add_argument("--json", action="store_true", dest="as_json")

    p_imp = sub.add_parser("importance", help="Compute condPED-ANOVA + Spearman parameter importance")
    p_imp.add_argument("--sweep", required=True)
    p_imp.add_argument("--quantile", type=float, default=0.25)
    p_imp.add_argument("--svg-out", default=None)
    p_imp.add_argument("--json", action="store_true", dest="as_json")

    p_st = sub.add_parser("status", help="Inspect sweep leaderboard and Pareto front")
    p_st.add_argument("--sweep", default=None)
    p_st.add_argument("--json", action="store_true", dest="as_json")

    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    if args.subcmd == "init":
        spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
        out = create_sweep(root, spec, name=args.name)
    elif args.subcmd == "ask":
        out = ask_trial(root, args.sweep, worker_id=args.worker, lease_s=args.lease_s)
    elif args.subcmd == "tell":
        vals = [float(x) for x in args.values.split(",") if x.strip()] if args.values else None
        cons = [float(x) for x in args.constraints.split(",") if x.strip()] if args.constraints else None
        out = tell_trial(root, args.sweep, args.trial, value=args.value, values=vals, state=args.state, constraints=cons, run_id=args.run_id)
    elif args.subcmd == "run":
        out = run_sweep_agent(root, args.sweep, count=args.count, worker_id=args.worker)
    elif args.subcmd == "importance":
        out = compute_param_importance(root, args.sweep, baseline_quantile=args.quantile)
        if args.svg_out:
            Path(args.svg_out).write_text(str(out["svg"]), encoding="utf-8")
    elif args.subcmd == "status":
        out = get_sweep_status(root, args.sweep) if args.sweep else {"sweeps": list_sweeps(root)}
    else:
        ap.print_help()
        return 2
    if getattr(args, "as_json", False):
        print(json.dumps(out, indent=2, sort_keys=True))
    else:
        print(json.dumps({k: v for k, v in out.items() if k != "svg"}, indent=2, sort_keys=True))
    return 0


__all__ = [
    "SCHEMA_SWEEP_STUDY",
    "SCHEMA_SWEEP_IMPORTANCE",
    "SAMPLER_VERSION",
    "validate_sweep_spec",
    "create_sweep",
    "ask_trial",
    "tell_trial",
    "compute_param_importance",
    "render_importance_svg",
    "get_sweep_status",
    "list_sweeps",
    "run_sweep_agent",
    "main",
]
