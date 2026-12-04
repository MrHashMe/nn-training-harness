#!/usr/bin/env python3
"""Tier 5 verification tests: FailureMemory, PostStallBrancher, MapElitesArchive, GpuSlotPool,
nnremote dry-run + secret scan + distinct cost fields, Gemini universal port, and all 7 isolated
opt-in `uv` SOTA ML recipe packs!

Stdlib only (Python 3.8+). Run directly: python tests/test_tier5_search_recipes.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402
from nnharness.search import (  # noqa: E402
    FailureMemory,
    GpuSlotPool,
    MapElitesArchive,
    PostStallBrancher,
    code_fingerprint,
)

KIT, PY = kitlib.KIT, kitlib.PY
SCRIPTS = KIT / ".claude" / "skills" / "nn-training" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import nnremote  # noqa: E402


def test_search_topologies(s: kitlib.Suite) -> None:
    print("== 1. FailureMemory, PostStallBrancher, MapElitesArchive & GpuSlotPool ==")
    with tempfile.TemporaryDirectory(prefix="nn-t5-mem-") as td:
        fm = FailureMemory(Path(td) / "failure-memory.jsonl")
        fm.record(condition="5min fixed budget pretrain", failed_change="add dropout 0.1 + EMA",
                  evidence="val_bpb regressed +0.024 across 3 seeds", tags=["pretrain", "regularization"])
        fm.record(condition="5min fixed budget pretrain", failed_change="swap Muon for AdamW on 2D matrices",
                  evidence="val_bpb regressed +0.041", tags=["optimizer"])
        hits = fm.query("pretrain dropout regularization", tags=["pretrain"])
        s.check(len(hits) >= 1 and "dropout" in hits[0]["failed_change"],
                "FailureMemory persists and ranks relevant negative results", "t5.search.failure_memory")

    # PostStallBrancher (bounded <=2 branches ONLY after declared stall)
    br = PostStallBrancher(stall_threshold=3, max_branches=2, branch_budget_runs=2, direction="minimize")
    s.check(not br.should_branch(2) and br.should_branch(3),
            "PostStallBrancher triggers only after declared stall threshold", "t5.search.branch_trigger")
    ids = br.open_branches("abc123", ["H1: NorMuon+CWD", "H2: WSD warmdown", "H3: ignored 3rd"])
    s.check(len(ids) == 2, f"PostStallBrancher caps branches at max_branches=2 ({ids})", "t5.search.branch_cap")
    br.record_branch_run("branch-1", 1.62)
    br.record_branch_run("branch-1", 1.63)
    br.record_branch_run("branch-2", 1.71)
    budget_enforced = False
    try:
        br.record_branch_run("branch-1", 1.60)
    except RuntimeError:
        budget_enforced = True
    win = br.select_winner(baseline_mean=1.70, margin=0.02)
    s.check(budget_enforced and win["decision"] == "keep_branch" and win["winner"] == "branch-1",
            f"PostStallBrancher enforces capped budget and selects verified winner ({win})", "t5.search.branch_select")

    # MapElitesArchive (multi-island + AST/code dedup + ring migration)
    me = MapElitesArchive(num_islands=3, direction="minimize", migration_interval=3)
    r1 = me.add(island=0, descriptor=(1, 1), score=1.50, code_hash=code_fingerprint("v1"), payload={"id": 1})
    r_dup = me.add(island=1, descriptor=(1, 1), score=1.20, code_hash=code_fingerprint("v1"), payload={"id": 1})
    r2 = me.add(island=1, descriptor=(1, 2), score=1.40, code_hash=code_fingerprint("v2"), payload={"id": 2})
    r3 = me.add(island=2, descriptor=(2, 1), score=1.30, code_hash=code_fingerprint("v3"), payload={"id": 3})
    s.check(r1["accepted"] and not r_dup["accepted"] and r_dup["reason"] == "duplicate_code_hash"
            and r3["migrated"] >= 1 and me.best_overall()["score"] == 1.30,
            f"MapElitesArchive deduplicates hashes, migrates elites across islands, tracks best ({me.summary()['cells_filled_per_island']})",
            "t5.search.map_elites")

    # GpuSlotPool (multi-GPU contention-free acquire/release)
    pool = GpuSlotPool([0, 1])
    g0 = pool.acquire(timeout=1.0)
    g1 = pool.acquire(timeout=1.0)
    g_none = pool.acquire(timeout=0.05)
    pool.release(g0)
    g_again = pool.acquire(timeout=1.0)
    s.check({g0, g1} == {0, 1} and g_none is None and g_again == g0,
            f"GpuSlotPool allocates disjoint GPUs and blocks cleanly when full", "t5.search.gpu_pool")


def test_nnremote_dryrun_and_gemini_port(s: kitlib.Suite) -> None:
    print("== 2. nnremote dry-run secret scan, cost fields & Gemini universal port ==")
    with kitlib.temp_project(prefix="nn-t5-rem-", extra_install=["--agents", "claude,gemini"]) as proj:
        s.check((proj / "GEMINI.md").is_file() and (proj / "AGENTS.md").is_file()
                and (proj / ".agents/skills/nn-training/SKILL.md").is_file(),
                "install.py --agents claude,gemini creates GEMINI.md, AGENTS.md & .agents/skills pointer",
                "t5.port.gemini")
        st_gem = kitlib.expctl(proj, "selftest")
        s.check(st_gem.returncode == 0 and kitlib.jout(st_gem)["ok"],
                "expctl selftest passes with --agents claude,gemini installed", "t5.port.gemini_selftest")

        # Configure paid remote target and verify distinct cost accounting fields
        cfg_p = proj / ".claude/nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg["remote"] = {"cap_usd": 5.0, "targets": {"gpu1": {"type": "ssh", "host": "h", "usd_per_hour": 1.0}}}
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        st = nnremote.settings(cfg)
        nnremote.reserve(proj, st, "r-cost", "gpu1", 1.0, 1.0)
        nnremote.settle_run(proj, "r-cost", 0.42)
        rows = nnremote.ledger(proj)
        s.check(rows[0].get("estimated_gpu_usd") == 1.0 and rows[1].get("actual_billed_usd") == 0.42
                and rows[0].get("included_subscription_usage") is False,
                "nnremote ledger separates estimated_gpu_usd, actual_billed_usd & included_subscription_usage",
                "t5.remote.cost_fields")

        # nnremote dry-run clean vs leaked secret token
        dr_ok = kitlib.sh([PY, str(proj / ".claude/skills/nn-training/scripts/nnremote.py"), "dry-run"], cwd=proj)
        do_ok = kitlib.jout(dr_ok)
        s.check(dr_ok.returncode == 0 and do_ok["ok"] and do_ok["file_count"] >= 1,
                f"nnremote dry-run lists bundled files cleanly ({do_ok['file_count']} files)", "t5.remote.dryrun_ok")

        # Plant synthetic fake AWS key in a tracked source file -> dry-run MUST flag secret warning!
        (proj / "leaky_cfg.py").write_text('TOKEN = "AKIA1234567890ABCDEF"\n', encoding="utf-8")
        dr_bad = kitlib.sh([PY, str(proj / ".claude/skills/nn-training/scripts/nnremote.py"), "dry-run"], cwd=proj)
        do_bad = kitlib.jout(dr_bad)
        s.check(dr_bad.returncode == 1 and not do_bad["ok"] and any("leaky_cfg.py" in f for f in do_bad["secret_warnings"]),
                "nnremote dry-run catches hardcoded credential pattern before remote upload", "t5.remote.dryrun_secret")


def test_seven_optin_sota_recipe_packs(s: kitlib.Suite) -> None:
    print("== 3. All 7 Opt-In Isolated `uv` SOTA ML Recipe Packs ==")
    packs = ("pretrain", "rlvr", "flora-floodgates", "autoresearch", "tabular-ts", "gepa", "autokernel")
    for pack in packs:
        pdir = KIT / "recipes" / pack
        ok_files = all((pdir / f).is_file() for f in ("pyproject.toml", "nn-training.task.json", "README.md"))
        task = json.loads((pdir / "nn-training.task.json").read_text(encoding="utf-8")) if ok_files else {}
        s.check(ok_files and task.get("schema") == "expctl.task/v2",
                f"recipes/{pack} has isolated pyproject.toml, task v2 schema & README", f"t5.recipe.{pack}.files")

    # Execute each pack's runnable pure-stdlib verification script!
    checks = [
        ("pretrain", [PY, str(KIT / "recipes/pretrain/check_preflight.py"), "--check"]),
        ("rlvr", [PY, str(KIT / "recipes/rlvr/check_tito_parity.py"), "--check"]),
        ("flora-floodgates", [PY, str(KIT / "recipes/flora-floodgates/flora_export_verify.py"), "--self-check"]),
        ("tabular-ts-ok", [PY, str(KIT / "recipes/tabular-ts/license_guard.py"), "--check"]),
        ("gepa", [PY, str(KIT / "recipes/gepa/gepa_handoff.py"), "--check"]),
        ("autokernel", [PY, str(KIT / "recipes/autokernel/bench_5stage.py"), "--self-check"]),
    ]
    for label, cmd in checks:
        r = subprocess.run(cmd, cwd=str(KIT), capture_output=True, text=True, timeout=30)
        out = json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else {}
        s.check(r.returncode == 0 and out.get("ok", True),
                f"recipe script {label} executes cleanly", f"t5.recipe.run.{label}")

    # Verify TabPFN-3.5 NC-weight commercial guard actively BLOCKS commercial use!
    r_nc = subprocess.run(
        [PY, str(KIT / "recipes/tabular-ts/license_guard.py"), "--models", "xgboost-3.4,tabpfn-3.5"],
        cwd=str(KIT), capture_output=True, text=True, timeout=30,
    )
    o_nc = json.loads(r_nc.stdout)
    s.check(r_nc.returncode == 1 and not o_nc["ok"] and len(o_nc["violations"]) == 1,
            "tabular-ts license_guard blocks commercial deployment of TabPFN-3.5 NC weights", "t5.recipe.tabpfn_nc_block")


def main() -> int:
    s = kitlib.Suite("tier5")
    test_search_topologies(s)
    test_nnremote_dryrun_and_gemini_port(s)
    test_seven_optin_sota_recipe_packs(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
