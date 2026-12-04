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
SRC = KIT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
from nnharness.search import SafeHalvingScheduler  # noqa: E402

DEFAULT_FIXTURE = KIT / "benchmarks" / "fixtures" / "computewise_pkg_halving.json"


def _run_safe_halving_policy(
    fixture: Dict[str, Any],
    *,
    keep_top_k: int,
    keep_fraction: float,
    policy_name: str,
) -> Dict[str, Any]:
    rungs = [int(r) for r in fixture["rungs"]]
    endpoint = int(fixture["endpoint_step"])
    direction = str(fixture.get("direction", "minimize")).strip().lower()
    minimize = direction == "minimize"
    trajs: Dict[str, Dict[int, float]] = {
        name: {int(k): float(v) for k, v in pts.items()}
        for name, pts in fixture["trajectories"].items()
    }
    names = sorted(trajs.keys())
    oracle_order = sorted(names, key=lambda n: (trajs[n][endpoint] if minimize else -trajs[n][endpoint], n))
    oracle_winner = oracle_order[0]
    oracle_val = trajs[oracle_winner][endpoint]

    sched = SafeHalvingScheduler(
        rungs=rungs,
        keep_top_k=keep_top_k,
        keep_fraction=keep_fraction,
        direction=direction,
    )
    active = list(names)
    prev_step = 0
    rung_decisions: List[Dict[str, Any]] = []
    pruned_rows: List[Dict[str, Any]] = []

    for step in rungs:
        seg_cost = float(step - prev_step)
        for cand in active:
            sched.register(cand, step, trajs[cand][step], cost_s=seg_cost)
        dec = sched.decide_rung(step)
        rung_decisions.append(dec)
        for dropped in dec["pruned"]:
            pruned_rows.append({
                "name": dropped,
                "pruned_at": step,
                "rung_val": trajs[dropped][step],
                "true_endpoint": trajs[dropped][endpoint],
            })
        active = list(dec["promoted"])
        prev_step = step

    chosen = active[0]
    chosen_val = trajs[chosen][endpoint]
    regret = round((chosen_val - oracle_val) if minimize else (oracle_val - chosen_val), 5)
    late_winner_discarded = oracle_winner not in active
    savings = sched.savings_summary(full_rung_cost_s=float(endpoint))
    return {
        "policy": policy_name,
        "keep_top_k": keep_top_k,
        "keep_fraction": keep_fraction,
        "chosen": chosen,
        "chosen_endpoint_val": chosen_val,
        "oracle_winner": oracle_winner,
        "oracle_endpoint_val": oracle_val,
        "regret": regret,
        "late_winner_discarded": late_winner_discarded,
        "total_steps": int(round(savings["actual_cost_s"])),
        "step_savings_pct": round(float(savings["savings_pct"]), 1),
        "pruned": pruned_rows,
        "shadow_exposed_misses": [],
        "rung_decisions": rung_decisions,
        "savings": savings,
    }


def verify_safe_halving(fixture: Dict[str, Any]) -> Dict[str, Any]:
    """Verify SafeHalvingScheduler(keep_top_k=2) vs unsafe keep_top_k=1 on the fixture."""
    unsafe_top1 = _run_safe_halving_policy(
        fixture,
        keep_top_k=1,
        keep_fraction=0.25,
        policy_name="SafeHalvingScheduler(keep_top_k=1, unsafe)",
    )
    safe_top2 = _run_safe_halving_policy(
        fixture,
        keep_top_k=2,
        keep_fraction=0.5,
        policy_name="SafeHalvingScheduler(keep_top_k=2)",
    )
    first_rung_pruned = (safe_top2["rung_decisions"][0]["pruned"] if safe_top2["rung_decisions"] else [])
    verified = (
        unsafe_top1["late_winner_discarded"] is True
        and unsafe_top1["regret"] > 0.0
        and safe_top2["late_winner_discarded"] is False
        and safe_top2["chosen"] == safe_top2["oracle_winner"]
        and safe_top2["regret"] == 0.0
        and len(first_rung_pruned) >= 2
        and float(safe_top2["savings"]["saved_cost_s"]) > 0.0
    )
    return {
        "verified": verified,
        "unsafe_top1": unsafe_top1,
        "safe_top2": safe_top2,
        "regret_avoided": round(unsafe_top1["regret"] - safe_top2["regret"], 5),
        "bottom_pruned_at_first_rung": list(first_rung_pruned),
    }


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

    safe_ver = verify_safe_halving(fixture)
    policies = [
        eval_policy("full_budget (default)", [len(names), len(names)]),
        eval_policy("halving_top1_at_625 (aggressive)", [1, 1]),
        eval_policy("halving_top2_at_625_top1_at_1500", [2, 1]),
        eval_policy("halving_top1_with_shadow_audit", [1, 1], shadow_finish_idx=0),
        {k: v for k, v in safe_ver["safe_top2"].items() if k not in ("rung_decisions", "savings", "keep_top_k", "keep_fraction")},
    ]
    step_leaders = {str(step): rank_at(names, step)[0] for step in rungs}
    return {
        "fixture": fixture["name"],
        "oracle_winner": oracle_winner,
        "oracle_endpoint_val": oracle_val,
        "step_leaders": step_leaders,
        "policies": policies,
        "safe_halving_verification": safe_ver,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Offline CPU replay on ComputeWise pkg-halving fixture.")
    ap.add_argument("--fixture", default=str(DEFAULT_FIXTURE))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--verify-safe-halving", action="store_true",
                    help="Fail non-zero if SafeHalvingScheduler(keep_top_k=2) verification does not pass.")
    a = ap.parse_args(argv)
    fx = json.loads(Path(a.fixture).read_text(encoding="utf-8"))
    out = replay_fixture(fx)
    sv = out["safe_halving_verification"]
    if a.json:
        print(json.dumps(out, indent=2))
        return 0 if (not a.verify_safe_halving or sv["verified"]) else 1
    print(f"Fixture: {out['fixture']} | Oracle winner: {out['oracle_winner']} ({out['oracle_endpoint_val']:.5f})")
    print(f"Step leaders: {out['step_leaders']}")
    print(f"{'Policy':<36s} {'Chosen':<16s} {'Final':>9s} {'Regret':>9s} {'LateMiss':>9s} {'Savings':>8s}")
    print("-" * 92)
    for p in out["policies"]:
        print(f"{p['policy']:<36s} {p['chosen']:<16s} {p['chosen_endpoint_val']:9.5f} "
              f"{p['regret']:9.5f} {str(p['late_winner_discarded']):>9s} {p['step_savings_pct']:7.1f}%")
    u1, s2 = sv["unsafe_top1"], sv["safe_top2"]
    print("-" * 92)
    print(
        f"SafeHalvingScheduler verification: {'PASS' if sv['verified'] else 'FAIL'} | "
        f"keep_top_k=1 -> {u1['chosen']} (regret=+{u1['regret']:.5f}, late_miss={u1['late_winner_discarded']}) vs "
        f"keep_top_k=2 -> {s2['chosen']} (regret={s2['regret']:.5f}, saved={s2['savings']['savings_pct']:.1f}%, "
        f"pruned_early={sv['bottom_pruned_at_first_rung']})"
    )
    return 0 if (not a.verify_safe_halving or sv["verified"]) else 1


if __name__ == "__main__":
    sys.exit(main())
