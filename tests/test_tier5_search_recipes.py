#!/usr/bin/env python3
"""Tier 5 verification tests: FailureMemory, PostStallBrancher, MapElitesArchive, GpuSlotPool,
nnremote dry-run + secret scan + distinct cost fields, Gemini universal port, and all 7 isolated
opt-in `uv` SOTA ML recipe packs!

Stdlib only (Python 3.8+). Run directly: python tests/test_tier5_search_recipes.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402
from nnharness.decide import compare_stats, decide_comparison  # noqa: E402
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
import nnloop  # noqa: E402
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
    s.check(r1["accepted"] and r2["accepted"] and not r_dup["accepted"] and r_dup["reason"] == "duplicate_code_hash"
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
            "GpuSlotPool allocates disjoint GPUs and blocks cleanly when full", "t5.search.gpu_pool")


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
        # Build the synthetic AWS-style key via concatenation so GitHub secret scanning does not false-positive.
        fake_key = "AKIA" + "1234567890" + "ABCDEF"
        (proj / "leaky_cfg.py").write_text(f'TOKEN = "{fake_key}"\n', encoding="utf-8")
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

    # Executable flagship smoke scripts: stdlib offline fallback + eval verification
    with tempfile.TemporaryDirectory(prefix="nn-t5-recipes-") as td:
        p_dir = Path(td) / "pretrain_stdlib"
        f_dir = Path(td) / "flora_stdlib"
        rp = subprocess.run(
            [PY, str(KIT / "recipes/pretrain/smoke_pretrain.py"), "--backend", "stdlib", "--steps", "15",
             "--output-dir", str(p_dir)],
            cwd=str(KIT), capture_output=True, text=True, timeout=60,
        )
        rpe = subprocess.run(
            [PY, str(KIT / "recipes/pretrain/check_preflight.py"), "--eval", str(p_dir)],
            cwd=str(KIT), capture_output=True, text=True, timeout=30,
        )
        op = json.loads(rp.stdout) if rp.returncode == 0 and rp.stdout.strip() else {}
        ope = json.loads(rpe.stdout) if rpe.returncode == 0 and rpe.stdout.strip() else {}
        s.check(rp.returncode == 0 and op.get("ok") and rpe.returncode == 0 and ope.get("ok"),
                "recipes/pretrain smoke_pretrain.py (--backend stdlib) + check_preflight --eval pass",
                "t5.recipe.pretrain_stdlib")

        rf = subprocess.run(
            [PY, str(KIT / "recipes/flora-floodgates/smoke_flora.py"), "--backend", "stdlib",
             "--output-dir", str(f_dir)],
            cwd=str(KIT), capture_output=True, text=True, timeout=60,
        )
        rfe = subprocess.run(
            [PY, str(KIT / "recipes/flora-floodgates/flora_export_verify.py"), "--run-dir", str(f_dir)],
            cwd=str(KIT), capture_output=True, text=True, timeout=30,
        )
        of = json.loads(rf.stdout) if rf.returncode == 0 and rf.stdout.strip() else {}
        ofe = json.loads(rfe.stdout) if rfe.returncode == 0 and rfe.stdout.strip() else {}
        s.check(rf.returncode == 0 and of.get("ok") and rfe.returncode == 0
                and ofe.get("max_abs_diff") == 0.0 and ofe.get("fidelity") == 1.0,
                "recipes/flora-floodgates smoke_flora.py (--backend stdlib) + fresh-process export parity pass",
                "t5.recipe.flora_stdlib")

        # Strict fidelity check: non-empty reference_tokens with empty exported_tokens MUST fail (no fail-open 1.0!)
        flora_scripts = str(KIT / "recipes/flora-floodgates")
        if flora_scripts not in sys.path:
            sys.path.insert(0, flora_scripts)
        from flora_export_verify import verify_flora_artifact
        bad_art = Path(td) / "bad_flora_artifact.json"
        bad_art.write_text(json.dumps({
            "reference_logits": [1.0, 2.0], "exported_logits": [1.0, 2.0],
            "reference_tokens": [10, 20, 30], "exported_tokens": [],
            "baseline_tps": 100.0, "looped_tps": 200.0,
        }), encoding="utf-8")
        fidelity_rejected = False
        try:
            verify_flora_artifact(bad_art)
        except ValueError:
            fidelity_rejected = True
        s.check(fidelity_rejected,
                "flora_export_verify refuses mismatched/empty exported_tokens instead of failing open to fidelity=1.0",
                "t5.recipe.flora_fidelity_strict")

        # When PyTorch is installed locally, exercise real PyTorch (CUDA or CPU) smoke runs!
        try:
            import torch  # noqa: F401
            has_torch = True
        except ImportError:
            has_torch = False
        if has_torch:
            pt_p = Path(td) / "pretrain_torch"
            pt_f = Path(td) / "flora_torch"
            trp = subprocess.run(
                [PY, str(KIT / "recipes/pretrain/smoke_pretrain.py"), "--backend", "torch",
                 "--steps", "12", "--seed", "42", "--output-dir", str(pt_p)],
                cwd=str(KIT), capture_output=True, text=True, timeout=120,
            )
            trpe = subprocess.run(
                [PY, str(KIT / "recipes/pretrain/check_preflight.py"), "--eval", str(pt_p)],
                cwd=str(KIT), capture_output=True, text=True, timeout=30,
            )
            top = json.loads(trp.stdout) if trp.returncode == 0 and trp.stdout.strip() else {}
            tope = json.loads(trpe.stdout) if trpe.returncode == 0 and trpe.stdout.strip() else {}
            s.check(trp.returncode == 0 and top.get("ok") and top.get("preflight_mutated") == "15/15"
                    and trpe.returncode == 0 and tope.get("ok"),
                    f"recipes/pretrain PyTorch smoke passes on {top.get('device')} (15/15 mutated, val_bpb={top.get('val_bpb')})",
                    "t5.recipe.pretrain_torch")

            trf = subprocess.run(
                [PY, str(KIT / "recipes/flora-floodgates/smoke_flora.py"), "--backend", "torch",
                 "--steps", "12", "--lora-steps", "10", "--decode-tokens", "16", "--seed", "42",
                 "--output-dir", str(pt_f)],
                cwd=str(KIT), capture_output=True, text=True, timeout=120,
            )
            tof = json.loads(trf.stdout) if trf.returncode == 0 and trf.stdout.strip() else {}
            tv = tof.get("verified") or {}
            s.check(trf.returncode == 0 and tof.get("ok") and tof.get("spec_exact_match") is True
                    and tv.get("max_abs_diff", 1.0) <= 1e-4 and tv.get("fidelity") == 1.0,
                    f"recipes/flora-floodgates PyTorch smoke passes on {tof.get('device')} (max_abs_diff={tv.get('max_abs_diff')}, fidelity={tv.get('fidelity')})",
                    "t5.recipe.flora_torch")


def test_nnloop_cli_topologies_and_gpus(s: kitlib.Suite) -> None:
    print("== 4. nnloop CLI --topology map-elites, --branch-on-stall, --gpus & nn CLI passthrough ==")
    train_src = (
        "import json, os, sys\n"
        "QUALITY = 1.0\n"
        "NOISE = {1: 0.0, 2: 0.02}\n"
        "seed = int(sys.argv[sys.argv.index('--seed') + 1])\n"
        "out = os.environ['EXP_RUN_DIR']\n"
        "with open(os.path.join(out, 'model.json'), 'w') as f:\n"
        "    json.dump({'value': QUALITY + NOISE.get(seed, 0.01), 'cuda_vis': os.environ.get('CUDA_VISIBLE_DEVICES')}, f)\n"
    )
    eval_src = (
        "import json, sys\n"
        "with open(sys.argv[1] + '/model.json') as f:\n"
        "    m = json.load(f)\n"
        "print(json.dumps({'score': m['value'], 'metric': 'val/score'}))\n"
    )

    with kitlib.temp_project(prefix="nn-t5-loop-") as proj:
        (proj / "train.py").write_text(train_src, encoding="utf-8")
        (proj / "evaluate.py").write_text(eval_src, encoding="utf-8")
        cfg_p = proj / ".claude/nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg.update({
            "min_free_disk_gb": 0,
            "metric": {"name": "val/score", "direction": "maximize", "select": "best"},
            "frozen_paths": ["evaluate.py"],
            "loop": {
                "task": "toy maximize quality",
                "train_command": ["{python}", "train.py", "--seed", "{seed}"],
                "eval_command": ["{python}", "evaluate.py", "{run_dir}"],
                "direction": "maximize",
                "seeds": [1, 2],
                "run_budget_s": 30,
                "editable_paths": ["train.py"],
                "confirm": False,
                "branch_stall_threshold": 2,
                "max_branches": 2,
                "branch_budget_runs": 1,
            },
        })
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        kitlib.sh(["git", "add", "-A"], cwd=proj)
        kitlib.sh(["git", "commit", "-q", "-m", "setup toy loop project"], cwd=proj)

        fake = KIT / "tests/fake_agent.py"
        if os.name == "nt":
            exe = proj.parent / "fake_agent_t5.cmd"
            exe.write_bytes(f'@"{PY}" "{fake}" %*\r\n'.encode())
        else:
            exe = proj.parent / "fake_agent_t5.sh"
            exe.write_text(f'#!/bin/sh\nexec "{PY}" "{fake}" "$@"\n', encoding="utf-8")
            exe.chmod(0o755)

        def _run_nn_loop(plan_steps, cli_args):
            plan_path = proj.parent / "t5_plan.json"
            plan_path.write_text(json.dumps(plan_steps), encoding="utf-8")
            for ext in (".n", ".log"):
                Path(str(plan_path) + ext).unlink(missing_ok=True)
            env = dict(os.environ, FAKE_PLAN=str(plan_path), FAKE_AGENT="",
                       PYTHONPATH=str(KIT / "src") + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""))
            return subprocess.run(
                [PY, "-m", "nnharness.cli", "loop", "--root", str(proj), *cli_args],
                cwd=str(proj), env=env, capture_output=True, text=True, timeout=180,
            )

        # 1. Opt-in --topology map-elites --gpus 0,1 via `nn loop start` CLI passthrough!
        me_plan = [
            {"do": [["sub", "train.py", "QUALITY = 1.0", "QUALITY = 1.6"]],
             "proposal": {"title": "raise to 1.6", "hypothesis": "higher score"}},
            {"do": [["sub", "train.py", "QUALITY = 1.6", "QUALITY = 1.35"]],
             "proposal": {"title": "distinct 1.35 variant", "hypothesis": "explore island 1"}},
        ]
        r_me = _run_nn_loop(
            me_plan,
            ["start", "--campaign", "me-camp", "--agent", "claude", "--agent-exe", str(exe),
             "--no-scout", "--topology", "map-elites", "--gpus", "0,1", "--max-runs", "6"],
        )
        st_me_r = subprocess.run(
            [PY, "-m", "nnharness.cli", "loop", "--root", str(proj), "status", "--campaign", "me-camp"],
            cwd=str(proj), env=dict(os.environ, PYTHONPATH=str(KIT / "src")), capture_output=True, text=True, timeout=30,
        )
        st_me = json.loads(st_me_r.stdout) if st_me_r.returncode == 0 and st_me_r.stdout.strip() else {}
        me_file = proj / "experiments/loop/me-camp/map_elites.json"
        seen_gpus = set()
        for mf in (proj / "runs").glob("*/manifest.json"):
            mdata = json.loads(mf.read_text(encoding="utf-8"))
            if (mdata.get("tags") or {}).get("loop") == "me-camp":
                for g in mdata.get("gpus") or []:
                    seen_gpus.add(str(g))
        s.check(
            r_me.returncode == 0
            and me_file.is_file()
            and st_me.get("topology") == "map-elites"
            and st_me.get("gpu_slots") == [0, 1]
            and (st_me.get("map_elites") or {}).get("insertions", 0) >= 2
            and seen_gpus == {"0", "1"},
            f"nn loop --topology map-elites --gpus 0,1 persists archive & dispatches disjoint GPUs ({seen_gpus}, ins={(st_me.get('map_elites') or {}).get('insertions')})",
            "t5.loop.map_elites_gpus",
        )

        # 1b. Resume MAP-Elites campaign and verify archive persistence + ledger hash chain across stop/resume!
        me_ins_before = (st_me.get("map_elites") or {}).get("insertions", 0)
        me_res_plan = [
            {"do": [["sub", "train.py", "QUALITY = 1.6", "QUALITY = 1.75"]],
             "proposal": {"title": "resumed island elite", "hypothesis": "higher score after resume"}},
        ]
        r_me_res = _run_nn_loop(
            me_res_plan,
            ["resume", "--campaign", "me-camp", "--agent", "claude", "--agent-exe", str(exe),
             "--no-scout", "--max-runs", "8"],
        )
        st_me2_r = subprocess.run(
            [PY, "-m", "nnharness.cli", "loop", "--root", str(proj), "status", "--campaign", "me-camp"],
            cwd=str(proj), env=dict(os.environ, PYTHONPATH=str(KIT / "src")), capture_output=True, text=True, timeout=30,
        )
        st_me2 = json.loads(st_me2_r.stdout) if st_me2_r.returncode == 0 and st_me2_r.stdout.strip() else {}
        _, me_chain_ok = nnloop.ledger_rows(proj / "experiments/loop/me-camp/ledger.jsonl")
        s.check(
            r_me_res.returncode == 0
            and me_chain_ok
            and st_me2.get("topology") == "map-elites"
            and (st_me2.get("map_elites") or {}).get("insertions", 0) > me_ins_before,
            f"nn loop resume preserves MAP-Elites archive & ledger chain ({me_ins_before} -> {(st_me2.get('map_elites') or {}).get('insertions')})",
            "t5.loop.map_elites_resume",
        )

        # 2. Opt-in --branch-on-stall triggers PostStallBrancher open -> bounded branches -> select!
        br_plan = [
            {"do": [["sub", "train.py", "QUALITY = 1.0", "QUALITY = 0.85"]],
             "proposal": {"title": "stall 1", "hypothesis": "regression 1"}},
            {"do": [["sub", "train.py", "QUALITY = 1.0", "QUALITY = 0.80"]],
             "proposal": {"title": "stall 2", "hypothesis": "regression 2"}},
            {"do": [["sub", "train.py", "QUALITY = 1.0", "QUALITY = 1.55"]],
             "proposal": {"title": "branch 1 winner", "hypothesis": "strong gain"}},
            {"do": [["sub", "train.py", "QUALITY = 1.0", "QUALITY = 0.90"]],
             "proposal": {"title": "branch 2 loser", "hypothesis": "weak variant"}},
        ]
        r_br = _run_nn_loop(
            br_plan,
            ["start", "--campaign", "br-camp", "--agent", "claude", "--agent-exe", str(exe),
             "--no-scout", "--branch-on-stall", "--max-runs", "8"],
        )
        led_rows, chain_ok = nnloop.ledger_rows(proj / "experiments/loop/br-camp/ledger.jsonl")
        row_types = [r.get("type") for r in led_rows]
        p3 = (proj / "experiments/loop/br-camp/iter-003/prompt-worker.md").read_text(encoding="utf-8") if (
            proj / "experiments/loop/br-camp/iter-003/prompt-worker.md").is_file() else ""
        p4 = (proj / "experiments/loop/br-camp/iter-004/prompt-worker.md").read_text(encoding="utf-8") if (
            proj / "experiments/loop/br-camp/iter-004/prompt-worker.md").is_file() else ""
        br_sel = next((r for r in led_rows if r.get("type") == "branch_select"), {})
        br_st = json.loads((proj / "experiments/loop/br-camp/state.json").read_text(encoding="utf-8"))
        br_ref = kitlib.sh(["git", "rev-parse", "refs/heads/nnloop/br-camp"], cwd=proj).stdout.strip()
        s.check(
            r_br.returncode == 0
            and chain_ok
            and "branch_open" in row_types
            and "branch_select" in row_types
            and "branch-1" in p3
            and "branch-2" in p4
            and br_sel.get("decision") == "keep_branch"
            and br_sel.get("winner") == "branch-1"
            and br_sel.get("applied") is True
            and br_sel.get("winner_commit") == br_st.get("kept_commit") == br_ref,
            f"nnloop --branch-on-stall opens bounded branches, injects prompts, selects & adopts winner ({br_sel})",
            "t5.loop.branch_on_stall",
        )

        # 2b. Branch isolation & resume mid-branching episode:
        # branch-1 (QUALITY=1.90) MUST NOT overwrite st['baseline'] before branch-2 (QUALITY=1.70) is tested!
        # Pause mid-episode via --max-runs 5, resume with --max-runs 10, verify both qualify vs 1.01 and branch-1 is applied!
        br_iso_plan = [
            {"do": [["sub", "train.py", "QUALITY = 1.0", "QUALITY = 0.85"]],
             "proposal": {"title": "stall a", "hypothesis": "reg a"}},
            {"do": [["sub", "train.py", "QUALITY = 1.0", "QUALITY = 0.80"]],
             "proposal": {"title": "stall b", "hypothesis": "reg b"}},
            {"do": [["sub", "train.py", "QUALITY = 1.0", "QUALITY = 1.90"]],
             "proposal": {"title": "branch 1 strong", "hypothesis": "h1"}},
            {"do": [["sub", "train.py", "QUALITY = 1.0", "QUALITY = 1.70"]],
             "proposal": {"title": "branch 2 also strong", "hypothesis": "h2"}},
        ]
        plan_iso = proj.parent / "t5_plan_iso.json"
        plan_iso.write_text(json.dumps(br_iso_plan), encoding="utf-8")
        for ext in (".n", ".log"):
            Path(str(plan_iso) + ext).unlink(missing_ok=True)
        env_iso = dict(os.environ, FAKE_PLAN=str(plan_iso), FAKE_AGENT="",
                       PYTHONPATH=str(KIT / "src") + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""))
        # Stop after iter 3 (baseline=2 + stall1=1 + stall2=1 + branch1=2 => 6 runs), BEFORE branch-2 runs!
        r_p1 = subprocess.run(
            [PY, "-m", "nnharness.cli", "loop", "--root", str(proj), "start",
             "--campaign", "br-resume", "--agent", "claude", "--agent-exe", str(exe),
             "--no-scout", "--branch-on-stall", "--max-runs", "6"],
            cwd=str(proj), env=env_iso, capture_output=True, text=True, timeout=180,
        )
        st_mid = json.loads((proj / "experiments/loop/br-resume/state.json").read_text(encoding="utf-8"))
        mid_active = bool((st_mid.get("brancher") or {}).get("active"))
        mid_kept_unchanged = st_mid["kept_commit"] == st_mid["base_commit"]
        # Resume campaign to finish branch-2 and execute branch_select!
        r_p2 = subprocess.run(
            [PY, "-m", "nnharness.cli", "loop", "--root", str(proj), "resume",
             "--campaign", "br-resume", "--agent", "claude", "--agent-exe", str(exe),
             "--no-scout", "--max-runs", "8"],
            cwd=str(proj), env=env_iso, capture_output=True, text=True, timeout=180,
        )
        iso_rows, iso_chain_ok = nnloop.ledger_rows(proj / "experiments/loop/br-resume/ledger.jsonl")
        iter_by_num = {r["iter"]: r for r in iso_rows if r.get("type") == "iteration"}
        iso_sel = next((r for r in iso_rows if r.get("type") == "branch_select"), {})
        st_end = json.loads((proj / "experiments/loop/br-resume/state.json").read_text(encoding="utf-8"))
        end_ref = kitlib.sh(["git", "rev-parse", "refs/heads/nnloop/br-resume"], cwd=proj).stdout.strip()
        s.check(
            r_p1.returncode == 0
            and r_p2.returncode == 0
            and iso_chain_ok
            and mid_active
            and mid_kept_unchanged
            and (iter_by_num.get(3) or {}).get("status") == "branch_candidate"
            and (iter_by_num.get(4) or {}).get("status") == "branch_candidate"
            and iso_sel.get("winner") == "branch-1"
            and iso_sel.get("applied") is True
            and st_end["kept_commit"] == iso_sel.get("winner_commit") == end_ref
            and abs(st_end["baseline"]["mean"] - 1.91) < 1e-6,
            f"branch-on-stall isolates competing branches across stop/resume and adopts verified winner (mid_active={mid_active}, sel={iso_sel})",
            "t5.loop.branch_isolation_and_resume",
        )

        # 2c. Parallel --gpus 0,1 sibling Stop cancellation (seed 1 hits external stop.json while seed 2 sleeps 25s)
        with kitlib.temp_project(prefix="nn-t5-gpustop-") as gproj:
            (gproj / "train.py").write_text(
                "import json, os, sys, time\n"
                "seed = int(sys.argv[sys.argv.index('--seed') + 1])\n"
                "out = os.environ['EXP_RUN_DIR']\n"
                "if seed == 1:\n"
                "    with open(os.path.join(out, 'stop.json'), 'w') as f: json.dump({'reason': 'ext'}, f)\n"
                "    sys.exit(0)\n"
                "time.sleep(25.0)\n"
                "with open(os.path.join(out, 'model.json'), 'w') as f: json.dump({'value': 1.0}, f)\n",
                encoding="utf-8",
            )
            (gproj / "evaluate.py").write_text(eval_src, encoding="utf-8")
            gcfg_p = gproj / ".claude/nn-training.json"
            gcfg = json.loads(gcfg_p.read_text(encoding="utf-8"))
            gcfg.update({
                "min_free_disk_gb": 0,
                "metric": {"name": "val/score", "direction": "maximize", "select": "best"},
                "frozen_paths": ["evaluate.py"],
                "loop": {
                    "task": "gpu cancel test",
                    "train_command": ["{python}", "train.py", "--seed", "{seed}"],
                    "eval_command": ["{python}", "evaluate.py", "{run_dir}"],
                    "direction": "maximize",
                    "seeds": [1, 2],
                    "run_budget_s": 40,
                    "editable_paths": ["train.py"],
                    "confirm": False,
                },
            })
            gcfg_p.write_text(json.dumps(gcfg, indent=2) + "\n", encoding="utf-8")
            kitlib.sh(["git", "add", "-A"], cwd=gproj)
            kitlib.sh(["git", "commit", "-q", "-m", "setup cancel"], cwd=gproj)
            r_cancel = subprocess.run(
                [PY, "-m", "nnharness.cli", "loop", "--root", str(gproj), "start",
                 "--campaign", "gcancel", "--agent", "claude", "--agent-exe", str(exe),
                 "--no-scout", "--gpus", "0,1", "--max-runs", "4"],
                cwd=str(gproj),
                env=dict(os.environ, FAKE_PLAN=str(plan_iso), FAKE_AGENT="", PYTHONPATH=str(KIT / "src")),
                capture_output=True, text=True, timeout=60,
            )
            gst = json.loads((gproj / "experiments/loop/gcancel/state.json").read_text(encoding="utf-8"))
            s2_dirs = [d for d in (gproj / "runs").glob("*-s2-*") if d.is_dir()]
            s2_exit = json.loads((s2_dirs[0] / "exit.json").read_text(encoding="utf-8")) if s2_dirs and (s2_dirs[0] / "exit.json").is_file() else {}
            s2_dur = float(s2_exit.get("duration_s", 99.0))
            s2_stopped = bool(s2_dirs and (s2_dirs[0] / "stop.json").is_file())
            s.check(
                r_cancel.returncode == 0
                and "stop requested" in str(gst.get("stop_reason") or "").lower()
                and (not s2_dirs or (s2_stopped and s2_dur < 10.0)),
                f"parallel --gpus 0,1 cancels uncooperative 25s sibling promptly on Stop (s2_dur={s2_dur:.2f}s, stopped={s2_stopped})",
                "t5.loop.parallel_stop_cancel",
            )

        # 3. Invalid --gpus refused cleanly; default linear keeps exact backwards compatibility
        r_bad_gpu = _run_nn_loop(
            [],
            ["start", "--campaign", "bad-gpu", "--agent", "claude", "--agent-exe", str(exe),
             "--no-scout", "--gpus", "notanint", "--max-runs", "2"],
        )
        r_comma_gpu = _run_nn_loop(
            [],
            ["start", "--campaign", "comma-gpu", "--agent", "claude", "--agent-exe", str(exe),
             "--no-scout", "--gpus", ",", "--max-runs", "2"],
        )
        r_lin = _run_nn_loop(
            [],
            ["start", "--campaign", "lin-camp", "--agent", "claude", "--agent-exe", str(exe),
             "--no-scout", "--max-runs", "2"],
        )
        st_lin_r = subprocess.run(
            [PY, "-m", "nnharness.cli", "loop", "--root", str(proj), "status", "--campaign", "lin-camp"],
            cwd=str(proj), env=dict(os.environ, PYTHONPATH=str(KIT / "src")), capture_output=True, text=True, timeout=30,
        )
        st_lin = json.loads(st_lin_r.stdout) if st_lin_r.returncode == 0 and st_lin_r.stdout.strip() else {}
        s.check(
            r_bad_gpu.returncode == 2
            and r_comma_gpu.returncode == 2
            and r_lin.returncode == 0
            and st_lin.get("topology") == "linear"
            and not (proj / "experiments/loop/lin-camp/map_elites.json").exists()
            and "brancher" not in st_lin,
            "nnloop refuses malformed --gpus (incl. ',') and keeps default linear topology 100% backwards-compatible",
            "t5.loop.linear_default_and_validation",
        )


def test_compare_decide_numerical_parity(s: kitlib.Suite) -> None:
    print("== 5. expctl compare / nnharness.decide Exact Numerical Parity ==")

    def _sig(x):
        return float(f"{x:.6g}") if isinstance(x, (int, float)) else x

    with tempfile.TemporaryDirectory(prefix="nn-t5-parity-") as td:
        root = Path(td)
        (root / ".claude").mkdir(parents=True)

        def _set_dir(direction: str) -> None:
            (root / ".claude/nn-training.json").write_text(
                json.dumps({"metric": {"name": "val/acc", "direction": direction}, "runs_dir": "runs"}),
                encoding="utf-8",
            )

        def _mk_run(rid: str, val: float, seed, group: str) -> None:
            d = root / "runs" / rid
            d.mkdir(parents=True)
            (d / "manifest.json").write_text(json.dumps({
                "run_id": rid, "name": rid, "seed": seed, "frozen_hash": "abc123",
                "tags": {"grp": group}, "created_ts": 1.0,
            }), encoding="utf-8")
            (d / "result.json").write_text(json.dumps({
                "state": "completed", "duration_s": 60,
                "best": {"metric": "val/acc", "value": val, "step": 100},
            }), encoding="utf-8")

        base = [0.800, 0.810, 0.790, 0.802, 0.806]
        wide = [v + 0.03 + 0.001 * (i - 2) for i, v in enumerate(base)]
        other = [v + 0.02 + 0.004 * ((-1) ** i) for i, v in enumerate(base)]
        shift7_a = base + [0.795, 0.812]
        shift7_b = [v + 0.03 for v in shift7_a]
        tie_a = base[:4]
        tie_b = [v + (0.01 if i in (1, 2) else 0.0) for i, v in enumerate(tie_a)]

        for i, v in enumerate(base):
            _mk_run(f"a{i}", v, i, "base")
            _mk_run(f"b{i}", wide[i], i, "wide")
            _mk_run(f"d{i}", other[i], 100 + i, "other")
        for i, v in enumerate(shift7_a):
            _mk_run(f"s7a{i}", v, i, "shift7_a")
            _mk_run(f"s7b{i}", shift7_b[i], i, "shift7_b")
        for i, v in enumerate(tie_a):
            _mk_run(f"ta{i}", v, i, "tie_a")
            _mk_run(f"tb{i}", tie_b[i], i, "tie_b")

        cases = [
            ("paired_max", "maximize", "grp=base", "grp=wide", [], base, wide, True, 1, None),
            ("paired_min", "minimize", "grp=wide", "grp=base", [], wide, base, True, 1, None),
            ("welch_unpaired", "maximize", "grp=base", "grp=wide", ["--unpaired"], base, wide, False, 1, None),
            ("welch_diff_seeds_tried", "maximize", "grp=base", "grp=other", ["--tried", "4"], base, other, False, 4, None),
            ("welch_effect", "maximize", "grp=base", "grp=other", ["--effect", "0.01"], base, other, False, 1, 0.01),
            ("single_vs_group", "maximize", "grp=base", "d0", [], base, [other[0]], False, 1, None),
            ("identical_shift7", "maximize", "grp=shift7_a", "grp=shift7_b", [], shift7_a, shift7_b, True, 1, None),
            ("tied_exact_perm", "maximize", "grp=tie_a", "grp=tie_b", [], tie_a, tie_b, True, 1, None),
        ]

        mismatches = []
        for label, direction, ga, gb, extra, xa, xb, paired, tried, eff in cases:
            _set_dir(direction)
            cr = subprocess.run(
                [PY, str(SCRIPTS / "expctl.py"), "--root", str(root), "compare", "--a", ga, "--b", gb, *extra],
                cwd=str(KIT), capture_output=True, text=True, timeout=30,
            )
            co = json.loads(cr.stdout)
            ct = co["test"]
            dec = decide_comparison(xa, xb, direction=direction, alpha=0.05, tried=tried, paired=paired, effect=eff)
            checks = [
                ("better", co["better"] == dec["better"]),
                ("df", ct["df"] == dec["df"]),
                ("diff", abs(ct["diff"] - _sig(dec["diff"])) <= 1e-6),
                ("se", abs(ct["se"] - _sig(dec["se"])) <= 1e-6),
                ("p", ct["p"] == dec["p"]),
                ("interval0", abs(ct["interval"][0] - _sig(dec["interval"][0])) <= 1e-6),
                ("interval1", abs(ct["interval"][1] - _sig(dec["interval"][1])) <= 1e-6),
                ("exact_p", ct["exact_p"] == dec["exact_p"]),
                ("exact_p_floor", (ct["exact_p_floor"] is None and dec["exact_p_floor"] is None)
                 or abs(ct["exact_p_floor"] - dec["exact_p_floor"]) <= 1e-6),
                ("seeds_needed", ct["seeds_needed"] == dec["seeds_needed"]),
            ]
            bad = [k for k, ok in checks if not ok]
            if bad:
                mismatches.append((label, bad, ct, dec))
        s.check(
            len(mismatches) == 0,
            f"expctl compare and nnharness.decide match identically across all {len(cases)} paired/Welch/edge cases"
            + (f" (mismatches: {mismatches[:2]})" if mismatches else ""),
            "t5.parity.compare_decide",
        )

        # Edge validation on compare_stats & decide_comparison (large na overflow, degenerate n=1, NaN/Inf)
        big_st = compare_stats([1.0] * 1100, [2.0] * 1100, paired=True)
        bad_n1 = False
        try:
            compare_stats([1.0], [2.0], paired=False)
        except ValueError:
            bad_n1 = True
        bad_nan = False
        try:
            decide_comparison([1.0, float("nan"), 1.2], [2.0, 2.1, 2.2])
        except ValueError:
            bad_nan = True
        s.check(
            big_st["p"] == 1e-15 and big_st["better"] == "b" and bad_n1 and bad_nan,
            "compare_stats handles na=1100 without OverflowError and validates degenerate/NaN inputs cleanly",
            "t5.decide.edge_validation",
        )


def main() -> int:
    s = kitlib.Suite("tier5")
    test_search_topologies(s)
    test_nnremote_dryrun_and_gemini_port(s)
    test_seven_optin_sota_recipe_packs(s)
    test_nnloop_cli_topologies_and_gpus(s)
    test_compare_decide_numerical_parity(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
