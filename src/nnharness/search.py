"""Bounded search topologies, negative-result memory, MAP-Elites & multi-GPU scheduling (Tier 5).

Pure stdlib, Python 3.8+. Every advanced topology (`branch_on_stall`, `map_elites`,
`parallel_gpus`) is strictly opt-in so linear-ratchet defaults remain untouched until
validated on held-out tasks (Codex Rank 10).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


# ------------------------------------------------------------------ 1. Negative-Result / Failure Memory
class FailureMemory:
    """Searchable append-only JSONL index of negative experimental results (Codex Rank 10).

    Records (condition, failed_change, evidence, transfer_limits, commit, iter, tags) so fresh
    sessions avoid re-testing known dead ends (e.g., 5-min dropout/EMA traps in fixed-time runs).
    """

    def __init__(self, path: Path):
        self.path = Path(path)

    def record(
        self,
        *,
        condition: str,
        failed_change: str,
        evidence: str,
        transfer_limits: str = "specific to declared budget/regime; re-test if compute horizon changes",
        commit: Optional[str] = None,
        iteration: Optional[int] = None,
        tags: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        row = {
            "schema": "nnharness.failure_memory/v1",
            "ts": round(time.time(), 3),
            "condition": str(condition).strip()[:300],
            "failed_change": str(failed_change).strip()[:300],
            "evidence": str(evidence).strip()[:400],
            "transfer_limits": str(transfer_limits).strip()[:300],
            "commit": commit,
            "iteration": iteration,
            "tags": sorted({str(t).lower() for t in (tags or ()) if str(t).strip()}),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        return row

    def all_rows(self) -> List[Dict[str, Any]]:
        if not self.path.is_file():
            return []
        rows: List[Dict[str, Any]] = []
        for ln in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                d = json.loads(s)
                if isinstance(d, dict):
                    rows.append(d)
            except ValueError:
                pass
        return rows

    def query(self, text: str = "", *, tags: Optional[Sequence[str]] = None, limit: int = 5) -> List[Dict[str, Any]]:
        """Rank stored negative results by token/tag overlap (most recent breaks ties)."""
        tokens = set(re.findall(r"[a-z0-9_]+", (text or "").lower()))
        want_tags = {str(t).lower() for t in (tags or ()) if str(t).strip()}
        scored: List[Tuple[int, float, Dict[str, Any]]] = []
        for row in self.all_rows():
            blob = " ".join([
                str(row.get("condition", "")),
                str(row.get("failed_change", "")),
                str(row.get("evidence", "")),
                " ".join(row.get("tags") or []),
            ]).lower()
            row_toks = set(re.findall(r"[a-z0-9_]+", blob))
            row_tags = set(row.get("tags") or [])
            overlap = len(tokens & row_toks) + 3 * len(want_tags & row_tags)
            if not tokens and not want_tags:
                overlap = 1
            if overlap > 0:
                scored.append((overlap, float(row.get("ts") or 0.0), row))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [r for _, _, r in scored[:max(1, limit)]]


# ------------------------------------------------------------------ 2. Bounded Post-Stall Branching
class PostStallBrancher:
    """Try at most `max_branches` (default 2) competing hypotheses ONLY after a declared stall (Codex Rank 10)."""

    def __init__(self, *, stall_threshold: int = 3, max_branches: int = 2,
                 branch_budget_runs: int = 6, direction: str = "minimize"):
        self.stall_threshold = max(1, int(stall_threshold))
        self.max_branches = max(1, min(int(max_branches), 4))
        self.branch_budget_runs = max(1, int(branch_budget_runs))
        self.direction = direction
        self.branches: Dict[str, Dict[str, Any]] = {}
        self.active = False

    def should_branch(self, stall_count: int) -> bool:
        return (not self.active) and int(stall_count) >= self.stall_threshold

    def open_branches(self, base_commit: str, hypotheses: Sequence[str]) -> List[str]:
        if len(hypotheses) == 0:
            return []
        self.branches = {}
        ids: List[str] = []
        for idx, hyp in enumerate(hypotheses[:self.max_branches], 1):
            bid = f"branch-{idx}"
            self.branches[bid] = {
                "id": bid,
                "base_commit": base_commit,
                "hypothesis": str(hyp),
                "runs_used": 0,
                "scores": [],
                "commits": [],
                "best_score": None,
                "best_commit": None,
                "best_qualified": None,
                "status": "open",
            }
            ids.append(bid)
        self.active = True
        return ids

    def next_open_branch(self) -> Optional[Dict[str, Any]]:
        """Return the open branch with the fewest runs used (round-robin bounded exploration)."""
        if not self.active:
            return None
        open_bs = [b for b in self.branches.values() if b["runs_used"] < self.branch_budget_runs]
        if not open_bs:
            return None
        open_bs.sort(key=lambda b: (b["runs_used"], b["id"]))
        return open_bs[0]

    def all_complete(self) -> bool:
        return bool(self.branches) and all(b["runs_used"] >= self.branch_budget_runs for b in self.branches.values())

    def record_branch_run(
        self,
        branch_id: str,
        score: float,
        commit: Optional[str] = None,
        *,
        qualified: bool = True,
        panel_scores: Optional[Dict[str, float]] = None,
        last_run: Optional[str] = None,
    ) -> Dict[str, Any]:
        b = self.branches[branch_id]
        if b["runs_used"] >= self.branch_budget_runs:
            raise RuntimeError(f"{branch_id} exceeded capped exploration budget ({self.branch_budget_runs} runs)")
        b["runs_used"] += 1
        val = float(score)
        if qualified:
            b["scores"].append(val)
        else:
            b.setdefault("unqualified_scores", []).append(val)
        if commit:
            b.setdefault("commits", []).append(commit)
            if qualified:
                cur_best = b.get("best_score")
                better = (
                    cur_best is None
                    or (val > cur_best if self.direction == "maximize" else val < cur_best)
                )
                if better:
                    b["best_score"] = val
                    b["best_commit"] = commit
                    if panel_scores is not None:
                        b["best_qualified"] = {
                            "score": val,
                            "commit": commit,
                            "scores": dict(panel_scores),
                            "run": last_run,
                        }
        if b["runs_used"] >= self.branch_budget_runs:
            b["status"] = "budget_complete"
        return b

    def record_branch_failure(self, branch_id: str, reason: str = "") -> Dict[str, Any]:
        """Consume one capped branch attempt when an iteration fails without producing a score."""
        b = self.branches[branch_id]
        if b["runs_used"] >= self.branch_budget_runs:
            raise RuntimeError(f"{branch_id} exceeded capped exploration budget ({self.branch_budget_runs} runs)")
        b["runs_used"] += 1
        if reason:
            b.setdefault("failures", []).append(str(reason)[:200])
        if b["runs_used"] >= self.branch_budget_runs:
            b["status"] = "budget_complete"
        return b

    def select_winner(self, baseline_mean: float, margin: float = 0.0) -> Dict[str, Any]:
        """Pick the best branch if and only if it beats baseline by > margin; otherwise revert all."""
        sign = 1.0 if self.direction == "maximize" else -1.0
        best_id, best_gain, best_mean = None, float("-inf"), None
        for bid, b in self.branches.items():
            bq = b.get("best_qualified")
            if isinstance(bq, dict) and bq.get("score") is not None:
                m = float(bq["score"])
            elif b["scores"]:
                m = sum(b["scores"]) / float(len(b["scores"]))
            else:
                continue
            gain = sign * (m - baseline_mean)
            if gain > best_gain:
                best_id, best_gain, best_mean = bid, gain, m
        self.active = False
        if best_id is not None and best_gain > margin:
            wb = self.branches[best_id]
            bq = wb.get("best_qualified") if isinstance(wb.get("best_qualified"), dict) else None
            out: Dict[str, Any] = {
                "decision": "keep_branch",
                "winner": best_id,
                "winner_commit": (bq or {}).get("commit") or wb.get("best_commit"),
                "mean": best_mean,
                "gain": round(best_gain, 6),
            }
            if bq is not None:
                out["winner_scores"] = dict(bq.get("scores") or {})
                out["winner_run"] = bq.get("run")
            return out
        return {"decision": "revert_all", "winner": None, "best_gain": round(best_gain, 6) if best_id else 0.0}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stall_threshold": self.stall_threshold,
            "max_branches": self.max_branches,
            "branch_budget_runs": self.branch_budget_runs,
            "direction": self.direction,
            "active": self.active,
            "branches": self.branches,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PostStallBrancher":
        obj = cls(
            stall_threshold=int(data.get("stall_threshold", 3)),
            max_branches=int(data.get("max_branches", 2)),
            branch_budget_runs=int(data.get("branch_budget_runs", 6)),
            direction=str(data.get("direction", "minimize")),
        )
        obj.active = bool(data.get("active", False))
        obj.branches = {k: dict(v) for k, v in (data.get("branches") or {}).items()}
        return obj


# ------------------------------------------------------------------ 3. Multi-Island MAP-Elites Archive
class MapElitesArchive:
    """Multi-island MAP-Elites quality-diversity grid (OpenEvolve v0.4.1 / ShinkaEvolve inspired).

    Maintains `num_islands` independent grids keyed by discrete behavioral descriptors
    (e.g., `(runtime_bin, memory_bin)`), rejects duplicate AST/code hashes, and performs
    periodic ring migration across islands to escape single-lineage local optima.
    """

    def __init__(self, *, num_islands: int = 3, direction: str = "minimize", migration_interval: int = 10):
        self.num_islands = max(1, int(num_islands))
        self.direction = direction
        self.migration_interval = max(1, int(migration_interval))
        self.islands: List[Dict[Tuple[int, ...], Dict[str, Any]]] = [{} for _ in range(self.num_islands)]
        self.seen_hashes = set()
        self.insertions = 0

    def _better(self, new_val: float, old_val: float) -> bool:
        return (new_val > old_val) if self.direction == "maximize" else (new_val < old_val)

    def add(
        self,
        *,
        island: int,
        descriptor: Tuple[int, ...],
        score: float,
        code_hash: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Attempt insertion into `island` cell `descriptor`. Rejects duplicate code_hash."""
        idx = int(island) % self.num_islands
        cell = tuple(int(x) for x in descriptor)
        if code_hash in self.seen_hashes:
            return {"accepted": False, "reason": "duplicate_code_hash", "island": idx, "cell": cell}
        self.seen_hashes.add(code_hash)
        self.insertions += 1
        grid = self.islands[idx]
        cur = grid.get(cell)
        entry = {"score": float(score), "code_hash": code_hash, "cell": list(cell), "payload": dict(payload)}
        accepted = cur is None or self._better(float(score), float(cur["score"]))
        if accepted:
            grid[cell] = entry
        migrated = 0
        if self.num_islands > 1 and self.insertions % self.migration_interval == 0:
            migrated = self.migrate()
        return {"accepted": accepted, "island": idx, "cell": list(cell), "migrated": migrated}

    def migrate(self) -> int:
        """Ring-migrate the top elite from island i to island (i + 1) % num_islands."""
        if self.num_islands < 2:
            return 0
        moved = 0
        snapshots = []
        for grid in self.islands:
            if not grid:
                snapshots.append(None)
                continue
            best = max(grid.values(), key=lambda e: e["score"] if self.direction == "maximize" else -e["score"])
            snapshots.append(best)
        for i, elite in enumerate(snapshots):
            if elite is None:
                continue
            dst = self.islands[(i + 1) % self.num_islands]
            cell = tuple(elite["cell"])
            cur = dst.get(cell)
            if cur is None or self._better(elite["score"], cur["score"]):
                dst[cell] = dict(elite)
                moved += 1
        return moved

    def select_parent(self, island: int) -> Optional[Dict[str, Any]]:
        """Select the top elite from `island`, falling back to the best elite overall."""
        idx = int(island) % self.num_islands
        grid = self.islands[idx]
        if grid:
            return max(grid.values(), key=lambda e: e["score"] if self.direction == "maximize" else -e["score"])
        return self.best_overall()

    def best_overall(self) -> Optional[Dict[str, Any]]:
        elites = [e for g in self.islands for e in g.values()]
        if not elites:
            return None
        return max(elites, key=lambda e: e["score"] if self.direction == "maximize" else -e["score"])

    def summary(self) -> Dict[str, Any]:
        return {
            "num_islands": self.num_islands,
            "insertions": self.insertions,
            "unique_hashes": len(self.seen_hashes),
            "cells_filled_per_island": [len(g) for g in self.islands],
            "best": self.best_overall(),
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "num_islands": self.num_islands,
            "direction": self.direction,
            "migration_interval": self.migration_interval,
            "insertions": self.insertions,
            "seen_hashes": sorted(self.seen_hashes),
            "islands": [list(g.values()) for g in self.islands],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MapElitesArchive":
        obj = cls(
            num_islands=int(data.get("num_islands", 3)),
            direction=str(data.get("direction", "minimize")),
            migration_interval=int(data.get("migration_interval", 10)),
        )
        obj.insertions = int(data.get("insertions", 0))
        obj.seen_hashes = set(data.get("seen_hashes") or [])
        raw_islands = data.get("islands") or []
        for idx, entries in enumerate(raw_islands[:obj.num_islands]):
            for e in entries:
                cell = tuple(int(x) for x in e.get("cell") or ())
                obj.islands[idx][cell] = dict(e)
        return obj


# ------------------------------------------------------------------ 4. Multi-GPU Parallel Slot Pool
class GpuSlotPool:
    """Thread-safe GPU slot scheduler for parallel seed-panel or multi-branch dispatch."""

    def __init__(self, gpus: Sequence[int]):
        self._all = list(dict.fromkeys(int(g) for g in gpus))
        self._free = list(self._all)
        self._cond = threading.Condition()

    @property
    def capacity(self) -> int:
        return len(self._all)

    def acquire(self, timeout: Optional[float] = None) -> Optional[int]:
        with self._cond:
            deadline = (time.monotonic() + timeout) if timeout is not None else None
            while not self._free:
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return None
                    self._cond.wait(rem)
                else:
                    self._cond.wait()
            return self._free.pop(0)

    def release(self, gpu: int) -> None:
        with self._cond:
            if gpu in self._all and gpu not in self._free:
                self._free.append(gpu)
                self._cond.notify()


def code_fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
