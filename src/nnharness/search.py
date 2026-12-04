"""Bounded search topologies, negative-result memory, MAP-Elites, multi-GPU scheduling,
and v3.0 SOTA search intelligence (UCT Draft-Debug-Improve tree, AST NoveltyFilter,
UCB1 BanditModelRouter, artifact feedback, bounded context, LessonStore, AsyncPlanPrefetcher).

Pure stdlib, Python 3.8+. Every advanced topology (`branch_on_stall`, `map_elites`,
`tree`, `parallel_gpus`) is strictly opt-in so linear-ratchet defaults remain untouched until
validated on held-out tasks.
"""
from __future__ import annotations

import ast
import builtins
import concurrent.futures
import hashlib
import json
import math
import os
import random
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple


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
        except (SyntaxError, ValueError, TypeError):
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


# ------------------------------------------------------------------ 7. UCB1 Reward-Per-Dollar Bandit Model Router
class BanditModelRouter:
    """Role-tagged UCB1 reward-per-dollar multi-model router.

    Explores every model in `models` once first per role (`draft`, `debug`, `improve`),
    then maximizes:
        mean(max(0, gain) / max(min_usd, usd)) + exploration_c * sqrt(ln(N) / n_m)
    """

    def __init__(
        self,
        models: Sequence[str],
        exploration_c: float = 1.0,
        min_usd: float = 0.01,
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
        self._stats: Dict[str, Dict[str, Dict[str, Any]]] = {}

    @staticmethod
    def _empty_arm() -> Dict[str, Any]:
        return {
            "pulls": 0,
            "reward_sum": 0.0,
            "total_gain": 0.0,
            "total_usd": 0.0,
            "improvements": 0,
        }

    def _role_key(self, role: str) -> str:
        return str(role or "improve").strip().lower() or "improve"

    def _role_stats(self, role: str) -> Dict[str, Dict[str, Any]]:
        rk = self._role_key(role)
        rstats = self._stats.setdefault(rk, {})
        for m in self.models:
            rstats.setdefault(m, self._empty_arm())
        return rstats

    def select(self, role: str = "improve") -> str:
        """Choose the next model for `role`: explore each arm once first, then UCB1."""
        rstats = self._role_stats(role)
        for m in self.models:
            if int(rstats[m]["pulls"]) == 0:
                return m
        if len(self.models) == 1:
            return self.models[0]
        total_pulls = sum(int(rstats[m]["pulls"]) for m in self.models)
        log_n = math.log(float(max(1, total_pulls)))
        best_model = self.models[0]
        best_ucb = float("-inf")
        for m in self.models:
            arm = rstats[m]
            n_m = max(1, int(arm["pulls"]))
            mean_r = float(arm["reward_sum"]) / float(n_m)
            ucb = mean_r + self.exploration_c * math.sqrt(log_n / float(n_m))
            if ucb > best_ucb:
                best_ucb = ucb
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
        rstats = self._role_stats(role)
        arm = rstats.setdefault(m, self._empty_arm())

        fgain = _finite_float(gain)
        fusd = _finite_float(usd)
        eff_usd = max(self.min_usd, fusd if (fusd is not None and fusd >= 0.0) else self.min_usd)
        eff_gain = max(0.0, fgain if fgain is not None else 0.0) if improved else 0.0
        reward = eff_gain / eff_usd

        arm["pulls"] = int(arm["pulls"]) + 1
        arm["reward_sum"] = float(arm["reward_sum"]) + reward
        arm["total_gain"] = float(arm["total_gain"]) + eff_gain
        arm["total_usd"] = float(arm["total_usd"]) + (fusd if (fusd is not None and fusd >= 0.0) else 0.0)
        if improved:
            arm["improvements"] = int(arm["improvements"]) + 1
        return {
            "model": m,
            "role": self._role_key(role),
            "reward_per_usd": round(reward, 6),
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
                roles_out[rk][m] = {
                    "pulls": pulls,
                    "mean_reward_per_usd": round(float(arm["reward_sum"]) / float(pulls), 6) if pulls else 0.0,
                    "total_gain": round(float(arm["total_gain"]), 6),
                    "total_usd": round(float(arm["total_usd"]), 6),
                    "improvements": int(arm["improvements"]),
                    "improve_rate": round(float(arm["improvements"]) / float(pulls), 4) if pulls else 0.0,
                }
        return {
            "models": list(self.models),
            "exploration_c": self.exploration_c,
            "min_usd": self.min_usd,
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
            "stats": {
                rk: {m: dict(arm) for m, arm in rstats.items()}
                for rk, rstats in self._stats.items()
            },
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BanditModelRouter":
        models = list(data.get("models") or [])
        obj = cls(
            models=models,
            exploration_c=float(data.get("exploration_c", 1.0)),
            min_usd=float(data.get("min_usd", 0.01)),
        )
        raw_stats = data.get("stats") or {}
        for rk, rstats in raw_stats.items():
            if not isinstance(rstats, dict):
                continue
            rk_norm = obj._role_key(rk)
            obj._stats[rk_norm] = {}
            for m, arm in rstats.items():
                if not isinstance(arm, dict):
                    continue
                if m not in obj.models:
                    obj.models.append(str(m))
                base = obj._empty_arm()
                base.update({
                    "pulls": int(arm.get("pulls", 0)),
                    "reward_sum": float(arm.get("reward_sum", 0.0)),
                    "total_gain": float(arm.get("total_gain", 0.0)),
                    "total_usd": float(arm.get("total_usd", 0.0)),
                    "improvements": int(arm.get("improvements", 0)),
                })
                obj._stats[rk_norm][str(m)] = base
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
            src = rec.get("metrics") if isinstance(rec.get("metrics"), dict) else rec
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

        self.objectives: List[Tuple[str, str]] = objs
        self._signs: List[float] = [1.0 if d == "maximize" else -1.0 for _, d in objs]
        self.mc_samples = max(256, int(mc_samples))
        self.mc_seed = int(mc_seed)

        self.ref_point: Optional[List[float]] = None
        if ref_point is not None:
            self.ref_point = self._coerce_vector(ref_point)

        self._frontier: Dict[str, Dict[str, Any]] = {}
        self._seen_min_y: Optional[List[float]] = None
        self._seen_max_y: Optional[List[float]] = None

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
        ordered = sorted(pts, key=lambda p: (p[0], p[1]), reverse=True)
        hv = 0.0
        max_y = 0.0
        for x, y in ordered:
            if y > max_y:
                hv += x * (y - max_y)
                max_y = y
        return hv

    @classmethod
    def _hv_3d(cls, pts: Sequence[Tuple[float, float, float]]) -> float:
        """Exact 3D dominated hypervolume above origin (0, 0, 0) via z-slice sweep."""
        if not pts:
            return 0.0
        ordered = sorted(pts, key=lambda p: p[2], reverse=True)
        hv = 0.0
        active_2d: List[Tuple[float, float]] = []
        i = 0
        n = len(ordered)
        while i < n:
            z_cur = ordered[i][2]
            while i < n and ordered[i][2] == z_cur:
                active_2d.append((ordered[i][0], ordered[i][1]))
                i += 1
            z_next = ordered[i][2] if i < n else 0.0
            dz = z_cur - z_next
            if dz > 0.0:
                hv += cls._hv_2d(active_2d) * dz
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
        shifted: List[Tuple[float, ...]] = []
        for y in y_points:
            u = tuple(y_i - r_i for y_i, r_i in zip(y, ref_max))
            if all(v > 0.0 for v in u):
                shifted.append(u)
        if not shifted:
            return 0.0
        dim = len(self.objectives)
        if dim == 1:
            return max(p[0] for p in shifted)
        if dim == 2:
            return self._hv_2d([(p[0], p[1]) for p in shifted])
        if dim == 3:
            return self._hv_3d([(p[0], p[1], p[2]) for p in shifted])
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
    ) -> Dict[str, Any]:
        """Insert candidate into the archive, pruning dominated frontier entries and computing HV gain."""
        cid = str(item_id).strip()
        if not cid:
            raise ValueError("item_id must be non-empty")
        raw_vec = self._coerce_vector(metrics)
        y_new = [s * v for s, v in zip(self._signs, raw_vec)]
        metrics_dict = {name: val for (name, _), val in zip(self.objectives, raw_vec)}

        # Compute ref_max shared across before/after so hv_gain is strictly monotonic even when ref_point is None
        ref_max = self._effective_ref_max(extra_y=y_new)
        before_y = [e["y"] for k, e in self._frontier.items() if k != cid]
        hv_before = self._compute_hv_from_y(before_y, ref_max)

        self._update_seen_bounds(y_new)

        # Check if any existing frontier entry dominates the incoming candidate
        for other_id, entry in self._frontier.items():
            if other_id == cid:
                continue
            if self.dominates(entry["metrics"], metrics_dict):
                return {
                    "on_frontier": False,
                    "dominated_removed": [],
                    "hv_before": round(hv_before, 8),
                    "hv_after": round(hv_before, 8),
                    "hv_gain": 0.0,
                    "frontier_size": len(self._frontier),
                }

        # Prune any existing frontier items dominated by the incoming candidate
        dominated_removed: List[str] = []
        for other_id, entry in list(self._frontier.items()):
            if other_id == cid:
                continue
            if self.dominates(metrics_dict, entry["metrics"]):
                dominated_removed.append(other_id)
                self._frontier.pop(other_id, None)
        dominated_removed.sort()

        self._frontier[cid] = {
            "item_id": cid,
            "metrics": metrics_dict,
            "y": y_new,
            "payload": dict(payload) if isinstance(payload, dict) else ({} if payload is None else {"value": payload}),
            "visits": 0,
            "created_ts": round(time.time(), 3),
        }

        after_y = [e["y"] for e in self._frontier.values()]
        hv_after = self._compute_hv_from_y(after_y, ref_max)
        hv_gain = max(0.0, hv_after - hv_before)
        return {
            "on_frontier": True,
            "dominated_removed": dominated_removed,
            "hv_before": round(hv_before, 8),
            "hv_after": round(hv_after, 8),
            "hv_gain": round(hv_gain, 8),
            "frontier_size": len(self._frontier),
        }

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
            "seen_min_y": list(self._seen_min_y) if self._seen_min_y is not None else None,
            "seen_max_y": list(self._seen_max_y) if self._seen_max_y is not None else None,
            "frontier": [
                {
                    "item_id": e["item_id"],
                    "metrics": dict(e["metrics"]),
                    "payload": dict(e.get("payload") or {}),
                    "visits": int(e.get("visits", 0)),
                    "created_ts": float(e.get("created_ts", 0.0)),
                }
                for e in self._frontier.values()
            ],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ParetoArchive":
        objs = [(str(o[0]), str(o[1])) for o in (data.get("objectives") or [])]
        obj = cls(
            objectives=objs,
            ref_point=data.get("ref_point"),
            mc_samples=int(data.get("mc_samples", 8192)),
            mc_seed=int(data.get("mc_seed", 42)),
        )
        if data.get("seen_min_y") is not None and data.get("seen_max_y") is not None:
            obj._seen_min_y = [float(v) for v in data["seen_min_y"]]
            obj._seen_max_y = [float(v) for v in data["seen_max_y"]]
        for e in data.get("frontier") or []:
            if not isinstance(e, dict):
                continue
            cid = str(e.get("item_id") or "").strip()
            if not cid:
                continue
            raw_vec = obj._coerce_vector(e.get("metrics") or {})
            y = [s * v for s, v in zip(obj._signs, raw_vec)]
            obj._frontier[cid] = {
                "item_id": cid,
                "metrics": {name: val for (name, _), val in zip(obj.objectives, raw_vec)},
                "y": y,
                "payload": dict(e.get("payload") or {}),
                "visits": int(e.get("visits", 0)),
                "created_ts": float(e.get("created_ts", 0.0)),
            }
            obj._update_seen_bounds(y)
        return obj


# ------------------------------------------------------------------ 13. ComputeWise-Safe Top-K Halving Scheduler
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

    def _rank_rung(self, entries: Dict[str, Dict[str, Any]]) -> List[str]:
        def _sort_key(cid: str) -> Tuple[int, float, str]:
            sc = entries[cid].get("score")
            if sc is None:
                return (1, 0.0, cid)
            val = float(sc) if self.direction == "minimize" else -float(sc)
            return (0, val, cid)

        return sorted(entries.keys(), key=_sort_key)

    def decide_rung(self, rung: int) -> Dict[str, Any]:
        """Compute promoted and pruned candidates at `rung` enforcing `max(keep_top_k, ceil(n * keep_fraction))`."""
        r = int(rung)
        if r in self._decisions:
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
        ordered = self._rank_rung(entries)
        n = len(ordered)
        keep_n = min(n, max(self.keep_top_k, int(math.ceil(n * self.keep_fraction)))) if n > 0 else 0
        promoted = ordered[:keep_n]
        pruned = ordered[keep_n:]
        scores = {cid: entries[cid]["score"] for cid in ordered}
        dec = {
            "rung": r,
            "promoted": promoted,
            "pruned": pruned,
            "scores": scores,
            "keep_top_k": self.keep_top_k,
            "winner": promoted[0] if promoted else None,
        }
        self._decisions[r] = dec
        return {
            "rung": dec["rung"],
            "promoted": list(dec["promoted"]),
            "pruned": list(dec["pruned"]),
            "scores": dict(dec["scores"]),
            "keep_top_k": dec["keep_top_k"],
            "winner": dec["winner"],
        }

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
            "records": {
                str(r): {cid: dict(rec) for cid, rec in entries.items()}
                for r, entries in sorted(self._records.items())
            },
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SafeHalvingScheduler":
        obj = cls(
            rungs=[int(r) for r in (data.get("rungs") or [])],
            keep_top_k=int(data.get("keep_top_k", 2)),
            keep_fraction=float(data.get("keep_fraction", 0.5)),
            direction=str(data.get("direction", "minimize")),
        )
        raw_recs = data.get("records") or {}
        for r_key, entries in raw_recs.items():
            if not isinstance(entries, dict):
                continue
            r_int = int(r_key)
            obj._records[r_int] = {}
            for cid, rec in entries.items():
                if isinstance(rec, dict):
                    obj._records[r_int][str(cid)] = {
                        "score": _finite_float(rec.get("score")),
                        "cost_s": max(0.0, float(_finite_float(rec.get("cost_s")) or 0.0)),
                        "ts": float(rec.get("ts") or 0.0),
                    }
        return obj
