"""Opt-In Progressive Monte Carlo Graph Search (MCGS) & Think-Again Self-Challenge (`nnharness.mcgs`).

Pure Python 3.8+ standard library (`dependencies = []`).
Implements two late-2026 frontier autonomous-search mechanisms cleanly outside `search.py` (avoiding monolith
bloat, strictly OFF by default per Apple/EPFL Oct 2026 lean-harness evidence):
  - **Progressive MCGS (`McgsGraphSearch`, MLEvolve 2026):** Extends UCT tree search into a multi-parent DAG
    with cross-branch reference edges (`parent_ids: List[str]`), orthogonal-gain pair selection,
    `to_dict()` / `from_dict()` cross-session persistence, and hardened non-destructive `git merge-tree`
    dry-run conflict preflight before recommending two-parent recombination.
  - **Self-Challenging Interventions (`ThinkAgainChallenger`, arXiv:2612.01040, 2026-12-01):** Detects genuine
    stall streaks (`discard`/`crash`/`timeout` >= `stall_window`) and synthesizes structured counterfactual
    probes + diagnostic error-slice challenges without false-triggering on progressing single-file repos.
"""
from __future__ import annotations

import math
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCHEMA_MCGS_STATE = "nnharness.mcgs_graph/v1"
SCHEMA_SELF_CHALLENGE = "nnharness.self_challenge/v1"

_STALL_STATUSES = frozenset((
    "discard",
    "discarded",
    "crash",
    "crashed",
    "timeout",
    "timed_out",
    "fail",
    "failed",
    "inconclusive",
    "reject",
    "rejected",
    "error",
))
_KEEP_STATUSES = frozenset(("keep", "kept", "accept", "accepted"))


def _is_valid_git_ref(ref: str) -> bool:
    s = str(ref or "").strip()
    if not s or s.startswith("-"):
        return False
    if any(ch.isspace() or ord(ch) < 32 or ch == "\x7f" for ch in s):
        return False
    if ".." in s or "@{" in s or "\\" in s:
        return False
    return True


