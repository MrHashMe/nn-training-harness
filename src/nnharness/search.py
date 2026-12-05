"""Bounded search topologies, negative-result memory, MAP-Elites, multi-GPU scheduling,
and v3.0 SOTA search intelligence (UCT Draft-Debug-Improve tree, AST NoveltyFilter,
UCB1 BanditModelRouter, artifact feedback, bounded context, LessonStore, AsyncPlanPrefetcher).

Pure stdlib, Python 3.8+. Every advanced topology (`branch_on_stall`, `map_elites`,
`tree`, `parallel_gpus`) is strictly opt-in so linear-ratchet defaults remain untouched until
validated on held-out tasks.
"""
from __future__ import annotations

import ast
import bisect
import builtins
import concurrent.futures
import hashlib
import inspect
import json
import math
import operator
import os
import random
import re
import statistics
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        fv = float(val)
        return int(fv) if math.isfinite(fv) else default
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        fv = float(val)
        return fv if math.isfinite(fv) else default
    except (TypeError, ValueError):
        return default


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
        val_opt = _finite_float(score)
        if val_opt is None:
            raise ValueError(f"branch score must be a finite real number, got {score!r}")
        b["runs_used"] += 1
        val = float(val_opt)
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
        self.seen_hashes: Set[str] = set()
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
        fscore = _finite_float(score)
        if fscore is None:
            return {"accepted": False, "reason": "non_finite_score", "island": idx, "cell": list(cell)}
        if code_hash in self.seen_hashes:
            return {"accepted": False, "reason": "duplicate_code_hash", "island": idx, "cell": cell}
        self.seen_hashes.add(code_hash)
        self.insertions += 1
        grid = self.islands[idx]
        cur = grid.get(cell)
        entry = {"score": fscore, "code_hash": code_hash, "cell": list(cell), "payload": dict(payload)}
        accepted = cur is None or self._better(fscore, float(cur["score"]))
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
        snapshots: List[Optional[Dict[str, Any]]] = []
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


def _finite_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    return fv if math.isfinite(fv) else None


