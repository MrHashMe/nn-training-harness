#!/usr/bin/env python3
"""Pure-stdlib SQLite run/metric warehouse & optional Trackio mirror for nn-training-harness (Python 3.8+).

Ingests `runs/*/manifest.json`, `metrics.jsonl`, `score.json`, and `result.json` idempotently into a
local queryable SQLite database (upsert by `run_id` and `(run_id, step)` / `(run_id, step, metric_key)`).
Optionally mirrors synced runs to Trackio (`--push-trackio --project NAME`), dynamically importing
`trackio` ONLY when explicitly requested.

Usage:
    python tools/sync_trackio.py --root . --db runs/metrics.sqlite [--json]
    python tools/sync_trackio.py --root . --db runs/metrics.sqlite --push-trackio --project my-exp [--json]
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCHEMA_VERSION = "nnharness.sqlite/v1"
_RESERVED_METRIC_KEYS = frozenset({"t", "ts", "step", "epoch"})


def _is_finite_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _read_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def _clean_json_val(v: Any) -> Any:
    if isinstance(v, float):
        if math.isnan(v):
            return "nan"
        if math.isinf(v):
            return "inf" if v > 0 else "-inf"
        return v
    if isinstance(v, dict):
        return {str(k): _clean_json_val(val) for k, val in v.items()}
    if isinstance(v, list):
        return [_clean_json_val(x) for x in v]
    return v


def init_db(conn: sqlite3.Connection) -> None:
    """Create tables and indexes idempotently."""
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sync_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT PRIMARY KEY,
            name TEXT,
            state TEXT,
            created_at TEXT,
            created_ts REAL,
            ended_at TEXT,
            ended_ts REAL,
            duration_s REAL,
            seed INTEGER,
            source_hash TEXT,
            git_commit TEXT,
            frozen_hash TEXT,
            launched_by TEXT,
            target TEXT,
            metric_name TEXT,
            metric_direction TEXT,
            trainer_value REAL,
            verified_score REAL,
            score_status TEXT,
            independently_scored INTEGER NOT NULL DEFAULT 0,
            constraints_ok INTEGER,
            checkpoint_sha256 TEXT,
            discrepancy REAL,
            tags_json TEXT,
            manifest_json TEXT,
            result_json TEXT,
            score_json TEXT,
            synced_ts REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS metric_steps (
            run_id TEXT NOT NULL,
            step INTEGER NOT NULL,
            epoch REAL,
            ts REAL,
            metrics_json TEXT NOT NULL,
            PRIMARY KEY (run_id, step),
            FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS metrics (
            run_id TEXT NOT NULL,
            step INTEGER NOT NULL,
            metric_key TEXT NOT NULL,
            value REAL,
            raw_value TEXT,
            epoch REAL,
            ts REAL,
            PRIMARY KEY (run_id, step, metric_key),
            FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_metrics_key_step ON metrics(metric_key, step);
        CREATE INDEX IF NOT EXISTS idx_runs_verified ON runs(independently_scored, verified_score);

        CREATE TABLE IF NOT EXISTS pushed_runs (
            run_id TEXT NOT NULL,
            project TEXT NOT NULL,
            space_id TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL,
            pushed_ts REAL NOT NULL,
            PRIMARY KEY (run_id, project, space_id),
            FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
        );
        """
    )


def _discover_runs_dir(root: Path, runs_dir: Optional[Path] = None) -> Path:
    if runs_dir is not None:
        return runs_dir if runs_dir.is_absolute() else (root / runs_dir)
    cfg = _read_json(root / ".claude" / "nn-training.json")
    rel = str(cfg.get("runs_dir") or "runs")
    p = Path(rel)
    return p if p.is_absolute() else (root / p)


def _parse_metrics_jsonl(path: Path) -> Tuple[Dict[int, Dict[str, Any]], int]:
    """Parse metrics.jsonl into a merged per-step mapping plus count of skipped malformed lines."""
    per_step: Dict[int, Dict[str, Any]] = {}
    skipped = 0
    if not path.is_file():
        return per_step, skipped
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return per_step, skipped
    for idx, line in enumerate(raw_lines):
        s = line.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
        except ValueError:
            skipped += 1
            continue
        if not isinstance(row, dict):
            skipped += 1
            continue
        step_raw = row.get("step")
        step = int(step_raw) if _is_finite_num(step_raw) else idx
        entry = per_step.setdefault(step, {"epoch": None, "ts": None, "values": {}})
        if _is_finite_num(row.get("epoch")):
            entry["epoch"] = float(row["epoch"])
        ts_val = row.get("t") if row.get("t") is not None else row.get("ts")
        if _is_finite_num(ts_val):
            entry["ts"] = float(ts_val)
        for k, v in row.items():
            if k in _RESERVED_METRIC_KEYS:
                continue
            entry["values"][str(k)] = v
    return per_step, skipped