class McgsGraphSearch:
    """Multi-parent DAG extension of UCT search supporting cross-branch reference & recombination edges."""

    def __init__(self, direction: str = "minimize", *, exploration_c: float = 1.414) -> None:
        if direction not in ("minimize", "maximize"):
            raise ValueError(f"invalid direction: {direction!r}")
        self.direction = direction
        self.exploration_c = float(exploration_c)
        self.nodes: Dict[str, Dict[str, Any]] = {}
        self.total_visits: int = 0

    def add_node(
        self,
        node_id: str,
        *,
        parent_ids: Sequence[str] = (),
        reference_ids: Sequence[str] = (),
        commit: Optional[str] = None,
        score: Optional[float] = None,
        tags: Sequence[str] = (),
        changed_files: Sequence[str] = (),
    ) -> Dict[str, Any]:
        nid = str(node_id)
        node: Dict[str, Any] = {
            "id": nid,
            "parent_ids": [str(p) for p in parent_ids],
            "reference_ids": [str(r) for r in reference_ids],
            "commit": str(commit) if commit else None,
            "score": float(score) if score is not None else None,
            "tags": sorted(set(str(t) for t in tags)),
            "changed_files": sorted(set(str(f) for f in changed_files)),
            "visits": 1 if score is not None else 0,
            "reward_sum": self._norm_reward(score) if score is not None else 0.0,
        }
        self.nodes[nid] = node
        if score is not None:
            self.total_visits += 1
            for pid in node["parent_ids"]:
                if pid in self.nodes:
                    self.nodes[pid]["visits"] += 1
                    self.nodes[pid]["reward_sum"] += node["reward_sum"]
        return node

    def _norm_reward(self, score: Optional[float]) -> float:
        if score is None or not math.isfinite(float(score)):
            return 0.0
        return -float(score) if self.direction == "minimize" else float(score)

    def select_best_node(self) -> Optional[Dict[str, Any]]:
        scored = [n for n in self.nodes.values() if n.get("score") is not None]
        if not scored:
            return None
        rev = self.direction == "maximize"
        return sorted(scored, key=lambda n: float(n["score"]), reverse=rev)[0]

    def select_uct_parent(self) -> Optional[Dict[str, Any]]:
        if not self.nodes:
            return None
        tot = max(1, self.total_visits)
        best_n = None
        best_val = -1e18
        for n in self.nodes.values():
            v = max(1, int(n["visits"]))
            mean_r = float(n["reward_sum"]) / float(v)
            uct = mean_r + self.exploration_c * math.sqrt(math.log(tot + 1.0) / float(v))
            if uct > best_val:
                best_val = uct
                best_n = n
        return best_n

    def select_crossover_pair(self) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        """Select two high-performing orthogonal branches (distinct tags/files/lineages) for recombination."""
        scored = [n for n in self.nodes.values() if n.get("score") is not None]
        if len(scored) < 2:
            return None
        rev = self.direction == "maximize"
        top = sorted(scored, key=lambda n: float(n["score"]), reverse=rev)[:6]
        best_pair: Optional[Tuple[Dict[str, Any], Dict[str, Any]]] = None
        best_ortho = -1.0
        for i in range(len(top)):
            for j in range(i + 1, len(top)):
                a, b = top[i], top[j]
                if a["id"] in b["parent_ids"] or b["id"] in a["parent_ids"]:
                    continue
                ta, tb = set(a["tags"]) | set(a["changed_files"]), set(b["tags"]) | set(b["changed_files"])
                union = ta | tb
                jaccard = (len(ta & tb) / float(len(union))) if union else 0.0
                ortho = (1.0 - jaccard) - 0.05 * (i + j)
                if ortho > best_ortho:
                    best_ortho = ortho
                    best_pair = (a, b)
        return best_pair

    @staticmethod
    def git_merge_tree_preflight(repo_root: Path, base_ref: str, branch_a: str, branch_b: str) -> Dict[str, Any]:
        """Hardened non-destructive `git merge-tree` dry-run checking if two winning commits recombine cleanly."""
        root = Path(repo_root).resolve()
        for label, ref in (("base_ref", base_ref), ("branch_a", branch_a), ("branch_b", branch_b)):
            if not _is_valid_git_ref(ref):
                return {
                    "ok": False,
                    "clean": False,
                    "tree_sha": None,
                    "conflicts": [],
                    "error": f"invalid git ref for {label}: {ref!r}",
                }

        git_prefix = [
            "git",
            "-c", "core.fsmonitor=",
            "-c", "core.hooksPath=/dev/null",
            "-c", "protocol.ext.allow=never",
        ]

        # Fail closed on non-existent / unresolvable refs (NEVER report {"ok": True, "clean": False}!)
        for label, ref in (("base_ref", base_ref), ("branch_a", branch_a), ("branch_b", branch_b)):
            try:
                chk = subprocess.run(
                    git_prefix + ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    timeout=15.0,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return {"ok": False, "clean": False, "tree_sha": None, "conflicts": [], "error": str(exc)}
            if chk.returncode != 0:
                return {
                    "ok": False,
                    "clean": False,
                    "tree_sha": None,
                    "conflicts": [],
                    "error": f"unknown git ref for {label}: {ref!r}",
                }

        # Modern `git merge-tree --write-tree --merge-base=<base>` (Git >= 2.38), fallback to legacy 3-arg form
        try:
            p = subprocess.run(
                git_prefix + ["merge-tree", "--write-tree", f"--merge-base={base_ref}", branch_a, branch_b],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=30.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "clean": False, "tree_sha": None, "conflicts": [], "error": str(exc)}

        if p.returncode == 0:
            tree_sha = p.stdout.splitlines()[0].strip() if p.stdout.strip() else ""
            return {"ok": True, "clean": True, "tree_sha": tree_sha, "conflicts": []}

        err_low = (p.stderr or "").lower()
        if p.returncode == 1 and "unknown option" not in err_low and "unrecognized" not in err_low:
            conflicts = [ln.strip() for ln in (p.stdout + "\n" + p.stderr).splitlines() if "CONFLICT" in ln]
            return {"ok": True, "clean": False, "tree_sha": None, "conflicts": conflicts[:20] or ["merge_conflict"]}

        if "unknown option" in err_low or "unrecognized" in err_low:
            try:
                p2 = subprocess.run(
                    git_prefix + ["merge-tree", base_ref, branch_a, branch_b],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    timeout=30.0,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return {"ok": False, "clean": False, "tree_sha": None, "conflicts": [], "error": str(exc)}
            if p2.returncode != 0:
                return {
                    "ok": False,
                    "clean": False,
                    "tree_sha": None,
                    "conflicts": [],
                    "error": (p2.stderr or p2.stdout or "git merge-tree failed").strip()[:240],
                }
            has_conflict = "<<<<<<<" in p2.stdout or "changed in both" in p2.stdout
            return {
                "ok": True,
                "clean": not has_conflict,
                "tree_sha": None,
                "conflicts": ["merge_conflict"] if has_conflict else [],
            }

        return {
            "ok": False,
            "clean": False,
            "tree_sha": None,
            "conflicts": [],
            "error": (p.stderr or p.stdout or f"git merge-tree exited {p.returncode}").strip()[:240],
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": SCHEMA_MCGS_STATE,
            "direction": self.direction,
            "exploration_c": self.exploration_c,
            "total_visits": self.total_visits,
            "node_count": len(self.nodes),
            "nodes": {
                k: {
                    "id": str(v.get("id") or k),
                    "parent_ids": list(v.get("parent_ids") or ()),
                    "reference_ids": list(v.get("reference_ids") or ()),
                    "commit": v.get("commit"),
                    "score": v.get("score"),
                    "tags": list(v.get("tags") or ()),
                    "changed_files": list(v.get("changed_files") or ()),
                    "visits": int(v.get("visits") or 0),
                    "reward_sum": float(v.get("reward_sum") or 0.0),
                }
                for k, v in self.nodes.items()
            },
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "McgsGraphSearch":
        """Restore a persisted `McgsGraphSearch` DAG across sessions."""
        if not isinstance(data, dict):
            raise ValueError("McgsGraphSearch.from_dict expects a JSON object")
        direction = str(data.get("direction") or "minimize")
        exploration_c = float(data.get("exploration_c", 1.414))
        obj = cls(direction=direction, exploration_c=exploration_c)
        obj.total_visits = max(0, int(data.get("total_visits") or 0))
        raw_nodes = data.get("nodes")
        if isinstance(raw_nodes, dict):
            for k, v in raw_nodes.items():
                if not isinstance(v, dict):
                    continue
                nid = str(v.get("id") or k)
                raw_score = v.get("score")
                score_f: Optional[float] = (
                    float(raw_score)
                    if (raw_score is not None and not isinstance(raw_score, bool) and math.isfinite(float(raw_score)))
                    else None
                )
                obj.nodes[nid] = {
                    "id": nid,
                    "parent_ids": [str(p) for p in (v.get("parent_ids") or ())],
                    "reference_ids": [str(r) for r in (v.get("reference_ids") or ())],
                    "commit": str(v["commit"]) if v.get("commit") else None,
                    "score": score_f,
                    "tags": sorted(set(str(t) for t in (v.get("tags") or ()))),
                    "changed_files": sorted(set(str(f) for f in (v.get("changed_files") or ()))),
                    "visits": max(0, int(v.get("visits") or 0)),
                    "reward_sum": float(v.get("reward_sum") or 0.0),
                }
        return obj


class ThinkAgainChallenger:
    """Counterfactual self-challenging intervention trigger (arXiv:2612.01040, 2026-12-01)."""

    def __init__(self, *, stall_window: int = 3, min_novelty_diversity: float = 0.25) -> None:
        self.stall_window = max(2, int(stall_window))
        self.min_novelty_diversity = float(min_novelty_diversity)

    def evaluate_intervention(
        self,
        recent_iterations: Sequence[Dict[str, Any]],
        *,
        best_score: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Trigger a structured counterfactual challenge ONLY on genuine stall streaks (`discard`/`crash`/`timeout`).

        Never false-triggers during continuous `keep` streaks in single-file repos (e.g. `train.py`).
        """
        tail = list(recent_iterations)[-self.stall_window :]
        if len(tail) < self.stall_window:
            return {"schema": SCHEMA_SELF_CHALLENGE, "trigger": False, "reason": "insufficient_history", "prompts": []}

        statuses = [str(it.get("status") or "").strip().lower() for it in tail]
        has_any_keep = any(st in _KEEP_STATUSES for st in statuses)
        stall_count = sum(1 for st in statuses if st in _STALL_STATUSES)
        genuine_stall = (stall_count >= self.stall_window) and (not has_any_keep)

        edited_sets = [set(str(f) for f in (it.get("files") or ())) for it in tail]
        all_files = set().union(*edited_sets) if edited_sets else set()
        low_diversity = bool(len(all_files) <= 1 and any(edited_sets))

        trigger = bool(genuine_stall)
        hypotheses = [
            str(it.get("title") or it.get("hypothesis") or "")
            for it in tail
            if it.get("title") or it.get("hypothesis")
        ]
        prompts: List[str] = []
        if trigger:
            prompts = [
                f"COUNTERFACTUAL CHALLENGE (last {len(tail)} iterations stalled around best={best_score}): "
                f"What implicit assumption shared by {hypotheses[:3]} could be wrong?",
                "DIAGNOSTIC PROBE FIRST: Before editing model code, inspect the worst-error slice / gradient / loss "
                "curve distribution to test whether the bottleneck is optimization, representation, or data.",
                "STRUCTURAL ESCAPE: Propose one hypothesis from a genuinely different mechanism family "
                "(e.g., objective/regularization, architecture topology, or schedule) rather than micro-tuning the same parameter.",
            ]
        return {
            "schema": SCHEMA_SELF_CHALLENGE,
            "trigger": trigger,
            "reason": ("stall_low_edit_diversity" if low_diversity else "stall_local_optima") if trigger else "progressing",
            "stalled_window": len(tail),
            "stall_count": stall_count,
            "prompts": prompts,
        }


__all__ = [
    "SCHEMA_MCGS_STATE",
    "SCHEMA_SELF_CHALLENGE",
    "McgsGraphSearch",
    "ThinkAgainChallenger",
]