def _truncate_str(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[:max_chars - 3].rstrip() + "..."


# ------------------------------------------------------------------ 5. UCT Draft-Debug-Improve Tree Search
class UctTreeSearch:
    """Best-first UCT tree search over explicit node states: draft, debug, improve, pruned.

    Matches AIDE / AIRA-dojo best-first Draft -> Debug -> Improve orchestration while keeping
    every score strictly owned by the harness's independent frozen evaluator.

    UCT score for active node v:
        U(v) = r_bar_v + exploration_c * sqrt(ln(N) / (n_v + 1))
    where r_bar_v is the min-max normalized reward in [0, 1] aligned with `direction`,
    n_v is direct expansions from v, and N = max(2, total_nodes).
    """

    VALID_STATES = ("draft", "debug", "improve", "pruned")

    def __init__(
        self,
        direction: str = "minimize",
        exploration_c: float = 1.414,
        debug_budget: int = 2,
        max_drafts: int = 3,
    ):
        d = str(direction).strip().lower()
        if d not in ("minimize", "maximize"):
            raise ValueError(f"direction must be 'minimize' or 'maximize', got {direction!r}")
        self.direction = d
        self.exploration_c = max(0.0, float(exploration_c))
        self.debug_budget = max(0, int(debug_budget))
        self.max_drafts = max(1, int(max_drafts))
        self.root_id: Optional[str] = None
        self._next_id = 0
        self.nodes: Dict[str, Dict[str, Any]] = {}

    def _better(self, a: float, b: float) -> bool:
        return (a > b) if self.direction == "maximize" else (a < b)

    def _alloc_id(self) -> str:
        nid = f"n{self._next_id}"
        self._next_id += 1
        return nid

    def add_root(self, commit: str, score: Optional[float], summary: str = "") -> str:
        """Register the campaign baseline root node and return its node ID."""
        if self.root_id is not None:
            raise ValueError(f"UctTreeSearch already has root {self.root_id}")
        nid = self._alloc_id()
        fscore = _finite_float(score)
        self.nodes[nid] = {
            "id": nid,
            "parent_id": None,
            "commit": str(commit or ""),
            "action": "root",
            "state": "draft",
            "score": fscore,
            "crashed": False,
            "error_artifact": "",
            "summary": str(summary or "")[:400],
            "visits": 0,
            "debug_attempts": 0,
            "debug_resolved": False,
            "debug_root_id": None,
            "active_debug_node": None,
            "resolved_by": None,
            "children": [],
            "depth": 0,
            "created_ts": round(time.time(), 3),
        }
        self.root_id = nid
        return nid

    def _score_bounds(self) -> Tuple[Optional[float], Optional[float]]:
        vals = [
            float(n["score"])
            for n in self.nodes.values()
            if (not n.get("crashed")) and _finite_float(n.get("score")) is not None
        ]
        if not vals:
            return None, None
        return min(vals), max(vals)

    def _normalize_score(self, score: Optional[float], lo: Optional[float], hi: Optional[float]) -> float:
        fv = _finite_float(score)
        if fv is None or lo is None or hi is None:
            return 0.0
        span = hi - lo
        if span <= 1e-12:
            return 0.5
        if self.direction == "maximize":
            return max(0.0, min(1.0, (fv - lo) / span))
        return max(0.0, min(1.0, (hi - fv) / span))

    def _node_mean_reward(self, node_id: str, lo: Optional[float], hi: Optional[float]) -> float:
        node = self.nodes[node_id]
        samples: List[float] = []
        if (not node.get("crashed")) and _finite_float(node.get("score")) is not None:
            samples.append(self._normalize_score(node["score"], lo, hi))
        for cid in node.get("children") or []:
            child = self.nodes.get(cid)
            if child is None:
                continue
            if (not child.get("crashed")) and _finite_float(child.get("score")) is not None:
                samples.append(self._normalize_score(child["score"], lo, hi))
            elif child.get("state") == "pruned":
                resolved_by = child.get("resolved_by")
                if resolved_by and resolved_by in self.nodes:
                    rec = self.nodes[resolved_by]
                    if _finite_float(rec.get("score")) is not None:
                        samples.append(self._normalize_score(rec["score"], lo, hi))
                        continue
                samples.append(0.0)
        if not samples:
            return 0.5
        return sum(samples) / float(len(samples))

    def _uct_value(self, node_id: str, total_n: int, lo: Optional[float], hi: Optional[float]) -> float:
        node = self.nodes[node_id]
        r_bar = self._node_mean_reward(node_id, lo, hi)
        visits = max(0, int(node.get("visits", 0)))
        explore = self.exploration_c * math.sqrt(math.log(float(max(2, total_n))) / float(visits + 1))
        return r_bar + explore

    def _resolve_commit(self, node_id: str) -> str:
        cur: Optional[str] = node_id
        seen: Set[str] = set()
        while cur and cur in self.nodes and cur not in seen:
            seen.add(cur)
            c = str(self.nodes[cur].get("commit") or "")
            if c:
                return c
            cur = self.nodes[cur].get("parent_id")
        return ""

    def _debug_chain_nodes(self, debug_root_id: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for n in self.nodes.values():
            if n["id"] == debug_root_id or n.get("debug_root_id") == debug_root_id:
                if n.get("crashed"):
                    out.append(n)
        return out

    def _promising_debug_candidates(self, lo: Optional[float], hi: Optional[float]) -> List[Tuple[float, int, int, Dict[str, Any], Dict[str, Any]]]:
        """Collect active crashed debug chains still within `debug_budget`, ranked by parent quality."""
        if self.debug_budget <= 0:
            return []
        candidates: List[Tuple[float, int, int, Dict[str, Any], Dict[str, Any]]] = []
        seen_roots: Set[str] = set()
        for node in self.nodes.values():
            if node.get("state") != "debug" or not node.get("crashed"):
                continue
            dr_id = node.get("debug_root_id") or node["id"]
            if dr_id in seen_roots:
                continue
            droot = self.nodes.get(dr_id)
            if droot is None:
                continue
            if droot.get("debug_resolved") or int(droot.get("debug_attempts", 0)) >= self.debug_budget:
                continue
            seen_roots.add(dr_id)
            # Pick the latest active crashed node in this debug chain
            active_id = droot.get("active_debug_node")
            head = self.nodes.get(active_id) if active_id else None
            if head is None or head.get("state") != "debug":
                chain = [c for c in self._debug_chain_nodes(dr_id) if c.get("state") == "debug"]
                head = chain[-1] if chain else droot
            # Rank by parent quality (how promising the crashed branch is)
            p_id = droot.get("parent_id")
            parent_reward = 0.5
            if p_id and p_id in self.nodes:
                p_node = self.nodes[p_id]
                if _finite_float(p_node.get("score")) is not None:
                    parent_reward = self._normalize_score(p_node["score"], lo, hi)
                else:
                    parent_reward = self._node_mean_reward(p_id, lo, hi)
            attempts = int(droot.get("debug_attempts", 0))
            order_idx = int(head["id"][1:]) if head["id"].startswith("n") and head["id"][1:].isdigit() else 0
            candidates.append((parent_reward, -attempts, order_idx, head, droot))
        candidates.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
        return candidates

    def next_action(self) -> Dict[str, Any]:
        """Select next search action: prioritize crashed promising nodes within debug_budget, then UCT."""
        if not self.nodes:
            return {"action": "draft", "parent_id": "", "parent_commit": "", "debug_context": ""}
        lo, hi = self._score_bounds()

        # 1. Prioritize crashed promising nodes within debug_budget
        debug_cands = self._promising_debug_candidates(lo, hi)
        if debug_cands:
            _, _, _, head, droot = debug_cands[0]
            err = str(head.get("error_artifact") or "").strip()
            if not err:
                err = str(droot.get("error_artifact") or head.get("summary") or "").strip()
            return {
                "action": "debug",
                "parent_id": head["id"],
                "parent_commit": self._resolve_commit(head["id"]),
                "debug_context": err,
                "debug_attempt": int(droot.get("debug_attempts", 0)) + 1,
                "debug_budget": self.debug_budget,
            }

        # 2. Best-first UCT over active non-crashed nodes
        active = [
            n for n in self.nodes.values()
            if n.get("state") in ("draft", "improve") and not n.get("crashed")
        ]
        if not active and self.root_id and self.root_id in self.nodes:
            active = [self.nodes[self.root_id]]
        total_n = max(2, len(self.nodes))
        scored: List[Tuple[float, float, int, Dict[str, Any]]] = []
        for n in active:
            u = self._uct_value(n["id"], total_n, lo, hi)
            own_r = self._normalize_score(n.get("score"), lo, hi)
            order_idx = int(n["id"][1:]) if n["id"].startswith("n") and n["id"][1:].isdigit() else 0
            scored.append((u, own_r, -order_idx, n))
        scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
        chosen_u, _, _, chosen = scored[0]
        action = "draft" if chosen.get("parent_id") is None else "improve"
        return {
            "action": action,
            "parent_id": chosen["id"],
            "parent_commit": self._resolve_commit(chosen["id"]),
            "debug_context": "",
            "uct_score": round(chosen_u, 6),
        }

    def record_node(
        self,
        *,
        parent_id: Optional[str],
        commit: str,
        action: str,
        score: Optional[float] = None,
        crashed: bool = False,
        error_artifact: str = "",
        summary: str = "",
    ) -> str:
        """Record an evaluated or crashed search node and update tree state transitions."""
        if parent_id is None:
            if self.root_id is None:
                return self.add_root(commit, score, summary=summary)
            parent_id = self.root_id
        if parent_id not in self.nodes:
            raise KeyError(f"Unknown parent_id: {parent_id!r}")

        parent = self.nodes[parent_id]
        act = str(action or "improve").strip().lower()
        fscore = _finite_float(score)
        is_crashed = bool(crashed)
        err_txt = str(error_artifact or "").strip()
        if score is not None and fscore is None:
            is_crashed = True
            if not err_txt:
                err_txt = "non-finite score"

        nid = self._alloc_id()
        depth = int(parent.get("depth", 0)) + 1
        node: Dict[str, Any] = {
            "id": nid,
            "parent_id": parent_id,
            "commit": str(commit or ""),
            "action": act,
            "state": "pruned",
            "score": fscore,
            "crashed": is_crashed,
            "error_artifact": err_txt[:2000],
            "summary": str(summary or "")[:400],
            "visits": 0,
            "debug_attempts": 0,
            "debug_resolved": False,
            "debug_root_id": None,
            "active_debug_node": None,
            "resolved_by": None,
            "children": [],
            "depth": depth,
            "created_ts": round(time.time(), 3),
        }

        self.nodes[nid] = node
        parent["children"].append(nid)
        parent["visits"] = int(parent.get("visits", 0)) + 1

        if act == "debug":
            dr_id = parent.get("debug_root_id") or parent_id
            droot = self.nodes[dr_id]
            droot["debug_attempts"] = int(droot.get("debug_attempts", 0)) + 1
            if (not is_crashed) and fscore is not None:
                node["state"] = "improve"
                droot["debug_resolved"] = True
                droot["resolved_by"] = nid
                droot["active_debug_node"] = None
                for cn in self._debug_chain_nodes(dr_id):
                    cn["state"] = "pruned"
                    cn["resolved_by"] = nid
            else:
                node["crashed"] = True
                node["debug_root_id"] = dr_id
                if int(droot["debug_attempts"]) >= self.debug_budget:
                    droot["active_debug_node"] = None
                    for cn in self._debug_chain_nodes(dr_id):
                        cn["state"] = "pruned"
                    node["state"] = "pruned"
                else:
                    node["state"] = "debug"
                    droot["active_debug_node"] = nid
        else:
            if is_crashed:
                if self.debug_budget > 0:
                    node["state"] = "debug"
                    node["debug_root_id"] = nid
                    node["active_debug_node"] = nid
                else:
                    node["state"] = "pruned"
            elif fscore is not None:
                node["state"] = "improve"
            else:
                node["state"] = "pruned"

        return nid

    def prune_node(self, node_id: str, reason: str = "") -> None:
        if node_id not in self.nodes:
            raise KeyError(f"Unknown node_id: {node_id!r}")
        self.nodes[node_id]["state"] = "pruned"
        if reason:
            self.nodes[node_id]["error_artifact"] = str(reason)[:2000]

    def best_node(self) -> Optional[Dict[str, Any]]:
        """Return a copy of the best non-crashed node with a finite score, or None."""
        best: Optional[Dict[str, Any]] = None
        for n in self.nodes.values():
            if n.get("crashed"):
                continue
            fv = _finite_float(n.get("score"))
            if fv is None:
                continue
            if best is None or self._better(fv, float(best["score"])):
                best = n
        return dict(best) if best is not None else None

    def tree_snapshot(self) -> Dict[str, Any]:
        """Return a JSON-serializable lineage snapshot for `webui.py` and diagnostics."""
        lo, hi = self._score_bounds()
        total_n = max(2, len(self.nodes))
        state_counts = {st: 0 for st in self.VALID_STATES}
        snap_nodes: List[Dict[str, Any]] = []
        edges: List[Dict[str, Any]] = []
        for n in self.nodes.values():
            st = str(n.get("state") or "pruned")
            state_counts[st] = state_counts.get(st, 0) + 1
            item = dict(n)
            item["children"] = list(n.get("children") or [])
            if st in ("draft", "improve") and not n.get("crashed"):
                item["uct_score"] = round(self._uct_value(n["id"], total_n, lo, hi), 6)
            else:
                item["uct_score"] = None
            snap_nodes.append(item)
            if n.get("parent_id") is not None:
                edges.append({
                    "source": n["parent_id"],
                    "target": n["id"],
                    "action": n.get("action") or "improve",
                    "state": st,
                })
        return {
            "schema": "nnharness.uct_tree/v1",
            "direction": self.direction,
            "exploration_c": self.exploration_c,
            "debug_budget": self.debug_budget,
            "root_id": self.root_id,
            "total_nodes": len(self.nodes),
            "state_counts": state_counts,
            "best": self.best_node(),
            "nodes": snap_nodes,
            "edges": edges,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": "nnharness.uct_tree/v1",
            "direction": self.direction,
            "exploration_c": self.exploration_c,
            "debug_budget": self.debug_budget,
            "max_drafts": self.max_drafts,
            "root_id": self.root_id,
            "next_id": self._next_id,
            "nodes": {k: dict(v, children=list(v.get("children") or [])) for k, v in self.nodes.items()},
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "UctTreeSearch":
        obj = cls(
            direction=str(data.get("direction", "minimize")),
            exploration_c=float(data.get("exploration_c", 1.414)),
            debug_budget=int(data.get("debug_budget", 2)),
            max_drafts=int(data.get("max_drafts", 3)),
        )
        obj.root_id = data.get("root_id")
        raw_nodes = data.get("nodes") or {}
        for k, v in raw_nodes.items():
            nd = dict(v)
            nd["children"] = list(v.get("children") or [])
            obj.nodes[str(k)] = nd
        obj._next_id = int(data.get("next_id", len(obj.nodes)))
        return obj


# ------------------------------------------------------------------ 6. Zero-Dep AST & Diff Novelty Filter
_BUILTIN_NAMES: Set[str] = set(dir(builtins)) | {"self", "cls"}


class _AstNormalizer(ast.NodeVisitor):
    """Deterministic alpha-normalizing AST pre-order tokenizer (Python 3.8+ pure stdlib)."""

    def __init__(self) -> None:
        self.tokens: List[str] = []
        self._id_map: Dict[str, str] = {}
        self._imported: Set[str] = set()

    def _canon(self, name: str) -> str:
        if name in _BUILTIN_NAMES or name in self._imported:
            return f"B:{name}"
        tok = self._id_map.get(name)
        if tok is None:
            tok = f"V{len(self._id_map)}"
            self._id_map[name] = tok
        return tok

    def _visit_body(self, body: Sequence[ast.stmt]) -> None:
        start = 0
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            start = 1  # Strip module/class/function docstring like comments
        for stmt in body[start:]:
            self.visit(stmt)

    def visit_Module(self, node: ast.Module) -> None:
        self.tokens.append("MOD")
        self._visit_body(node.body)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._imported.add(alias.asname or alias.name.split(".")[0])
            self.tokens.append(f"IMP:{alias.name}")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        for alias in node.names:
            self._imported.add(alias.asname or alias.name)
            self.tokens.append(f"FROM:{mod}:{alias.name}")

    def _visit_func(self, kind: str, node: Any) -> None:
        self.tokens.append(kind)
        self.tokens.append(self._canon(node.name))
        for dec in node.decorator_list:
            self.tokens.append("DEC")
            self.visit(dec)
        args = node.args
        all_args = list(getattr(args, "posonlyargs", [])) + list(args.args) + list(args.kwonlyargs)
        for a in all_args:
            self.tokens.append(f"ARG:{self._canon(a.arg)}")
        if args.vararg:
            self.tokens.append(f"VARARG:{self._canon(args.vararg.arg)}")
        if args.kwarg:
            self.tokens.append(f"KWARG:{self._canon(args.kwarg.arg)}")
        for d in args.defaults:
            self.tokens.append("DEFVAL")
            self.visit(d)
        for d in args.kw_defaults:
            if d is not None:
                self.tokens.append("KWDEFVAL")
                self.visit(d)
        self._visit_body(node.body)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func("DEF", node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func("ADEF", node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.tokens.append("CLASS")
        self.tokens.append(self._canon(node.name))
        for base in node.bases:
            self.visit(base)
        self._visit_body(node.body)

    def visit_Name(self, node: ast.Name) -> None:
        self.tokens.append(f"ID:{self._canon(node.id)}")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.visit(node.value)
        self.tokens.append(f"ATTR:{node.attr}")

    def visit_Constant(self, node: ast.Constant) -> None:
        v = node.value
        if v is None:
            self.tokens.append("C:NONE")
        elif isinstance(v, bool):
            self.tokens.append(f"C:BOOL:{v}")
        elif isinstance(v, (int, float)):
            self.tokens.append(f"C:NUM:{v!r}")
        elif isinstance(v, str):
            self.tokens.append(f"C:STR:{v[:40]}")
        else:
            self.tokens.append(f"C:{type(v).__name__}")

    def visit_keyword(self, node: ast.keyword) -> None:
        self.tokens.append(f"KW:{node.arg or '**'}")
        self.visit(node.value)

    def generic_visit(self, node: ast.AST) -> None:
        self.tokens.append(type(node).__name__)
        for child in ast.iter_child_nodes(node):
            self.visit(child)


class NoveltyFilter:
    """Zero-dep AST-normalized token + diff k-shingle (k=4) Jaccard novelty filter.

    Detects near-duplicate candidate patches (including variable/function renames, comment
    edits, and reformatting) BEFORE spending GPU time on evaluation.
    """

    def __init__(self, threshold: float = 0.88, *, k: int = 4):
        th = float(threshold)
        if not (0.0 < th <= 1.0):
            raise ValueError(f"threshold must be in (0.0, 1.0], got {threshold!r}")
        self.threshold = th
        self.k = max(1, int(k))
        self.entries: List[Dict[str, Any]] = []

    def _tokenize(self, text: str) -> List[str]:
        raw = str(text or "")
        if not raw.strip():
            return []
        # 1. Valid Python -> AST-normalized structural tokens (ignores comments/whitespace/renames)
        try:
            tree = ast.parse(raw)
            norm = _AstNormalizer()
            norm.visit(tree)
            if norm.tokens:
                return norm.tokens
        except (SyntaxError, ValueError, TypeError, RecursionError):
            pass

        # 2. Fallback: unified diff or non-Python code -> normalized non-whitespace tokens
        lines = raw.splitlines()
        is_diff = any(ln.startswith(("diff --git ", "@@ ", "+++ ", "--- ")) for ln in lines[:20])
        tokens: List[str] = []
        id_map: Dict[str, str] = {}
        for ln in lines:
            if is_diff and ln.startswith(("diff --git ", "index ", "--- ", "+++ ", "@@ ")):
                continue
            prefix = ""
            body = ln
            if is_diff and ln and ln[0] in ("+", "-"):
                prefix = ln[0]
                body = ln[1:]
            # Strip trailing line comments (# or //) outside simple string quotes
            body = re.sub(r"(?:^|\s)(?:#|//).*$", "", body).strip()
            if not body:
                continue
            for tok in re.findall(r"[A-Za-z_]\w*|\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|[^\s\w]", body):
                if re.fullmatch(r"[A-Za-z_]\w*", tok):
                    if tok in _BUILTIN_NAMES or tok in (
                        "def", "class", "return", "if", "elif", "else", "for", "while",
                        "import", "from", "as", "with", "try", "except", "finally",
                        "and", "or", "not", "in", "is", "None", "True", "False",
                        "int", "float", "void", "const", "struct", "auto", "let",
                    ):
                        t = f"{prefix}K:{tok}"
                    else:
                        if is_diff:
                            t = f"{prefix}W:{tok}"
                        else:
                            cid = id_map.get(tok)
                            if cid is None:
                                cid = f"V{len(id_map)}"
                                id_map[tok] = cid
                            t = f"{prefix}I:{cid}"
                else:
                    t = f"{prefix}{tok}"
                tokens.append(t)
        return tokens

    def fingerprint(self, text: str) -> List[str]:
        """Compute deterministic sorted unique k-shingle hashes for `text`."""
        tokens = self._tokenize(text)
        if not tokens:
            return []
        k = self.k
        shingles: Set[str] = set()
        if len(tokens) < k:
            raw_s = "\x1f".join(tokens)
            shingles.add(hashlib.blake2b(raw_s.encode("utf-8"), digest_size=8).hexdigest())
        else:
            for i in range(len(tokens) - k + 1):
                raw_s = "\x1f".join(tokens[i:i + k])
                shingles.add(hashlib.blake2b(raw_s.encode("utf-8"), digest_size=8).hexdigest())
        return sorted(shingles)

    @staticmethod
    def _jaccard(a_set: Set[str], b_set: Set[str]) -> float:
        if not a_set and not b_set:
            return 1.0
        if not a_set or not b_set:
            return 0.0
        inter = len(a_set & b_set)
        union = len(a_set | b_set)
        return float(inter) / float(union) if union else 0.0

    def similarity(self, a: str, b: str) -> float:
        """Jaccard similarity in [0.0, 1.0] over AST/diff k-shingles."""
        return self._jaccard(set(self.fingerprint(a)), set(self.fingerprint(b)))

    def check(self, text: str) -> Dict[str, Any]:
        """Check whether `text` is novel relative to all registered candidates."""
        if not self.entries:
            return {"novel": True, "max_similarity": 0.0, "most_similar": None}
        fp = set(self.fingerprint(text))
        max_sim = 0.0
        most_sim: Optional[str] = None
        for entry in self.entries:
            sim = self._jaccard(fp, set(entry.get("shingles") or ()))
            if sim > max_sim or (sim == max_sim and most_sim is None):
                max_sim = sim
                most_sim = str(entry.get("label") or "")
        novel = max_sim < self.threshold
        return {
            "novel": bool(novel),
            "max_similarity": round(max_sim, 6),
            "most_similar": most_sim,
        }

    def register(self, text: str, label: str) -> List[str]:
        """Add `text` under `label` to the novelty archive and return its fingerprint."""
        fp = self.fingerprint(text)
        self.entries.append({"label": str(label), "shingles": fp})
        return fp

    def check_and_register(self, text: str, label: str) -> Dict[str, Any]:
        """Check novelty and register automatically when novel."""
        res = self.check(text)
        if res["novel"]:
            self.register(text, label)
        return res

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": "nnharness.novelty_filter/v1",
            "threshold": self.threshold,
            "k": self.k,
            "entries": [{"label": e["label"], "shingles": list(e["shingles"])} for e in self.entries],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "NoveltyFilter":
        obj = cls(
            threshold=float(data.get("threshold", 0.88)),
            k=int(data.get("k", 4)),
        )
        for e in data.get("entries") or []:
            if isinstance(e, dict):
                obj.entries.append({
                    "label": str(e.get("label") or ""),
                    "shingles": [str(s) for s in (e.get("shingles") or [])],
                })
        return obj


# ------------------------------------------------------------------ 7. Discounted Rank-Normalized Thompson Model Router
class BanditModelRouter:
    """Role-tagged, rank/quantile-normalized discounted Thompson Sampling model router (Opp #22).

    Replaces stationary raw-scale UCB1 with scale-invariant rank-normalized `[0, 1]` rewards,
    exponential discounting (`gamma=0.92`) for non-stationary campaign regimes, and regime-conditioned
    Beta-Thompson Sampling (`early_explore`, `post_stall`, `exploit`, `default`) while maintaining
    100% API and serialization backwards compatibility.
    """

    REGIMES: Tuple[str, ...] = ("default", "early_explore", "post_stall", "exploit")

    def __init__(
        self,
        models: Sequence[str],
        exploration_c: float = 1.0,
        min_usd: float = 0.01,
        *,
        gamma: float = 0.92,
        seed: int = 20261205,
    ):
        clean: List[str] = []
        for m in models:
            s = str(m).strip()
            if s and s not in clean:
                clean.append(s)
        if not clean:
            raise ValueError("BanditModelRouter requires at least one non-empty model name")
        self.models: List[str] = clean
        self.exploration_c = max(0.0, float(exploration_c))
        self.min_usd = max(1e-6, float(min_usd))
        g = float(gamma)
        self.gamma = min(1.0, max(0.5, g if math.isfinite(g) else 0.92))
        self.seed = int(seed)
        self._draw_counter: int = 0
        self._stats: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._role_history: Dict[str, List[float]] = {}
        self._role_obs: Dict[str, List[Tuple[str, float]]] = {}

    @staticmethod
    def _empty_arm() -> Dict[str, Any]:
        return {
            "pulls": 0,
            "reward_sum": 0.0,
            "total_gain": 0.0,
            "total_usd": 0.0,
            "improvements": 0,
            "disc_alpha": 0.0,
            "disc_beta": 0.0,
            "disc_pulls": 0.0,
            "disc_reward_sum": 0.0,
        }

    def _role_key(self, role: str) -> str:
        return str(role or "improve").strip().lower() or "improve"

    def _role_stats(self, role: str) -> Dict[str, Dict[str, Any]]:
        rk = self._role_key(role)
        rstats = self._stats.setdefault(rk, {})
        for m in self.models:
            rstats.setdefault(m, self._empty_arm())
        return rstats

    def _recompute_discounted_posteriors(self, role_key: str) -> None:
        """Recompute scale-invariant rank/magnitude-normalized discounted Beta counts from role history."""
        obs = self._role_obs.get(role_key)
        if not obs:
            return
        rstats = self._role_stats(role_key)
        pos_vals = [r for _, r in obs if r > 0.0]
        pos_models = {m for m, r in obs if r > 0.0}
        max_v = max(pos_vals) if pos_vals else 0.0
        distinct_pos = len({round(v, 9) for v in pos_vals})
        n_pos = float(len(pos_vals))

        da_map: Dict[str, float] = {m: 0.0 for m in rstats}
        db_map: Dict[str, float] = {m: 0.0 for m in rstats}
        dp_map: Dict[str, float] = {m: 0.0 for m in rstats}

        n_obs = len(obs)
        g = self.gamma
        for idx, (m, r) in enumerate(obs):
            if m not in da_map:
                da_map[m] = 0.0
                db_map[m] = 0.0
                dp_map[m] = 0.0
            age = n_obs - 1 - idx
            w = g ** age
            if r <= 0.0 or max_v <= 0.0:
                u = 0.0
            elif distinct_pos == 1 and len(pos_models) == 1 and len(self.models) > 1:
                # Single positive arm seen so far: reward above 0 without starving uncalibrated arms
                u = 0.60
            else:
                less = sum(1 for v in pos_vals if v < r)
                equal = sum(1 for v in pos_vals if v == r)
                emp_cdf = (float(less) + 0.5 * float(equal)) / n_pos
                rel_mag = r / max_v
                u = min(1.0, max(0.02, 0.25 * emp_cdf + 0.75 * rel_mag))
            da_map[m] += w * u
            db_map[m] += w * (1.0 - u)
            dp_map[m] += w

        for m, arm in rstats.items():
            arm["disc_alpha"] = da_map.get(m, 0.0)
            arm["disc_beta"] = db_map.get(m, 0.0)
            arm["disc_pulls"] = dp_map.get(m, 0.0)
            arm["disc_reward_sum"] = da_map.get(m, 0.0)

    def _rank_normalize(self, role_key: str, raw_reward: float) -> float:
        """Map raw reward-per-dollar to scale-invariant `[0, 1]` score across observed role history."""
        if raw_reward <= 0.0:
            return 0.0
        hist = self._role_history.setdefault(role_key, [])
        pos_hist = [v for v in hist if v > 0.0]
        if not pos_hist:
            return 1.0
        max_v = max(max(pos_hist), raw_reward)
        less = sum(1 for v in pos_hist if v < raw_reward)
        equal = sum(1 for v in pos_hist if v == raw_reward)
        emp_cdf = (float(less) + 0.5 * float(equal)) / float(len(pos_hist))
        rel_mag = raw_reward / max_v if max_v > 0.0 else 0.0
        return min(1.0, max(0.02, 0.25 * emp_cdf + 0.75 * rel_mag))

    def select(self, role: str = "improve", *, regime: str = "default") -> str:
        """Choose next model for `role`: explore each arm once first, then discounted Thompson Sampling."""
        rk = self._role_key(role)
        rstats = self._role_stats(rk)
        for m in self.models:
            if int(rstats[m]["pulls"]) == 0:
                return m
        if len(self.models) == 1:
            return self.models[0]

        reg = str(regime or "default").strip().lower()
        if reg not in self.REGIMES:
            reg = "default"
        # Regime-conditioned posterior sharpness (higher kappa = tighter exploitation, lower = broader TS exploration)
        reg_mult = {
            "early_explore": 0.5,
            "post_stall": 0.4,
            "default": 1.0,
            "exploit": 2.0,
        }[reg]
        base_temp = max(0.25, self.exploration_c) if self.exploration_c > 0.0 else 0.05
        kappa = (6.0 * reg_mult) / base_temp
        ucb_c = (0.35 * self.exploration_c) / max(0.25, reg_mult)

        total_pulls = sum(int(rstats[m]["pulls"]) for m in self.models)
        log_n = math.log(float(max(2, total_pulls)))
        draw_id = self._draw_counter
        self._draw_counter += 1
        seed_blob = f"{self.seed}:{rk}:{reg}:{total_pulls}:{draw_id}".encode("utf-8")
        rng = random.Random(int.from_bytes(hashlib.blake2b(seed_blob, digest_size=8).digest(), "little"))

        best_model = self.models[0]
        best_sample = float("-inf")
        for m in self.models:
            arm = rstats[m]
            da = float(arm.get("disc_alpha", 0.0))
            db = float(arm.get("disc_beta", 0.0))
            dp = float(arm.get("disc_pulls", 0.0))
            if da == 0.0 and db == 0.0 and int(arm["pulls"]) > 0:
                # Backwards-compat reconstruction for legacy serialized routers without disc_alpha/disc_beta
                n_m = float(max(1, int(arm["pulls"])))
                mean_raw = float(arm["reward_sum"]) / n_m
                all_means = [float(rstats[x]["reward_sum"]) / float(max(1, int(rstats[x]["pulls"]))) for x in self.models]
                mx_m = max(all_means) if all_means else 0.0
                p_est = (mean_raw / mx_m) if mx_m > 0.0 else 0.0
                da = p_est * min(n_m, 10.0)
                db = (1.0 - p_est) * min(n_m, 10.0)
                dp = min(n_m, 10.0)
            a_post = max(1e-3, 1.0 + kappa * da)
            b_post = max(1e-3, 1.0 + kappa * db)
            ts_draw = rng.betavariate(a_post, b_post)
            ucb_bonus = ucb_c * math.sqrt(log_n / max(0.5, dp if dp > 0.0 else float(max(1, int(arm["pulls"])))))
            sample = ts_draw + ucb_bonus
            if sample > best_sample:
                best_sample = sample
                best_model = m
        return best_model

    def record(
        self,
        model: str,
        *,
        gain: float,
        usd: float,
        improved: bool,
        role: str = "improve",
    ) -> Dict[str, Any]:
        """Record an observed outcome (verified gain, dollar spend, improvement flag) for `model`."""
        m = str(model).strip()
        if not m:
            raise ValueError("model name must be non-empty")
        if m not in self.models:
            self.models.append(m)
        rk = self._role_key(role)
        rstats = self._role_stats(rk)
        arm = rstats.setdefault(m, self._empty_arm())

        fgain = _finite_float(gain)
        fusd = _finite_float(usd)
        eff_usd = max(self.min_usd, fusd if (fusd is not None and fusd >= 0.0) else self.min_usd)
        eff_gain = max(0.0, fgain if fgain is not None else 0.0) if improved else 0.0
        reward = eff_gain / eff_usd

        norm_r = self._rank_normalize(rk, reward)
        hist = self._role_history.setdefault(rk, [])
        hist.append(reward)
        if len(hist) > 256:
            del hist[:-256]

        obs = self._role_obs.setdefault(rk, [])
        obs.append((m, reward))
        if len(obs) > 256:
            del obs[:-256]

        arm["pulls"] = int(arm["pulls"]) + 1
        arm["reward_sum"] = float(arm["reward_sum"]) + reward
        arm["total_gain"] = float(arm["total_gain"]) + eff_gain
        arm["total_usd"] = float(arm["total_usd"]) + (fusd if (fusd is not None and fusd >= 0.0) else 0.0)
        if improved:
            arm["improvements"] = int(arm["improvements"]) + 1
        self._recompute_discounted_posteriors(rk)
        return {
            "model": m,
            "role": rk,
            "reward_per_usd": round(reward, 6),
            "normalized_reward": round(norm_r, 6),
            "pulls": arm["pulls"],
        }

    def summary(self) -> Dict[str, Any]:
        roles_out: Dict[str, Dict[str, Dict[str, Any]]] = {}
        tot_pulls = 0
        tot_gain = 0.0
        tot_usd = 0.0
        tot_imp = 0
        for rk, rstats in sorted(self._stats.items()):
            roles_out[rk] = {}
            for m in self.models:
                arm = rstats.get(m) or self._empty_arm()
                pulls = int(arm["pulls"])
                tot_pulls += pulls
                tot_gain += float(arm["total_gain"])
                tot_usd += float(arm["total_usd"])
                tot_imp += int(arm["improvements"])
                da = float(arm.get("disc_alpha", 0.0))
                db = float(arm.get("disc_beta", 0.0))
                roles_out[rk][m] = {
                    "pulls": pulls,
                    "mean_reward_per_usd": round(float(arm["reward_sum"]) / float(pulls), 6) if pulls else 0.0,
                    "discounted_win_prob": round((1.0 + da) / (2.0 + da + db), 4),
                    "total_gain": round(float(arm["total_gain"]), 6),
                    "total_usd": round(float(arm["total_usd"]), 6),
                    "improvements": int(arm["improvements"]),
                    "improve_rate": round(float(arm["improvements"]) / float(pulls), 4) if pulls else 0.0,
                }
        return {
            "models": list(self.models),
            "exploration_c": self.exploration_c,
            "min_usd": self.min_usd,
            "gamma": self.gamma,
            "policy": "discounted_rank_thompson",
            "roles": roles_out,
            "totals": {
                "pulls": tot_pulls,
                "total_gain": round(tot_gain, 6),
                "total_usd": round(tot_usd, 6),
                "improvements": tot_imp,
            },
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": "nnharness.bandit_router/v1",
            "models": list(self.models),
            "exploration_c": self.exploration_c,
            "min_usd": self.min_usd,
            "gamma": self.gamma,
            "seed": self.seed,
            "draw_counter": self._draw_counter,
            "role_history": {rk: list(vals) for rk, vals in self._role_history.items()},
            "role_obs": {rk: [[m, r] for m, r in obs] for rk, obs in self._role_obs.items()},
            "stats": {
                rk: {m: dict(arm) for m, arm in rstats.items()}
                for rk, rstats in self._stats.items()
            },
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BanditModelRouter":
        if not isinstance(data, dict):
            raise ValueError("BanditModelRouter.from_dict expects a dict")
        models = [str(m).strip() for m in (data.get("models") or []) if str(m or "").strip()]
        if not models:
            models = ["default"]
        obj = cls(
            models=models,
            exploration_c=_safe_float(data.get("exploration_c"), 1.0),
            min_usd=max(1e-6, _safe_float(data.get("min_usd"), 0.01)),
            gamma=_safe_float(data.get("gamma"), 0.92),
            seed=_safe_int(data.get("seed"), 20261205),
        )
        obj._draw_counter = max(0, _safe_int(data.get("draw_counter"), 0))
        raw_hist = data.get("role_history")
        if isinstance(raw_hist, dict):
            for rk, vals in raw_hist.items():
                if isinstance(vals, list):
                    obj._role_history[obj._role_key(rk)] = [
                        fv for fv in (_finite_float(v) for v in vals) if fv is not None
                    ][-256:]
        raw_obs = data.get("role_obs")
        if isinstance(raw_obs, dict):
            for rk, obs_list in raw_obs.items():
                if isinstance(obs_list, list):
                    clean_obs: List[Tuple[str, float]] = []
                    for item in obs_list:
                        if isinstance(item, (list, tuple)) and len(item) == 2:
                            ms = str(item[0] or "").strip()
                            fv = _finite_float(item[1])
                            if ms and fv is not None:
                                clean_obs.append((ms, fv))
                    obj._role_obs[obj._role_key(rk)] = clean_obs[-256:]
        raw_stats = data.get("stats") or {}
        if isinstance(raw_stats, dict):
            for rk, rstats in raw_stats.items():
                if not isinstance(rstats, dict):
                    continue
                rk_norm = obj._role_key(rk)
                obj._stats[rk_norm] = {}
                for m, arm in rstats.items():
                    if not isinstance(arm, dict):
                        continue
                    ms = str(m).strip()
                    if not ms:
                        continue
                    if ms not in obj.models:
                        obj.models.append(ms)
                    base = obj._empty_arm()
                    base.update({
                        "pulls": max(0, _safe_int(arm.get("pulls"), 0)),
                        "reward_sum": _safe_float(arm.get("reward_sum"), 0.0),
                        "total_gain": _safe_float(arm.get("total_gain"), 0.0),
                        "total_usd": max(0.0, _safe_float(arm.get("total_usd"), 0.0)),
                        "improvements": max(0, _safe_int(arm.get("improvements"), 0)),
                        "disc_alpha": max(0.0, _safe_float(arm.get("disc_alpha"), 0.0)),
                        "disc_beta": max(0.0, _safe_float(arm.get("disc_beta"), 0.0)),
                        "disc_pulls": max(0.0, _safe_float(arm.get("disc_pulls"), 0.0)),
                        "disc_reward_sum": max(0.0, _safe_float(arm.get("disc_reward_sum"), 0.0)),
                    })
                    obj._stats[rk_norm][ms] = base
        return obj


# ------------------------------------------------------------------ 8. Compact Artifact Feedback Extractor
_OOM_RE = re.compile(
    r"cuda out of memory|outofmemoryerror|out of memory|cublas_status_alloc_failed|"
    r"mps backend out of memory|\bmemoryerror\b|can'?t allocate memory",
    re.I,
)
_SYNTAX_RE = re.compile(r"\b(?:SyntaxError|IndentationError|TabError)\b")
_SHAPE_RE = re.compile(
    r"mat1 and mat2 shapes cannot be multiplied|size mismatch|shapes? .* (?:cannot|invalid|mismatch)|"
    r"the size of tensor [a-z] .* must match|dimension out of range|cannot reshape|"
    r"could not be broadcast|incompatible shapes|expected \d+d|runtimeerror:.*shape|valueerror:.*shape",
    re.I,
)
_NAN_RE = re.compile(
    r"(?:loss|grad|gradient|metric|value|logits?|weight|param|tensor)\s*(?:is|=|:|became)?\s*(?:nan|inf|-inf)\b|"
    r"\b(?:nan|inf)\s+(?:detected|loss|gradient|value|in\s+loss)\b|non-?finite|gradient overflow",
    re.I,
)
_TIMEOUT_RE = re.compile(r"\b(?:timeoutexpired|timed?\s*out|deadline\s+(?:reached|exceeded|passed))\b", re.I)
_CONSTRAINT_RE = re.compile(r"\bconstraint(?:_failed|\s+violation|\s+failed)\b", re.I)
_ERROR_LINE_RE = re.compile(
    r"traceback \(most recent call last\)|^\s*file \".+\", line \d+|"
    r"\b\w*(?:Error|Exception)\b:|cuda out of memory|out of memory|"
    r"\b(?:nan|inf)\b|non-?finite|constraint|timed?\s*out|deadline|killed|fatal|critical",
    re.I,
)
_METRIC_RESERVED = {"t", "ts", "time", "step", "epoch"}


def _read_tail_text(path: Path, max_bytes: int = 32768) -> str:
    if not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            raw = f.read(max_bytes)
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _read_json_dict(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def _infer_failure_class(text: str) -> str:
    blob = str(text or "")
    if _OOM_RE.search(blob):
        return "oom"
    if _SYNTAX_RE.search(blob):
        return "syntax_error"
    if _SHAPE_RE.search(blob):
        return "shape_error"
    if _NAN_RE.search(blob):
        return "nan"
    if _TIMEOUT_RE.search(blob):
        return "timeout"
    if _CONSTRAINT_RE.search(blob):
        return "constraint_violation"
    if re.search(r"regress|worse|discard|no gain|failed|error|crash|exception", blob, re.I):
        return "regression"
    return "other"


def extract_artifact_feedback(run_dir: Path, *, max_chars: int = 1200) -> Dict[str, Any]:
    """Read run artifacts and extract failure class, key error lines, last valid metric, and prompt block.

    Inspects `stderr.log`, `supervisor.log`, `train.log`, `stdout.log`, `exit.json`,
    `score.json`, `result.json`, and `metrics.jsonl` tail. Always bounds `prompt_block`
    strictly to `<= max_chars`.
    """
    rdir = Path(run_dir)
    exit_data = _read_json_dict(rdir / "exit.json") or {}
    score_data = _read_json_dict(rdir / "score.json") or {}
    result_data = _read_json_dict(rdir / "result.json") or {}

    log_blobs: List[Tuple[str, str]] = []
    for fname in ("stderr.log", "train.log", "supervisor.log", "stdout.log"):
        txt = _read_tail_text(rdir / fname, max_bytes=32768)
        if txt.strip():
            log_blobs.append((fname, txt))

    # Inspect metrics.jsonl tail for last valid metric AND non-finite values
    last_valid_metric: Optional[Dict[str, Any]] = None
    nonfinite_detected = False
    nonfinite_step: Optional[int] = None
    nonfinite_keys: List[str] = []

    metrics_tail = _read_tail_text(rdir / "metrics.jsonl", max_bytes=65536)
    if metrics_tail.strip():
        parsed_rows: List[Dict[str, Any]] = []
        for ln in metrics_tail.splitlines():
            s = ln.strip()
            if not s or not s.startswith("{"):
                continue
            try:
                rec = json.loads(s)
                if isinstance(rec, dict):
                    parsed_rows.append(rec)
            except ValueError:
                continue
        for rec in parsed_rows:
            step = rec.get("step")
            _src = rec.get("metrics")
            src: Dict[str, Any] = _src if isinstance(_src, dict) else rec
            valid_vals: Dict[str, float] = {}
            for k, v in src.items():
                if k in _METRIC_RESERVED or isinstance(v, bool):
                    continue
                if isinstance(v, (int, float)):
                    fv = float(v)
                    if math.isfinite(fv):
                        valid_vals[str(k)] = fv
                    else:
                        nonfinite_detected = True
                        if step is not None:
                            nonfinite_step = int(step) if isinstance(step, (int, float)) else nonfinite_step
                        if str(k) not in nonfinite_keys:
                            nonfinite_keys.append(str(k))
                elif isinstance(v, str) and v.strip().lower() in ("nan", "inf", "-inf", "+inf", "infinity", "-infinity"):
                    nonfinite_detected = True
                    if step is not None and isinstance(step, (int, float)):
                        nonfinite_step = int(step)
                    if str(k) not in nonfinite_keys:
                        nonfinite_keys.append(str(k))
            if valid_vals:
                last_valid_metric = {"step": step, "metrics": valid_vals}

    # Check result.json for nonfinite / fallback last_valid_metric
    res_nonfinite = result_data.get("nonfinite")
    if isinstance(res_nonfinite, list) and res_nonfinite:
        nonfinite_detected = True
        for k in res_nonfinite:
            if str(k) not in nonfinite_keys:
                nonfinite_keys.append(str(k))
    if isinstance(result_data.get("metrics"), dict):
        res_valid: Dict[str, float] = {}
        for k, v in result_data["metrics"].items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                fv = float(v)
                if math.isfinite(fv):
                    res_valid[str(k)] = fv
                else:
                    nonfinite_detected = True
                    if str(k) not in nonfinite_keys:
                        nonfinite_keys.append(str(k))
        if last_valid_metric is None and res_valid:
            last_valid_metric = {"step": result_data.get("final_step"), "metrics": res_valid}

    score_val = _finite_float(score_data.get("value"))
    if last_valid_metric is None and score_val is not None:
        mname = str(score_data.get("metric") or "score")
        last_valid_metric = {"step": result_data.get("final_step"), "metrics": {mname: score_val}}
    elif last_valid_metric is None and isinstance(result_data.get("best"), dict):
        bval = _finite_float(result_data["best"].get("value"))
        if bval is not None:
            mname = str(result_data["best"].get("metric") or "best")
            last_valid_metric = {"step": result_data["best"].get("step"), "metrics": {mname: bval}}

    # Gather structured metadata strings and log text
    returncode = exit_data.get("returncode")
    constraints_ok = score_data.get("constraints_ok")
    score_status = str(score_data.get("status") or "").lower()
    result_state = str(result_data.get("state") or "").lower()

    meta_notes: List[str] = []
    if exit_data.get("error"):
        meta_notes.append(f"exit.error: {exit_data['error']}")
    if exit_data.get("reason"):
        meta_notes.append(f"exit.reason: {exit_data['reason']}")
    if result_data.get("reason"):
        meta_notes.append(f"result.reason: {result_data['reason']}")
    if score_data.get("error"):
        meta_notes.append(f"score.error: {score_data['error']}")
    if constraints_ok is False or score_status == "constraint_failed":
        failed_c: List[str] = []
        raw_c = score_data.get("constraints")
        if isinstance(raw_c, dict):
            for ck, cv in raw_c.items():
                if isinstance(cv, dict) and cv.get("ok") is False:
                    failed_c.append(f"{ck}({cv.get('value')} vs {cv.get('limit') or cv.get('rule') or 'limit'})")
                elif cv is False:
                    failed_c.append(str(ck))
        elif isinstance(raw_c, list):
            for item in raw_c:
                if isinstance(item, dict) and item.get("ok") is False:
                    failed_c.append(str(item.get("name") or item.get("constraint") or item))
        detail = ", ".join(failed_c) if failed_c else "hard constraint gate failed"
        meta_notes.append(f"constraint_violation: {detail}")
    if nonfinite_detected:
        step_s = f" at step {nonfinite_step}" if nonfinite_step is not None else ""
        keys_s = ", ".join(nonfinite_keys[:4]) if nonfinite_keys else "metric"
        meta_notes.append(f"non-finite value detected in {keys_s}{step_s}")

    combined_logs = "\n".join(txt for _, txt in log_blobs)
    combined_all = "\n".join(meta_notes + [combined_logs])

    # Classify failure in deterministic priority order
    is_timeout = (
        bool(exit_data.get("timed_out"))
        or returncode == 124
        or result_state == "timeout"
        or score_status == "timeout"
        or bool(_TIMEOUT_RE.search(combined_all))
    )
    is_constraint = (
        constraints_ok is False
        or score_status == "constraint_failed"
        or bool(_CONSTRAINT_RE.search(combined_all))
    )
    is_oom = bool(_OOM_RE.search(combined_all)) or (
        returncode in (137, -9) and bool(re.search(r"killed|oom|memory", combined_all, re.I))
    )
    is_syntax = bool(_SYNTAX_RE.search(combined_logs))
    is_shape = bool(_SHAPE_RE.search(combined_all))
    is_nan = nonfinite_detected or bool(_NAN_RE.search(combined_all))

    has_generic_failure = (
        (returncode is not None and returncode != 0)
        or result_state in ("failed", "crashed", "error", "incomplete")
        or (score_data and score_data.get("ok") is False and score_status not in ("", "ok"))
        or bool(exit_data.get("error"))
        or bool(re.search(r"Traceback \(most recent call last\):", combined_logs))
    )

    if is_oom:
        failure_class = "oom"
    elif is_syntax:
        failure_class = "syntax_error"
    elif is_shape:
        failure_class = "shape_error"
    elif is_nan:
        failure_class = "nan"
    elif is_timeout:
        failure_class = "timeout"
    elif is_constraint:
        failure_class = "constraint_violation"
    elif has_generic_failure:
        failure_class = "runtime_error"
    else:
        failure_class = "clean"

    # Extract concise key error lines
    error_lines: List[str] = []
    seen_lines: Set[str] = set()

    def _add_err(line: str) -> None:
        cleaned = re.sub(r"\s+", " ", line).strip()
        if not cleaned or cleaned in seen_lines:
            return
        seen_lines.add(cleaned)
        error_lines.append(_truncate_str(cleaned, 220))

    for note in meta_notes:
        _add_err(note)

    for fname, txt in log_blobs:
        lines = txt.splitlines()
        # If there's a Python traceback, capture the final traceback tail cleanly
        tb_idx = -1
        for i, ln in enumerate(lines):
            if "Traceback (most recent call last):" in ln:
                tb_idx = i
        if tb_idx >= 0:
            tb_tail = [ln.strip() for ln in lines[tb_idx:] if ln.strip()][-6:]
            for ln in tb_tail:
                _add_err(ln)
        else:
            matched = [ln.strip() for ln in lines if _ERROR_LINE_RE.search(ln)]
            for ln in matched[-6:]:
                _add_err(ln)
            if not matched and failure_class != "clean" and fname in ("stderr.log", "supervisor.log"):
                tail = [ln.strip() for ln in lines if ln.strip()][-3:]
                for ln in tail:
                    _add_err(ln)

    error_lines = error_lines[:8]

    # Build bounded prompt block strictly <= max_chars
    parts: List[str] = [f"[Artifact Feedback] class={failure_class}"]
    if returncode is not None:
        parts[0] += f" exit={returncode}"
    if score_val is not None:
        parts[0] += f" score={score_val:g}"
    if constraints_ok is False:
        parts[0] += " constraints=FAILED"

    if last_valid_metric is not None:
        m_items = ", ".join(f"{k}={v:g}" for k, v in list((last_valid_metric.get("metrics") or {}).items())[:4])
        st_lbl = f"step={last_valid_metric['step']} " if last_valid_metric.get("step") is not None else ""
        parts.append(f"Last valid metric: {st_lbl}{m_items}")

    if error_lines:
        parts.append("Key signals:")
        for ln in error_lines:
            parts.append(f"- {ln}")

    prompt_block = "\n".join(parts)
    if len(prompt_block) > max_chars:
        prompt_block = _truncate_str(prompt_block, max_chars)

    return {
        "run_dir": str(rdir),
        "failure_class": failure_class,
        "returncode": returncode,
        "score": score_val,
        "constraints_ok": constraints_ok,
        "error_lines": error_lines,
        "last_valid_metric": last_valid_metric,
        "nonfinite_step": nonfinite_step,
        "prompt_block": prompt_block,
    }


# ------------------------------------------------------------------ 9. Constant-Size Context & DEAD_ENDS.md
def render_dead_ends_md(failure_rows: Sequence[Dict[str, Any]]) -> str:
    """Render a deduplicated Markdown `DEAD_ENDS.md` report from FailureMemory rows."""
    lines: List[str] = ["# DEAD_ENDS", ""]
    if not failure_rows:
        lines.append("No recorded dead ends yet.")
        return "\n".join(lines) + "\n"

    grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}
    order: List[Tuple[str, str]] = []
    for row in failure_rows:
        if not isinstance(row, dict):
            continue
        change = str(row.get("failed_change") or row.get("change") or "").strip()
        cond = str(row.get("condition") or "general").strip()
        ev = str(row.get("evidence") or "").strip()
        limits = str(row.get("transfer_limits") or "").strip()
        tags = [str(t).lower() for t in (row.get("tags") or []) if str(t).strip()]
        if not change and not ev:
            continue
        key = (change.lower(), cond.lower())
        if key not in grouped:
            order.append(key)
            grouped[key] = {
                "failed_change": change or "(unspecified change)",
                "condition": cond,
                "evidence": ev,
                "transfer_limits": limits,
                "tags": sorted(set(tags)),
                "hits": 1,
                "ts": float(row.get("ts") or 0.0),
            }
        else:
            g = grouped[key]
            g["hits"] += 1
            if ev and float(row.get("ts") or 0.0) >= g["ts"]:
                g["evidence"] = ev
                g["ts"] = float(row.get("ts") or 0.0)
            if limits and not g["transfer_limits"]:
                g["transfer_limits"] = limits
            g["tags"] = sorted(set(g["tags"]) | set(tags))

    if not order:
        lines.append("No recorded dead ends yet.")
        return "\n".join(lines) + "\n"

    lines.append(f"Recorded negative hypotheses ({len(order)} unique patterns, {len(failure_rows)} total observations):")
    lines.append("")
    for key in order:
        g = grouped[key]
        hit_s = f" ({g['hits']}x)" if g["hits"] > 1 else ""
        tag_s = f" | tags: {', '.join(g['tags'])}" if g["tags"] else ""
        lines.append(f"- **{g['failed_change']}**{hit_s} — *{g['condition']}*{tag_s}")
        if g["evidence"]:
            lines.append(f"  - Evidence: {g['evidence']}")
        if g["transfer_limits"]:
            lines.append(f"  - Transfer limits: {g['transfer_limits']}")
    return "\n".join(lines) + "\n"


def _format_failure_line(row: Dict[str, Any]) -> str:
    change = str(row.get("failed_change") or row.get("change") or "").strip()
    ev = str(row.get("evidence") or "").strip()
    cond = str(row.get("condition") or "").strip()
    txt = f"- {change}: {ev}" if (change and ev) else f"- {change or ev}"
    if cond:
        txt += f" [{cond}]"
    return _truncate_str(txt, 220)


def _format_lesson_line(row: Dict[str, Any]) -> str:
    fc = str(row.get("failure_class") or "general").strip()
    rule = str(row.get("rule") or "").strip()
    cond = str(row.get("condition") or "").strip()
    hits = row.get("hits")
    meta: List[str] = []
    if hits is not None:
        meta.append(f"hits={hits}")
    if cond:
        meta.append(cond)
    suffix = f" ({', '.join(meta)})" if meta else ""
    return _truncate_str(f"- [{fc}] {rule}{suffix}", 220)


def _pack_section(header: str, items: Sequence[str], budget: int, *, from_tail: bool = False) -> str:
    if budget <= 0 or not items:
        return ""
    hdr = header.strip()
    if len(hdr) + 2 > budget:
        return ""
    selected: List[str] = []
    used = len(hdr)
    ordered = list(reversed(items)) if from_tail else list(items)
    for raw in ordered:
        ln = str(raw).strip()
        if not ln:
            continue
        add_len = 1 + len(ln)  # "\n" + ln
        if used + add_len <= budget:
            selected.append(ln)
            used += add_len
        elif not selected:
            avail = budget - used - 1
            if avail >= 12:
                selected.append(_truncate_str(ln, avail))
                used = budget
            break
        else:
            break
    if not selected:
        return ""
    if from_tail:
        selected.reverse()
    return hdr + "\n" + "\n".join(selected)


def build_bounded_context(
    brief: str,
    history_lines: Sequence[str],
    failure_rows: Sequence[Dict[str, Any]],
    lessons: Sequence[Dict[str, Any]],
    *,
    max_chars: int = 5000,
) -> str:
    """Build a strictly `<= max_chars` rolling context window for 24/7 campaigns.

    Preserves the frozen `brief`, then allocates remaining space across most recent
    `history_lines`, top `failure_rows`, and top `lessons` with dynamic budget redistribution.
    """
    cap = int(max_chars)
    if cap <= 0:
        return ""

    brief_txt = str(brief or "").strip()
    if len(brief_txt) >= cap:
        return _truncate_str(brief_txt, cap)

    hist_clean = [str(h).strip() for h in (history_lines or ()) if str(h).strip()]
    fail_lines = [_format_failure_line(r) for r in (failure_rows or ()) if isinstance(r, dict)]
    lesson_lines = [_format_lesson_line(r) for r in (lessons or ()) if isinstance(r, dict)]

    # Prepare dynamic sections: (name, header, items, weight, from_tail)
    specs = [
        ("history", "## Recent History", hist_clean, 0.45, True),
        ("failures", "## Known Dead Ends", fail_lines, 0.30, False),
        ("lessons", "## Cross-Campaign Lessons", lesson_lines, 0.25, False),
    ]
    active_specs = [sp for sp in specs if sp[2]]
    if not active_specs:
        return brief_txt

    sep = "\n\n"
    overhead = (len(sep) if brief_txt else 0) + len(sep) * max(0, len(active_specs) - 1)
    remaining = cap - len(brief_txt) - overhead
    if remaining <= 0:
        return brief_txt

    # Compute initial weighted budgets, then redistribute unused chars from short sections
    total_w = sum(sp[3] for sp in active_specs)
    budgets: Dict[str, int] = {sp[0]: int(remaining * (sp[3] / total_w)) for sp in active_specs}
    rendered: Dict[str, str] = {}

    # Two-pass packing so short sections donate surplus chars to longer sections
    surplus = remaining - sum(budgets.values())
    need_more: List[Tuple[str, str, List[str], float, bool]] = []
    for sp in active_specs:
        name, hdr, items, _, from_tail = sp
        full_len = len(hdr) + sum(1 + len(x) for x in items)
        if full_len <= budgets[name]:
            rendered[name] = _pack_section(hdr, items, budgets[name], from_tail=from_tail)
            surplus += budgets[name] - len(rendered[name])
        else:
            need_more.append(sp)

    if need_more:
        rem_w = sum(sp[3] for sp in need_more)
        for idx, sp in enumerate(need_more):
            name, hdr, items, w, from_tail = sp
            extra = surplus if idx == len(need_more) - 1 else int(surplus * (w / rem_w))
            if idx != len(need_more) - 1:
                surplus -= extra
            b = budgets[name] + max(0, extra)
            rendered[name] = _pack_section(hdr, items, b, from_tail=from_tail)

    blocks: List[str] = []
    if brief_txt:
        blocks.append(brief_txt)
    for sp in active_specs:
        sec = rendered.get(sp[0], "")
        if sec:
            blocks.append(sec)

    out = sep.join(blocks)
    if len(out) > cap:
        out = _truncate_str(out, cap)
    return out


# ------------------------------------------------------------------ 10. Cross-Campaign LessonStore
_CONCRETE_FAILURE_CLASSES = {"oom", "nan", "shape_error", "syntax_error", "timeout", "constraint_violation"}


class LessonStore:
    """Append-only `.nnharness/lessons.jsonl` cross-campaign lesson distiller (MetaClaw pattern)."""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path is not None else Path(".nnharness/lessons.jsonl")

    @staticmethod
    def _lesson_id(condition: str, failure_class: str, rule: str) -> str:
        key = f"{condition.strip().lower()}\0{failure_class.strip().lower()}\0{rule.strip().lower()}"
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _normalize_pattern(text: str) -> str:
        s = re.sub(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", "<num>", str(text or "").lower())
        toks = re.findall(r"[a-z_]+|<num>", s)
        return " ".join(toks[:12]).strip()

    def record(
        self,
        *,
        condition: str,
        failure_class: str,
        rule: str,
        hits: int = 1,
        campaign: Optional[str] = None,
        evidence: str = "",
        tags: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        cond = str(condition).strip()[:300]
        fc = str(failure_class).strip().lower()[:64] or "general"
        rule_txt = str(rule).strip()[:400]
        row = {
            "schema": "nnharness.lesson/v1",
            "lesson_id": self._lesson_id(cond, fc, rule_txt),
            "ts": round(time.time(), 3),
            "condition": cond,
            "failure_class": fc,
            "rule": rule_txt,
            "hits": max(1, int(hits)),
            "campaign": str(campaign) if campaign else None,
            "evidence": str(evidence).strip()[:400],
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

    def _latest_by_id(self) -> Dict[str, Dict[str, Any]]:
        latest: Dict[str, Dict[str, Any]] = {}
        for row in self.all_rows():
            lid = str(row.get("lesson_id") or self._lesson_id(
                str(row.get("condition") or ""),
                str(row.get("failure_class") or ""),
                str(row.get("rule") or ""),
            ))
            prev = latest.get(lid)
            if prev is None or (int(row.get("hits") or 0), float(row.get("ts") or 0.0)) >= (
                int(prev.get("hits") or 0), float(prev.get("ts") or 0.0)
            ):
                latest[lid] = row
        return latest

    def distill_from_failures(
        self,
        failure_rows: Sequence[Dict[str, Any]],
        min_hits: int = 2,
        *,
        campaign: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Distill recurring failure patterns (>= min_hits) into persisted cross-campaign lessons."""
        threshold = max(1, int(min_hits))
        existing = self._latest_by_id()

        # Pass 1: group tightly by (norm_condition, failure_class, norm_change_pattern)
        tight_groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        unmatched: List[Tuple[str, str, Dict[str, Any]]] = []
        for row in failure_rows or ():
            if not isinstance(row, dict):
                continue
            cond = str(row.get("condition") or "general").strip()
            change = str(row.get("failed_change") or row.get("change") or "").strip()
            ev = str(row.get("evidence") or "").strip()
            fc = str(row.get("failure_class") or _infer_failure_class(f"{change} {ev}")).strip().lower()
            cond_key = cond.lower()
            change_pat = self._normalize_pattern(change)
            enriched = {
                "condition": cond,
                "failed_change": change,
                "evidence": ev,
                "failure_class": fc,
                "tags": [str(t).lower() for t in (row.get("tags") or ()) if str(t).strip()],
            }
            if change_pat:
                tight_groups.setdefault((cond_key, fc, change_pat), []).append(enriched)
            else:
                unmatched.append((cond_key, fc, enriched))

        distilled: List[Dict[str, Any]] = []
        used_rows: List[Tuple[str, str, Dict[str, Any]]] = []
        for (cond_key, fc, change_pat), items in tight_groups.items():
            if len(items) >= threshold:
                cond_disp = items[0]["condition"]
                latest_ev = items[-1]["evidence"]
                all_tags = sorted({t for it in items for t in it["tags"]} | {fc})
                rule = f"Avoid '{change_pat}' under '{cond_disp}' (recurring {fc})"
                lid = self._lesson_id(cond_disp, fc, rule)
                prev = existing.get(lid)
                if prev is not None and int(prev.get("hits") or 0) >= len(items):
                    continue
                rec = self.record(
                    condition=cond_disp,
                    failure_class=fc,
                    rule=rule,
                    hits=len(items),
                    campaign=campaign,
                    evidence=latest_ev,
                    tags=all_tags,
                )
                existing[lid] = rec
                distilled.append(rec)
            else:
                for it in items:
                    used_rows.append((cond_key, fc, it))

        # Pass 2: group remaining concrete-crash rows by (norm_condition, failure_class)
        class_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for cond_key, fc, it in unmatched + used_rows:
            if fc in _CONCRETE_FAILURE_CLASSES:
                class_groups.setdefault((cond_key, fc), []).append(it)

        for (_cond_key, fc), items in class_groups.items():
            if len(items) < threshold:
                continue
            cond_disp = items[0]["condition"]
            latest_ev = items[-1]["evidence"]
            all_tags = sorted({t for it in items for t in it["tags"]} | {fc})
            rule = f"Guard against recurring '{fc}' failures under '{cond_disp}'"
            lid = self._lesson_id(cond_disp, fc, rule)
            prev = existing.get(lid)
            if prev is not None and int(prev.get("hits") or 0) >= len(items):
                continue
            rec = self.record(
                condition=cond_disp,
                failure_class=fc,
                rule=rule,
                hits=len(items),
                campaign=campaign,
                evidence=latest_ev,
                tags=all_tags,
            )
            existing[lid] = rec
            distilled.append(rec)

        return distilled

    def query(self, text: str = "", tags: Optional[Sequence[str]] = None, limit: int = 5) -> List[Dict[str, Any]]:
        """Rank distilled lessons by token/tag overlap, breaking ties by hits then recency."""
        tokens = set(re.findall(r"[a-z0-9_]+", (text or "").lower()))
        want_tags = {str(t).lower() for t in (tags or ()) if str(t).strip()}
        scored: List[Tuple[int, int, float, Dict[str, Any]]] = []
        for row in self._latest_by_id().values():
            blob = " ".join([
                str(row.get("condition", "")),
                str(row.get("failure_class", "")),
                str(row.get("rule", "")),
                str(row.get("evidence", "")),
                " ".join(row.get("tags") or []),
            ]).lower()
            row_toks = set(re.findall(r"[a-z0-9_]+", blob))
            row_tags = set(row.get("tags") or [])
            overlap = len(tokens & row_toks) + 3 * len(want_tags & row_tags)
            if not tokens and not want_tags:
                overlap = 1
            if overlap > 0:
                scored.append((overlap, int(row.get("hits") or 1), float(row.get("ts") or 0.0), row))
        scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
        return [r for _, _, _, r in scored[:max(1, int(limit))]]


# ------------------------------------------------------------------ 11. Async Proposal Prefetcher
class AsyncPlanPrefetcher:
    """Thread-safe pure-stdlib background prefetcher for `--async-plan`.

    Allows `nnloop` to pre-draft candidate N+1 while candidate N trains on GPU without
    race conditions, cleanly cancelling stale plans on revert/stop/branch switches.
    """

    def __init__(self, max_workers: int = 2):
        self._max_workers = max(1, int(max_workers))
        self._lock = threading.Lock()
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="nn-prefetch",
        )
        self._futures: Dict[str, concurrent.futures.Future] = {}
        self._last_errors: Dict[str, str] = {}
        self._closed = False

    def submit(self, key: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> bool:
        """Schedule `fn(*args, **kwargs)` in the background under `key`."""
        k = str(key)
        with self._lock:
            if self._closed:
                return False
            prev = self._futures.pop(k, None)
            if prev is not None:
                prev.cancel()
            self._last_errors.pop(k, None)
            self._futures[k] = self._executor.submit(fn, *args, **kwargs)
            return True

    def has(self, key: str) -> bool:
        with self._lock:
            return str(key) in self._futures

    def is_ready(self, key: str) -> bool:
        with self._lock:
            fut = self._futures.get(str(key))
            return bool(fut is not None and fut.done())

    def pending_keys(self) -> List[str]:
        with self._lock:
            return list(self._futures.keys())

    def last_error(self, key: str) -> Optional[str]:
        with self._lock:
            return self._last_errors.get(str(key))

    def pop(self, key: str, timeout: Optional[float] = 0.0) -> Any:
        """Pop the prefetched result for `key`, waiting up to `timeout` seconds.

        Returns `None` if `key` is absent, still pending after `timeout`, cancelled, or failed.
        When still pending on timeout, keeps `key` registered so a later `pop` can still claim it.
        """
        k = str(key)
        with self._lock:
            fut = self._futures.get(k)
        if fut is None:
            return None

        if timeout is not None and float(timeout) <= 0.0:
            if not fut.done():
                return None
            wait_s: Optional[float] = 0.0
        else:
            wait_s = None if timeout is None else float(timeout)

        try:
            res = fut.result(timeout=wait_s)
        except concurrent.futures.TimeoutError:
            return None
        except concurrent.futures.CancelledError:
            with self._lock:
                if self._futures.get(k) is fut:
                    self._futures.pop(k, None)
            return None
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                if self._futures.get(k) is fut:
                    self._futures.pop(k, None)
                self._last_errors[k] = f"{type(exc).__name__}: {exc}"
            return None

        with self._lock:
            if self._futures.get(k) is fut:
                self._futures.pop(k, None)
            else:
                # Future was cancelled/replaced while we awaited it -> do not return stale result
                return None
        return res

    def cancel_all(self) -> int:
        """Cancel all queued/in-flight prefetches without permanently closing the prefetcher."""
        with self._lock:
            futs = list(self._futures.values())
            self._futures.clear()
        cancelled = 0
        for fut in futs:
            if fut.cancel():
                cancelled += 1
        return cancelled

    def close(self, wait: bool = False) -> None:
        """Cancel pending work and shut down the underlying thread pool (Python 3.8 compatible)."""
        with self._lock:
            self._closed = True
            futs = list(self._futures.values())
            self._futures.clear()
        for fut in futs:
            fut.cancel()
        self._executor.shutdown(wait=wait)

    def __enter__(self) -> "AsyncPlanPrefetcher":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close(wait=False)


# ------------------------------------------------------------------ 12. Multi-Objective Pareto Archive (Exact HV)
class ParetoArchive:
    """Multi-objective non-dominated Pareto frontier archive with exact 2D/3D hypervolume.

    Configured with `objectives` such as:
        [("val_bpb", "minimize"), ("tok_per_s", "maximize"), ("peak_vram_gb", "minimize")]
    and optional `ref_point`. Computes exact dominated hypervolume via sweep-line (2D) and
    z-slice sweep (3D), falling back to fixed-seed Monte Carlo integration for >3D.
    """

    def __init__(
        self,
        objectives: Sequence[Tuple[str, str]],
        ref_point: Optional[Any] = None,
        *,
        mc_samples: int = 8192,
        mc_seed: int = 42,
        dominance_mode: str = "deterministic",
    ):
        objs: List[Tuple[str, str]] = []
        seen_names: Set[str] = set()
        for item in objectives or ():
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise ValueError(f"Each objective must be a (name, direction) pair, got {item!r}")
            name = str(item[0]).strip()
            direction = str(item[1]).strip().lower()
            if not name:
                raise ValueError("Objective name must be non-empty")
            if name in seen_names:
                raise ValueError(f"Duplicate objective name: {name!r}")
            if direction not in ("minimize", "maximize"):
                raise ValueError(f"Objective direction must be 'minimize' or 'maximize', got {direction!r}")
            seen_names.add(name)
            objs.append((name, direction))
        if not objs:
            raise ValueError("ParetoArchive requires at least one objective")

        dm = str(dominance_mode or "deterministic").strip().lower()
        if dm not in ("deterministic", "probabilistic"):
            raise ValueError(f"dominance_mode must be 'deterministic' or 'probabilistic', got {dominance_mode!r}")

        self.objectives: List[Tuple[str, str]] = objs
        self._signs: List[float] = [1.0 if d == "maximize" else -1.0 for _, d in objs]
        self.mc_samples = max(256, int(mc_samples))
        self.mc_seed = int(mc_seed)
        self.dominance_mode: str = dm

        self.ref_point: Optional[List[float]] = None
        if ref_point is not None:
            self.ref_point = self._coerce_vector(ref_point)

        self._frontier: Dict[str, Dict[str, Any]] = {}
        self._seen_min_y: Optional[List[float]] = None
        self._seen_max_y: Optional[List[float]] = None
        self._cached_hv: Optional[float] = None
        self._cached_ref_max: Optional[List[float]] = None
        self._cum_gpu_hours: float = 0.0
        self._cum_usd: float = 0.0
        self._shift_history: List[Dict[str, Any]] = []

    def _coerce_vector_with_ci(self, raw: Any) -> Tuple[List[float], Optional[List[Tuple[float, float]]]]:
        """Extract mean vector and optional `(ci_low, ci_high)` bounds when metrics carry `(mean, lo, hi)`."""
        if isinstance(raw, dict):
            vec: List[float] = []
            cis: List[Tuple[float, float]] = []
            any_ci = False
            for name, _ in self.objectives:
                if name not in raw:
                    raise ValueError(f"Missing objective {name!r} in metrics")
                val = raw[name]
                if isinstance(val, (tuple, list)) and len(val) == 3:
                    fm = _finite_float(val[0])
                    flo = _finite_float(val[1])
                    fhi = _finite_float(val[2])
                    if fm is None or flo is None or fhi is None:
                        raise ValueError(f"Non-finite CI tuple for objective {name!r}: {val!r}")
                    vec.append(fm)
                    cis.append((min(flo, fhi), max(flo, fhi)))
                    any_ci = True
                elif isinstance(val, dict) and "mean" in val:
                    fm = _finite_float(val.get("mean"))
                    flo = _finite_float(val.get("ci_low", fm))
                    fhi = _finite_float(val.get("ci_high", fm))
                    if fm is None or flo is None or fhi is None:
                        raise ValueError(f"Non-finite CI dict for objective {name!r}: {val!r}")
                    vec.append(fm)
                    cis.append((min(flo, fhi), max(flo, fhi)))
                    any_ci = True
                else:
                    fv = _finite_float(val)
                    if fv is None:
                        raise ValueError(f"Non-finite value for objective {name!r}: {val!r}")
                    vec.append(fv)
                    cis.append((fv, fv))
            return vec, (cis if any_ci else None)
        vec = self._coerce_vector(raw)
        return vec, None

    def _ci_to_max_space(self, ci_raw: Optional[List[Tuple[float, float]]]) -> Optional[List[Tuple[float, float]]]:
        if ci_raw is None:
            return None
        out: List[Tuple[float, float]] = []
        for s, (lo, hi) in zip(self._signs, ci_raw):
            a, b = s * lo, s * hi
            out.append((min(a, b), max(a, b)))
        return out

    def _probabilistically_dominates(
        self,
        ya: Sequence[float],
        yb: Sequence[float],
        ci_a: Optional[Sequence[Tuple[float, float]]],
        ci_b: Optional[Sequence[Tuple[float, float]]],
    ) -> bool:
        """Return True iff `a` dominates `b` with non-overlapping CI separation on >=1 objective (Opp #26)."""
        if ci_a is None and ci_b is None:
            strict = False
            for va, vb in zip(ya, yb):
                if va < vb:
                    return False
                if va > vb:
                    strict = True
            return strict
        eff_a = ci_a if ci_a is not None else [(v, v) for v in ya]
        eff_b = ci_b if ci_b is not None else [(v, v) for v in yb]
        strict_sep = False
        for (a_lo, a_hi), (b_lo, b_hi) in zip(eff_a, eff_b):
            # Must not be probabilistically worse (conservative a_hi < b_lo or mean a < mean b)
            if a_hi < b_lo or a_lo < b_lo - 1e-12:
                return False
            if a_lo > b_hi:
                strict_sep = True
        return strict_sep

    def _coerce_vector(self, raw: Any) -> List[float]:
        if isinstance(raw, dict):
            vec: List[float] = []
            for name, _ in self.objectives:
                if name not in raw:
                    raise ValueError(f"Missing objective {name!r} in metrics")
                fv = _finite_float(raw[name])
                if fv is None:
                    raise ValueError(f"Non-finite value for objective {name!r}: {raw[name]!r}")
                vec.append(fv)
            return vec
        if isinstance(raw, (list, tuple)):
            if len(raw) != len(self.objectives):
                raise ValueError(f"Expected {len(self.objectives)} objective values, got {len(raw)}")
            out: List[float] = []
            for idx, v in enumerate(raw):
                fv = _finite_float(v)
                if fv is None:
                    raise ValueError(f"Non-finite objective value at index {idx}: {v!r}")
                out.append(fv)
            return out
        raise TypeError(f"Expected metric dict or sequence of floats, got {type(raw).__name__}")

    def _to_max_space(self, raw: Any) -> List[float]:
        vec = self._coerce_vector(raw)
        return [s * v for s, v in zip(self._signs, vec)]

    def dominates(self, a: Any, b: Any) -> bool:
        """Return True iff point `a` Pareto-dominates point `b` (>= on all objectives, > on at least one)."""
        ya = self._to_max_space(a)
        yb = self._to_max_space(b)
        strictly_better = False
        for va, vb in zip(ya, yb):
            if va < vb:
                return False
            if va > vb:
                strictly_better = True
        return strictly_better

    def _effective_ref_max(self, extra_y: Optional[List[float]] = None) -> List[float]:
        if self.ref_point is not None:
            return [s * v for s, v in zip(self._signs, self.ref_point)]
        lo = list(self._seen_min_y) if self._seen_min_y is not None else None
        hi = list(self._seen_max_y) if self._seen_max_y is not None else None
        if extra_y is not None:
            if lo is None:
                lo = list(extra_y)
                hi = list(extra_y)
            else:
                for i, v in enumerate(extra_y):
                    if v < lo[i]:
                        lo[i] = v
                    if hi is not None and v > hi[i]:
                        hi[i] = v
        if lo is None or hi is None:
            return [0.0 for _ in self.objectives]
        ref_max: List[float] = []
        for l_val, h_val in zip(lo, hi):
            span = max(0.0, h_val - l_val)
            margin = max(1e-6, 0.1 * max(1.0, span))
            ref_max.append(l_val - margin)
        return ref_max

    @staticmethod
    def _hv_2d(pts: Sequence[Tuple[float, float]]) -> float:
        """Exact 2D dominated hypervolume above origin (0, 0) via sweep-line."""
        if not pts:
            return 0.0
        ordered = sorted(pts, reverse=True)
        hv = 0.0
        max_y = 0.0
        for x, y in ordered:
            if y > max_y:
                hv += x * (y - max_y)
                max_y = y
        return hv

    @classmethod
    def _hv_3d(cls, pts: Sequence[Tuple[float, float, float]]) -> float:
        """Exact O(N log N) 3D dominated hypervolume above origin (0, 0, 0) via incremental 2D staircase."""
        n = len(pts)
        if n == 0:
            return 0.0
        if n == 1:
            p0 = pts[0]
            return p0[0] * p0[1] * p0[2]
        ordered = sorted(pts, key=operator.itemgetter(2), reverse=True)
        hv = 0.0
        # 2D non-dominated staircase sorted by x ascending (and strictly y descending)
        xs: List[float] = []
        ys: List[float] = []
        bisect_left = bisect.bisect_left
        area_2d = 0.0
        i = 0
        m = 0
        while i < n:
            z_cur = ordered[i][2]
            while i < n:
                pt = ordered[i]
                if pt[2] != z_cur:
                    break
                x = pt[0]
                y = pt[1]
                i += 1
                right = bisect_left(xs, x)
                if right < m and ys[right] >= y:
                    continue
                if right < m and xs[right] == x:
                    right += 1
                left = right
                while left > 0 and ys[left - 1] <= y:
                    left -= 1
                x_prev = xs[left - 1] if left > 0 else 0.0
                old_a = 0.0
                stop_j = right + 1 if right < m else right
                xp = x_prev
                for j in range(left, stop_j):
                    xj = xs[j]
                    old_a += (xj - xp) * ys[j]
                    xp = xj
                new_a = (x - x_prev) * y
                if right < m:
                    new_a += (xs[right] - x) * ys[right]
                area_2d += new_a - old_a
                xs[left:right] = (x,)
                ys[left:right] = (y,)
                m += 1 - (right - left)
            z_next = ordered[i][2] if i < n else 0.0
            dz = z_cur - z_next
            if dz > 0.0 and area_2d > 0.0:
                hv += area_2d * dz
        return hv

    def _hv_mc(self, pts: Sequence[Tuple[float, ...]]) -> float:
        """Deterministic fixed-seed Monte Carlo hypervolume for >3 objectives."""
        if not pts:
            return 0.0
        d = len(pts[0])
        if len(pts) == 1:
            vol = 1.0
            for v in pts[0]:
                vol *= v
            return vol
        upper = [max(p[j] for p in pts) for j in range(d)]
        box_vol = 1.0
        for u in upper:
            box_vol *= u
        if box_vol <= 0.0:
            return 0.0
        rng = random.Random(self.mc_seed)
        hits = 0
        samples = self.mc_samples
        for _ in range(samples):
            q = [rng.random() * upper[j] for j in range(d)]
            for p in pts:
                dominated = True
                for j in range(d):
                    if p[j] < q[j]:
                        dominated = False
                        break
                if dominated:
                    hits += 1
                    break
        return box_vol * (float(hits) / float(samples))

    def _compute_hv_from_y(self, y_points: Sequence[Sequence[float]], ref_max: Sequence[float]) -> float:
        if not y_points:
            return 0.0
        dim = len(self.objectives)
        if dim == 1:
            r0 = ref_max[0]
            best = 0.0
            for y in y_points:
                v = y[0] - r0
                if v > best:
                    best = v
            return best
        if dim == 2:
            r0, r1 = ref_max[0], ref_max[1]
            pts2 = [
                (y[0] - r0, y[1] - r1)
                for y in y_points
                if y[0] > r0 and y[1] > r1
            ]
            return self._hv_2d(pts2)
        if dim == 3:
            r0, r1, r2 = ref_max[0], ref_max[1], ref_max[2]
            pts3 = [
                (y[0] - r0, y[1] - r1, y[2] - r2)
                for y in y_points
                if y[0] > r0 and y[1] > r1 and y[2] > r2
            ]
            return self._hv_3d(pts3)
        shifted: List[Tuple[float, ...]] = []
        for y in y_points:
            u = tuple(y_i - r_i for y_i, r_i in zip(y, ref_max))
            if all(v > 0.0 for v in u):
                shifted.append(u)
        if not shifted:
            return 0.0
        return self._hv_mc(shifted)

    def hypervolume(self, ref_point: Optional[Any] = None) -> float:
        """Compute dominated hypervolume of the current Pareto frontier."""
        if not self._frontier:
            return 0.0
        if ref_point is not None:
            ref_max = self._to_max_space(ref_point)
        else:
            ref_max = self._effective_ref_max()
        y_pts = [item["y"] for item in self._frontier.values()]
        return float(self._compute_hv_from_y(y_pts, ref_max))

    def _update_seen_bounds(self, y: Sequence[float]) -> None:
        if self._seen_min_y is None or self._seen_max_y is None:
            self._seen_min_y = list(y)
            self._seen_max_y = list(y)
            return
        for i, v in enumerate(y):
            if v < self._seen_min_y[i]:
                self._seen_min_y[i] = v
            if v > self._seen_max_y[i]:
                self._seen_max_y[i] = v

    def add(
        self,
        item_id: str,
        metrics: Any,
        payload: Optional[Dict[str, Any]] = None,
        *,
        ci_metrics: Optional[Dict[str, Tuple[float, float]]] = None,
        cost_gpu_hours: float = 0.0,
        cost_usd: float = 0.0,
    ) -> Dict[str, Any]:
        """Insert candidate into the archive, pruning dominated frontier entries and computing HV gain."""
        cid = str(item_id).strip()
        if not cid:
            raise ValueError("item_id must be non-empty")
        raw_vec, embedded_ci = self._coerce_vector_with_ci(metrics)
        if ci_metrics is not None and isinstance(ci_metrics, dict):
            parsed_ci: List[Tuple[float, float]] = []
            for (name, _), val in zip(self.objectives, raw_vec):
                pair = ci_metrics.get(name)
                if isinstance(pair, (tuple, list)) and len(pair) == 2:
                    flo = _finite_float(pair[0])
                    fhi = _finite_float(pair[1])
                    if flo is not None and fhi is not None:
                        parsed_ci.append((min(flo, fhi), max(flo, fhi)))
                        continue
                parsed_ci.append((val, val))
            embedded_ci = parsed_ci

        y_new = [s * v for s, v in zip(self._signs, raw_vec)]
        ci_y_new = self._ci_to_max_space(embedded_ci)
        metrics_dict = {name: val for (name, _), val in zip(self.objectives, raw_vec)}

        cg = max(0.0, _safe_float(cost_gpu_hours, 0.0))
        cu = max(0.0, _safe_float(cost_usd, 0.0))
        self._cum_gpu_hours += cg
        self._cum_usd += cu

        # Compute ref_max shared across before/after; reuse cached HV when ref_max is unchanged!
        ref_max = self._effective_ref_max(extra_y=y_new)
        if (
            self._cached_hv is not None
            and self._cached_ref_max == ref_max
            and cid not in self._frontier
        ):
            hv_before = self._cached_hv
        else:
            before_y = [e["y"] for k, e in self._frontier.items() if k != cid]
            hv_before = self._compute_hv_from_y(before_y, ref_max)

        self._update_seen_bounds(y_new)

        dominated_removed: List[str] = []
        dup_of: Optional[str] = None
        is_dominated = False

        if self.dominance_mode == "probabilistic":
            for other_id, entry in self._frontier.items():
                if other_id == cid:
                    continue
                ey = entry["y"]
                if all(abs(a - b) <= 1e-12 for a, b in zip(ey, y_new)):
                    dup_of = other_id
                    break
                if self._probabilistically_dominates(ey, y_new, entry.get("ci_y"), ci_y_new):
                    is_dominated = True
                    break
                if self._probabilistically_dominates(y_new, ey, ci_y_new, entry.get("ci_y")):
                    dominated_removed.append(other_id)
        else:
            dim = len(y_new)
            if dim == 3:
                n0, n1, n2 = y_new[0], y_new[1], y_new[2]
                for other_id, entry in self._frontier.items():
                    if other_id == cid:
                        continue
                    ey = entry["y"]
                    e0, e1, e2 = ey[0], ey[1], ey[2]
                    d0 = e0 - n0
                    d1 = e1 - n1
                    d2 = e2 - n2
                    if -1e-12 <= d0 <= 1e-12 and -1e-12 <= d1 <= 1e-12 and -1e-12 <= d2 <= 1e-12:
                        dup_of = other_id
                        break
                    if e0 >= n0 and e1 >= n1 and e2 >= n2:
                        if e0 > n0 or e1 > n1 or e2 > n2:
                            is_dominated = True
                            break
                    elif n0 >= e0 and n1 >= e1 and n2 >= e2:
                        if n0 > e0 or n1 > e1 or n2 > e2:
                            dominated_removed.append(other_id)
            else:
                for other_id, entry in self._frontier.items():
                    if other_id == cid:
                        continue
                    ey = entry["y"]
                    all_eq = True
                    e_ge = True
                    n_ge = True
                    e_gt = False
                    n_gt = False
                    for k in range(dim):
                        ek = ey[k]
                        nk = y_new[k]
                        diff = ek - nk
                        if diff > 1e-12 or diff < -1e-12:
                            all_eq = False
                        if ek < nk:
                            e_ge = False
                            n_gt = True
                        elif ek > nk:
                            n_ge = False
                            e_gt = True
                    if all_eq:
                        dup_of = other_id
                        break
                    if e_ge and e_gt:
                        is_dominated = True
                        break
                    if n_ge and n_gt:
                        dominated_removed.append(other_id)

        if dup_of is not None:
            self._cached_hv = hv_before
            self._cached_ref_max = list(ref_max)
            self._shift_history.append({
                "step": len(self._shift_history) + 1,
                "item_id": cid,
                "on_frontier": False,
                "cum_gpu_hours": round(self._cum_gpu_hours, 6),
                "cum_usd": round(self._cum_usd, 6),
                "hypervolume": round(hv_before, 8),
                "frontier_size": len(self._frontier),
            })
            return {
                "on_frontier": False,
                "duplicate_of": dup_of,
                "dominated_removed": [],
                "hv_before": round(hv_before, 8),
                "hv_after": round(hv_before, 8),
                "hv_gain": 0.0,
                "frontier_size": len(self._frontier),
            }
        if is_dominated:
            self._cached_hv = hv_before
            self._cached_ref_max = list(ref_max)
            self._shift_history.append({
                "step": len(self._shift_history) + 1,
                "item_id": cid,
                "on_frontier": False,
                "cum_gpu_hours": round(self._cum_gpu_hours, 6),
                "cum_usd": round(self._cum_usd, 6),
                "hypervolume": round(hv_before, 8),
                "frontier_size": len(self._frontier),
            })
            return {
                "on_frontier": False,
                "dominated_removed": [],
                "hv_before": round(hv_before, 8),
                "hv_after": round(hv_before, 8),
                "hv_gain": 0.0,
                "frontier_size": len(self._frontier),
            }

        for other_id in dominated_removed:
            self._frontier.pop(other_id, None)
        dominated_removed.sort()

        self._frontier[cid] = {
            "item_id": cid,
            "metrics": metrics_dict,
            "y": y_new,
            "ci_y": ci_y_new,
            "ci_raw": embedded_ci,
            "payload": dict(payload) if isinstance(payload, dict) else ({} if payload is None else {"value": payload}),
            "visits": 0,
            "created_ts": round(time.time(), 3),
        }

        after_y = [e["y"] for e in self._frontier.values()]
        hv_after = self._compute_hv_from_y(after_y, ref_max)
        self._cached_hv = hv_after
        self._cached_ref_max = list(ref_max)
        hv_gain = max(0.0, hv_after - hv_before)
        self._shift_history.append({
            "step": len(self._shift_history) + 1,
            "item_id": cid,
            "on_frontier": True,
            "cum_gpu_hours": round(self._cum_gpu_hours, 6),
            "cum_usd": round(self._cum_usd, 6),
            "hypervolume": round(hv_after, 8),
            "frontier_size": len(self._frontier),
        })
        return {
            "on_frontier": True,
            "dominated_removed": dominated_removed,
            "hv_before": round(hv_before, 8),
            "hv_after": round(hv_after, 8),
            "hv_gain": round(hv_gain, 8),
            "frontier_size": len(self._frontier),
        }

    def frontier_shift_curve(self) -> List[Dict[str, Any]]:
        """Return hypervolume progression over cumulative GPU-hours and USD (Cost-of-Discovery, Opp #26)."""
        return [dict(row) for row in self._shift_history]

    def _crowding_distances(self) -> Dict[str, float]:
        ids = sorted(self._frontier.keys())
        n = len(ids)
        if n == 0:
            return {}
        dim = len(self.objectives)
        if n <= 2:
            return {cid: float(1.5 * dim) for cid in ids}

        dist: Dict[str, float] = {cid: 0.0 for cid in ids}
        for d in range(dim):
            ordered = sorted(ids, key=lambda cid: (self._frontier[cid]["y"][d], cid))
            lo = self._frontier[ordered[0]]["y"][d]
            hi = self._frontier[ordered[-1]]["y"][d]
            span = hi - lo
            # Boundary points receive a finite bonus > max possible interior contribution (1.0)
            # so sparse extremes are favored while still decaying cleanly with visits.
            dist[ordered[0]] += 1.5
            dist[ordered[-1]] += 1.5
            if span <= 1e-12:
                continue
            for idx in range(1, n - 1):
                prev_v = self._frontier[ordered[idx - 1]]["y"][d]
                next_v = self._frontier[ordered[idx + 1]]["y"][d]
                dist[ordered[idx]] += (next_v - prev_v) / span
        return dist

    def select_parent(self) -> Optional[Dict[str, Any]]:
        """Select the frontier point maximizing crowding distance per visit to expand the frontier."""
        if not self._frontier:
            return None
        cd = self._crowding_distances()
        scored: List[Tuple[float, float, int, str]] = []
        for cid, entry in self._frontier.items():
            visits = max(0, int(entry.get("visits", 0)))
            c_val = cd.get(cid, 0.0)
            priority = c_val / float(visits + 1)
            scored.append((priority, c_val, -visits, cid))
        scored.sort(key=lambda x: (-x[0], -x[1], -x[2], x[3]))
        chosen_id = scored[0][3]
        entry = self._frontier[chosen_id]
        entry["visits"] = int(entry.get("visits", 0)) + 1
        return {
            "item_id": entry["item_id"],
            "metrics": dict(entry["metrics"]),
            "payload": dict(entry.get("payload") or {}),
            "visits": entry["visits"],
            "crowding_distance": round(cd.get(chosen_id, 0.0), 6),
        }

    def frontier(self) -> List[Dict[str, Any]]:
        """Return non-dominated frontier points sorted best-first by the primary objective."""
        if not self._frontier:
            return []
        cd = self._crowding_distances()
        ordered = sorted(
            self._frontier.values(),
            key=lambda e: (-e["y"][0], e["item_id"]),
        )
        return [
            {
                "item_id": e["item_id"],
                "metrics": dict(e["metrics"]),
                "payload": dict(e.get("payload") or {}),
                "visits": int(e.get("visits", 0)),
                "crowding_distance": round(cd.get(e["item_id"], 0.0), 6),
            }
            for e in ordered
        ]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": "nnharness.pareto_archive/v1",
            "objectives": [[name, d] for name, d in self.objectives],
            "ref_point": list(self.ref_point) if self.ref_point is not None else None,
            "mc_samples": self.mc_samples,
            "mc_seed": self.mc_seed,
            "dominance_mode": self.dominance_mode,
            "cum_gpu_hours": round(self._cum_gpu_hours, 6),
            "cum_usd": round(self._cum_usd, 6),
            "shift_history": [dict(r) for r in self._shift_history],
            "seen_min_y": list(self._seen_min_y) if self._seen_min_y is not None else None,
            "seen_max_y": list(self._seen_max_y) if self._seen_max_y is not None else None,
            "frontier": [
                {
                    "item_id": e["item_id"],
                    "metrics": dict(e["metrics"]),
                    "ci_raw": [list(p) for p in e["ci_raw"]] if e.get("ci_raw") else None,
                    "payload": dict(e.get("payload") or {}),
                    "visits": int(e.get("visits", 0)),
                    "created_ts": float(e.get("created_ts", 0.0)),
                }
                for e in self._frontier.values()
            ],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ParetoArchive":
        if not isinstance(data, dict):
            raise ValueError("ParetoArchive.from_dict expects a dict")
        objs: List[Tuple[str, str]] = []
        for o in data.get("objectives") or []:
            if isinstance(o, (list, tuple)) and len(o) == 2:
                name = str(o[0] or "").strip()
                d = str(o[1] or "minimize").strip().lower()
                if name and d in ("minimize", "maximize"):
                    objs.append((name, d))
        if not objs:
            objs = [("score", "minimize")]
        dm = str(data.get("dominance_mode") or "deterministic").strip().lower()
        if dm not in ("deterministic", "probabilistic"):
            dm = "deterministic"
        ref_pt = data.get("ref_point")
        try:
            obj = cls(
                objectives=objs,
                ref_point=ref_pt,
                mc_samples=max(256, _safe_int(data.get("mc_samples"), 8192)),
                mc_seed=_safe_int(data.get("mc_seed"), 42),
                dominance_mode=dm,
            )
        except (TypeError, ValueError):
            obj = cls(objectives=objs, ref_point=None, dominance_mode=dm)
        obj._cum_gpu_hours = max(0.0, _safe_float(data.get("cum_gpu_hours"), 0.0))
        obj._cum_usd = max(0.0, _safe_float(data.get("cum_usd"), 0.0))
        if isinstance(data.get("shift_history"), list):
            obj._shift_history = [dict(r) for r in data["shift_history"] if isinstance(r, dict)]
        smin = data.get("seen_min_y")
        smax = data.get("seen_max_y")
        if isinstance(smin, list) and isinstance(smax, list) and len(smin) == len(objs) and len(smax) == len(objs):
            pmin = [_finite_float(v) for v in smin]
            pmax = [_finite_float(v) for v in smax]
            if all(v is not None for v in pmin) and all(v is not None for v in pmax):
                obj._seen_min_y = [float(v) for v in pmin]  # type: ignore[arg-type]
                obj._seen_max_y = [float(v) for v in pmax]  # type: ignore[arg-type]
        for e in data.get("frontier") or []:
            if not isinstance(e, dict):
                continue
            cid = str(e.get("item_id") or "").strip()
            if not cid:
                continue
            try:
                raw_vec = obj._coerce_vector(e.get("metrics") or {})
            except (TypeError, ValueError):
                continue
            y = [s * v for s, v in zip(obj._signs, raw_vec)]
            ci_raw = None
            if isinstance(e.get("ci_raw"), list) and len(e["ci_raw"]) == len(objs):
                parsed_ci = []
                for p in e["ci_raw"]:
                    if isinstance(p, (list, tuple)) and len(p) == 2:
                        flo, fhi = _finite_float(p[0]), _finite_float(p[1])
                        if flo is not None and fhi is not None:
                            parsed_ci.append((min(flo, fhi), max(flo, fhi)))
                if len(parsed_ci) == len(objs):
                    ci_raw = parsed_ci
            obj._frontier[cid] = {
                "item_id": cid,
                "metrics": {name: val for (name, _), val in zip(obj.objectives, raw_vec)},
                "y": y,
                "ci_raw": ci_raw,
                "ci_y": obj._ci_to_max_space(ci_raw),
                "payload": dict(e.get("payload") or {}) if isinstance(e.get("payload"), dict) else {},
                "visits": max(0, _safe_int(e.get("visits"), 0)),
                "created_ts": _safe_float(e.get("created_ts"), 0.0),
            }
            obj._update_seen_bounds(y)
        return obj


# ------------------------------------------------------------------ 13. Power-Law Curve Extrapolator & Safe Halving
class PowerLawCurveExtrapolator:
    """Weighted power-law learning-curve extrapolator `y(s) = c + a * s^(-b)` (Opp #22).

    Fits decaying curves (minimizing loss or negated maximizing reward) using later-step weighting
    and computes an uncertainty band `[lcb, ucb]` at `target_step` so steep late-bloomers are not
    prematurely killed by early-rung halving.
    """

    def __init__(self, direction: str = "minimize"):
        d = str(direction or "minimize").strip().lower()
        if d not in ("minimize", "maximize"):
            raise ValueError(f"direction must be 'minimize' or 'maximize', got {direction!r}")
        self.direction = d

    def predict(
        self,
        history: Sequence[Tuple[float, float]],
        target_step: float,
    ) -> Dict[str, Any]:
        """Extrapolate `(step, score)` observations to `target_step` with optimistic/pessimistic bounds."""
        pts: List[Tuple[float, float]] = []
        for s_raw, y_raw in history:
            sf = _finite_float(s_raw)
            yf = _finite_float(y_raw)
            if sf is not None and yf is not None and sf > 0.0:
                pts.append((sf, yf))
        pts.sort(key=lambda p: p[0])
        tgt = _finite_float(target_step)
        if not pts or tgt is None or tgt <= 0.0:
            return {
                "ok": False,
                "predicted": None,
                "lcb": None,
                "ucb": None,
                "std_err": 0.0,
                "extrapolated": False,
            }
        last_s, last_y = pts[-1]
        if len(pts) < 2 or tgt <= last_s:
            return {
                "ok": True,
                "predicted": last_y,
                "lcb": last_y,
                "ucb": last_y,
                "std_err": 0.0,
                "asymptote": last_y,
                "exponent": 0.0,
                "r2": 1.0,
                "extrapolated": False,
            }

        # Work in minimizing-loss orientation (y_min = score if minimize else -score)
        sign = 1.0 if self.direction == "minimize" else -1.0
        xs = [p[0] for p in pts]
        ys = [sign * p[1] for p in pts]

        # Non-decreasing curve in minimize space -> conservative flat prediction with residual band
        if ys[-1] >= ys[0]:
            spread = max(abs(ys[-1] - ys[0]), 1e-6)
            pred_min = ys[-1]
            se = 0.5 * spread
            pred_orig = sign * pred_min
            lo = min(sign * (pred_min - 1.5 * se), sign * (pred_min + 1.5 * se))
            hi = max(sign * (pred_min - 1.5 * se), sign * (pred_min + 1.5 * se))
            return {
                "ok": True,
                "predicted": round(pred_orig, 6),
                "lcb": round(lo, 6),
                "ucb": round(hi, 6),
                "std_err": round(se, 6),
                "asymptote": round(pred_orig, 6),
                "exponent": 0.0,
                "r2": 0.0,
                "extrapolated": True,
            }

        y_min = min(ys)
        y_max = max(ys)
        span = max(y_max - y_min, 1e-6)
        log_xs = [math.log(x) for x in xs]
        weights = [x / last_s for x in xs]  # later rungs weighted higher
        w_sum = sum(weights)

        # Grid-search asymptote `c < y_min`, solving exact weighted OLS for log(y - c) = log(a) - b * log(x)
        best_sse = float("inf")
        best_params = (y_min - 0.1 * span, span, 0.3)
        c_cands = [y_min - frac * span for frac in (
            0.01, 0.03, 0.06, 0.10, 0.15, 0.22, 0.30, 0.40, 0.55, 0.75, 1.0, 1.4, 2.0, 3.0, 5.0
        )]
        if y_min > 0.0:
            c_cands.extend([0.0, 0.25 * y_min, 0.5 * y_min, 0.75 * y_min, 0.9 * y_min])

        for c in c_cands:
            if c >= y_min - 1e-9:
                continue
            log_dy = [math.log(max(1e-12, y - c)) for y in ys]
            mx = sum(w * lx for w, lx in zip(weights, log_xs)) / w_sum
            my = sum(w * ly for w, ly in zip(weights, log_dy)) / w_sum
            sxx = sum(w * (lx - mx) ** 2 for w, lx in zip(weights, log_xs))
            if sxx <= 1e-12:
                continue
            sxy = sum(w * (lx - mx) * (ly - my) for w, lx, ly in zip(weights, log_xs, log_dy))
            b = max(0.05, min(2.0, -sxy / sxx))
            log_a = my + b * mx
            a = math.exp(min(60.0, max(-60.0, log_a)))
            sse = sum(w * ((c + a * (x ** -b)) - y) ** 2 for w, x, y in zip(weights, xs, ys))
            if sse < best_sse:
                best_sse = sse
                best_params = (c, a, b)

        c_hat, a_hat, b_hat = best_params
        pred_min = c_hat + a_hat * (tgt ** -b_hat)
        # Clamp extreme wild extrapolation to a sane floor below y_min
        pred_min = max(y_min - 2.0 * span, min(y_max, pred_min))

        rmse = math.sqrt(best_sse / max(1e-9, w_sum))
        mean_y = sum(ys) / float(len(ys))
        ss_tot = sum((y - mean_y) ** 2 for y in ys)
        ss_res = sum(((c_hat + a_hat * (x ** -b_hat)) - y) ** 2 for x, y in zip(xs, ys))
        r2 = max(0.0, 1.0 - ss_res / ss_tot) if ss_tot > 1e-18 else 1.0

        extrap_ratio = max(1.0, tgt / last_s)
        # Uncertainty widens with fit residual + log extrapolation distance + small-N factor
        se = max(rmse, 0.05 * abs(ys[-1] - pred_min)) * math.sqrt(1.0 + 0.5 * math.log(extrap_ratio)) / math.sqrt(max(1.0, len(pts) - 1.0))
        opt_min = pred_min - 1.5 * se
        pes_min = pred_min + 1.5 * se

        pred_orig = sign * pred_min
        lo = min(sign * opt_min, sign * pes_min)
        hi = max(sign * opt_min, sign * pes_min)
        return {
            "ok": True,
            "predicted": round(pred_orig, 6),
            "lcb": round(lo, 6),
            "ucb": round(hi, 6),
            "std_err": round(se, 6),
            "asymptote": round(sign * c_hat, 6),
            "exponent": round(b_hat, 4),
            "r2": round(r2, 4),
            "extrapolated": True,
        }
class SafeHalvingScheduler:
    """ComputeWise-calibrated rung halving scheduler with Top-K safety floor.

    At every rung, promotes `min(n, max(keep_top_k, ceil(n * keep_fraction)))` candidates.
    With the default `keep_top_k=2`, at least 2 candidates survive early noisy cuts so
    late-blooming winners (such as `circuit-muon` on the ComputeWise `pkg-halving` fixture)
    are preserved while bottom candidates are pruned early to save GPU budget.
    """

    def __init__(
        self,
        rungs: Sequence[int],
        keep_top_k: int = 2,
        keep_fraction: float = 0.5,
        direction: str = "minimize",
        *,
        use_curve_extrapolation: bool = False,
    ):
        clean_rungs = sorted({int(r) for r in (rungs or ())})
        if not clean_rungs or any(r <= 0 for r in clean_rungs):
            raise ValueError(f"rungs must be a non-empty sequence of positive ints, got {rungs!r}")
        d = str(direction).strip().lower()
        if d not in ("minimize", "maximize"):
            raise ValueError(f"direction must be 'minimize' or 'maximize', got {direction!r}")
        frac = float(keep_fraction)
        if not (0.0 < frac <= 1.0):
            raise ValueError(f"keep_fraction must be in (0.0, 1.0], got {keep_fraction!r}")

        self.rungs: List[int] = clean_rungs
        self.keep_top_k: int = max(1, int(keep_top_k))
        self.keep_fraction: float = frac
        self.direction: str = d
        self.use_curve_extrapolation: bool = bool(use_curve_extrapolation)
        self._extrapolator = PowerLawCurveExtrapolator(direction=d)
        self._records: Dict[int, Dict[str, Dict[str, Any]]] = {}
        self._decisions: Dict[int, Dict[str, Any]] = {}

    def register(
        self,
        candidate_id: str,
        rung: int,
        score: Optional[float],
        cost_s: float = 0.0,
    ) -> Dict[str, Any]:
        """Register a candidate's observed `score` and incremental `cost_s` at `rung`."""
        cid = str(candidate_id).strip()
        if not cid:
            raise ValueError("candidate_id must be non-empty")
        r = int(rung)
        if r <= 0:
            raise ValueError(f"rung must be positive, got {rung!r}")
        fscore = _finite_float(score)
        fcost = _finite_float(cost_s)
        eff_cost = max(0.0, fcost if fcost is not None else 0.0)
        rec = {"score": fscore, "cost_s": eff_cost, "ts": round(time.time(), 3)}
        self._records.setdefault(r, {})[cid] = rec
        self._decisions.pop(r, None)
        return {"candidate_id": cid, "rung": r, "score": fscore, "cost_s": eff_cost}

    def _candidate_history(self, cid: str, up_to_rung: int) -> List[Tuple[float, float]]:
        hist: List[Tuple[float, float]] = []
        for r_k in sorted(self._records.keys()):
            if r_k > up_to_rung:
                continue
            rec = self._records[r_k].get(cid)
            if rec is not None and rec.get("score") is not None:
                hist.append((float(r_k), float(rec["score"])))
        return hist

    def _rank_rung(
        self,
        entries: Dict[str, Dict[str, Any]],
        *,
        rung: Optional[int] = None,
        use_extrapolation: bool = False,
    ) -> Tuple[List[str], Dict[str, Dict[str, Any]]]:
        extrap_info: Dict[str, Dict[str, Any]] = {}
        final_rung = float(max(self.rungs))

        def _sort_key(cid: str) -> Tuple[int, float, str]:
            sc = entries[cid].get("score")
            if sc is None:
                return (1, 0.0, cid)
            eff = float(sc)
            if use_extrapolation and rung is not None and float(rung) < final_rung:
                hist = self._candidate_history(cid, rung)
                if len(hist) >= 2:
                    pr = self._extrapolator.predict(hist, final_rung)
                    extrap_info[cid] = pr
                    if pr.get("ok") and pr.get("lcb") is not None and pr.get("ucb") is not None:
                        # Optimistic final-rung bound preserves steep late-bloomers!
                        eff = float(pr["lcb"]) if self.direction == "minimize" else float(pr["ucb"])
            val = eff if self.direction == "minimize" else -eff
            return (0, val, cid)

        return sorted(entries.keys(), key=_sort_key), extrap_info

    def decide_rung(self, rung: int, *, use_extrapolation: Optional[bool] = None) -> Dict[str, Any]:
        """Compute promoted and pruned candidates at `rung` enforcing `max(keep_top_k, ceil(n * keep_fraction))`."""
        r = int(rung)
        use_ext = self.use_curve_extrapolation if use_extrapolation is None else bool(use_extrapolation)
        if not use_ext and r in self._decisions:
            cached = self._decisions[r]
            return {
                "rung": cached["rung"],
                "promoted": list(cached["promoted"]),
                "pruned": list(cached["pruned"]),
                "scores": dict(cached["scores"]),
                "keep_top_k": cached["keep_top_k"],
                "winner": cached["winner"],
            }
        entries = self._records.get(r) or {}
        ordered, extrap_info = self._rank_rung(entries, rung=r, use_extrapolation=use_ext)
        n = len(ordered)
        keep_n = min(n, max(self.keep_top_k, int(math.ceil(n * self.keep_fraction)))) if n > 0 else 0
        promoted = ordered[:keep_n]
        pruned = ordered[keep_n:]
        scores = {cid: entries[cid]["score"] for cid in ordered}
        dec: Dict[str, Any] = {
            "rung": r,
            "promoted": promoted,
            "pruned": pruned,
            "scores": scores,
            "keep_top_k": self.keep_top_k,
            "winner": promoted[0] if promoted else None,
        }
        if use_ext and extrap_info:
            dec["extrapolations"] = extrap_info
        if not use_ext:
            self._decisions[r] = dec
        out = {
            "rung": dec["rung"],
            "promoted": list(dec["promoted"]),
            "pruned": list(dec["pruned"]),
            "scores": dict(dec["scores"]),
            "keep_top_k": dec["keep_top_k"],
            "winner": dec["winner"],
        }
        if "extrapolations" in dec:
            out["extrapolations"] = dec["extrapolations"]
        return out

    def is_promoted(self, candidate_id: str, rung: int) -> bool:
        """Return True iff `candidate_id` survives the cut at `rung`."""
        dec = self.decide_rung(rung)
        return str(candidate_id).strip() in dec["promoted"]

    def savings_summary(self, full_rung_cost_s: float) -> Dict[str, Any]:
        """Summarize actual vs full-budget cost and percentage saved across all registered candidates."""
        full_c = max(0.0, float(_finite_float(full_rung_cost_s) or 0.0))
        all_cands: Set[str] = set()
        recorded_per_cand: Dict[str, float] = {}
        max_rung_per_cand: Dict[str, int] = {}
        for r, entries in self._records.items():
            for cid, rec in entries.items():
                all_cands.add(cid)
                recorded_per_cand[cid] = recorded_per_cand.get(cid, 0.0) + float(rec.get("cost_s") or 0.0)
                if cid not in max_rung_per_cand or r > max_rung_per_cand[cid]:
                    max_rung_per_cand[cid] = r

        n_cands = len(all_cands)
        full_total = float(n_cands) * full_c
        recorded_sum = sum(recorded_per_cand.values())
        if recorded_sum > 0.0:
            per_cand = recorded_per_cand
            cost_source = "recorded"
        else:
            max_rung = float(max(self.rungs))
            per_cand = {
                cid: full_c * (float(max_rung_per_cand.get(cid, 0)) / max_rung)
                for cid in all_cands
            }
            cost_source = "rung_proportional"

        actual_total = sum(per_cand.values())
        saved = max(0.0, full_total - actual_total)
        savings_pct = (100.0 * saved / full_total) if full_total > 0.0 else 0.0
        return {
            "candidates": n_cands,
            "full_rung_cost_s": round(full_c, 4),
            "full_budget_cost_s": round(full_total, 4),
            "actual_cost_s": round(actual_total, 4),
            "saved_cost_s": round(saved, 4),
            "savings_pct": round(savings_pct, 2),
            "cost_source": cost_source,
            "per_candidate_cost_s": {cid: round(per_cand[cid], 4) for cid in sorted(all_cands)},
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": "nnharness.safe_halving/v1",
            "rungs": list(self.rungs),
            "keep_top_k": self.keep_top_k,
            "keep_fraction": self.keep_fraction,
            "direction": self.direction,
            "use_curve_extrapolation": self.use_curve_extrapolation,
            "records": {
                str(r): {cid: dict(rec) for cid, rec in entries.items()}
                for r, entries in sorted(self._records.items())
            },
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SafeHalvingScheduler":
        if not isinstance(data, dict):
            raise ValueError("SafeHalvingScheduler.from_dict expects a dict")
        _raw_rungs = data.get("rungs")
        raw_rungs: List[Any] = _raw_rungs if isinstance(_raw_rungs, list) else []
        clean_rungs = [r for r in (_safe_int(x, 0) for x in raw_rungs) if r > 0]
        if not clean_rungs:
            clean_rungs = [1]
        frac = _safe_float(data.get("keep_fraction"), 0.5)
        if not (0.0 < frac <= 1.0):
            frac = 0.5
        d = str(data.get("direction") or "minimize").strip().lower()
        if d not in ("minimize", "maximize"):
            d = "minimize"
        obj = cls(
            rungs=clean_rungs,
            keep_top_k=max(1, _safe_int(data.get("keep_top_k"), 2)),
            keep_fraction=frac,
            direction=d,
            use_curve_extrapolation=bool(data.get("use_curve_extrapolation", False)),
        )
        _raw_recs = data.get("records")
        raw_recs: Dict[str, Any] = _raw_recs if isinstance(_raw_recs, dict) else {}
        for r_key, entries in raw_recs.items():
            if not isinstance(entries, dict):
                continue
            r_int = _safe_int(r_key, 0)
            if r_int <= 0:
                continue
            obj._records[r_int] = {}
            for cid, rec in entries.items():
                if isinstance(rec, dict):
                    obj._records[r_int][str(cid)] = {
                        "score": _finite_float(rec.get("score")),
                        "cost_s": max(0.0, _safe_float(rec.get("cost_s"), 0.0)),
                        "ts": _safe_float(rec.get("ts"), 0.0),
                    }
        return obj


# ------------------------------------------------------------------ 14. Meta-Scratchpad (Positive Dual Memory)
_STOP_WORDS: Set[str] = {
    "the", "and", "for", "with", "from", "into", "that", "this", "use", "using",
    "add", "added", "set", "make", "change", "changed", "update", "updated", "try",
    "over", "under", "more", "less", "only", "when", "then", "than", "have", "has",
    "are", "was", "were", "been", "not", "all", "new", "run", "iter", "step", "code",
}


def _extract_meaningful_tokens(text: str) -> Set[str]:
    toks = set(re.findall(r"[a-z][a-z0-9_]{2,}", str(text or "").lower()))
    return {t for t in toks if t not in _STOP_WORDS}


class MetaScratchpad:
    """ShinkaEvolve-style online positive-insight dual memory (WIN_PATTERNS.md).

    Complements FailureMemory / DEAD_ENDS.md by recording verified winning mutations,
    aggregating recurring high-gain patterns/tags, synthesizing bounded macro-insights
    for worker prompts, and providing tag/token affinity scoring for ProposalScreener.
    """

    def __init__(self, *, max_entries: int = 200):
        self.max_entries = max(1, int(max_entries))
        self.wins: List[Dict[str, Any]] = []

    def record_win(
        self,
        *,
        iteration: int,
        commit: str,
        gain: float,
        summary: str,
        diff_excerpt: str = "",
        island: int = 0,
        tags: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Record a verified winning mutation."""
        fgain = _finite_float(gain)
        eff_gain = max(0.0, fgain if fgain is not None else 0.0)
        clean_tags = sorted({str(t).strip().lower() for t in (tags or ()) if str(t).strip()})
        entry: Dict[str, Any] = {
            "iteration": int(iteration),
            "commit": str(commit or "").strip(),
            "gain": round(eff_gain, 8),
            "summary": str(summary or "").strip()[:400],
            "diff_excerpt": str(diff_excerpt or "").strip()[:600],
            "island": int(island),
            "tags": clean_tags,
            "ts": round(time.time(), 3),
        }
        self.wins.append(entry)
        if len(self.wins) > self.max_entries:
            # Preserve top-10 highest-gain wins plus most recent wins within max_entries
            top_indices = {
                idx for idx, _ in sorted(
                    enumerate(self.wins),
                    key=lambda kv: (kv[1]["gain"], kv[0]),
                    reverse=True,
                )[:min(10, self.max_entries)]
            }
            kept: List[Dict[str, Any]] = []
            need_recent = self.max_entries - len(top_indices)
            recent_indices = [i for i in range(len(self.wins)) if i not in top_indices][-need_recent:] if need_recent > 0 else []
            keep_set = top_indices | set(recent_indices)
            for idx, item in enumerate(self.wins):
                if idx in keep_set:
                    kept.append(item)
            self.wins = kept
        return dict(entry)

    def top_patterns(self, limit: int = 8) -> List[Dict[str, Any]]:
        """Aggregate recurring winning tags/patterns ranked by frequency and cumulative gain."""
        agg: Dict[str, Dict[str, Any]] = {}
        for w in self.wins:
            w_tags = list(w.get("tags") or [])
            if not w_tags:
                # Fall back to meaningful summary tokens when explicit tags are absent
                w_tags = sorted(_extract_meaningful_tokens(w.get("summary") or ""))[:4]
            g = float(w.get("gain") or 0.0)
            isl = int(w.get("island") or 0)
            for tag in w_tags:
                st = agg.get(tag)
                if st is None:
                    st = {
                        "tag": tag,
                        "count": 0,
                        "total_gain": 0.0,
                        "best_gain": 0.0,
                        "islands": set(),
                        "latest_summary": "",
                    }
                    agg[tag] = st
                st["count"] += 1
                st["total_gain"] += g
                if g > st["best_gain"]:
                    st["best_gain"] = g
                st["islands"].add(isl)
                if w.get("summary"):
                    st["latest_summary"] = str(w["summary"])

        rows: List[Dict[str, Any]] = []
        for st in agg.values():
            cnt = int(st["count"])
            rows.append({
                "tag": st["tag"],
                "count": cnt,
                "total_gain": round(st["total_gain"], 6),
                "mean_gain": round(st["total_gain"] / float(cnt), 6) if cnt else 0.0,
                "best_gain": round(st["best_gain"], 6),
                "islands": sorted(st["islands"]),
                "latest_summary": st["latest_summary"],
            })
        rows.sort(key=lambda r: (r["count"], r["total_gain"], r["best_gain"], r["tag"]), reverse=True)
        return rows[:max(1, int(limit))]

    def affinity_score(self, text: str = "", tags: Optional[Sequence[str]] = None) -> float:
        """Return [0.0, 1.0] alignment of candidate text/tags with proven winning patterns."""
        if not self.wins:
            return 0.0
        patterns = self.top_patterns(limit=24)
        if not patterns:
            return 0.0
        cand_toks = _extract_meaningful_tokens(text)
        cand_tags = {str(t).strip().lower() for t in (tags or ()) if str(t).strip()}
        cand_all = cand_toks | cand_tags
        if not cand_all:
            return 0.0

        # Score matching explicit winning tags + winning summary tokens weighted by count & gain
        matched_weight = 0.0
        total_top_weight = 0.0
        for idx, pat in enumerate(patterns):
            w = float(pat["count"]) * (1.0 + float(pat["mean_gain"]))
            if idx < 6:
                total_top_weight += w
            tag = str(pat["tag"]).lower()
            tag_parts = set(re.findall(r"[a-z][a-z0-9_]{2,}", tag)) | {tag}
            if tag in cand_tags:
                matched_weight += 1.5 * w
            elif tag in cand_all or (tag_parts & cand_all):
                matched_weight += w

        # Secondary check against top-5 winning summary tokens
        sum_toks: Set[str] = set()
        for win in sorted(self.wins, key=lambda x: x["gain"], reverse=True)[:5]:
            sum_toks |= _extract_meaningful_tokens(win.get("summary") or "")
        extra_hits = len(cand_all & sum_toks)
        denom = max(1.0, total_top_weight)
        raw = (matched_weight / denom) + 0.08 * float(min(extra_hits, 4))
        return round(max(0.0, min(1.0, raw)), 6)

    def synthesize(self, max_chars: int = 2500) -> str:
        """Synthesize a strictly <= `max_chars` macro-insight block for agent prompts."""
        cap = int(max_chars)
        if cap <= 0:
            return ""
        if not self.wins:
            return _truncate_str("No verified wins recorded yet.", cap)

        tot_gain = sum(float(w.get("gain") or 0.0) for w in self.wins)
        best_win = max(self.wins, key=lambda w: float(w.get("gain") or 0.0))
        islands = sorted({int(w.get("island") or 0) for w in self.wins})
        header = (
            f"## Meta-Scratchpad (Verified Win Insights)\n"
            f"Wins: {len(self.wins)} | Cumulative gain: +{tot_gain:.4f} | "
            f"Best single gain: +{float(best_win['gain']):.4f} (iter {best_win['iteration']}) | "
            f"Active islands: {islands}"
        )
        if len(header) >= cap:
            return _truncate_str(header, cap)

        lines: List[str] = [header]
        patterns = self.top_patterns(limit=6)
        if patterns:
            pat_strs = [f"{p['tag']} ({p['count']}x, avg +{p['mean_gain']:.4f})" for p in patterns]
            lines.append("Recurring positive patterns: " + ", ".join(pat_strs))

        top_wins = sorted(self.wins, key=lambda w: (float(w["gain"]), int(w["iteration"])), reverse=True)[:5]
        lines.append("Top verified breakthroughs:")
        seen_iters: Set[int] = set()
        for w in top_wins:
            seen_iters.add(int(w["iteration"]))
            tag_s = f" [{', '.join(w['tags'])}]" if w.get("tags") else ""
            lines.append(
                f"- iter {w['iteration']} (island {w['island']}, +{float(w['gain']):.4f}){tag_s}: "
                f"{_truncate_str(w['summary'], 180)}"
            )

        recent = [w for w in self.wins[-3:] if int(w["iteration"]) not in seen_iters]
        if recent:
            lines.append("Recent verified wins:")
            for w in reversed(recent):
                lines.append(
                    f"- iter {w['iteration']} (island {w['island']}, +{float(w['gain']):.4f}): "
                    f"{_truncate_str(w['summary'], 160)}"
                )

        packed: List[str] = []
        used = 0
        for ln in lines:
            add = len(ln) + (1 if packed else 0)
            if used + add <= cap:
                packed.append(ln)
                used += add
            else:
                break
        out = "\n".join(packed)
        if len(out) > cap:
            out = _truncate_str(out, cap)
        return out

    def render_win_patterns_md(self) -> str:
        """Render a structured Markdown `WIN_PATTERNS.md` report mirroring `DEAD_ENDS.md`."""
        lines: List[str] = ["# WIN_PATTERNS", ""]
        if not self.wins:
            lines.append("No verified winning patterns recorded yet.")
            return "\n".join(lines) + "\n"

        tot_gain = sum(float(w.get("gain") or 0.0) for w in self.wins)
        islands = sorted({int(w.get("island") or 0) for w in self.wins})
        lines.append(
            f"Verified positive mutations ({len(self.wins)} wins, cumulative gain `+{tot_gain:.5f}`, "
            f"islands: {', '.join(str(i) for i in islands)}):"
        )
        lines.append("")

        patterns = self.top_patterns(limit=12)
        if patterns:
            lines.append("## Recurring Positive Patterns")
            lines.append("")
            for p in patterns:
                hit_s = f" ({p['count']}x)" if p["count"] > 1 else " (1x)"
                lines.append(
                    f"- **{p['tag']}**{hit_s} — avg gain `+{p['mean_gain']:.5f}`, "
                    f"best `+{p['best_gain']:.5f}`, islands `{p['islands']}`"
                )
            lines.append("")

        lines.append("## Top Verified Breakthroughs")
        lines.append("")
        ranked = sorted(self.wins, key=lambda w: (float(w["gain"]), int(w["iteration"])), reverse=True)
        for w in ranked[:20]:
            tag_s = f" | tags: {', '.join(w['tags'])}" if w.get("tags") else ""
            commit_s = f" `{w['commit'][:10]}`" if w.get("commit") else ""
            lines.append(
                f"- **iter {w['iteration']}**{commit_s} (island {w['island']}, gain `+{float(w['gain']):.5f}`{tag_s}): "
                f"{w['summary']}"
            )
            if w.get("diff_excerpt"):
                excerpt = re.sub(r"\s+", " ", str(w["diff_excerpt"])).strip()
                lines.append(f"  - Diff excerpt: `{_truncate_str(excerpt, 200)}`")
        return "\n".join(lines) + "\n"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": "nnharness.meta_scratchpad/v1",
            "max_entries": self.max_entries,
            "wins": [dict(w, tags=list(w.get("tags") or [])) for w in self.wins],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MetaScratchpad":
        if not isinstance(data, dict):
            return cls()
        obj = cls(max_entries=max(1, _safe_int(data.get("max_entries"), 200)))
        for w in data.get("wins") or []:
            if not isinstance(w, dict):
                continue
            obj.wins.append({
                "iteration": _safe_int(w.get("iteration"), 0),
                "commit": str(w.get("commit") or ""),
                "gain": _safe_float(w.get("gain"), 0.0),
                "summary": str(w.get("summary") or ""),
                "diff_excerpt": str(w.get("diff_excerpt") or ""),
                "island": _safe_int(w.get("island"), 0),
                "tags": [str(t).lower() for t in (w.get("tags") or []) if str(t).strip()],
                "ts": _safe_float(w.get("ts"), 0.0),
            })
        return obj


# ------------------------------------------------------------------ 15. AdaEvolve Adaptive Island Controller
class AdaEvolveController:
    """UC Berkeley SkyDiscover AdaEvolve + bounded EvoX strategy pivot + orthogonal crossover.

    - Routes compute across `num_islands` via a scale-invariant UCB island bandit driven by
      each island's EMA accumulated improvement signal (`ema_gain`), concentrating trials on
      productive islands while starving dead ones.
    - Selects 1 primary elite parent from the active island + up to `n_inspirations`
      orthogonal high-performing ancestors from other islands maximizing AST/shingle
      novelty distance (`NoveltyFilter.similarity`).
    - Adapts strictly whitelisted search strategy parameters (`mutation_style`,
      `exploration_c` in `[0.5, 2.5]`, `novelty_threshold` in `[0.75, 0.95]`) on global
      stalls — never mutating harness, guard, or evaluator code.
    """

    MUTATION_STYLES: Tuple[str, ...] = ("tweak", "crossover", "architectural_leap")
    EXPLORATION_C_BOUNDS: Tuple[float, float] = (0.5, 2.5)
    NOVELTY_THRESHOLD_BOUNDS: Tuple[float, float] = (0.75, 0.95)

    def __init__(
        self,
        num_islands: int = 3,
        *,
        direction: str = "minimize",
        ema_alpha: float = 0.35,
        stall_pivot_after: int = 4,
        exploration_c: float = 1.0,
        novelty_threshold: float = 0.88,
        max_elites_per_island: int = 12,
    ):
        d = str(direction).strip().lower()
        if d not in ("minimize", "maximize"):
            raise ValueError(f"direction must be 'minimize' or 'maximize', got {direction!r}")
        alpha = float(ema_alpha)
        if not (0.0 < alpha <= 1.0):
            raise ValueError(f"ema_alpha must be in (0.0, 1.0], got {ema_alpha!r}")

        self.num_islands = max(1, int(num_islands))
        self.direction = d
        self.ema_alpha = alpha
        self.stall_pivot_after = max(1, int(stall_pivot_after))
        self.max_elites_per_island = max(1, int(max_elites_per_island))

        self.strategy: Dict[str, Any] = {
            "mutation_style": "tweak",
            "exploration_c": self._clamp_exploration(exploration_c),
            "novelty_threshold": self._clamp_novelty(novelty_threshold),
            "pivot_count": 0,
            "last_pivot_reason": "",
        }
        self.islands: List[Dict[str, Any]] = [self._empty_island(i) for i in range(self.num_islands)]
        self.global_trials = 0
        self.global_stalls = 0
        self.total_improvements = 0
        self._novelty = NoveltyFilter(threshold=self.strategy["novelty_threshold"])

    @classmethod
    def _clamp_exploration(cls, val: float) -> float:
        lo, hi = cls.EXPLORATION_C_BOUNDS
        return round(max(lo, min(hi, float(val))), 4)

    @classmethod
    def _clamp_novelty(cls, val: float) -> float:
        lo, hi = cls.NOVELTY_THRESHOLD_BOUNDS
        return round(max(lo, min(hi, float(val))), 4)

    @staticmethod
    def _empty_island(idx: int) -> Dict[str, Any]:
        return {
            "island": idx,
            "trials": 0,
            "improvements": 0,
            "stalls": 0,
            "ema_gain": 0.0,
            "ema_hit_rate": 0.0,
            "total_gain": 0.0,
            "best_score": None,
            "elites": [],
        }

    def _better(self, new_val: float, old_val: float) -> bool:
        return (new_val > old_val) if self.direction == "maximize" else (new_val < old_val)

    def _meta_guidance(self) -> str:
        style = self.strategy["mutation_style"]
        exp_c = self.strategy["exploration_c"]
        nov_th = self.strategy["novelty_threshold"]
        if style == "tweak":
            return (
                f"Strategy=tweak (exploration_c={exp_c}, novelty_threshold={nov_th}): "
                "refine the primary elite with focused, high-confidence single-axis improvements."
            )
        if style == "crossover":
            return (
                f"Strategy=crossover (exploration_c={exp_c}, novelty_threshold={nov_th}): "
                "synthesize a hybrid combining the primary elite with mechanisms from the orthogonal inspiration ancestors."
            )
        return (
            f"Strategy=architectural_leap (exploration_c={exp_c}, novelty_threshold={nov_th}): "
            "campaign is stalled in a local basin; propose a structurally distinct mechanism/architecture "
            "inspired by orthogonal islands while respecting hard constraints."
        )

    def select_island(self) -> int:
        """Select the next island using a scale-invariant EMA-gain UCB bandit."""
        if self.num_islands == 1:
            return 0
        # Explore every island once first
        for isl in self.islands:
            if int(isl["trials"]) == 0:
                return int(isl["island"])

        total_n = max(1, sum(int(isl["trials"]) for isl in self.islands))
        log_n = math.log(float(max(2, total_n)))
        max_ema = max(float(isl["ema_gain"]) for isl in self.islands)
        # Scale exploration constant relative to normalized [0, 1] productivity so dead islands starve cleanly
        c_eff = 0.30 * float(self.strategy["exploration_c"])

        best_idx = 0
        best_ucb = float("-inf")
        for isl in self.islands:
            n_i = max(1, int(isl["trials"]))
            norm_gain = (float(isl["ema_gain"]) / max_ema) if max_ema > 1e-12 else 0.0
            hit_rate = float(isl.get("ema_hit_rate", 0.0))
            productivity = 0.70 * norm_gain + 0.30 * hit_rate
            ucb = productivity + c_eff * math.sqrt(log_n / float(n_i))
            if ucb > best_ucb:
                best_ucb = ucb
                best_idx = int(isl["island"])
        return best_idx

    def _island_best_elite(self, idx: int) -> Optional[Dict[str, Any]]:
        elites = self.islands[idx]["elites"]
        if not elites:
            return None
        return max(
            elites,
            key=lambda e: (float(e["score"]) if self.direction == "maximize" else -float(e["score"]), float(e.get("ts", 0.0))),
        )

    def select_parents(self, island: int, *, n_inspirations: int = 2) -> Dict[str, Any]:
        """Select 1 primary elite from `island` + up to `n_inspirations` orthogonal ancestors from other islands."""
        idx = int(island) % self.num_islands
        primary = self._island_best_elite(idx)
        if primary is None:
            # Fall back to best elite across all islands if this island is empty
            all_elites = [e for isl in self.islands for e in isl["elites"]]
            if all_elites:
                primary = max(
                    all_elites,
                    key=lambda e: (float(e["score"]) if self.direction == "maximize" else -float(e["score"]), float(e.get("ts", 0.0))),
                )

        if primary is None:
            return {
                "island": idx,
                "primary": None,
                "inspirations": [],
                "strategy": dict(self.strategy),
                "meta_guidance": self._meta_guidance(),
            }

        k_insp = max(0, int(n_inspirations))
        # Candidate pool: high-performing elites strictly from OTHER islands
        pool: List[Dict[str, Any]] = []
        for other_idx, isl in enumerate(self.islands):
            if other_idx == idx:
                continue
            ranked_other = sorted(
                isl["elites"],
                key=lambda e: (float(e["score"]) if self.direction == "maximize" else -float(e["score"]), float(e.get("ts", 0.0))),
                reverse=True,
            )
            for cand in ranked_other[:4]:
                if cand["candidate_id"] != primary["candidate_id"]:
                    pool.append(cand)

        inspirations: List[Dict[str, Any]] = []
        if k_insp > 0 and pool:
            # Compute normalized quality scores across the pool as a secondary tie-breaker
            scores = [float(c["score"]) for c in pool if _finite_float(c.get("score")) is not None]
            lo_s = min(scores) if scores else 0.0
            hi_s = max(scores) if scores else 0.0
            span_s = hi_s - lo_s

            def _norm_q(c: Dict[str, Any]) -> float:
                fv = _finite_float(c.get("score"))
                if fv is None or span_s <= 1e-12:
                    return 0.5
                return (fv - lo_s) / span_s if self.direction == "maximize" else (hi_s - fv) / span_s

            # Greedy max-min novelty distance selection via NoveltyFilter.similarity
            selected_texts: List[str] = [str(primary.get("code_text") or "")]
            remaining = list(pool)
            for _ in range(min(k_insp, len(remaining))):
                best_pos = 0
                best_obj = float("-inf")
                best_min_dist = 0.0
                for pos, cand in enumerate(remaining):
                    ctext = str(cand.get("code_text") or "")
                    min_dist = min(
                        1.0 - self._novelty.similarity(ctext, ref_t)
                        for ref_t in selected_texts
                    )
                    # Heavily prioritize orthogonality (0.85) with quality tie-breaker (0.15)
                    obj = 0.85 * min_dist + 0.15 * _norm_q(cand)
                    if obj > best_obj:
                        best_obj = obj
                        best_pos = pos
                        best_min_dist = min_dist
                picked = remaining.pop(best_pos)
                item = dict(picked)
                item["novelty_distance"] = round(best_min_dist, 6)
                inspirations.append(item)
                selected_texts.append(str(picked.get("code_text") or ""))

        return {
            "island": idx,
            "primary": dict(primary),
            "inspirations": inspirations,
            "strategy": dict(self.strategy),
            "meta_guidance": self._meta_guidance(),
        }

    def record_outcome(
        self,
        *,
        island: int,
        candidate_id: str,
        code_text: str,
        score: Optional[float],
        improved: bool,
        gain: float = 0.0,
        summary: str = "",
    ) -> Dict[str, Any]:
        """Record an island trial outcome, update EMA signals, maintain elites, and pivot on stalls."""
        idx = int(island) % self.num_islands
        isl = self.islands[idx]
        isl["trials"] = int(isl["trials"]) + 1
        self.global_trials += 1

        fscore = _finite_float(score)
        fgain = _finite_float(gain)
        is_imp = bool(improved)
        eff_gain = max(0.0, fgain if fgain is not None else 0.0) if is_imp else 0.0
        # Ensure a verified improvement with gain==0 still produces tiny positive signal vs dead 0.0
        signal_val = eff_gain if (not is_imp or eff_gain > 0.0) else 1e-6

        a = self.ema_alpha
        isl["ema_gain"] = (1.0 - a) * float(isl["ema_gain"]) + a * signal_val
        isl["ema_hit_rate"] = (1.0 - a) * float(isl.get("ema_hit_rate", 0.0)) + a * (1.0 if is_imp else 0.0)
        isl["total_gain"] = float(isl["total_gain"]) + eff_gain

        if is_imp:
            isl["improvements"] = int(isl["improvements"]) + 1
            isl["stalls"] = 0
            self.total_improvements += 1
            self.global_stalls = 0
        else:
            isl["stalls"] = int(isl["stalls"]) + 1
            self.global_stalls += 1

        if fscore is not None:
            cur_best = isl.get("best_score")
            if cur_best is None or self._better(fscore, float(cur_best)):
                isl["best_score"] = fscore
            elite_entry = {
                "candidate_id": str(candidate_id),
                "island": idx,
                "code_text": str(code_text or ""),
                "score": fscore,
                "gain": round(eff_gain, 8),
                "summary": str(summary or "").strip()[:300],
                "ts": round(time.time(), 3),
            }
            # Replace existing entry with same candidate_id or append, then keep top elites
            elites = [e for e in isl["elites"] if e["candidate_id"] != elite_entry["candidate_id"]]
            elites.append(elite_entry)
            elites.sort(
                key=lambda e: (float(e["score"]) if self.direction == "maximize" else -float(e["score"]), float(e["ts"])),
                reverse=True,
            )
            isl["elites"] = elites[:self.max_elites_per_island]

        # Bounded EvoX-safe strategy adaptation (strictly whitelisted parameters only)
        pivoted = False
        if is_imp:
            self.strategy["exploration_c"] = self._clamp_exploration(self.strategy["exploration_c"] - 0.10)
            self.strategy["novelty_threshold"] = self._clamp_novelty(self.strategy["novelty_threshold"] + 0.02)
            if self.strategy["mutation_style"] == "architectural_leap":
                self.strategy["mutation_style"] = "crossover"
            elif self.strategy["mutation_style"] == "crossover" and isl["improvements"] >= 2:
                self.strategy["mutation_style"] = "tweak"
        elif self.global_stalls >= self.stall_pivot_after and (self.global_stalls % self.stall_pivot_after == 0):
            old_style = self.strategy["mutation_style"]
            style_idx = self.MUTATION_STYLES.index(old_style) if old_style in self.MUTATION_STYLES else 0
            new_style = self.MUTATION_STYLES[min(len(self.MUTATION_STYLES) - 1, style_idx + 1)]
            self.strategy["mutation_style"] = new_style
            self.strategy["exploration_c"] = self._clamp_exploration(self.strategy["exploration_c"] + 0.35)
            self.strategy["novelty_threshold"] = self._clamp_novelty(self.strategy["novelty_threshold"] - 0.04)
            self.strategy["pivot_count"] = int(self.strategy["pivot_count"]) + 1
            self.strategy["last_pivot_reason"] = (
                f"global_stalls={self.global_stalls} >= {self.stall_pivot_after}: "
                f"{old_style} -> {new_style}"
            )
            pivoted = True

        self._novelty.threshold = float(self.strategy["novelty_threshold"])
        return {
            "island": idx,
            "improved": is_imp,
            "ema_gain": round(float(isl["ema_gain"]), 8),
            "global_stalls": self.global_stalls,
            "pivoted": pivoted,
            "strategy": dict(self.strategy),
            "meta_guidance": self._meta_guidance(),
        }

    def status_summary(self) -> Dict[str, Any]:
        return {
            "num_islands": self.num_islands,
            "direction": self.direction,
            "global_trials": self.global_trials,
            "global_stalls": self.global_stalls,
            "total_improvements": self.total_improvements,
            "strategy": dict(self.strategy),
            "meta_guidance": self._meta_guidance(),
            "islands": [
                {
                    "island": isl["island"],
                    "trials": isl["trials"],
                    "improvements": isl["improvements"],
                    "stalls": isl["stalls"],
                    "ema_gain": round(float(isl["ema_gain"]), 8),
                    "total_gain": round(float(isl["total_gain"]), 6),
                    "best_score": isl["best_score"],
                    "elites_count": len(isl["elites"]),
                }
                for isl in self.islands
            ],
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": "nnharness.adaevolve/v1",
            "num_islands": self.num_islands,
            "direction": self.direction,
            "ema_alpha": self.ema_alpha,
            "stall_pivot_after": self.stall_pivot_after,
            "max_elites_per_island": self.max_elites_per_island,
            "global_trials": self.global_trials,
            "global_stalls": self.global_stalls,
            "total_improvements": self.total_improvements,
            "strategy": dict(self.strategy),
            "islands": [
                dict(isl, elites=[dict(e) for e in isl["elites"]])
                for isl in self.islands
            ],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AdaEvolveController":
        if not isinstance(data, dict):
            return cls()
        _strat = data.get("strategy")
        strat: Dict[str, Any] = _strat if isinstance(_strat, dict) else {}
        d = str(data.get("direction") or "minimize").strip().lower()
        if d not in ("minimize", "maximize"):
            d = "minimize"
        ema_a = _safe_float(data.get("ema_alpha"), 0.35)
        if not (0.0 < ema_a <= 1.0):
            ema_a = 0.35
        obj = cls(
            num_islands=max(1, _safe_int(data.get("num_islands"), 3)),
            direction=d,
            ema_alpha=ema_a,
            stall_pivot_after=max(1, _safe_int(data.get("stall_pivot_after"), 4)),
            exploration_c=_safe_float(strat.get("exploration_c"), 1.0),
            novelty_threshold=_safe_float(strat.get("novelty_threshold"), 0.88),
            max_elites_per_island=max(1, _safe_int(data.get("max_elites_per_island"), 12)),
        )
        style = str(strat.get("mutation_style") or "tweak")
        if style not in cls.MUTATION_STYLES:
            style = "tweak"
        obj.strategy["mutation_style"] = style
        obj.strategy["pivot_count"] = max(0, _safe_int(strat.get("pivot_count"), 0))
        obj.strategy["last_pivot_reason"] = str(strat.get("last_pivot_reason") or "")
        obj.global_trials = max(0, _safe_int(data.get("global_trials"), 0))
        obj.global_stalls = max(0, _safe_int(data.get("global_stalls"), 0))
        obj.total_improvements = max(0, _safe_int(data.get("total_improvements"), 0))
        _raw_islands = data.get("islands")
        raw_islands: List[Any] = _raw_islands if isinstance(_raw_islands, list) else []
        for idx, raw in enumerate(raw_islands[:obj.num_islands]):
            if not isinstance(raw, dict):
                continue
            isl = obj._empty_island(idx)
            valid_elites: List[Dict[str, Any]] = []
            _raw_elites = raw.get("elites")
            raw_elites: List[Any] = _raw_elites if isinstance(_raw_elites, list) else []
            for e in raw_elites:
                if not isinstance(e, dict):
                    continue
                sc = _finite_float(e.get("score"))
                if sc is None:
                    continue
                ec = dict(e)
                ec["score"] = sc
                valid_elites.append(ec)
            isl.update({
                "trials": max(0, _safe_int(raw.get("trials"), 0)),
                "improvements": max(0, _safe_int(raw.get("improvements"), 0)),
                "stalls": max(0, _safe_int(raw.get("stalls"), 0)),
                "ema_gain": _safe_float(raw.get("ema_gain"), 0.0),
                "ema_hit_rate": _safe_float(raw.get("ema_hit_rate"), 0.0),
                "total_gain": _safe_float(raw.get("total_gain"), 0.0),
                "best_score": _finite_float(raw.get("best_score")),
                "elites": valid_elites,
            })
            obj.islands[idx] = isl
        obj._novelty.threshold = float(obj.strategy["novelty_threshold"])
        return obj


# ------------------------------------------------------------------ 16. 5-Gate Zero-GPU ProposalScreener (RPM)
_DEFAULT_FORBIDDEN_CALLS: Set[str] = {
    "eval",
    "exec",
    "__import__",
    "builtins.eval",
    "builtins.exec",
    "builtins.__import__",
    "importlib.import_module",
    "importlib.__import__",
    "os.system",
    "os.popen",
    "os.kill",
    "os.killpg",
    "os.fork",
    "os.execv",
    "os.execl",
    "os.execve",
    "os.execvp",
    "os.execvpe",
    "os.execlp",
    "os.execlpe",
    "os.spawnv",
    "os.spawnl",
    "os.spawnve",
    "os.spawnvp",
    "subprocess.run",
    "subprocess.Popen",
    "subprocess.call",
    "subprocess.check_call",
    "subprocess.check_output",
    "shutil.rmtree",
    "urllib.request.urlopen",
    "socket.create_connection",
    "socket.socket",
    "requests.get",
    "requests.post",
    "httpx.get",
    "httpx.post",
    "ctypes.CDLL",
    "ctypes.WinDLL",
    "ctypes.cdll.LoadLibrary",
    "ctypes.windll.LoadLibrary",
}

_DANGEROUS_DYNAMIC_ATTRS: Set[str] = {
    "eval",
    "exec",
    "__import__",
    "system",
    "popen",
    "execv",
    "execl",
    "execve",
    "execvp",
    "execvpe",
    "execlp",
    "execlpe",
    "spawnv",
    "spawnl",
    "spawnve",
    "spawnvp",
    "Popen",
    "rmtree",
    "import_module",
}


def _dotted_name(node: ast.AST) -> str:
    parts: List[str] = []
    cur: Optional[ast.AST] = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _find_forbidden_calls(tree: ast.AST, forbidden: Set[str]) -> List[str]:
    """AST-level check for forbidden calls (tracks imports, builtins, importlib, getattr, ctypes)."""
    aliases: Dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name
                aliases[local] = alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                local = alias.asname or alias.name
                aliases[local] = f"{mod}.{alias.name}" if mod else alias.name

    hits: List[str] = []

    def _add_hit(name: str) -> None:
        if name and name not in hits:
            hits.append(name)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "ctypes" or alias.name.startswith("ctypes."):
                    _add_hit("ctypes")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "ctypes" or mod.startswith("ctypes."):
                _add_hit("ctypes")
        if not isinstance(node, ast.Call):
            continue
        raw_name = _dotted_name(node.func)
        if raw_name:
            resolved = raw_name
            head = raw_name.split(".", 1)[0]
            if head in aliases:
                tail = raw_name[len(head):]
                resolved = aliases[head] + tail
            if raw_name in forbidden or resolved in forbidden:
                _add_hit(resolved)
            elif resolved.startswith("ctypes.") or resolved == "ctypes":
                _add_hit(resolved)
            # Detect dynamic `getattr(obj, "system"|"popen"|"exec*"|"eval"|...)`
            if resolved in ("getattr", "builtins.getattr") and len(node.args) >= 2:
                attr_arg = node.args[1]
                if isinstance(attr_arg, ast.Constant) and isinstance(attr_arg.value, str):
                    attr_s = attr_arg.value.strip()
                    if attr_s in _DANGEROUS_DYNAMIC_ATTRS or attr_s.startswith(("exec", "spawn")):
                        _add_hit(f"getattr:{attr_s}")
        # Detect subscript-based builtin dispatch: `__builtins__["eval"](...)`
        if isinstance(node.func, ast.Subscript):
            slc: Any = node.func.slice
            # Python 3.8 wraps slice in ast.Index(value=ast.Constant); 3.9+ uses ast.Constant directly
            val_node: Any = slc if isinstance(slc, ast.Constant) else getattr(slc, "value", slc)
            if isinstance(val_node, ast.Constant) and isinstance(val_node.value, str):
                if val_node.value in _DANGEROUS_DYNAMIC_ATTRS:
                    _add_hit(f"subscript:{val_node.value}")
        # Detect chained call: `getattr(os, "system")(...)` or `importlib.import_module("os").system(...)`
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Call):
            inner_name = _dotted_name(node.func.value.func)
            if inner_name:
                head = inner_name.split(".", 1)[0]
                inner_res = (aliases[head] + inner_name[len(head):]) if head in aliases else inner_name
                if inner_res in ("importlib.import_module", "__import__", "builtins.__import__"):
                    _add_hit(f"{inner_res}.{node.func.attr}")
    return hits


def _fallback_compare_complexity(base_text: str, cand_text: str, *, filename: str = "target.py") -> Dict[str, Any]:
    """Pure-stdlib complexity comparator used when `nnharness.parsimony` is not yet available."""
    def _measure(txt: str) -> Tuple[int, int, float]:
        loc = sum(1 for ln in txt.splitlines() if ln.strip() and not ln.strip().startswith("#"))
        ast_nodes = 0
        if filename.endswith(".py"):
            try:
                ast_nodes = sum(1 for _ in ast.walk(ast.parse(txt)))
            except SyntaxError:
                ast_nodes = 0
        score = float(ast_nodes) + 2.0 * float(loc) if ast_nodes > 0 else float(loc) + 0.2 * float(len(txt.split()))
        return ast_nodes, loc, score

    b_ast, b_loc, b_sc = _measure(base_text)
    c_ast, c_loc, c_sc = _measure(cand_text)
    delta = c_sc - b_sc
    ratio = (c_sc / b_sc) if b_sc > 1e-9 else (1.0 if c_sc <= 1e-9 else 2.0)
    return {
        "delta_score": round(delta, 4),
        "delta_ast_nodes": c_ast - b_ast,
        "delta_loc": c_loc - b_loc,
        "simpler": delta < 0.0,
        "bloat_ratio": round(ratio, 4),
    }


class ProposalScreener:
    """AIRA-dojo RPM + 5-Gate Zero-GPU Proposal Screening Funnel.

    Screens K candidate proposals BEFORE spending GPU compute:
      Gate 1: `evolve_blocks` outer-skeleton verification (when `region_locked=True`).
      Gate 2: Python `ast.parse` syntax + AST forbidden-call sanity (when `.py`).
      Gate 3: `NoveltyFilter` duplicate rejection (against archive & intra-batch siblings).
      Gate 4: Composite dry-rank score combining `parsimony` complexity, `FailureMemory`
              dead-end penalty/rejection, `MetaScratchpad` winning-tag affinity, and optional
              pluggable `rpm_scorer(candidate) -> float` callback.
      Gate 5: Optional `micro_probe_fn(candidate) -> Dict[str, Any]` Agentic RPM hook.
    """

    def __init__(
        self,
        *,
        region_locked: bool = False,
        novelty_filter: Optional[NoveltyFilter] = None,
        failure_memory: Optional[Any] = None,
        meta_scratchpad: Optional[MetaScratchpad] = None,
        rpm_scorer: Optional[Callable[[Dict[str, Any]], float]] = None,
        micro_probe_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        forbidden_calls: Optional[Sequence[str]] = None,
        allow_network_calls: bool = False,
        dead_end_reject_threshold: float = 0.72,
        register_selected_novelty: bool = False,
    ):
        self.region_locked = bool(region_locked)
        self.novelty_filter = novelty_filter
        self.failure_memory = failure_memory
        self.meta_scratchpad = meta_scratchpad
        self.rpm_scorer = rpm_scorer
        self.micro_probe_fn = micro_probe_fn
        self.dead_end_reject_threshold = max(0.0, min(1.0, float(dead_end_reject_threshold)))
        self.register_selected_novelty = bool(register_selected_novelty)

        if forbidden_calls is not None:
            self.forbidden_calls: Set[str] = {str(c).strip() for c in forbidden_calls if str(c).strip()}
        elif allow_network_calls:
            _net_calls = {
                "urllib.request.urlopen",
                "socket.create_connection",
                "socket.socket",
                "requests.get",
                "requests.post",
                "httpx.get",
                "httpx.post",
            }
            self.forbidden_calls = set(_DEFAULT_FORBIDDEN_CALLS) - _net_calls
        else:
            self.forbidden_calls = set(_DEFAULT_FORBIDDEN_CALLS)

    def _failure_rows(self) -> List[Dict[str, Any]]:
        fm = self.failure_memory
        if fm is None:
            return []
        if hasattr(fm, "all_rows") and callable(fm.all_rows):
            return list(fm.all_rows())
        if isinstance(fm, (list, tuple)):
            return [r for r in fm if isinstance(r, dict)]
        return []

    def _dead_end_match(self, cand: Dict[str, Any], failure_rows: Sequence[Dict[str, Any]]) -> Tuple[float, Optional[str]]:
        if not failure_rows:
            return 0.0, None
        code = str(cand.get("code") or "")
        base_code = str(cand.get("base_code") or "")
        added_code = ""
        if code and base_code:
            base_lines = {ln.strip() for ln in base_code.splitlines() if ln.strip()}
            added_code = "\n".join(ln for ln in code.splitlines() if ln.strip() and ln.strip() not in base_lines)
        elif code and not cand.get("diff"):
            added_code = code[:1500]
        blob = " ".join([
            str(cand.get("hypothesis") or ""),
            str(cand.get("diff") or ""),
            str(cand.get("summary") or ""),
            added_code[:1500],
            " ".join(str(t) for t in (cand.get("tags") or ())),
        ])
        cand_toks = _extract_meaningful_tokens(blob)
        if not cand_toks:
            return 0.0, None

        best_overlap = 0.0
        best_desc: Optional[str] = None
        for row in failure_rows:
            fc = str(row.get("failed_change") or row.get("change") or "").strip()
            fc_toks = _extract_meaningful_tokens(fc)
            if not fc_toks:
                continue
            inter = len(cand_toks & fc_toks)
            if inter == 0:
                continue
            # Recall over the dead-end's failed_change tokens + tag boost
            recall = float(inter) / float(len(fc_toks))
            row_tags = {str(t).lower() for t in (row.get("tags") or ()) if str(t).strip()}
            cand_tags = {str(t).lower() for t in (cand.get("tags") or ()) if str(t).strip()}
            tag_bonus = 0.15 if (row_tags & cand_tags) else 0.0
            score = min(1.0, recall + tag_bonus)
            if score > best_overlap:
                best_overlap = score
                best_desc = fc
        return round(best_overlap, 6), best_desc

    @staticmethod
    def _compare_parsimony(base_code: str, code: str, filename: str) -> Dict[str, Any]:
        try:
            from .parsimony import compare_complexity
            return compare_complexity(base_code, code, filename=filename)
        except Exception:  # noqa: BLE001
            return _fallback_compare_complexity(base_code, code, filename=filename)

    def screen_batch(
        self,
        candidates: Sequence[Dict[str, Any]],
        *,
        top_k: int = 1,
        est_gpu_s_per_run: float = 60.0,
    ) -> Dict[str, Any]:
        """Screen a batch of candidate proposals through all 5 zero-GPU gates."""
        k_sel = max(0, int(top_k))
        gpu_unit = max(0.0, float(_finite_float(est_gpu_s_per_run) or 0.0))
        failure_rows = self._failure_rows()
        batch_th = self.novelty_filter.threshold if self.novelty_filter is not None else 0.88
        batch_k = self.novelty_filter.k if self.novelty_filter is not None else 4
        batch_novelty = NoveltyFilter(threshold=batch_th, k=batch_k)

        rejected: List[Dict[str, Any]] = []
        pre_probe: List[Dict[str, Any]] = []
        gate_counts: Dict[str, int] = {
            "total": len(candidates),
            "rejected_evolve_blocks": 0,
            "rejected_syntax": 0,
            "rejected_static_sanity": 0,
            "rejected_novelty": 0,
            "rejected_dead_end": 0,
            "rejected_micro_probe": 0,
            "ranked_survivors": 0,
            "selected": 0,
            "screened_out_total": 0,
        }

        for idx, raw_cand in enumerate(candidates or ()):
            cand = dict(raw_cand) if isinstance(raw_cand, dict) else {"id": f"cand-{idx}", "code": str(raw_cand)}
            cid = str(cand.get("id") or f"cand-{idx}")
            code = str(cand.get("code") or "")
            base_code = str(cand.get("base_code") or "")
            filename = str(cand.get("filename") or "target.py")
            hypothesis = str(cand.get("hypothesis") or "")
            diff_text = str(cand.get("diff") or "")

            # Gate 1: evolve_blocks outer-skeleton check
            if self.region_locked or bool(cand.get("region_locked", False)):
                from .evolve_blocks import check_proposed_content, parse_evolve_blocks
                if base_code:
                    eb_res = check_proposed_content(base_code, code)
                    if not eb_res.get("allowed"):
                        eb_reason = str(eb_res.get("reason") or "modified code outside # EVOLVE-BLOCK")
                        eb_err = str(eb_res.get("error") or "")
                        eb_low = (eb_reason + " " + eb_err).lower()
                        is_py_syntax = False
                        if filename.lower().endswith(".py") and any(
                            k in eb_low for k in ("token", "unterminated", "lexical neutrality", "eof in multi-line")
                        ):
                            try:
                                ast.parse(code, filename=filename)
                            except SyntaxError:
                                is_py_syntax = True
                        if not is_py_syntax:
                            gate_counts["rejected_evolve_blocks"] += 1
                            rejected.append({
                                "id": cid,
                                "gate": "evolve_blocks",
                                "reason": eb_reason,
                            })
                            continue
                else:
                    eb_parse = parse_evolve_blocks(code)
                    if not eb_parse.get("ok"):
                        eb_err = str(eb_parse.get("error") or "invalid # EVOLVE-BLOCK markers")
                        eb_low = eb_err.lower()
                        is_py_syntax = False
                        if filename.lower().endswith(".py") and any(
                            k in eb_low for k in ("token", "unterminated", "lexical neutrality", "eof in multi-line")
                        ):
                            try:
                                ast.parse(code, filename=filename)
                            except SyntaxError:
                                is_py_syntax = True
                        if not is_py_syntax:
                            gate_counts["rejected_evolve_blocks"] += 1
                            rejected.append({
                                "id": cid,
                                "gate": "evolve_blocks",
                                "reason": eb_err,
                            })
                            continue

            # Gate 2: Python syntax + AST forbidden-call sanity
            if filename.lower().endswith(".py") and code.strip():
                try:
                    tree = ast.parse(code, filename=filename)
                except SyntaxError as exc:
                    gate_counts["rejected_syntax"] += 1
                    rejected.append({
                        "id": cid,
                        "gate": "syntax",
                        "reason": f"SyntaxError (line {exc.lineno}): {exc.msg}",
                    })
                    continue
                if self.forbidden_calls:
                    bad_calls = _find_forbidden_calls(tree, self.forbidden_calls)
                    if bad_calls:
                        gate_counts["rejected_static_sanity"] += 1
                        rejected.append({
                            "id": cid,
                            "gate": "static_sanity",
                            "reason": f"forbidden call(s) detected: {', '.join(bad_calls)}",
                        })
                        continue

            # Gate 3: NoveltyFilter duplicate rejection (archive + intra-batch)
            nov_text = code if code.strip() else diff_text
            if nov_text.strip():
                if self.novelty_filter is not None:
                    arch_chk = self.novelty_filter.check(nov_text)
                    if not arch_chk["novel"]:
                        gate_counts["rejected_novelty"] += 1
                        rejected.append({
                            "id": cid,
                            "gate": "novelty",
                            "reason": (
                                f"near-duplicate of {arch_chk['most_similar']} "
                                f"(sim={arch_chk['max_similarity']:.3f})"
                            ),
                            "max_similarity": arch_chk["max_similarity"],
                            "most_similar": arch_chk["most_similar"],
                        })
                        continue
                intra_chk = batch_novelty.check(nov_text)
                if not intra_chk["novel"]:
                    gate_counts["rejected_novelty"] += 1
                    rejected.append({
                        "id": cid,
                        "gate": "novelty",
                        "reason": (
                            f"intra-batch duplicate of {intra_chk['most_similar']} "
                            f"(sim={intra_chk['max_similarity']:.3f})"
                        ),
                        "max_similarity": intra_chk["max_similarity"],
                        "most_similar": intra_chk["most_similar"],
                    })
                    continue
                batch_novelty.register(nov_text, cid)

            # Gate 4: Composite dry-rank score (parsimony + FailureMemory + MetaScratchpad + optional RPM callback)
            fail_pen, fail_match = self._dead_end_match(cand, failure_rows)
            if fail_pen >= self.dead_end_reject_threshold and fail_match:
                gate_counts["rejected_dead_end"] += 1
                rejected.append({
                    "id": cid,
                    "gate": "dead_end",
                    "reason": f"repeats known dead end '{fail_match}' (overlap={fail_pen:.2f})",
                    "failure_penalty": fail_pen,
                    "matched_dead_end": fail_match,
                })
                continue

            parsimony_bonus = 0.0
            parsimony_info: Optional[Dict[str, Any]] = None
            if base_code and code:
                parsimony_info = self._compare_parsimony(base_code, code, filename)
                if parsimony_info.get("simpler"):
                    parsimony_bonus = 0.15
                else:
                    bloat = float(parsimony_info.get("bloat_ratio") or 1.0)
                    if bloat > 1.0:
                        parsimony_bonus = -min(0.40, 0.25 * (bloat - 1.0))

            scratch_aff = 0.0
            if self.meta_scratchpad is not None:
                scratch_aff = self.meta_scratchpad.affinity_score(
                    f"{hypothesis} {diff_text} {code[:1500]}",
                    tags=cand.get("tags"),
                )

            rpm_val = 0.0
            if self.rpm_scorer is not None:
                try:
                    rv = _finite_float(self.rpm_scorer(cand))
                    if rv is not None:
                        rpm_val = rv
                except Exception:  # noqa: BLE001
                    rpm_val = 0.0

            dry_score = round(parsimony_bonus - 0.60 * fail_pen + 0.50 * scratch_aff + rpm_val, 6)
            pre_probe.append({
                "id": cid,
                "idx": idx,
                "dry_rank_score": dry_score,
                "score_breakdown": {
                    "parsimony_bonus": round(parsimony_bonus, 6),
                    "failure_penalty": fail_pen,
                    "scratchpad_affinity": scratch_aff,
                    "rpm_score": round(rpm_val, 6),
                    "parsimony": parsimony_info,
                },
                "candidate": cand,
                "nov_text": nov_text,
            })

        pre_probe.sort(key=lambda item: (-item["dry_rank_score"], item["idx"]))

        # Gate 5: Optional micro_probe_fn hook for Agentic RPM quick validation
        ranked: List[Dict[str, Any]] = []
        for item in pre_probe:
            probe_out: Optional[Dict[str, Any]] = None
            if self.micro_probe_fn is not None:
                try:
                    raw_probe = self.micro_probe_fn(item["candidate"])
                    probe_out = dict(raw_probe) if isinstance(raw_probe, dict) else {"ok": bool(raw_probe)}
                except Exception as exc:  # noqa: BLE001
                    probe_out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                if not probe_out.get("ok", True):
                    gate_counts["rejected_micro_probe"] += 1
                    rejected.append({
                        "id": item["id"],
                        "gate": "micro_probe",
                        "reason": str(probe_out.get("error") or probe_out.get("reason") or "micro_probe failed"),
                        "micro_probe": probe_out,
                    })
                    continue
                p_score = _finite_float(probe_out.get("score"))
                if p_score is not None:
                    item["dry_rank_score"] = round(item["dry_rank_score"] + 0.25 * p_score, 6)
                    item["score_breakdown"]["micro_probe_score"] = p_score
            entry_out = {
                "id": item["id"],
                "dry_rank_score": item["dry_rank_score"],
                "score_breakdown": item["score_breakdown"],
                "candidate": item["candidate"],
            }
            if probe_out is not None:
                entry_out["micro_probe"] = probe_out
            ranked.append(entry_out)

        ranked.sort(key=lambda r: -r["dry_rank_score"])
        selected = ranked[:k_sel]

        if self.register_selected_novelty and self.novelty_filter is not None:
            for item in selected:
                c = item["candidate"]
                nt = str(c.get("code") or c.get("diff") or "")
                if nt.strip():
                    self.novelty_filter.register(nt, item["id"])

        screened_out = max(0, len(candidates) - len(selected))
        gate_counts["ranked_survivors"] = len(ranked)
        gate_counts["selected"] = len(selected)
        gate_counts["screened_out_total"] = screened_out
        gpu_s_saved_est = round(float(screened_out) * gpu_unit, 3)

        return {
            "selected": selected,
            "rejected": rejected,
            "ranked": ranked,
            "gpu_s_saved_est": gpu_s_saved_est,
            "gate_counts": gate_counts,
        }


# ------------------------------------------------------------------ 17. Pure-Stdlib TPE Surrogate (Opp #22)
class TpeSurrogate:
    """Pure-stdlib Tree-structured Parzen Estimator (TPE) hyperparameter surrogate (Opp #22).

    Supports continuous (`float`), log-uniform (`log=True`), integer (`int`), and `categorical`
    search dimensions using 1D Gaussian Parzen KDE with Scott's rule bandwidth + `l(x)/g(x)`
    Expected Improvement acquisition, plus warm-starting directly from campaign `ledger.jsonl`.
    """

    def __init__(
        self,
        space: Dict[str, Dict[str, Any]],
        *,
        direction: str = "minimize",
        gamma: float = 0.25,
        n_startup: int = 6,
        seed: int = 20261205,
    ):
        if not isinstance(space, dict) or not space:
            raise ValueError("TpeSurrogate requires a non-empty search space dict")
        d = str(direction or "minimize").strip().lower()
        if d not in ("minimize", "maximize"):
            raise ValueError(f"direction must be 'minimize' or 'maximize', got {direction!r}")
        self.space: Dict[str, Dict[str, Any]] = {}
        for k, spec in space.items():
            if not isinstance(spec, dict):
                raise ValueError(f"space[{k!r}] must be a dict")
            stype = str(spec.get("type") or "float").strip().lower()
            if stype in ("float", "int"):
                lo = _finite_float(spec.get("low"))
                hi = _finite_float(spec.get("high"))
                if lo is None or hi is None or hi <= lo:
                    raise ValueError(f"space[{k!r}] requires finite low < high")
                is_log = bool(spec.get("log", False))
                if is_log and lo <= 0.0:
                    raise ValueError(f"space[{k!r}] log scale requires low > 0")
                self.space[str(k)] = {"type": stype, "low": lo, "high": hi, "log": is_log}
            elif stype == "categorical":
                choices = list(spec.get("choices") or [])
                if not choices:
                    raise ValueError(f"space[{k!r}] categorical requires non-empty choices")
                self.space[str(k)] = {"type": "categorical", "choices": choices}
            else:
                raise ValueError(f"unsupported space type for {k!r}: {stype!r}")

        self.direction = d
        self.gamma = min(0.5, max(0.05, _safe_float(gamma, 0.25)))
        self.n_startup = max(2, _safe_int(n_startup, 6))
        self.seed = _safe_int(seed, 20261205)
        self._rng = random.Random(self.seed)
        self.trials: List[Dict[str, Any]] = []

    def _to_unit(self, spec: Dict[str, Any], val: Any) -> float:
        lo, hi = float(spec["low"]), float(spec["high"])
        fv = float(val)
        if spec.get("log"):
            l_lo, l_hi = math.log(lo), math.log(hi)
            u = (math.log(max(lo, min(hi, fv))) - l_lo) / max(1e-12, l_hi - l_lo)
        else:
            u = (fv - lo) / max(1e-12, hi - lo)
        return min(1.0, max(0.0, u))

    def _from_unit(self, spec: Dict[str, Any], u: float) -> Any:
        u_c = min(1.0, max(0.0, float(u)))
        lo, hi = float(spec["low"]), float(spec["high"])
        if spec.get("log"):
            val = math.exp(math.log(lo) + u_c * (math.log(hi) - math.log(lo)))
        else:
            val = lo + u_c * (hi - lo)
        if spec["type"] == "int":
            return int(max(int(round(lo)), min(int(round(hi)), int(round(val)))))
        return float(val)

    def _sample_prior(self) -> Dict[str, Any]:
        """Sample startup configurations with stratified coverage to avoid blind corners."""
        idx = len(self.trials)
        n_s = max(1, self.n_startup)
        cand: Dict[str, Any] = {}
        for dim_i, (k, spec) in enumerate(self.space.items()):
            if spec["type"] == "categorical":
                choices = spec["choices"]
                if idx < n_s:
                    cand[k] = choices[(idx + dim_i) % len(choices)]
                else:
                    cand[k] = self._rng.choice(choices)
            else:
                if idx < n_s:
                    # Stratified bin jitter per dimension using coprime stride for quasi-Latin coverage
                    slot = (idx * (2 * dim_i + 1) + dim_i) % n_s
                    u = (float(slot) + self._rng.random()) / float(n_s)
                else:
                    u = self._rng.random()
                cand[k] = self._from_unit(spec, u)
        return cand

    def observe(self, params: Dict[str, Any], score: float) -> Dict[str, Any]:
        """Record an observed `(params, score)` evaluation."""
        fscore = _finite_float(score)
        if fscore is None:
            raise ValueError(f"TpeSurrogate.observe requires finite score, got {score!r}")
        clean: Dict[str, Any] = {}
        for k, spec in self.space.items():
            if k not in params:
                continue
            v = params[k]
            if spec["type"] == "categorical":
                if v in spec["choices"]:
                    clean[k] = v
            else:
                fv = _finite_float(v)
                if fv is not None:
                    clean[k] = int(round(fv)) if spec["type"] == "int" else fv
        rec = {"params": clean, "score": fscore}
        self.trials.append(rec)
        return rec

    def warm_start_from_ledger(
        self,
        ledger_path: Path,
        *,
        param_key: str = "params",
        score_key: str = "score",
    ) -> int:
        """Warm-start surrogate observations from an existing campaign `ledger.jsonl`."""
        p = Path(ledger_path)
        if not p.is_file():
            return 0
        loaded = 0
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
            prms = row.get(param_key)
            sc = _finite_float(row.get(score_key))
            if isinstance(prms, dict) and sc is not None:
                if any(k in prms for k in self.space):
                    self.observe(prms, sc)
                    loaded += 1
        return loaded

    @staticmethod
    def _kde_bandwidth(vals: Sequence[float]) -> float:
        n = len(vals)
        if n <= 1:
            return 0.25
        sd = statistics.stdev(vals)
        scott = 1.06 * sd * (float(n) ** -0.2)
        # Bergstra/Optuna floor prevents mode collapse when early good points cluster tightly
        floor_h = max(0.06, 0.35 / math.sqrt(float(n)))
        return min(0.45, max(floor_h, scott))

    @staticmethod
    def _kde_log_density(x: float, samples: Sequence[float], bw: float) -> float:
        n = len(samples)
        if n == 0:
            return 0.0
        inv_2h2 = 0.5 / (bw * bw)
        norm = 1.0 / (bw * math.sqrt(2.0 * math.pi))
        # Bergstra et al. prior_weight=1.0 mixed with observed kernels (uniform density 1.0 on [0, 1])
        prior_w = 1.0 / float(n + 1)
        obs_dens = sum(norm * math.exp(-((x - s) ** 2) * inv_2h2) for s in samples) / float(n)
        dens = prior_w * 1.0 + (1.0 - prior_w) * obs_dens
        return math.log(max(1e-300, dens))

    def suggest(self, n_candidates: int = 24) -> Dict[str, Any]:
        """Suggest next parameter dict maximizing TPE Expected Improvement `log(l(x) / g(x))`."""
        if len(self.trials) < self.n_startup:
            return self._sample_prior()

        ordered = sorted(
            self.trials,
            key=lambda r: float(r["score"]) if self.direction == "minimize" else -float(r["score"]),
        )
        n_good = max(2, min(len(ordered) - 1, int(math.ceil(self.gamma * len(ordered)))))
        good_trials = ordered[:n_good]
        bad_trials = ordered[n_good:]

        # Precompute per-dimension KDE parameters for good (l) and bad (g) sets
        dim_models: Dict[str, Dict[str, Any]] = {}
        for k, spec in self.space.items():
            if spec["type"] == "categorical":
                choices = spec["choices"]
                k_c = len(choices)
                g_cnt = {c: 1.0 for c in choices}
                b_cnt = {c: 1.0 for c in choices}
                for t in good_trials:
                    if k in t["params"] and t["params"][k] in g_cnt:
                        g_cnt[t["params"][k]] += 1.0
                for t in bad_trials:
                    if k in t["params"] and t["params"][k] in b_cnt:
                        b_cnt[t["params"][k]] += 1.0
                g_tot = sum(g_cnt.values())
                b_tot = sum(b_cnt.values())
                dim_models[k] = {
                    "type": "categorical",
                    "choices": choices,
                    "p_l": {c: g_cnt[c] / g_tot for c in choices},
                    "p_g": {c: b_cnt[c] / b_tot for c in choices},
                    "k_c": k_c,
                }
            else:
                l_vals = [self._to_unit(spec, t["params"][k]) for t in good_trials if k in t["params"]]
                g_vals = [self._to_unit(spec, t["params"][k]) for t in bad_trials if k in t["params"]]
                dim_models[k] = {
                    "type": "numeric",
                    "spec": spec,
                    "l_vals": l_vals,
                    "g_vals": g_vals,
                    "bw_l": self._kde_bandwidth(l_vals),
                    "bw_g": self._kde_bandwidth(g_vals),
                }

        best_cand: Optional[Dict[str, Any]] = None
        best_ei = float("-inf")
        n_draw = max(4, int(n_candidates))
        for draw_idx in range(n_draw):
            cand: Dict[str, Any] = {}
            log_ei = 0.0
            explore_prior = (draw_idx % 6 == 0)
            for k, dm in dim_models.items():
                if dm["type"] == "categorical":
                    choices = dm["choices"]
                    if explore_prior:
                        val = self._rng.choice(choices)
                    else:
                        r = self._rng.random()
                        acc = 0.0
                        val = choices[-1]
                        for c in choices:
                            acc += dm["p_l"][c]
                            if r <= acc:
                                val = c
                                break
                    cand[k] = val
                    log_ei += math.log(max(1e-12, dm["p_l"][val])) - math.log(max(1e-12, dm["p_g"][val]))
                else:
                    l_vals = dm["l_vals"]
                    if explore_prior or not l_vals:
                        u = self._rng.random()
                    else:
                        center = self._rng.choice(l_vals)
                        u = min(1.0, max(0.0, self._rng.gauss(center, dm["bw_l"])))
                    cand[k] = self._from_unit(dm["spec"], u)
                    u_eval = self._to_unit(dm["spec"], cand[k])
                    log_l = self._kde_log_density(u_eval, l_vals, dm["bw_l"])
                    log_g = self._kde_log_density(u_eval, dm["g_vals"], dm["bw_g"])
                    log_ei += log_l - log_g
            if log_ei > best_ei:
                best_ei = log_ei
                best_cand = cand
        return best_cand if best_cand is not None else self._sample_prior()

    def best(self) -> Optional[Dict[str, Any]]:
        if not self.trials:
            return None
        b = min(self.trials, key=lambda r: float(r["score"]) if self.direction == "minimize" else -float(r["score"]))
        return {"params": dict(b["params"]), "score": b["score"]}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": "nnharness.tpe_surrogate/v1",
            "space": {k: dict(v) for k, v in self.space.items()},
            "direction": self.direction,
            "gamma": self.gamma,
            "n_startup": self.n_startup,
            "seed": self.seed,
            "trials": [{"params": dict(t["params"]), "score": t["score"]} for t in self.trials],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TpeSurrogate":
        if not isinstance(data, dict):
            raise ValueError("TpeSurrogate.from_dict expects a dict")
        obj = cls(
            space=data.get("space") or {},
            direction=str(data.get("direction") or "minimize"),
            gamma=_safe_float(data.get("gamma"), 0.25),
            n_startup=_safe_int(data.get("n_startup"), 6),
            seed=_safe_int(data.get("seed"), 20261205),
        )
        for t in data.get("trials") or []:
            if isinstance(t, dict) and isinstance(t.get("params"), dict) and _finite_float(t.get("score")) is not None:
                obj.observe(t["params"], float(t["score"]))
        return obj


# ------------------------------------------------------------------ 13. SemanticNoveltyFilter (ShinkaEvolve pattern)
class SemanticNoveltyFilter(NoveltyFilter):
    """Pure-stdlib hybrid semantic clone detector catching renames, comment padding & loop/comprehension rewrites.

    Combines four signals before GPU evaluation:
      1. Identifier-blind canonical AST k-shingle Jaccard (`ast_jaccard`, inherited from `NoveltyFilter`).
      2. Structural AST-operator + char-3gram TF-IDF cosine similarity (`tfidf_cosine`).
      3. Winnowing structural fingerprint overlap (`winnow_overlap`).
      4. Optional caller-provided dense embedding callback `embed_fn(text) -> Sequence[float]`.
    """

    SCHEMA = "nnharness.semantic_novelty_filter/v1"

    def __init__(
        self,
        threshold: float = 0.85,
        *,
        k: int = 4,
        winnow_window: int = 4,
        embed_fn: Optional[Any] = None,
    ):
        super().__init__(threshold=threshold, k=k)
        self.winnow_window = max(2, int(winnow_window))
        self._embed_fn = embed_fn

    @staticmethod
    def _ast_structural_bag(text: str) -> Dict[str, float]:
        """Extract identifier-blind structural features resilient to loop vs comprehension & statement reordering."""
        raw = str(text or "")
        bag: Dict[str, float] = {}
        try:
            tree = ast.parse(raw)
        except (SyntaxError, ValueError, TypeError, RecursionError):
            tree = None

        if tree is not None:
            for node in ast.walk(tree):
                tname = type(node).__name__
                # Collapse semantically equivalent iteration, collection & conditional idioms
                if tname in ("For", "ListComp", "SetComp", "DictComp", "GeneratorExp"):
                    key = "SEM:ITER"
                    if tname in ("ListComp", "SetComp", "DictComp"):
                        bag["SEM:COLLECT"] = bag.get("SEM:COLLECT", 0.0) + 1.0
                elif isinstance(node, ast.comprehension):
                    if node.ifs:
                        bag["SEM:BRANCH"] = bag.get("SEM:BRANCH", 0.0) + float(len(node.ifs))
                    continue
                elif tname in ("AugAssign", "AnnAssign"):
                    key = "SEM:ASSIGN"
                elif tname == "Assign":
                    # Ignore empty-list/set/dict accumulator init (`out = []`) so loop-vs-comp matches cleanly
                    val_n = getattr(node, "value", None)
                    if isinstance(val_n, (ast.List, ast.Set, ast.Dict)) and not (
                        getattr(val_n, "elts", None) or getattr(val_n, "keys", None)
                    ):
                        continue
                    key = "SEM:ASSIGN"
                elif tname in ("FunctionDef", "AsyncFunctionDef", "Lambda"):
                    key = "SEM:FUNC"
                elif tname in ("If", "IfExp"):
                    key = "SEM:BRANCH"
                elif isinstance(node, ast.Call):
                    attr = getattr(node.func, "attr", None)
                    fname = getattr(node.func, "id", None)
                    if attr in ("append", "add", "extend"):
                        key = "SEM:COLLECT"
                    elif attr:
                        key = f"CALL_ATTR:{attr}"
                    elif fname in _BUILTIN_NAMES:
                        key = f"CALL_BI:{fname}"
                    else:
                        key = "CALL_LOCAL"
                elif tname == "Constant":
                    v = getattr(node, "value", None)
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        key = f"NUM:{round(float(v), 4)}"
                    elif isinstance(v, bool):
                        key = f"BOOL:{v}"
                    else:
                        continue
                elif tname in (
                    "Add", "Sub", "Mult", "Div", "FloorDiv", "Mod", "Pow", "MatMult",
                    "Eq", "NotEq", "Lt", "LtE", "Gt", "GtE", "And", "Or", "Not",
                    "Return", "Yield", "Subscript", "BinOp", "Compare", "BoolOp", "UnaryOp",
                ):
                    key = f"OP:{tname}"
                else:
                    continue
                bag[key] = bag.get(key, 0.0) + 1.0
            if bag:
                return bag

        # Fallback: normalized char 3-grams over comment-stripped lowercase text
        cleaned = re.sub(r"(?m)#.*$", "", raw)
        cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
        if len(cleaned) < 3:
            if cleaned:
                bag[f"G:{cleaned}"] = 1.0
            return bag
        for i in range(len(cleaned) - 2):
            g = f"G:{cleaned[i:i + 3]}"
            bag[g] = bag.get(g, 0.0) + 1.0
        return bag

    def _winnow(self, tokens: Sequence[str]) -> List[str]:
        if not tokens:
            return []
        k = self.k
        hashes: List[str] = []
        if len(tokens) < k:
            hashes.append(hashlib.blake2b("\x1f".join(tokens).encode("utf-8"), digest_size=8).hexdigest())
        else:
            for i in range(len(tokens) - k + 1):
                hashes.append(hashlib.blake2b("\x1f".join(tokens[i:i + k]).encode("utf-8"), digest_size=8).hexdigest())
        w = min(self.winnow_window, len(hashes))
        selected: Set[str] = set()
        for i in range(len(hashes) - w + 1):
            selected.add(min(hashes[i:i + w]))
        return sorted(selected)

    @staticmethod
    def _cosine_dict(a: Dict[str, float], b: Dict[str, float], idf: Optional[Dict[str, float]] = None) -> float:
        if not a and not b:
            return 1.0
        if not a or not b:
            return 0.0
        dot = 0.0
        na = 0.0
        nb = 0.0
        for k, va in a.items():
            w = idf.get(k, 1.0) if idf else 1.0
            wa = va * w
            na += wa * wa
            vb = b.get(k)
            if vb is not None:
                dot += wa * (vb * w)
        for k, vb in b.items():
            w = idf.get(k, 1.0) if idf else 1.0
            wb = vb * w
            nb += wb * wb
        denom = math.sqrt(na) * math.sqrt(nb)
        return float(dot / denom) if denom > 0.0 else 0.0

    @staticmethod
    def _cosine_vec(a: Sequence[float], b: Sequence[float]) -> float:
        if not a or not b or len(a) != len(b):
            return 0.0
        dot = sum(float(x) * float(y) for x, y in zip(a, b))
        na = math.sqrt(sum(float(x) * float(x) for x in a))
        nb = math.sqrt(sum(float(y) * float(y) for y in b))
        denom = na * nb
        return max(0.0, min(1.0, float(dot / denom))) if denom > 0.0 else 0.0

    def _compute_idf(self, query_bag: Dict[str, float]) -> Dict[str, float]:
        n_docs = len(self.entries) + 1
        df: Dict[str, int] = {}
        for k in query_bag:
            df[k] = df.get(k, 0) + 1
        for entry in self.entries:
            ebag = entry.get("bag") or {}
            if isinstance(ebag, dict):
                for k in ebag:
                    df[k] = df.get(k, 0) + 1
        return {k: 1.0 + math.log((n_docs + 1.0) / (cnt + 1.0)) for k, cnt in df.items()}

    @staticmethod
    def _numeric_constants(text: str) -> List[str]:
        """Extract sorted numeric & non-docstring string literals so hyperparameter/prompt edits stay novel."""
        try:
            tree = ast.parse(str(text or ""))
        except (SyntaxError, ValueError, TypeError, RecursionError):
            return []
        doc_nodes: Set[int] = set()
        for node in ast.walk(tree):
            body = getattr(node, "body", None)
            if (
                isinstance(body, list)
                and body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                doc_nodes.add(id(body[0].value))
        lits: List[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant):
                v = node.value
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    fv = float(v)
                    if math.isfinite(fv):
                        lits.append(f"N:{fv:.8g}")
                elif isinstance(v, str) and id(node) not in doc_nodes and v.strip():
                    lits.append("S:" + hashlib.blake2b(v.encode("utf-8"), digest_size=4).hexdigest())
        lits.sort()
        return lits

    def _extract_profile(self, text: str) -> Dict[str, Any]:
        tokens = self._tokenize(text)
        shingles = self.fingerprint(text)
        bag = self._ast_structural_bag(text)
        winnow = self._winnow(tokens)
        num_consts = self._numeric_constants(text)
        emb: Optional[List[float]] = None
        if callable(self._embed_fn):
            try:
                vec = self._embed_fn(text)
                if vec is not None:
                    emb = [float(x) for x in vec]
            except Exception:  # noqa: BLE001
                emb = None
        return {"shingles": shingles, "bag": bag, "winnow": winnow, "num_consts": num_consts, "embedding": emb}

    def _pair_similarity(self, pa: Dict[str, Any], pb: Dict[str, Any], idf: Optional[Dict[str, float]] = None) -> Tuple[float, Dict[str, Any]]:
        ast_j = self._jaccard(set(pa.get("shingles") or ()), set(pb.get("shingles") or ()))
        tfidf_c = self._cosine_dict(pa.get("bag") or {}, pb.get("bag") or {}, idf=idf)
        win_j = self._jaccard(set(pa.get("winnow") or ()), set(pb.get("winnow") or ()))
        emb_c: Optional[float] = None
        if pa.get("embedding") and pb.get("embedding"):
            emb_c = self._cosine_vec(pa["embedding"], pb["embedding"])
            combined = max(ast_j, 0.45 * tfidf_c + 0.35 * emb_c + 0.20 * win_j, emb_c)
        else:
            # Structural semantic match (e.g. loop vs list-comp rewrite) lifts similarity cleanly
            combined = max(ast_j, 0.72 * tfidf_c + 0.28 * win_j, 0.94 * tfidf_c)
        na = pa.get("num_consts")
        nb = pb.get("num_consts")
        if isinstance(na, list) and isinstance(nb, list) and (na or nb) and na != nb:
            # Numeric constants changed (e.g. lr / epochs / batch_size sweep) -> never a trivial semantic clone!
            sa, sb = set(na), set(nb)
            cj = self._jaccard(sa, sb)
            combined = min(combined * (0.65 + 0.30 * cj), 0.78)
        return min(1.0, max(0.0, combined)), {
            "ast_jaccard": round(ast_j, 6),
            "tfidf_cosine": round(tfidf_c, 6),
            "winnow_overlap": round(win_j, 6),
            "embed_cosine": round(emb_c, 6) if emb_c is not None else None,
        }

    def similarity(self, a: str, b: str) -> float:
        pa = self._extract_profile(a)
        pb = self._extract_profile(b)
        sim, _ = self._pair_similarity(pa, pb, idf=None)
        return sim

    def check(self, text: str) -> Dict[str, Any]:
        if not self.entries:
            return {
                "novel": True,
                "max_similarity": 0.0,
                "most_similar": None,
                "signals": {"ast_jaccard": 0.0, "tfidf_cosine": 0.0, "winnow_overlap": 0.0, "embed_cosine": None},
            }
        prof = self._extract_profile(text)
        idf = self._compute_idf(prof["bag"])
        max_sim = 0.0
        most_sim: Optional[str] = None
        best_sig: Dict[str, Any] = {"ast_jaccard": 0.0, "tfidf_cosine": 0.0, "winnow_overlap": 0.0, "embed_cosine": None}
        for entry in self.entries:
            sim, sig = self._pair_similarity(prof, entry, idf=idf)
            if sim > max_sim or (sim == max_sim and most_sim is None):
                max_sim = sim
                most_sim = str(entry.get("label") or "")
                best_sig = sig
        novel = max_sim < self.threshold
        return {
            "novel": bool(novel),
            "max_similarity": round(max_sim, 6),
            "most_similar": most_sim,
            "signals": best_sig,
        }

    def register(self, text: str, label: str) -> List[str]:
        prof = self._extract_profile(text)
        entry: Dict[str, Any] = {
            "label": str(label),
            "shingles": prof["shingles"],
            "bag": prof["bag"],
            "winnow": prof["winnow"],
            "num_consts": prof["num_consts"],
        }
        if prof["embedding"] is not None:
            entry["embedding"] = prof["embedding"]
        self.entries.append(entry)
        return prof["shingles"]

    def to_dict(self) -> Dict[str, Any]:
        out_entries: List[Dict[str, Any]] = []
        for e in self.entries:
            rec: Dict[str, Any] = {
                "label": str(e.get("label") or ""),
                "shingles": list(e.get("shingles") or ()),
                "bag": dict(e.get("bag") or {}),
                "winnow": list(e.get("winnow") or ()),
                "num_consts": list(e.get("num_consts") or ()),
            }
            if isinstance(e.get("embedding"), list):
                rec["embedding"] = list(e["embedding"])
            out_entries.append(rec)
        return {
            "schema": self.SCHEMA,
            "threshold": self.threshold,
            "k": self.k,
            "winnow_window": self.winnow_window,
            "entries": out_entries,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any], *, embed_fn: Optional[Any] = None) -> "SemanticNoveltyFilter":
        obj = cls(
            threshold=float(data.get("threshold", 0.85)),
            k=int(data.get("k", 4)),
            winnow_window=int(data.get("winnow_window", 4)),
            embed_fn=embed_fn,
        )
        for e in data.get("entries") or []:
            if isinstance(e, dict):
                rec: Dict[str, Any] = {
                    "label": str(e.get("label") or ""),
                    "shingles": [str(s) for s in (e.get("shingles") or [])],
                    "bag": {str(k): float(v) for k, v in (e.get("bag") or {}).items() if _finite_float(v) is not None},
                    "winnow": [str(s) for s in (e.get("winnow") or [])],
                    "num_consts": [str(s) for s in (e.get("num_consts") or [])],
                }
                if isinstance(e.get("embedding"), list):
                    rec["embedding"] = [float(x) for x in e["embedding"] if _finite_float(x) is not None]
                obj.entries.append(rec)
        return obj


# ------------------------------------------------------------------ 14. MetaStrategyEvolver (EvoX / AIDE^2 outer-loop)
SCHEMA_META_STRATEGY = "nnharness.meta_strategy/v1"

DEFAULT_STRATEGY_ARMS: Dict[str, Dict[str, Any]] = {
    "minimal_diff": {
        "topology_hint": "linear",
        "temperature_hint": "low",
        "guidance": (
            "STRATEGY=minimal_diff: Make one surgical, low-risk edit (<=20 LOC) targeting the tightest measured "
            "bottleneck. Avoid sweeping rewrites; optimize signal-per-line."
        ),
    },
    "structural_refactor": {
        "topology_hint": "tree",
        "temperature_hint": "high",
        "guidance": (
            "STRATEGY=structural_refactor: Propose an algorithmic or architectural shift (new data structure, "
            "better model block, fused kernel, or fundamentally different feature/loss) rather than tiny tweaks."
        ),
    },
    "hyperparam_sweep": {
        "topology_hint": "pareto",
        "temperature_hint": "medium",
        "guidance": (
            "STRATEGY=hyperparam_sweep: Focus on quantitative hyperparameters (learning rate, warmup/decay schedule, "
            "batch size, regularization, or numeric thresholds) grounded in prior curve trajectories."
        ),
    },
    "ablation_simplify": {
        "topology_hint": "ada-evolve",
        "temperature_hint": "low",
        "guidance": (
            "STRATEGY=ablation_simplify: Remove speculative complexity, dead branches, or redundant overhead "
            "(Karpathy Occam ratchet). A simpler, cleaner implementation that matches or beats baseline wins."
        ),
    },
}


class MetaStrategyEvolver:
    """Outer-loop discounted Thompson Sampling meta-strategy controller (SkyDiscover/EvoX & AIDE^2 pattern).

    Selects which proposal strategy arm (`minimal_diff`, `structural_refactor`, `hyperparam_sweep`,
    `ablation_simplify`) to inject into the volatile worker prompt suffix, updates arm posteriors from
    verified `gain_per_usd` / keep outcomes, and automatically shifts away from stagnating arms on stall.
    """

    def __init__(
        self,
        arms: Optional[Sequence[str]] = None,
        *,
        gamma: float = 0.90,
        stall_shift_after: int = 3,
        seed: int = 20261205,
        min_usd: float = 0.01,
    ):
        arm_names = list(arms) if arms else list(DEFAULT_STRATEGY_ARMS.keys())
        clean: List[str] = []
        for a in arm_names:
            s = str(a).strip()
            if s and s not in clean:
                clean.append(s)
        if not clean:
            raise ValueError("MetaStrategyEvolver requires at least one strategy arm")
        self.arms: List[str] = clean
        g = float(gamma)
        self.gamma = min(1.0, max(0.5, g if math.isfinite(g) else 0.90))
        self.stall_shift_after = max(1, int(stall_shift_after))
        self.seed = int(seed)
        self.min_usd = max(1e-6, float(min_usd))
        self._draw_counter: int = 0
        self._last_arm: Optional[str] = None
        self._stats: Dict[str, Dict[str, Any]] = {a: self._empty_arm() for a in self.arms}
        self._history: List[Dict[str, Any]] = []

    @staticmethod
    def _empty_arm() -> Dict[str, Any]:
        return {
            "pulls": 0,
            "keeps": 0,
            "crashes": 0,
            "total_gain": 0.0,
            "total_usd": 0.0,
            "disc_alpha": 1.0,
            "disc_beta": 1.0,
            "last_reward": 0.0,
        }

    def select(self, *, stall_streak: int = 0) -> Dict[str, Any]:
        """Select next meta-strategy arm via discounted Beta-Thompson Sampling with stagnation auto-shift."""
        rng = random.Random(self.seed + self._draw_counter * 7919 + int(stall_streak) * 101)
        self._draw_counter += 1

        stalled = int(stall_streak) >= self.stall_shift_after
        # Explore unpulled arms first (round-robin cold start) unless stalled on a specific arm
        unpulled = [a for a in self.arms if self._stats[a]["pulls"] == 0]
        if unpulled and not stalled:
            chosen = unpulled[0]
            reason = "cold_start_exploration"
        else:
            best_arm = self.arms[0]
            best_draw = -1.0
            for arm in self.arms:
                st = self._stats[arm]
                alpha = max(0.25, float(st["disc_alpha"]))
                beta = max(0.25, float(st["disc_beta"]))
                sample = rng.betavariate(alpha, beta)
                if stalled:
                    if arm == self._last_arm:
                        sample *= 0.35  # push away from stagnating tactic
                    elif arm in ("structural_refactor", "ablation_simplify"):
                        sample = min(1.0, sample * 1.25 + 0.10)
                if sample > best_draw:
                    best_draw = sample
                    best_arm = arm
            chosen = best_arm
            reason = "stagnation_auto_shift" if stalled else "discounted_thompson"

        self._last_arm = chosen
        meta = DEFAULT_STRATEGY_ARMS.get(chosen, {
            "topology_hint": "linear",
            "temperature_hint": "medium",
            "guidance": f"STRATEGY={chosen}: Focus proposals along the '{chosen}' search axis.",
        })
        return {
            "arm": chosen,
            "reason": reason,
            "stall_streak": int(stall_streak),
            "topology_hint": meta["topology_hint"],
            "temperature_hint": meta["temperature_hint"],
            "guidance": meta["guidance"],
        }

    def observe(
        self,
        arm: str,
        *,
        kept: bool,
        gain: float = 0.0,
        usd: float = 0.0,
        crashed: bool = False,
    ) -> Dict[str, Any]:
        """Update discounted Beta posterior for `arm` from a verified iteration outcome."""
        a = str(arm).strip()
        if a not in self._stats:
            self.arms.append(a)
            self._stats[a] = self._empty_arm()

        # Exponential discount across all arms for non-stationarity
        for st in self._stats.values():
            st["disc_alpha"] = max(1.0, 1.0 + (st["disc_alpha"] - 1.0) * self.gamma)
            st["disc_beta"] = max(1.0, 1.0 + (st["disc_beta"] - 1.0) * self.gamma)

        st = self._stats[a]
        g = max(0.0, float(gain)) if (isinstance(gain, (int, float)) and math.isfinite(float(gain))) else 0.0
        cost = max(self.min_usd, float(usd)) if (isinstance(usd, (int, float)) and math.isfinite(float(usd)) and float(usd) > 0) else self.min_usd

        # Bounded reward in [0, 1]: verified keep + smooth log-gain-per-usd lift
        if kept:
            g_per_usd = g / cost
            reward = min(1.0, 0.55 + 0.45 * (1.0 - math.exp(-g_per_usd)))
        elif crashed:
            reward = 0.0
        else:
            reward = 0.12 if g > 0.0 else 0.05

        st["pulls"] += 1
        if kept:
            st["keeps"] += 1
        if crashed:
            st["crashes"] += 1
        st["total_gain"] = round(st["total_gain"] + (g if kept else 0.0), 8)
        st["total_usd"] = round(st["total_usd"] + (float(usd) if (isinstance(usd, (int, float)) and float(usd) > 0) else 0.0), 6)
        st["disc_alpha"] = round(st["disc_alpha"] + reward, 6)
        st["disc_beta"] = round(st["disc_beta"] + (1.0 - reward), 6)
        st["last_reward"] = round(reward, 6)

        ev = {
            "arm": a,
            "kept": bool(kept),
            "crashed": bool(crashed),
            "gain": round(g, 8),
            "usd": round(float(usd) if isinstance(usd, (int, float)) else 0.0, 6),
            "reward": round(reward, 6),
        }
        self._history.append(ev)
        if len(self._history) > 200:
            self._history = self._history[-200:]
        return ev

    def summary(self) -> Dict[str, Any]:
        arms_out: Dict[str, Dict[str, Any]] = {}
        best_arm = None
        best_mean = -1.0
        for a in self.arms:
            st = self._stats[a]
            mean_p = st["disc_alpha"] / max(1e-9, st["disc_alpha"] + st["disc_beta"])
            arms_out[a] = {
                "pulls": st["pulls"],
                "keeps": st["keeps"],
                "crashes": st["crashes"],
                "total_gain": st["total_gain"],
                "total_usd": st["total_usd"],
                "posterior_mean": round(mean_p, 4),
            }
            if mean_p > best_mean:
                best_mean = mean_p
                best_arm = a
        return {
            "schema": SCHEMA_META_STRATEGY,
            "total_observations": len(self._history),
            "last_arm": self._last_arm,
            "leading_arm": best_arm,
            "arms": arms_out,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": SCHEMA_META_STRATEGY,
            "arms": list(self.arms),
            "gamma": self.gamma,
            "stall_shift_after": self.stall_shift_after,
            "seed": self.seed,
            "min_usd": self.min_usd,
            "draw_counter": self._draw_counter,
            "last_arm": self._last_arm,
            "stats": {k: dict(v) for k, v in self._stats.items()},
            "history": list(self._history),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MetaStrategyEvolver":
        if not isinstance(data, dict):
            raise ValueError("MetaStrategyEvolver.from_dict expects a dict")
        obj = cls(
            arms=data.get("arms") or None,
            gamma=_safe_float(data.get("gamma"), 0.90),
            stall_shift_after=_safe_int(data.get("stall_shift_after"), 3),
            seed=_safe_int(data.get("seed"), 20261205),
            min_usd=_safe_float(data.get("min_usd"), 0.01),
        )
        obj._draw_counter = max(0, _safe_int(data.get("draw_counter"), 0))
        obj._last_arm = str(data["last_arm"]) if data.get("last_arm") else None
        _raw_stats = data.get("stats")
        raw_stats: Dict[str, Any] = _raw_stats if isinstance(_raw_stats, dict) else {}
        for a in obj.arms:
            if isinstance(raw_stats.get(a), dict):
                base = obj._empty_arm()
                for k in base:
                    if k in raw_stats[a]:
                        base[k] = raw_stats[a][k]
                obj._stats[a] = base
        hist = data.get("history")
        if isinstance(hist, list):
            obj._history = [dict(x) for x in hist[-200:] if isinstance(x, dict)]
        return obj

    def save(self, path: Path) -> Path:
        from ._common import atomic_write_json

        p = Path(path)
        atomic_write_json(p, self.to_dict())
        return p

    @classmethod
    def load(cls, path: Path, **kwargs: Any) -> "MetaStrategyEvolver":
        p = Path(path)
        if p.is_file():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded, dict) and "arms" in loaded:
                    return cls.from_dict(loaded)
            except (OSError, ValueError):
                pass
        return cls(**kwargs)


# ------------------------------------------------------------------ 15. Plugin Search Scorers (`nnharness.search_scorers`)


def _resolve_search_scorer_callable(plugin_obj: Any, plugin_name: str) -> Callable[..., Any]:
    target = plugin_obj
    if isinstance(target, type):
        target = target()
    if callable(target):
        return target
    for meth in ("score", "evaluate", "rank", "__call__"):
        fn = getattr(target, meth, None)
        if callable(fn):
            return fn
    raise TypeError(f"Plugin nnharness.search_scorers:{plugin_name} is not callable and has no score() method")


def _invoke_search_scorer(
    scorer_fn: Callable[..., Any],
    candidate: Any,
    *,
    context: Dict[str, Any],
    direction: str,
    root: Path,
) -> Any:
    try:
        sig = inspect.signature(scorer_fn)
        params = list(sig.parameters.values())
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        has_varpos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        pos_only = [p for p in params if p.kind == inspect.Parameter.POSITIONAL_ONLY]
        pos_or_kw = [p for p in params if p.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD]
        kw_only = [p for p in params if p.kind == inspect.Parameter.KEYWORD_ONLY]
    except (TypeError, ValueError):
        return scorer_fn(candidate)

    avail: Dict[str, Any] = {
        "candidate": candidate,
        "item": candidate,
        "proposal": candidate,
        "context": context,
        "direction": direction,
        "root": root,
    }
    if has_varpos and has_varkw and not pos_only and not pos_or_kw:
        return scorer_fn(candidate, context=context, direction=direction, root=root)

    args_out: List[Any] = []
    kwargs_out: Dict[str, Any] = {}
    used: Set[str] = set()
    fallback_pos = [candidate, context, direction, root]
    fb_idx = 0

    for p in pos_only:
        if p.name in avail:
            args_out.append(avail[p.name])
            used.add(p.name)
        elif fb_idx < len(fallback_pos):
            args_out.append(fallback_pos[fb_idx])
            fb_idx += 1

    last_unknown = -1
    for idx, p in enumerate(pos_or_kw):
        if p.name not in avail and p.default is inspect.Parameter.empty:
            last_unknown = idx

    for idx, p in enumerate(pos_or_kw):
        if idx <= last_unknown:
            if p.name in avail:
                args_out.append(avail[p.name])
                used.add(p.name)
            elif fb_idx < len(fallback_pos):
                args_out.append(fallback_pos[fb_idx])
                fb_idx += 1
        elif p.name in avail:
            kwargs_out[p.name] = avail[p.name]
            used.add(p.name)

    for p in kw_only:
        if p.name in avail:
            kwargs_out[p.name] = avail[p.name]
            used.add(p.name)

    if has_varkw:
        for k in ("context", "direction", "root"):
            if k not in used and k not in kwargs_out:
                kwargs_out[k] = avail[k]
    return scorer_fn(*args_out, **kwargs_out)


def _normalize_plugin_score_result(
    raw: Any,
    *,
    plugin_name: str,
    direction: str,
) -> Dict[str, Any]:
    details: Dict[str, Any] = {}
    raw_score: Any = raw
    plugin_ok = True
    err_msg: Optional[str] = None

    if isinstance(raw, dict):
        details = dict(raw)
        if "score" in raw:
            raw_score = raw.get("score")
        elif "value" in raw:
            raw_score = raw.get("value")
        else:
            raw_score = None
        if "ok" in raw:
            plugin_ok = bool(raw.get("ok"))
        if raw.get("error"):
            err_msg = str(raw["error"])

    fscore = _finite_float(raw_score)
    if fscore is None:
        return {
            "ok": False,
            "plugin": plugin_name,
            "group": "nnharness.search_scorers",
            "direction": direction,
            "score": None,
            "details": details,
            "error": err_msg or f"Plugin scorer {plugin_name!r} returned non-finite score {raw_score!r}",
        }

    return {
        "ok": bool(plugin_ok),
        "plugin": plugin_name,
        "group": "nnharness.search_scorers",
        "direction": direction,
        "score": float(fscore),
        "details": details,
        "error": err_msg if not plugin_ok else None,
    }


def score_with_plugin(
    root: Path,
    plugin_name: str,
    candidate: Any,
    *,
    context: Optional[Dict[str, Any]] = None,
    direction: str = "minimize",
    entry_points_override: Optional[Dict[str, Sequence[Any]]] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Score a search candidate via a fail-closed SHA-256 allowlisted `nnharness.search_scorers` plugin.

    Strictly loads the plugin through `nnharness.plugins.load_plugin(root, 'nnharness.search_scorers', plugin_name)`
    (raising `PluginSecurityError` on any unallowlisted, workspace-resident, or SHA-mismatched plugin)
    and rejects non-finite scores fail-closed.
    """
    from .plugins import load_plugin

    root_p = Path(root).resolve()
    eff_dir = str(direction or "minimize").strip().lower()
    if eff_dir not in ("minimize", "maximize"):
        raise ValueError(f"direction must be 'minimize' or 'maximize', got {direction!r}")

    plugin_obj = load_plugin(
        root_p,
        "nnharness.search_scorers",
        plugin_name,
        entry_points_override=entry_points_override,
        search_paths=search_paths,
    )
    scorer_fn = _resolve_search_scorer_callable(plugin_obj, plugin_name)
    raw = _invoke_search_scorer(
        scorer_fn,
        candidate,
        context=dict(context or {}),
        direction=eff_dir,
        root=root_p,
    )
    return _normalize_plugin_score_result(raw, plugin_name=plugin_name, direction=eff_dir)


def rank_candidates_with_plugin(
    root: Path,
    plugin_name: str,
    candidates: Sequence[Any],
    *,
    context: Optional[Dict[str, Any]] = None,
    direction: str = "minimize",
    entry_points_override: Optional[Dict[str, Sequence[Any]]] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Score and rank `candidates` using a single SHA-256 allowlist-verified `nnharness.search_scorers` plugin."""
    from .plugins import load_plugin

    root_p = Path(root).resolve()
    eff_dir = str(direction or "minimize").strip().lower()
    if eff_dir not in ("minimize", "maximize"):
        raise ValueError(f"direction must be 'minimize' or 'maximize', got {direction!r}")

    plugin_obj = load_plugin(
        root_p,
        "nnharness.search_scorers",
        plugin_name,
        entry_points_override=entry_points_override,
        search_paths=search_paths,
    )
    scorer_fn = _resolve_search_scorer_callable(plugin_obj, plugin_name)
    eff_ctx = dict(context or {})

    scored: List[Dict[str, Any]] = []
    for idx, cand in enumerate(candidates):
        raw = _invoke_search_scorer(
            scorer_fn,
            cand,
            context=eff_ctx,
            direction=eff_dir,
            root=root_p,
        )
        res = _normalize_plugin_score_result(raw, plugin_name=plugin_name, direction=eff_dir)
        res["index"] = idx
        res["candidate"] = cand
        scored.append(res)

    def _sort_key(item: Dict[str, Any]) -> Tuple[int, float, int]:
        if item.get("ok") and item.get("score") is not None:
            sc = float(item["score"])
            return (0, -sc if eff_dir == "maximize" else sc, int(item["index"]))
        return (1, 0.0, int(item["index"]))

    scored.sort(key=_sort_key)
    return scored
