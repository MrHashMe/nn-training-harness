"""Standalone WAL-SQLite HPO Sweep Engine with Multivariate/Conditional/Constrained TPE & condPED-ANOVA (`nnharness.sweep`).

Pure Python 3.8+ standard library (`dependencies = []`).
Features:
  - Declarative JSON/YAML-lite sweep specs (`uniform`, `log_uniform`, `q_uniform`, `q_log_uniform`, `int`, `log_int`, `categorical`)
  - Conditional/hierarchical search spaces (`parent` + `when`) with topological sampling & cycle detection
  - Deterministic conditional Cartesian `grid` sampler, `random`, and constrained multivariate MOTPE
  - Feasibility-constrained optimization (`constraints` <= 0 feasible; infeasible trials strictly excluded from `good` & Pareto front)
  - Multi-objective Pareto MOTPE with NSGA-II crowding-distance tie-breaking, Aitchison-Aitken categorical KDE,
    per-dimension empirical bandwidth scaling, and uniform prior mixture (preventing corner EI divergence)
  - HPC-safe SQLite journaling (`mirrors.check_sqlite_wal_safety`), strict read-only URI mode (`?mode=ro`),
    atomic `BEGIN IMMEDIATE` trial leasing, periodic lease heartbeat (`renew_lease`), and stale-worker recovery
  - Optuna v5 / KDD-2026 `condPED-ANOVA` (per-subspace top-quantile Parzen divergence scaled by `p_active`) + Spearman rank importance
  - Inline pure-SVG parameter importance bar chart (goal-aware Spearman colors)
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
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ._common import is_finite_real, iso_now, load_config
from .compliance import scrub_pii_and_secrets_obj

SCHEMA_SWEEP_STUDY = "nnharness.sweep_study/v1"
SCHEMA_SWEEP_IMPORTANCE = "nnharness.sweep_importance/v1"
SAMPLER_VERSION = "nnharness-motpe-v9.1"

_MAX_GRID_CONFIGS = 10000
_MAX_LOG_READ_BYTES = 262144  # 256 KiB tail read cap for trial subprocess logs
_INFEASIBLE_SENTINEL = 1e9


def _db_path(root: Path, *, create_dir: bool = True) -> Path:
    d = Path(root).resolve() / ".claude" / "state"
    if create_dir:
        d.mkdir(parents=True, exist_ok=True)
    return d / "sweeps.sqlite"


def _connect(root: Path, *, read_only: bool = False) -> sqlite3.Connection:
    if read_only:
        db_p = _db_path(root, create_dir=False)
        uri = db_p.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    from . import mirrors

    db_p = _db_path(root, create_dir=True)
    wal_info = mirrors.check_sqlite_wal_safety(db_p)
    recommended = str(wal_info.get("recommended_journal_mode") or "WAL").upper()

    conn = sqlite3.connect(str(db_p), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    if recommended == "DELETE":
        try:
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.execute("PRAGMA synchronous = FULL")
        except sqlite3.OperationalError:
            pass
    else:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.OperationalError:
            try:
                conn.execute("PRAGMA journal_mode = DELETE")
                conn.execute("PRAGMA synchronous = FULL")
            except sqlite3.OperationalError:
                pass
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


def _topo_sort_params(params: Dict[str, Dict[str, Any]]) -> List[str]:
    """Deterministic topological sort of parameters (parents strictly before children); rejects cycles."""
    in_deg: Dict[str, int] = {k: 0 for k in params}
    children: Dict[str, List[str]] = {k: [] for k in params}
    for k, p in params.items():
        parent = p.get("parent")
        if parent:
            if parent not in params:
                raise ValueError(f"conditional parameter {k!r} references unknown parent {parent!r}")
            in_deg[k] += 1
            children[parent].append(k)
    ready: List[str] = sorted(k for k, d in in_deg.items() if d == 0)
    ordered: List[str] = []
    while ready:
        cur = ready.pop(0)
        ordered.append(cur)
        for ch in sorted(children[cur]):
            in_deg[ch] -= 1
            if in_deg[ch] == 0:
                ready.append(ch)
                ready.sort()
    if len(ordered) != len(params):
        cyc = sorted(k for k in params if k not in set(ordered))
        raise ValueError(f"cycle detected in conditional parameter dependencies: {cyc!r}")
    return ordered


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
        "q_log_uniform_values": "q_log_uniform",
        "q_log_uniform": "q_log_uniform",
        "choice": "categorical",
        "float": "uniform",
    }
    dist = alias_map.get(dist, dist)
    if dist not in ("uniform", "log_uniform", "q_uniform", "q_log_uniform", "int", "log_int", "categorical"):
        raise ValueError(f"unsupported distribution {dist!r} for parameter {name!r}")
    out: Dict[str, Any] = {
        "name": name,
        "type": dist,
        "parent": str(spec["parent"]) if spec.get("parent") else None,
        "when": spec.get("when"),
    }
    if spec.get("grid_points") is not None:
        gp = int(spec["grid_points"])
        if gp < 1:
            raise ValueError(f"grid_points for parameter {name!r} must be >= 1")
        out["grid_points"] = gp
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
        if dist in ("log_uniform", "log_int", "q_log_uniform") and lo <= 0.0:
            raise ValueError(f"log-scale parameter {name!r} requires min > 0 (got {lo})")
        out["min"] = int(lo) if dist in ("int", "log_int") else lo
        out["max"] = int(hi) if dist in ("int", "log_int") else hi
        if dist in ("q_uniform", "q_log_uniform"):
            q = float(spec.get("q") or spec.get("step") or 1.0)
            if not math.isfinite(q) or q <= 0.0:
                raise ValueError(f"{dist} parameter {name!r} requires q > 0")
            out["q"] = q
    return out


def validate_sweep_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Fail-closed validation of a sweep specification (rejects invalid ranges & dependency cycles)."""
    if not isinstance(spec, dict):
        raise ValueError("sweep spec must be a JSON object")
    raw_params = spec.get("parameters")
    if not isinstance(raw_params, dict) or not raw_params:
        raise ValueError("sweep spec requires non-empty 'parameters' mapping")
    params: Dict[str, Dict[str, Any]] = {}
    for k, v in raw_params.items():
        params[str(k)] = _normalize_param_spec(str(k), v)
    # Validates unknown parents AND rejects any conditional dependency cycles
    _topo_sort_params(params)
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
        k = max(1, len(choices))
        try:
            idx = choices.index(val)
        except ValueError:
            idx = 0
        # Map each category to the exact center of its equal-width bin [idx/K, (idx+1)/K)
        return (float(idx) + 0.5) / float(k)
    lo, hi = float(p["min"]), float(p["max"])
    if hi <= lo:
        return 0.5
    v = float(val)
    if t in ("log_uniform", "log_int", "q_log_uniform"):
        return max(0.0, min(1.0, (math.log(max(v, 1e-300)) - math.log(lo)) / (math.log(hi) - math.log(lo))))
    return max(0.0, min(1.0, (v - lo) / (hi - lo)))