def _extract_run_row(run_dir: Path, now_ts: float) -> Dict[str, Any]:
    man = _read_json(run_dir / "manifest.json")
    res = _read_json(run_dir / "result.json")
    sc = _read_json(run_dir / "score.json")
    ex = _read_json(run_dir / "exit.json")

    run_id = str(man.get("run_id") or sc.get("run_id") or run_dir.name)
    snap = man.get("snapshot") if isinstance(man.get("snapshot"), dict) else {}
    git_info = snap.get("git") if isinstance(snap.get("git"), dict) else {}
    rem = man.get("remote") if isinstance(man.get("remote"), dict) else {}
    best = res.get("best") if isinstance(res.get("best"), dict) else {}

    state = res.get("state")
    if not state:
        if ex:
            state = "completed" if ex.get("returncode") == 0 else "failed"
        elif sc.get("status"):
            state = "scored"
        else:
            state = "unknown"

    metric_name = sc.get("metric") or best.get("metric")
    metric_dir = sc.get("direction") or best.get("direction")

    trainer_val: Optional[float] = None
    if _is_finite_num(sc.get("trainer_reported_value")):
        trainer_val = float(sc["trainer_reported_value"])
    elif _is_finite_num(best.get("value")):
        trainer_val = float(best["value"])

    verified_score: Optional[float] = None
    if _is_finite_num(sc.get("value")):
        verified_score = float(sc["value"])

    score_status = str(sc["status"]) if sc.get("status") is not None else None
    indep_scored = 1 if score_status == "ok" and verified_score is not None else 0

    c_ok = sc.get("constraints_ok")
    constraints_ok = (1 if c_ok else 0) if isinstance(c_ok, bool) else None

    disc = float(sc["discrepancy"]) if _is_finite_num(sc.get("discrepancy")) else None
    seed_raw = man.get("seed")
    seed = int(seed_raw) if isinstance(seed_raw, int) and not isinstance(seed_raw, bool) else None

    dur_raw = res.get("duration_s") if res.get("duration_s") is not None else ex.get("duration_s")
    dur = float(dur_raw) if _is_finite_num(dur_raw) else None

    return {
        "run_id": run_id,
        "name": str(man.get("name") or run_dir.name),
        "state": str(state),
        "created_at": man.get("created_at"),
        "created_ts": float(man["created_ts"]) if _is_finite_num(man.get("created_ts")) else None,
        "ended_at": res.get("ended_at") or ex.get("ended_at"),
        "ended_ts": float(res["ended_ts"]) if _is_finite_num(res.get("ended_ts"))
        else (float(ex["ended_ts"]) if _is_finite_num(ex.get("ended_ts")) else None),
        "duration_s": dur,
        "seed": seed,
        "source_hash": snap.get("source_hash") or man.get("source_hash") or sc.get("source_hash"),
        "git_commit": git_info.get("commit"),
        "frozen_hash": man.get("frozen_hash") or sc.get("frozen_hash"),
        "launched_by": man.get("launched_by"),
        "target": rem.get("target"),
        "metric_name": str(metric_name) if metric_name is not None else None,
        "metric_direction": str(metric_dir) if metric_dir is not None else None,
        "trainer_value": trainer_val,
        "verified_score": verified_score,
        "score_status": score_status,
        "independently_scored": indep_scored,
        "constraints_ok": constraints_ok,
        "checkpoint_sha256": sc.get("checkpoint_sha256"),
        "discrepancy": disc,
        "tags_json": json.dumps(_clean_json_val(man.get("tags") or {}), sort_keys=True),
        "manifest_json": json.dumps(_clean_json_val(man), sort_keys=True) if man else None,
        "result_json": json.dumps(_clean_json_val(res), sort_keys=True) if res else None,
        "score_json": json.dumps(_clean_json_val(sc), sort_keys=True) if sc else None,
        "synced_ts": now_ts,
    }


