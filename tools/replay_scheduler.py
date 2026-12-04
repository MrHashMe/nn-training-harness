#!/usr/bin/env python3
"""Offline CPU scheduler replay on pinned ComputeWise `pkg-halving` trajectories (Codex Rank 7).

Evaluates scheduling / early-stopping policies WITHOUT spending GPU hours, measuring:
- Selected winner & final validation loss regret vs oracle endpoint winner
- Late winners discarded prematurely
- Total training steps consumed & step savings vs full-budget search
- Shadow-audit exposure (finishing a deterministic sample of pruned candidates)

Usage:
    python tools/replay_scheduler.py
    python tools/replay_scheduler.py --json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

KIT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURE = KIT / "benchmarks" / "fixtures" / "computewise_pkg_halving.json"


def replay_fixture(fixture: Dict[str, Any]) -> Dict[str, Any]:
    rungs = [int(r) for r in fixture["rungs"]]
    endpoint = int(fixture["endpoint_step"])
    minimize = fixture.get("direction", "minimize") == "minimize"
    trajs: Dict[str, Dict[int, float]] = {
        name: {int(k): float(v) for k, v in pts.items()}
        for name, pts in fixture["trajectories"].items()
    }
    names = sorted(trajs.keys())

    def rank_at(cands: List[str], step: int) -> List[str]:
        return sorted(cands, key=lambda n: (trajs[n][step] if minimize else -trajs[n][step], n))

    oracle_order = rank_at(names, endpoint)
    oracle_winner = oracle_order[0]
    oracle_val = trajs[oracle_winner][endpoint]
    full_steps = len(names) * endpoint

    def eval_policy(policy_name: str, keep_schedule: List[int], shadow_finish_idx: int = -1) -> Dict[str, Any]:
        active = list(names)
        spent = {n: 0 for n in names}
        pruned: List[Dict[str, Any]] = []
        for idx, step in enumerate(rungs):
            for n in active:
                spent[n] = max(spent[n], step)
            ordered = rank_at(active, step)
            if idx < len(keep_schedule):
                k = keep_schedule[idx]
                dropped = ordered[k:]
                for d in dropped:
                    pruned.append({"name": d, "pruned_at": step, "rung_val": trajs[d][step],
                                   "true_endpoint": trajs[d][endpoint]})
                active = ordered[:k]
        # Shadow audit: optionally finish one pruned candidate to endpoint to expose late-winner misses
        shadow_exposed = []
        if shadow_finish_idx >= 0 and pruned:
            picked = pruned[shadow_finish_idx % len(pruned)]
            spent[picked["name"]] = endpoint
            if (picked["true_endpoint"] < trajs[active[0]][endpoint]) if minimize else (picked["true_endpoint"] > trajs[active[0]][endpoint]):
                shadow_exposed.append(picked["name"])

        chosen = rank_at(active, endpoint)[0]
        chosen_val = trajs[chosen][endpoint]
        regret = round((chosen_val - oracle_val) if minimize else (oracle_val - chosen_val), 5)
        late_winner_discarded = oracle_winner not in active
        total_steps = sum(spent.values())
        return {
            "policy": policy_name,
            "chosen": chosen,
            "chosen_endpoint_val": chosen_val,
            "oracle_winner": oracle_winner,
            "oracle_endpoint_val": oracle_val,
            "regret": regret,
            "late_winner_discarded": late_winner_discarded,
            "total_steps": total_steps,
            "step_savings_pct": round(100.0 * (1.0 - total_steps / float(full_steps)), 1),
            "pruned": pruned,
            "shadow_exposed_misses": shadow_exposed,
        }

    policies = [
        eval_policy("full_budget (default)", [len(names), len(names)]),
        eval_policy("halving_top1_at_625 (aggressive)", [1, 1]),
        eval_policy("halving_top2_at_625_top1_at_1500", [2, 1]),
        eval_policy("halving_top1_with_shadow_audit", [1, 1], shadow_finish_idx=0),
    ]
    step_leaders = {str(step): rank_at(names, step)[0] for step in rungs}
    return {
        "fixture": fixture["name"],
        "oracle_winner": oracle_winner,
        "oracle_endpoint_val": oracle_val,
        "step_leaders": step_leaders,
        "policies": policies,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Offline CPU replay on ComputeWise pkg-halving fixture.")
    ap.add_argument("--fixture", default=str(DEFAULT_FIXTURE))
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    fx = json.loads(Path(a.fixture).read_text(encoding="utf-8"))
    out = replay_fixture(fx)
    if a.json:
        print(json.dumps(out, indent=2))
        return 0
    print(f"Fixture: {out['fixture']} | Oracle winner: {out['oracle_winner']} ({out['oracle_endpoint_val']:.5f})")
    print(f"Step leaders: {out['step_leaders']}")
    print(f"{'Policy':<36s} {'Chosen':<16s} {'Final':>9s} {'Regret':>9s} {'LateMiss':>9s} {'Savings':>8s}")
    print("-" * 92)
    for p in out["policies"]:
        print(f"{p['policy']:<36s} {p['chosen']:<16s} {p['chosen_endpoint_val']:9.5f} "
              f"{p['regret']:9.5f} {str(p['late_winner_discarded']):>9s} {p['step_savings_pct']:7.1f}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())