def _from_unit(p: Dict[str, Any], u: float) -> Any:
    u = max(0.0, min(1.0, float(u)))
    t = p["type"]
    if t == "categorical":
        choices = p["choices"]
        idx = min(len(choices) - 1, int(max(0.0, min(1.0 - 1e-12, u)) * len(choices)))
        return choices[idx]
    lo, hi = float(p["min"]), float(p["max"])
    if hi <= lo:
        return int(lo) if t in ("int", "log_int") else lo
    if t == "log_uniform":
        return math.exp(math.log(lo) + u * (math.log(hi) - math.log(lo)))
    if t == "q_log_uniform":
        # Sample in log-space, then quantize cleanly to multiples of q clamped to [lo, hi]
        q = float(p["q"])
        v_raw = math.exp(math.log(lo) + u * (math.log(hi) - math.log(lo)))
        v_q = round(v_raw / q) * q
        if v_q <= 0.0:
            v_q = lo
        return max(lo, min(hi, v_q))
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


def _enumerate_grid_values(p: Dict[str, Any], default_points: int = 5) -> List[Any]:
    t = p["type"]
    if t == "categorical":
        return list(p["choices"])
    lo, hi = float(p["min"]), float(p["max"])
    if hi <= lo:
        return [int(lo) if t in ("int", "log_int") else lo]
    n_pts = max(2, int(p.get("grid_points") or default_points))
    if t == "int":
        ilo, ihi = int(lo), int(hi)
        if ihi - ilo <= 20 and p.get("grid_points") is None:
            return list(range(ilo, ihi + 1))
        vals_i = [_from_unit(p, i / float(n_pts - 1)) for i in range(n_pts)]
        return list(dict.fromkeys(vals_i))
    if t == "q_uniform":
        q = float(p["q"])
        steps = int(math.floor((hi - lo) / q + 1e-9))
        if steps <= 20 and p.get("grid_points") is None:
            return [round(min(hi, lo + i * q), 12) for i in range(steps + 1)]
        vals_q = [_from_unit(p, i / float(n_pts - 1)) for i in range(n_pts)]
        return list(dict.fromkeys(vals_q))
    # uniform, log_uniform, q_log_uniform, log_int
    vals = [_from_unit(p, i / float(n_pts - 1)) for i in range(n_pts)]
    return list(dict.fromkeys(vals))