def _is_run_dir(d: Path) -> bool:
    if not d.is_dir() or d.name.startswith((".", "_")):
        return False
    return any((d / f).is_file() for f in ("manifest.json", "metrics.jsonl", "score.json", "result.json"))


def sync_project(root: Path, db_path: Path, *, runs_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Ingest all run directories under `root` into `db_path` idempotently."""
    root_p = Path(root).resolve()
    rdir = _discover_runs_dir(root_p, runs_dir)
    db_p = Path(db_path)
    if not db_p.is_absolute():
        db_p = (root_p / db_p).resolve()
    db_p.parent.mkdir(parents=True, exist_ok=True)

    run_dirs = sorted(d for d in rdir.iterdir() if _is_run_dir(d)) if rdir.is_dir() else []
    now_ts = round(time.time(), 3)
    steps_upserted = 0
    metrics_upserted = 0
    skipped_lines = 0
    synced_ids: List[str] = []

    conn = sqlite3.connect(str(db_p))
    try:
        init_db(conn)
        with conn:
            for d in run_dirs:
                row = _extract_run_row(d, now_ts)
                rid = row["run_id"]
                synced_ids.append(rid)
                conn.execute(
                    """
                    INSERT INTO runs (
                        run_id, name, state, created_at, created_ts, ended_at, ended_ts, duration_s,
                        seed, source_hash, git_commit, frozen_hash, launched_by, target,
                        metric_name, metric_direction, trainer_value, verified_score, score_status,
                        independently_scored, constraints_ok, checkpoint_sha256, discrepancy,
                        tags_json, manifest_json, result_json, score_json, synced_ts
                    ) VALUES (
                        :run_id, :name, :state, :created_at, :created_ts, :ended_at, :ended_ts, :duration_s,
                        :seed, :source_hash, :git_commit, :frozen_hash, :launched_by, :target,
                        :metric_name, :metric_direction, :trainer_value, :verified_score, :score_status,
                        :independently_scored, :constraints_ok, :checkpoint_sha256, :discrepancy,
                        :tags_json, :manifest_json, :result_json, :score_json, :synced_ts
                    )
                    ON CONFLICT(run_id) DO UPDATE SET
                        name = excluded.name,
                        state = excluded.state,
                        created_at = excluded.created_at,
                        created_ts = excluded.created_ts,
                        ended_at = excluded.ended_at,
                        ended_ts = excluded.ended_ts,
                        duration_s = excluded.duration_s,
                        seed = excluded.seed,
                        source_hash = excluded.source_hash,
                        git_commit = excluded.git_commit,
                        frozen_hash = excluded.frozen_hash,
                        launched_by = excluded.launched_by,
                        target = excluded.target,
                        metric_name = excluded.metric_name,
                        metric_direction = excluded.metric_direction,
                        trainer_value = excluded.trainer_value,
                        verified_score = excluded.verified_score,
                        score_status = excluded.score_status,
                        independently_scored = excluded.independently_scored,
                        constraints_ok = excluded.constraints_ok,
                        checkpoint_sha256 = excluded.checkpoint_sha256,
                        discrepancy = excluded.discrepancy,
                        tags_json = excluded.tags_json,
                        manifest_json = excluded.manifest_json,
                        result_json = excluded.result_json,
                        score_json = excluded.score_json,
                        synced_ts = excluded.synced_ts
                    """,
                    row,
                )

                per_step, skipped = _parse_metrics_jsonl(d / "metrics.jsonl")
                skipped_lines += skipped
                for step in sorted(per_step):
                    entry = per_step[step]
                    vals = entry["values"]
                    conn.execute(
                        """
                        INSERT INTO metric_steps (run_id, step, epoch, ts, metrics_json)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(run_id, step) DO UPDATE SET
                            epoch = excluded.epoch,
                            ts = excluded.ts,
                            metrics_json = excluded.metrics_json
                        """,
                        (rid, step, entry["epoch"], entry["ts"], json.dumps(_clean_json_val(vals), sort_keys=True)),
                    )
                    steps_upserted += 1
                    for mk, mv in sorted(vals.items()):
                        if _is_finite_num(mv):
                            fval: Optional[float] = float(mv)
                            raw_v: Optional[str] = None
                        else:
                            fval = None
                            raw_v = str(_clean_json_val(mv))
                        conn.execute(
                            """
                            INSERT INTO metrics (run_id, step, metric_key, value, raw_value, epoch, ts)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(run_id, step, metric_key) DO UPDATE SET
                                value = excluded.value,
                                raw_value = excluded.raw_value,
                                epoch = excluded.epoch,
                                ts = excluded.ts
                            """,
                            (rid, step, mk, fval, raw_v, entry["epoch"], entry["ts"]),
                        )
                        metrics_upserted += 1

            meta_rows = [
                ("schema_version", SCHEMA_VERSION),
                ("root", str(root_p)),
                ("runs_dir", str(rdir)),
                ("last_sync_ts", str(now_ts)),
                ("runs_synced", str(len(synced_ids))),
            ]
            conn.executemany(
                "INSERT INTO sync_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                meta_rows,
            )

        total_runs = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        total_steps = conn.execute("SELECT COUNT(*) FROM metric_steps").fetchone()[0]
        total_metrics = conn.execute("SELECT COUNT(*) FROM metrics").fetchone()[0]
    finally:
        conn.close()

    return {
        "ok": True,
        "schema": SCHEMA_VERSION,
        "root": str(root_p),
        "runs_dir": str(rdir),
        "db": str(db_p),
        "runs_synced": len(synced_ids),
        "run_ids": synced_ids,
        "steps_upserted": steps_upserted,
        "metrics_upserted": metrics_upserted,
        "skipped_lines": skipped_lines,
        "totals": {
            "runs": int(total_runs),
            "metric_steps": int(total_steps),
            "metrics": int(total_metrics),
        },
    }


def query_leaderboard(db_path: Path, *, limit: int = 20) -> List[Dict[str, Any]]:
    """Query synced runs ordered by independent verification status and timestamp."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT run_id, name, state, seed, metric_name, metric_direction,
                   trainer_value, verified_score, score_status, independently_scored,
                   constraints_ok, discrepancy, duration_s, checkpoint_sha256
            FROM runs
            ORDER BY independently_scored DESC, created_ts DESC, run_id DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _run_push_fingerprint(r: sqlite3.Row, step_rows: List[sqlite3.Row]) -> str:
    h = hashlib.sha256()
    base = {
        "run_id": r["run_id"],
        "name": r["name"],
        "state": r["state"],
        "seed": r["seed"],
        "source_hash": r["source_hash"],
        "frozen_hash": r["frozen_hash"],
        "verified_score": r["verified_score"],
        "independently_scored": r["independently_scored"],
        "checkpoint_sha256": r["checkpoint_sha256"],
    }
    h.update(json.dumps(base, sort_keys=True).encode("utf-8"))
    for sr in step_rows:
        h.update(f"\n{sr['step']}:{sr['metrics_json']}".encode("utf-8"))
    return h.hexdigest()


def push_to_trackio(
    db_path: Path,
    project: str,
    *,
    run_ids: Optional[List[str]] = None,
    space_id: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Optionally push synced runs from the SQLite warehouse to Trackio (dynamically imports `trackio`).

    Tracks pushed run fingerprints in `pushed_runs` so repeat invocations are strictly idempotent
    (skipping runs whose metrics and verified score have not changed unless `force=True`).
    """
    try:
        trackio = importlib.import_module("trackio")
    except ImportError:
        return {
            "ok": False,
            "pushed": 0,
            "skipped": 0,
            "project": project,
            "space_id": space_id,
            "error": (
                "optional package 'trackio' is not installed; install it inside an isolated uv environment "
                "(e.g. `uv run --with trackio python tools/sync_trackio.py --root . --db runs/metrics.sqlite "
                f"--push-trackio --project {project}`)"
            ),
        }

    space_key = str(space_id or "").strip()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    pushed_runs: List[str] = []
    skipped_runs: List[str] = []
    logged_steps = 0
    try:
        init_db(conn)
        if run_ids:
            placeholders = ",".join("?" for _ in run_ids)
            runs = conn.execute(f"SELECT * FROM runs WHERE run_id IN ({placeholders}) ORDER BY run_id", run_ids).fetchall()
        else:
            runs = conn.execute("SELECT * FROM runs ORDER BY run_id").fetchall()
        for r in runs:
            rid = r["run_id"]
            step_rows = conn.execute(
                "SELECT step, metrics_json FROM metric_steps WHERE run_id = ? ORDER BY step ASC",
                (rid,),
            ).fetchall()
            fp = _run_push_fingerprint(r, step_rows)
            if not force:
                prev = conn.execute(
                    "SELECT content_hash FROM pushed_runs WHERE run_id = ? AND project = ? AND space_id = ?",
                    (rid, project, space_key),
                ).fetchone()
                if prev is not None and prev["content_hash"] == fp:
                    skipped_runs.append(rid)
                    continue

            cfg: Dict[str, Any] = {
                "run_id": rid,
                "state": r["state"],
                "seed": r["seed"],
                "source_hash": r["source_hash"],
                "frozen_hash": r["frozen_hash"],
                "independently_scored": bool(r["independently_scored"]),
            }
            if r["checkpoint_sha256"]:
                cfg["checkpoint_sha256"] = r["checkpoint_sha256"]
            init_kwargs: Dict[str, Any] = {"project": project, "name": r["name"] or rid, "config": cfg}
            if space_key:
                init_kwargs["space_id"] = space_key
            trackio.init(**init_kwargs)
            try:
                for sr in step_rows:
                    payload = json.loads(sr["metrics_json"])
                    numeric = {k: float(v) for k, v in payload.items() if _is_finite_num(v)}
                    if numeric:
                        numeric["step"] = int(sr["step"])
                        trackio.log(numeric)
                        logged_steps += 1
                if r["verified_score"] is not None:
                    mkey = f"verified/{r['metric_name'] or 'score'}"
                    trackio.log({mkey: float(r["verified_score"])})
            finally:
                trackio.finish()
            with conn:
                conn.execute(
                    """
                    INSERT INTO pushed_runs (run_id, project, space_id, content_hash, pushed_ts)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(run_id, project, space_id) DO UPDATE SET
                        content_hash = excluded.content_hash,
                        pushed_ts = excluded.pushed_ts
                    """,
                    (rid, project, space_key, fp, round(time.time(), 3)),
                )
            pushed_runs.append(rid)
    finally:
        conn.close()

    return {
        "ok": True,
        "project": project,
        "space_id": space_key or None,
        "pushed": len(pushed_runs),
        "skipped": len(skipped_runs),
        "run_ids": pushed_runs,
        "skipped_run_ids": skipped_runs,
        "logged_steps": logged_steps,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Sync nn-training-harness runs into SQLite (and optionally Trackio).")
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--db", default="runs/metrics.sqlite", help="SQLite DB path (relative to --root if not absolute)")
    ap.add_argument("--runs-dir", help="Optional override for runs directory")
    ap.add_argument("--push-trackio", action="store_true", help="Mirror synced runs to Trackio (imports trackio lazily)")
    ap.add_argument("--project", help="Trackio project name (default: project root directory name)")
    ap.add_argument("--space-id", help="Optional Hugging Face Space ID (e.g. username/my-space) for Trackio sync")
    ap.add_argument("--force-push", action="store_true", help="Re-push runs to Trackio even if unchanged since last push")
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    a = ap.parse_args(argv)

    root = Path(a.root).resolve()
    runs_override = Path(a.runs_dir) if a.runs_dir else None
    res = sync_project(root, Path(a.db), runs_dir=runs_override)

    exit_code = 0
    if a.push_trackio:
        proj_name = str(a.project or root.name or "nn-training-harness")
        push_res = push_to_trackio(
            Path(res["db"]),
            proj_name,
            run_ids=res["run_ids"],
            space_id=a.space_id,
            force=bool(a.force_push),
        )
        res["trackio"] = push_res
        if not push_res.get("ok"):
            res["ok"] = False
            exit_code = 1

    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print(
            f"Synced {res['runs_synced']} run(s), {res['steps_upserted']} step(s), "
            f"{res['metrics_upserted']} metric point(s) -> {res['db']}"
        )
        if "trackio" in res:
            tr = res["trackio"]
            if tr.get("ok"):
                print(
                    f"Pushed {tr['pushed']} run(s) (skipped {tr.get('skipped', 0)} unchanged, "
                    f"{tr['logged_steps']} step(s)) to Trackio project '{tr['project']}'"
                )
            else:
                sys.stderr.write(f"Trackio push failed: {tr.get('error')}\n")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