def _generate_grid_configs(params: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Generate deterministic conditional-aware Cartesian grid in topological parameter order."""
    topo_keys = _topo_sort_params(params)
    configs: List[Dict[str, Any]] = [{}]
    for k in topo_keys:
        p = params[k]
        vals = _enumerate_grid_values(p)
        next_configs: List[Dict[str, Any]] = []
        for cfg in configs:
            if _param_active(p, cfg):
                for v in vals:
                    c2 = dict(cfg)
                    c2[k] = v
                    next_configs.append(c2)
                    if len(next_configs) >= _MAX_GRID_CONFIGS:
                        break
            else:
                next_configs.append(cfg)
            if len(next_configs) >= _MAX_GRID_CONFIGS:
                break
        configs = next_configs
    return configs


def _sample_random_params(params: Dict[str, Dict[str, Any]], rng: random.Random) -> Dict[str, Any]:
    chosen: Dict[str, Any] = {}
    for k in _topo_sort_params(params):
        p = params[k]
        if _param_active(p, chosen):
            if p["type"] == "categorical":
                chosen[k] = rng.choice(p["choices"])
            else:
                chosen[k] = _from_unit(p, rng.random())
    return chosen


def _constraint_violation(trial: Dict[str, Any]) -> float:
    """Sum of positive constraint violations; NaN/Inf constraints are strictly infeasible (+1e9)."""
    tot = 0.0
    for c in (trial.get("constraints") or []):
        try:
            cf = float(c)
        except (TypeError, ValueError):
            tot += _INFEASIBLE_SENTINEL
            continue
        if not is_finite_real(cf):
            tot += _INFEASIBLE_SENTINEL
        elif cf > 0.0:
            tot += cf
    return tot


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


def _crowding_distances(front: List[Dict[str, Any]], directions: Sequence[str]) -> Dict[int, float]:
    """NSGA-II crowding distance inside a Pareto front (higher = better boundary/spread diversity)."""
    if len(front) <= 2:
        return {int(t["trial_number"]): float("inf") for t in front}
    dist: Dict[int, float] = {int(t["trial_number"]): 0.0 for t in front}
    n_obj = len(directions)
    for m in range(n_obj):
        sf = sorted(front, key=lambda t: float(t["values"][m]))
        dist[int(sf[0]["trial_number"])] = float("inf")
        dist[int(sf[-1]["trial_number"])] = float("inf")
        span = float(sf[-1]["values"][m]) - float(sf[0]["values"][m])
        if span <= 1e-12:
            continue
        for i in range(1, len(sf) - 1):
            tn = int(sf[i]["trial_number"])
            if not math.isinf(dist[tn]):
                dist[tn] += (float(sf[i + 1]["values"][m]) - float(sf[i - 1]["values"][m])) / span
    return dist


def _rank_feasible_trials(feasible: List[Dict[str, Any]], directions: Sequence[str]) -> List[Dict[str, Any]]:
    """Rank feasible trials by single objective or non-dominated Pareto fronts with crowding-distance tie-breaking."""
    if not feasible:
        return []
    if len(directions) == 1:
        rev = directions[0] == "maximize"
        return sorted(feasible, key=lambda t: float(t["values"][0]), reverse=rev)
    ordered: List[Dict[str, Any]] = []
    pool = list(feasible)
    while pool:
        front: List[Dict[str, Any]] = []
        for idx, cand in enumerate(pool):
            if not any(_dominates(other["values"], cand["values"], directions) for j, other in enumerate(pool) if j != idx):
                front.append(cand)
        if not front:
            ordered.extend(pool)
            break
        cd = _crowding_distances(front, directions)
        front.sort(key=lambda t: (-cd.get(int(t["trial_number"]), 0.0), int(t["trial_number"])))
        ordered.extend(front)
        f_nums = {int(t["trial_number"]) for t in front}
        pool = [t for t in pool if int(t["trial_number"]) not in f_nums]
    return ordered


def _rank_trials_for_tpe(completed: List[Dict[str, Any]], directions: Sequence[str]) -> List[Dict[str, Any]]:
    """Order trials by feasibility first, then Pareto front + crowding distance, then ascending constraint violation."""
    feasible = [t for t in completed if t.get("feasible", True)]
    infeasible = [t for t in completed if not t.get("feasible", True)]
    infeasible.sort(key=_constraint_violation)
    return _rank_feasible_trials(feasible, directions) + infeasible


def _gauss_kde_logpdf(x: Sequence[float], samples: Sequence[Sequence[float]], bw: float) -> float:
    """Scalar-bandwidth Gaussian KDE log-density (retained for 1D condPED-ANOVA helper)."""
    if not samples:
        return 0.0
    d = max(1, len(x))
    bw_eff = max(1e-3, float(bw))
    inv_2bw2 = 1.0 / (2.0 * bw_eff * bw_eff)
    log_norm = -0.5 * d * math.log(2.0 * math.pi * bw_eff * bw_eff)
    terms: List[float] = []
    for s in samples:
        sq = sum((xi - si) * (xi - si) for xi, si in zip(x, s))
        terms.append(log_norm - sq * inv_2bw2)
    m = max(terms)
    return m + math.log(sum(math.exp(t - m) for t in terms) / float(len(terms)))


def _compute_dim_bandwidths(
    sample_dicts: Sequence[Dict[str, Any]],
    active_keys: Sequence[str],
    params: Dict[str, Dict[str, Any]],
) -> Dict[str, float]:
    """Empirical per-dimension Scott bandwidth using len(active_keys) and per-dim std floored at 0.08."""
    d = max(1, len(active_keys))
    n = max(1, len(sample_dicts))
    scott = float(n) ** (-1.0 / (float(d) + 4.0))
    bws: Dict[str, float] = {}
    for k in active_keys:
        p = params[k]
        if p["type"] == "categorical":
            continue
        vals = [_to_unit(p, s[k]) for s in sample_dicts if k in s]
        if len(vals) >= 2:
            mu = sum(vals) / float(len(vals))
            sd = math.sqrt(sum((v - mu) ** 2 for v in vals) / float(len(vals) - 1))
        else:
            sd = 0.25
        sd_eff = max(0.08, sd)
        bws[k] = max(0.08, min(0.5, 1.06 * sd_eff * scott))
    return bws


def _mixed_kde_logpdf(
    cand: Dict[str, Any],
    sample_dicts: Sequence[Dict[str, Any]],
    active_keys: Sequence[str],
    params: Dict[str, Dict[str, Any]],
    *,
    prior_weight: float = 1.0,
) -> float:
    """Joint/univariate mixed-type KDE log-density with:
      - Truncated-normal kernel on [0, 1] with per-dimension empirical bandwidth (floored at 0.08)
      - Aitchison-Aitken categorical kernel (1 - lam on match, lam/(K-1) on mismatch, lam=min(0.5, 1/(n+1)))
      - Uniform prior mixture (prior_weight=1.0 via logsumexp) preventing corner EI divergence & empty-set artifacts
    """
    log_prior = 0.0
    for k in active_keys:
        p = params[k]
        if p["type"] == "categorical":
            k_cat = max(1, len(p["choices"]))
            log_prior -= math.log(float(k_cat))
        # Numeric dims live on [0, 1] where Uniform(0, 1) density is 1.0 (log = 0.0)

    n = len(sample_dicts)
    pw = max(1e-6, float(prior_weight))
    if n == 0:
        return log_prior

    bws = _compute_dim_bandwidths(sample_dicts, active_keys, params)
    lam = min(0.5, 1.0 / float(n + 1))
    sqrt2 = math.sqrt(2.0)

    log_terms: List[float] = [math.log(pw) + log_prior]
    for s in sample_dicts:
        log_k = 0.0
        for k in active_keys:
            p = params[k]
            if p["type"] == "categorical":
                k_cat = len(p["choices"])
                if k_cat > 1:
                    prob = (1.0 - lam) if cand[k] == s[k] else (lam / float(k_cat - 1))
                    log_k += math.log(max(1e-12, prob))
            else:
                xi = _to_unit(p, cand[k])
                si = _to_unit(p, s[k])
                bw = bws[k]
                # Exact truncated Gaussian density on [0, 1]
                z_norm = 0.5 * (
                    math.erf((1.0 - si) / (sqrt2 * bw)) - math.erf((0.0 - si) / (sqrt2 * bw))
                )
                z_norm = max(1e-12, z_norm)
                log_k += -0.5 * math.log(2.0 * math.pi * bw * bw) - ((xi - si) ** 2) / (2.0 * bw * bw) - math.log(z_norm)
        log_terms.append(log_k)

    m = max(log_terms)
    return m + math.log(sum(math.exp(lt - m) for lt in log_terms)) - math.log(float(n) + pw)


def _suggest_multivariate_tpe(
    spec: Dict[str, Any],
    completed: List[Dict[str, Any]],
    pending: List[Dict[str, Any]],
    rng: random.Random,
    *,
    tried_params: Optional[Sequence[Dict[str, Any]]] = None,
    trial_number: int = 0,
) -> Dict[str, Any]:
    """Pure-stdlib multivariate joint-KDE + conditional-space + constrained MOTPE / Grid / Random sampler."""
    params = spec["parameters"]
    if spec["sampler"] == "grid":
        grid = _generate_grid_configs(params)
        if not grid:
            return _sample_random_params(params, rng)
        seen_sigs: Set[str] = set()
        for tp in (tried_params or ()):
            seen_sigs.add(json.dumps(tp, sort_keys=True))
        for t in completed:
            seen_sigs.add(json.dumps(t["params"], sort_keys=True))
        for t in pending:
            seen_sigs.add(json.dumps(t["params"], sort_keys=True))
        for cand_g in grid:
            sig = json.dumps(cand_g, sort_keys=True)
            if sig not in seen_sigs:
                return cand_g
        return grid[int(trial_number) % len(grid)]

    if spec["sampler"] == "random" or len(completed) < int(spec.get("startup_trials", 6)):
        return _sample_random_params(params, rng)

    feasible_trials = [t for t in completed if t.get("feasible", True)]
    infeasible_trials = sorted(
        [t for t in completed if not t.get("feasible", True)],
        key=_constraint_violation,
    )
    feasible_ranked = _rank_feasible_trials(feasible_trials, spec["directions"])

    # Constrained MOTPE: NEVER allow infeasible trials to leak into `good`!
    n_good = max(1, int(math.ceil(len(completed) * float(spec.get("gamma", 0.25)))))
    good = feasible_ranked[:n_good]
    bad = feasible_ranked[len(good):] + infeasible_trials + pending
    if not bad:
        return _sample_random_params(params, rng)

    # Topological order guarantees parents are always sampled before children (e.g. a_child with parent z_parent)!
    topo_keys = _topo_sort_params(params)
    good_param_dicts = [t["params"] for t in good]
    bad_param_dicts = [t["params"] for t in bad]
    prop_bws = _compute_dim_bandwidths(good_param_dicts, topo_keys, params) if good_param_dicts else {}

    best_cand: Optional[Dict[str, Any]] = None
    best_score = -1e18
    n_candidates = 48

    for i in range(n_candidates):
        if i < n_candidates // 2 and good:
            anchor = rng.choice(good)["params"]
            cand: Dict[str, Any] = {}
            for k in topo_keys:
                p = params[k]
                if not _param_active(p, cand):
                    continue
                if k in anchor and rng.random() < 0.85:
                    if p["type"] == "categorical":
                        cand[k] = anchor[k] if rng.random() < 0.75 else rng.choice(p["choices"])
                    else:
                        u0 = _to_unit(p, anchor[k])
                        bw_k = prop_bws.get(k, 0.20)
                        cand[k] = _from_unit(p, u0 + rng.gauss(0.0, bw_k))
                else:
                    cand[k] = rng.choice(p["choices"]) if p["type"] == "categorical" else _from_unit(p, rng.random())
        else:
            cand = _sample_random_params(params, rng)

        active_keys = [k for k in topo_keys if k in cand]
        if not active_keys:
            continue

        if spec.get("multivariate", True):
            g_sub = [d for d in good_param_dicts if all(k in d for k in active_keys)]
            b_sub = [d for d in bad_param_dicts if all(k in d for k in active_keys)]
            lp_good = _mixed_kde_logpdf(cand, g_sub, active_keys, params, prior_weight=1.0)
            lp_bad = _mixed_kde_logpdf(cand, b_sub, active_keys, params, prior_weight=1.0)
            ei_log = lp_good - lp_bad
        else:
            ei_log = 0.0
            for k in active_keys:
                g_sub = [d for d in good_param_dicts if k in d]
                b_sub = [d for d in bad_param_dicts if k in d]
                lp_g = _mixed_kde_logpdf(cand, g_sub, [k], params, prior_weight=1.0)
                lp_b = _mixed_kde_logpdf(cand, b_sub, [k], params, prior_weight=1.0)
                ei_log += lp_g - lp_b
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
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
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
        tried_params: List[Dict[str, Any]] = []
        max_num = -1
        for r in rows:
            tn = int(r["trial_number"])
            if tn > max_num:
                max_num = tn
            p_dict = json.loads(r["params_json"])
            if r["state"] in ("complete", "running", "pruned", "failed"):
                tried_params.append(p_dict)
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
        params = _suggest_multivariate_tpe(
            spec,
            completed,
            pending,
            rng,
            tried_params=tried_params,
            trial_number=trial_num,
        )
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


def renew_lease(
    root: Path,
    sweep_id: str,
    trial_number: int,
    *,
    worker_id: Optional[str] = None,
    lease_s: float = 3600.0,
) -> Dict[str, Any]:
    """Extend `lease_expires_ts` for an active running trial (prevents stale eviction on long GPU runs)."""
    conn = _connect(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT state, worker_id FROM trials WHERE sweep_id = ? AND trial_number = ?",
            (sweep_id, int(trial_number)),
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return {"ok": False, "reason": "unknown_trial", "sweep_id": sweep_id, "trial_number": int(trial_number)}
        if str(row["state"]) != "running":
            conn.execute("ROLLBACK")
            return {
                "ok": False,
                "reason": "not_running",
                "state": str(row["state"]),
                "sweep_id": sweep_id,
                "trial_number": int(trial_number),
            }
        if worker_id is not None and row["worker_id"] is not None and str(row["worker_id"]) != str(worker_id):
            conn.execute("ROLLBACK")
            return {
                "ok": False,
                "reason": "worker_mismatch",
                "expected_worker_id": str(row["worker_id"]),
                "sweep_id": sweep_id,
                "trial_number": int(trial_number),
            }
        now = time.time()
        new_exp = now + max(10.0, float(lease_s))
        conn.execute(
            "UPDATE trials SET lease_expires_ts = ?, updated_ts = ? WHERE sweep_id = ? AND trial_number = ?",
            (new_exp, now, sweep_id, int(trial_number)),
        )
        conn.execute("COMMIT")
        return {
            "ok": True,
            "sweep_id": sweep_id,
            "trial_number": int(trial_number),
            "worker_id": str(row["worker_id"]) if row["worker_id"] is not None else worker_id,
            "lease_expires_ts": round(new_exp, 3),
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
    """Record a trial outcome with constraint feasibility (constraints <= 0 are feasible; NaN/Inf strictly infeasible)."""
    if state not in ("complete", "pruned", "failed"):
        raise ValueError(f"invalid trial state: {state!r}")
    vals: List[float] = []
    if values is not None:
        vals = [float(v) for v in values]
    elif value is not None:
        vals = [float(value)]
    if state == "complete" and (not vals or any(not is_finite_real(v) for v in vals)):
        raise ValueError("completed trial requires finite objective value(s)")

    c_sanitized: List[float] = []
    has_non_finite_constraint = False
    if constraints is not None:
        for raw_c in constraints:
            try:
                cf = float(raw_c)
            except (TypeError, ValueError):
                has_non_finite_constraint = True
                c_sanitized.append(_INFEASIBLE_SENTINEL)
                continue
            if not is_finite_real(cf):
                has_non_finite_constraint = True
                c_sanitized.append(_INFEASIBLE_SENTINEL)
            else:
                c_sanitized.append(cf)
    if has_non_finite_constraint:
        feasible = 0
    else:
        feasible = 1 if all(c <= 0.0 for c in c_sanitized) else 0

    cfg = load_config(Path(root).resolve())
    scrubbed_metrics = scrub_pii_and_secrets_obj(metrics or {}, cfg=cfg, redact_paths=False)

    conn = _connect(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        srow = conn.execute("SELECT spec_json FROM sweeps WHERE sweep_id = ?", (sweep_id,)).fetchone()
        if srow is None:
            conn.execute("ROLLBACK")
            raise KeyError(f"unknown sweep_id: {sweep_id}")
        spec = json.loads(srow["spec_json"])
        expected_dirs = len(spec.get("directions") or [spec.get("direction") or "minimize"])
        if state == "complete" and len(vals) != expected_dirs:
            conn.execute("ROLLBACK")
            raise ValueError(
                f"objective count mismatch for sweep {sweep_id}: expected {expected_dirs} value(s), got {len(vals)}"
            )
        cur = conn.execute(
            "SELECT state FROM trials WHERE sweep_id = ? AND trial_number = ?",
            (sweep_id, int(trial_number)),
        ).fetchone()
        if cur is None:
            conn.execute("ROLLBACK")
            raise KeyError(f"unknown trial {trial_number} in sweep {sweep_id}")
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
                json.dumps(c_sanitized) if constraints is not None else None,
                feasible,
                json.dumps(scrubbed_metrics, sort_keys=True),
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
    read_only: bool = False,
) -> Dict[str, Any]:
    """Optuna v5 / KDD-2026 `condPED-ANOVA` + Spearman rank correlation over completed feasible trials.

    Computes per-subspace top-quantile Pearson divergence scaled by subspace activation probability `p_active`
    for BOTH numeric and categorical parameters.
    """
    q = max(0.05, min(0.5, float(baseline_quantile)))
    if read_only and not _db_path(root, create_dir=False).is_file():
        return {
            "ok": False,
            "schema": SCHEMA_SWEEP_IMPORTANCE,
            "sweep_id": sweep_id,
            "method": "condPED-ANOVA",
            "baseline_quantile": q,
            "feasible_trials": 0,
            "importances": [],
            "svg": render_importance_svg([], title="condPED-ANOVA Importance"),
            "error": "sweep_db_not_found",
        }
    conn = _connect(root, read_only=read_only)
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
    except sqlite3.OperationalError:
        if read_only:
            return {
                "ok": False,
                "schema": SCHEMA_SWEEP_IMPORTANCE,
                "sweep_id": sweep_id,
                "method": "condPED-ANOVA",
                "baseline_quantile": q,
                "feasible_trials": 0,
                "importances": [],
                "svg": render_importance_svg([], title="condPED-ANOVA Importance"),
                "error": "sweep_db_uninitialized",
            }
        raise
    finally:
        conn.close()

    trials: List[Dict[str, Any]] = []
    for r in trows:
        vals = json.loads(r["values_json"]) if r["values_json"] else ([r["value"]] if r["value"] is not None else [])
        if vals:
            trials.append({
                "trial_number": int(r["trial_number"]),
                "params": json.loads(r["params_json"]),
                "value": float(vals[0]),
                "values": vals,
            })

    params = spec["parameters"]
    direction = str(spec.get("direction") or "minimize").lower()
    rev = direction == "maximize"
    trials_sorted = sorted(trials, key=lambda t: t["value"], reverse=rev)

    raw_scores: Dict[str, float] = {}
    corrs: Dict[str, Optional[float]] = {}
    active_counts: Dict[str, int] = {}

    grid = [i / 24.0 for i in range(25)]
    for k, p in sorted(params.items()):
        # `sub` is already ordered best-first by objective value!
        sub = [t for t in trials_sorted if k in t["params"]]
        active_counts[k] = len(sub)
        if len(sub) < 4:
            raw_scores[k] = 0.0
            corrs[k] = None
            continue
        p_active = float(len(sub)) / float(max(1, len(trials_sorted)))
        # Per-subspace top quantile (exact condPED-ANOVA over each conditional parameter's active subspace)
        n_sub_top = max(2, int(math.ceil(len(sub) * q)))
        sub_top = sub[:n_sub_top]
        xs_all = [_to_unit(p, t["params"][k]) for t in sub]
        ys_all = [t["value"] for t in sub]
        xs_top = [_to_unit(p, t["params"][k]) for t in sub_top]

        if p["type"] == "categorical":
            choices = list(p["choices"])
            eps = 0.5
            div = 0.0
            for ch in choices:
                p_all = (sum(1 for t in sub if t["params"][k] == ch) + eps) / (len(sub) + eps * len(choices))
                p_top = (sum(1 for t in sub_top if t["params"][k] == ch) + eps) / (len(sub_top) + eps * len(choices))
                div += ((p_top - p_all) ** 2) / max(1e-9, p_all)
            # Scale categorical divergence by subspace activation probability p_active (matching numeric params!)
            raw_scores[k] = max(0.0, p_active * div)
            corrs[k] = None
        else:
            bw = max(0.08, 0.30 * (len(xs_all) ** -0.2))
            p_all_g = [math.exp(_gauss_kde_logpdf([g], [[x] for x in xs_all], bw)) for g in grid]
            p_top_g = [math.exp(_gauss_kde_logpdf([g], [[x] for x in xs_top], bw)) for g in grid]
            sa = sum(p_all_g) or 1.0
            st = sum(p_top_g) or 1.0
            p_all_n = [v / sa for v in p_all_g]
            p_top_n = [v / st for v in p_top_g]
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
        key=lambda item: (-float(item["importance"]), str(item["param"])),
    )
    return {
        "ok": True,
        "schema": SCHEMA_SWEEP_IMPORTANCE,
        "sweep_id": sweep_id,
        "direction": direction,
        "method": "condPED-ANOVA",
        "baseline_quantile": q,
        "feasible_trials": len(trials_sorted),
        "importances": ranked_items,
        "svg": render_importance_svg(ranked_items, title=f"condPED-ANOVA Importance ({spec['name']})", goal=direction),
    }


def render_importance_svg(
    items: Sequence[Dict[str, Any]],
    *,
    title: str = "Hyperparameter Importance",
    goal: str = "minimize",
) -> str:
    """Zero-dep inline SVG horizontal bar chart with goal-aware signed Spearman correlation badges."""
    rows = list(items)[:14]
    w, row_h, top_pad = 540, 26, 36
    h = top_pad + max(1, len(rows)) * row_h + 16
    is_max = str(goal or "minimize").strip().lower() == "maximize"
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
        if sp is None:
            color = "#58a6ff"
        else:
            # Green = increasing parameter correlates with BETTER objective; Red = worse objective
            helpful = (float(sp) > 0.0) if is_max else (float(sp) < 0.0)
            color = "#3fb950" if helpful else "#f78166"
        sp_txt = f" r={sp:+.2f}" if isinstance(sp, (int, float)) else ""
        parts.append(f'<text x="14" y="{y + 16}" fill="#c9d1d9">{_svg_esc(str(it["param"])[:20])}</text>')
        parts.append(f'<rect x="180" y="{y + 4}" width="240" height="14" rx="3" fill="#21262d"/>')
        parts.append(f'<rect x="180" y="{y + 4}" width="{bar_w}" height="14" rx="3" fill="{color}"/>')
        parts.append(f'<text x="428" y="{y + 16}" fill="#e6edf3">{imp * 100:4.1f}%{_svg_esc(sp_txt)}</text>')
    parts.append("</svg>")
    return "\n".join(parts)


def _svg_esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def get_sweep_status(root: Path, sweep_id: str, *, read_only: bool = False) -> Dict[str, Any]:
    """Return full sweep summary, feasible best/Pareto front, and trial breakdown."""
    if read_only and not _db_path(root, create_dir=False).is_file():
        return {
            "ok": False,
            "schema": SCHEMA_SWEEP_STUDY,
            "sweep_id": sweep_id,
            "name": "",
            "metric": "",
            "directions": [],
            "sampler": "",
            "counts": {"running": 0, "complete": 0, "pruned": 0, "failed": 0, "stale": 0},
            "total_trials": 0,
            "feasible_complete": 0,
            "best_trial": None,
            "pareto_front": [],
            "trials": [],
            "error": "sweep_db_not_found",
        }
    conn = _connect(root, read_only=read_only)
    try:
        srow = conn.execute("SELECT * FROM sweeps WHERE sweep_id = ?", (sweep_id,)).fetchone()
        if srow is None:
            raise KeyError(f"unknown sweep_id: {sweep_id}")
        spec = json.loads(srow["spec_json"])
        trows = conn.execute("SELECT * FROM trials WHERE sweep_id = ? ORDER BY trial_number ASC", (sweep_id,)).fetchall()
    except sqlite3.OperationalError:
        if read_only:
            return {
                "ok": False,
                "schema": SCHEMA_SWEEP_STUDY,
                "sweep_id": sweep_id,
                "name": "",
                "metric": "",
                "directions": [],
                "sampler": "",
                "counts": {"running": 0, "complete": 0, "pruned": 0, "failed": 0, "stale": 0},
                "total_trials": 0,
                "feasible_complete": 0,
                "best_trial": None,
                "pareto_front": [],
                "trials": [],
                "error": "sweep_db_uninitialized",
            }
        raise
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
        "ok": True,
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


def list_sweeps(root: Path, *, read_only: bool = False) -> List[Dict[str, Any]]:
    if not _db_path(root, create_dir=False).is_file():
        return []
    conn = _connect(root, read_only=read_only)
    try:
        rows = conn.execute("SELECT sweep_id, name, direction, sampler, created_at FROM sweeps ORDER BY created_ts DESC").fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _read_bounded_tail(path: Path, max_bytes: int = _MAX_LOG_READ_BYTES) -> str:
    """Read at most the last `max_bytes` of a trial output log without unbounded RAM buffering."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            data = fh.read(max_bytes)
        return data.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _parse_metric_from_output(text: str, metric_name: str) -> Tuple[Optional[float], Optional[Dict[str, Any]]]:
    for line in reversed(text.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict) and metric_name in obj and is_finite_real(obj[metric_name]):
                    return float(obj[metric_name]), obj
            except ValueError:
                pass
    return None, None


def run_sweep_agent(
    root: Path,
    sweep_id: str,
    *,
    function: Optional[Callable[[], Any]] = None,
    count: Optional[int] = None,
    worker_id: str = "agent",
    lease_s: float = 3600.0,
    timeout_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Run local `wandb.agent`-compatible sweep loop with periodic lease renewal, timeout & bounded log streaming."""
    from . import wandb_shim

    st = get_sweep_status(root, sweep_id)
    n_runs = max(1, int(count or 1))
    eff_lease = max(10.0, float(lease_s))
    renew_every = max(5.0, eff_lease * 0.4)
    completed: List[Dict[str, Any]] = []

    for _ in range(n_runs):
        leased = ask_trial(root, sweep_id, worker_id=worker_id, lease_s=eff_lease)
        tnum = int(leased["trial_number"])
        params = dict(leased["params"])

        if callable(function):
            r = wandb_shim.init(project=st["name"], name=f"{sweep_id}-t{tnum}", config=params, dir=root, reinit=True)
            stop_hb = threading.Event()

            def _hb_worker(trial_n: int = tnum, stop_ev: threading.Event = stop_hb) -> None:
                while not stop_ev.wait(renew_every):
                    try:
                        renew_lease(root, sweep_id, trial_n, worker_id=worker_id, lease_s=eff_lease)
                    except Exception:
                        break

            hb_thread = threading.Thread(target=_hb_worker, name=f"nn-sweep-hb-{tnum}", daemon=True)
            hb_thread.start()
            try:
                ret = function()
                val: Optional[float] = None
                if is_finite_real(ret):
                    val = float(ret)
                elif st["metric"] in r.summary and is_finite_real(r.summary[st["metric"]]):
                    val = float(r.summary[st["metric"]])
                summary_dict = dict(r.summary) if isinstance(getattr(r, "summary", None), dict) else {}
                r.finish(exit_code=0 if val is not None else 1)
                if val is not None:
                    res = tell_trial(root, sweep_id, tnum, value=val, state="complete", metrics=summary_dict, run_id=r.dir.name)
                else:
                    res = tell_trial(root, sweep_id, tnum, state="failed", metrics=summary_dict, run_id=r.dir.name)
                completed.append(res)
            except Exception:  # noqa: BLE001
                r.finish(exit_code=1)
                completed.append(tell_trial(root, sweep_id, tnum, state="failed", run_id=r.dir.name))
            finally:
                stop_hb.set()
                hb_thread.join(timeout=1.0)
        else:
            conn = _connect(root, read_only=True)
            try:
                srow = conn.execute("SELECT spec_json FROM sweeps WHERE sweep_id = ?", (sweep_id,)).fetchone()
                spec = json.loads(srow["spec_json"]) if srow else {}
            finally:
                conn.close()
            cmd_tmpl = list(spec.get("command") or [])
            if not cmd_tmpl:
                completed.append(tell_trial(root, sweep_id, tnum, state="failed"))
                break
            cmd: List[str] = []
            for tok in cmd_tmpl:
                t_s = str(tok).replace("{python}", sys.executable)
                for pk, pv in params.items():
                    t_s = t_s.replace("{" + pk + "}", str(pv))
                cmd.append(t_s)
            env = dict(
                os.environ,
                NN_SWEEP_ID=sweep_id,
                NN_TRIAL_NUMBER=str(tnum),
                NN_TRIAL_PARAMS=json.dumps(params, sort_keys=True),
            )
            # Stream stdout/stderr to a temporary log file (never unbounded RAM capture_output=True)
            log_dir = Path(root).resolve() / ".claude" / "state" / "sweep_logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            timed_out = False
            rc = 1
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=f"{sweep_id}_t{tnum}_",
                suffix=".log",
                dir=str(log_dir),
                delete=False,
            ) as log_fh:
                log_path = Path(log_fh.name)
                start_mono = time.monotonic()
                last_renew = start_mono
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(root),
                    env=env,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                )
                try:
                    while True:
                        rc_poll = proc.poll()
                        if rc_poll is not None:
                            rc = int(rc_poll)
                            break
                        now_mono = time.monotonic()
                        if timeout_s is not None and (now_mono - start_mono) >= float(timeout_s):
                            timed_out = True
                            proc.terminate()
                            try:
                                proc.wait(timeout=5.0)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait(timeout=5.0)
                            rc = -1
                            break
                        if (now_mono - last_renew) >= renew_every:
                            renew_lease(root, sweep_id, tnum, worker_id=worker_id, lease_s=eff_lease)
                            last_renew = now_mono
                        time.sleep(0.1)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5.0)
            tail_txt = _read_bounded_tail(log_path)
            val_out, parsed_obj = _parse_metric_from_output(tail_txt, st["metric"])
            try:
                log_path.unlink()
            except OSError:
                pass
            if timed_out:
                completed.append(
                    tell_trial(
                        root,
                        sweep_id,
                        tnum,
                        state="failed",
                        metrics={"error": "timeout", "timeout_s": float(timeout_s or 0.0)},
                    )
                )
            elif rc == 0 and val_out is not None:
                completed.append(tell_trial(root, sweep_id, tnum, value=val_out, state="complete", metrics=parsed_obj))
            else:
                completed.append(
                    tell_trial(root, sweep_id, tnum, state="failed", metrics=parsed_obj or {"returncode": rc})
                )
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
    p_run.add_argument("--lease-s", type=float, default=3600.0)
    p_run.add_argument("--timeout", type=float, default=None, help="Optional per-trial timeout in seconds")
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
    out: Dict[str, Any]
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
        out = run_sweep_agent(root, args.sweep, count=args.count, worker_id=args.worker, lease_s=args.lease_s, timeout_s=args.timeout)
    elif args.subcmd == "importance":
        out = compute_param_importance(root, args.sweep, baseline_quantile=args.quantile, read_only=True)
        if args.svg_out and out.get("svg"):
            Path(args.svg_out).write_text(str(out["svg"]), encoding="utf-8")
    elif args.subcmd == "status":
        out = get_sweep_status(root, args.sweep, read_only=True) if args.sweep else {"ok": True, "sweeps": list_sweeps(root, read_only=True)}
    else:
        ap.print_help()
        return 2
    if getattr(args, "as_json", False):
        print(json.dumps(out, indent=2, sort_keys=True))
    else:
        print(json.dumps({k: v for k, v in out.items() if k != "svg"}, indent=2, sort_keys=True))
    return 0 if out.get("ok", True) else 1


__all__ = [
    "SCHEMA_SWEEP_STUDY",
    "SCHEMA_SWEEP_IMPORTANCE",
    "SAMPLER_VERSION",
    "validate_sweep_spec",
    "create_sweep",
    "ask_trial",
    "renew_lease",
    "tell_trial",
    "compute_param_importance",
    "render_importance_svg",
    "get_sweep_status",
    "list_sweeps",
    "run_sweep_agent",
    "main",
]
