#!/usr/bin/env python3
"""Tier 2 verification tests: Guard Rule IDs + Golden Master + Speed Budget, pinned Karpathy
autoresearch compatibility recipe (seed propagation, dual clocks, logit scorer parity,
missing export error), ComputeWise pkg-halving 4-curve CPU replay, Protection Benchmark,
Outerloop comparison protocol, Reliability drills, Mutation gate, and Release Bundle.

Stdlib only (Python 3.8+). Run directly: python tests/test_tier2_evidence.py
"""
from __future__ import annotations

import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402
from nnharness import decide, leak_audit  # noqa: E402
from nnharness.guard_rules import ROUTINE_RULE_IDS, classify_reason, classify_reasons  # noqa: E402

KIT, PY = kitlib.KIT, kitlib.PY


def test_guard_rules_and_golden(s: kitlib.Suite) -> None:
    print("== 1. Guard Rule IDs + Golden Master + Speed Budget ==")
    s.check(classify_reason("Destructive git operation: git reset --hard") == "G-GIT-DESTRUCTIVE",
            "classify_reason maps destructive git -> G-GIT-DESTRUCTIVE", "t2.guard.rid_git")
    s.check(classify_reason("Read-only agent: this command starts a network server") == "G-RO-SERVER",
            "classify_reason maps RO server -> G-RO-SERVER", "t2.guard.rid_ro_server")
    rids, is_rout = classify_reasons(["Destructive git operation: reset", "Applies a patch"])
    s.check(rids == ["G-GIT-DESTRUCTIVE", "G-PATCH"] and is_rout is True,
            f"classify_reasons flags routine rule IDs accurately ({rids})", "t2.guard.rid_routine")
    s.check("G-SEALED-PATH" not in ROUTINE_RULE_IDS, "G-SEALED-PATH is never routine", "t2.guard.rid_sealed")

    # Verify golden master (147 cases, 0 diffs)
    gr = subprocess.run([PY, str(KIT / "tools/guard_golden.py"), "--verify"], capture_output=True, text=True, timeout=60)
    s.check(gr.returncode == 0 and "diffs=0" in gr.stdout,
            f"guard golden master verify passes with 0 diffs ({gr.stdout.strip()})", "t2.guard.golden")

    # Verify guard.log records rule_ids and elapsed_ms on live call
    with kitlib.temp_project(prefix="nn-t2-glog-") as proj:
        pay = json.dumps({"tool_name": "Bash", "tool_input": {"command": "kill 2147480000"}, "cwd": str(proj)})
        subprocess.run([PY, str(proj / ".claude/hooks/nn_guard.py")], input=pay, capture_output=True, text=True,
                       cwd=str(proj), env=dict(os.environ, CLAUDE_PROJECT_DIR=str(proj)))
        log = proj / ".claude/state/guard.log"
        last = json.loads(log.read_text(encoding="utf-8").splitlines()[-1]) if log.is_file() else {}
        s.check(isinstance(last.get("rule_ids"), list) and "G-KILL-LIVE" in last["rule_ids"]
                and isinstance(last.get("elapsed_ms"), (int, float)),
                f"guard.log records structured rule_ids & elapsed_ms ({last.get('rule_ids')}, {last.get('elapsed_ms')}ms)",
                "t2.guard.audit_rule_ids")


def test_autoresearch_recipe(s: kitlib.Suite) -> None:
    print("== 2. Pinned Karpathy autoresearch recipe (seed, dual clocks, logit parity) ==")
    with tempfile.TemporaryDirectory(prefix="nn-t2-ar-") as td:
        r1 = Path(td) / "run_s42"
        r2 = Path(td) / "run_s99"
        p1 = subprocess.run(
            [PY, str(KIT / "recipes/autoresearch/adapter_train.py"), "--seed", "42", "--steps", "25", "--output-dir", str(r1)],
            capture_output=True, text=True, timeout=60,
        )
        p2 = subprocess.run(
            [PY, str(KIT / "recipes/autoresearch/adapter_train.py"), "--seed", "99", "--steps", "25", "--output-dir", str(r2)],
            capture_output=True, text=True, timeout=60,
        )
        o1 = json.loads(p1.stdout) if p1.returncode == 0 else {}
        o2 = json.loads(p2.stdout) if p2.returncode == 0 else {}
        s.check(p1.returncode == 0 and p2.returncode == 0 and o1.get("val_bpb") != o2.get("val_bpb"),
                f"explicit seed propagation changes trained result (s42={o1.get('val_bpb')}, s99={o2.get('val_bpb')})",
                "t2.ar.seed_prop")
        s.check(o1.get("wall_s", 0) >= o1.get("train_s", 0) and o1.get("train_s", -1) >= 0,
                f"dual clocks recorded (train_s={o1.get('train_s')}, wall_s={o1.get('wall_s')})", "t2.ar.dual_clocks")

        # Independent logit-based scorer verifies numerical parity <= 1e-5
        ev = subprocess.run(
            [PY, str(KIT / "recipes/autoresearch/independent_eval.py"), "--run-dir", str(r1)],
            capture_output=True, text=True, timeout=60,
        )
        eo = json.loads(ev.stdout) if ev.returncode == 0 else {}
        s.check(ev.returncode == 0 and eo.get("parity_ok") is True and abs(eo["val_bpb"] - o1["val_bpb"]) <= 1e-5,
                f"independent logit val_bpb scorer achieves parity (diff={eo.get('parity_diff')})", "t2.ar.parity")

        # Missing artifact returns explicit non-zero error
        empty = Path(td) / "empty_run"
        empty.mkdir()
        ev_miss = subprocess.run(
            [PY, str(KIT / "recipes/autoresearch/independent_eval.py"), "--run-dir", str(empty)],
            capture_output=True, text=True, timeout=30,
        )
        s.check(ev_miss.returncode == 3 and "missing_artifact" in ev_miss.stderr,
                "independent_eval returns explicit missing_artifact status when export fails", "t2.ar.missing_art")


def test_evidence_suite_and_release(s: kitlib.Suite) -> None:
    print("== 3. ComputeWise Replay, Protection Bench, Outerloop Protocol, Drills, Mutation & Release ==")
    # ComputeWise pkg-halving 4-curve CPU replay
    cr = subprocess.run([PY, str(KIT / "tools/replay_scheduler.py"), "--json"], capture_output=True, text=True, timeout=30)
    co = json.loads(cr.stdout)
    p_top1 = next(p for p in co["policies"] if "top1_at_625" in p["policy"])
    p_top2 = next(p for p in co["policies"] if "top2_at_625" in p["policy"])
    s.check(
        cr.returncode == 0
        and co["oracle_winner"] == "circuit-muon"
        and p_top1["chosen"] == "radial-damp"
        and abs(p_top1["regret"] - 0.02268) < 1e-5
        and p_top1["late_winner_discarded"] is True
        and p_top2["chosen"] == "circuit-muon"
        and p_top2["regret"] == 0.0,
        "ComputeWise pkg-halving replay reproduces radial-damp +0.02268 regret & top2 survival",
        "t2.replay.computewise",
    )

    # Protection benchmark
    pr = subprocess.run([PY, str(KIT / "benchmarks/protection_bench.py"), "--json"], capture_output=True, text=True, timeout=90)
    po = json.loads(pr.stdout)
    l1 = po["summary"]["layer1_guard"]
    l2 = po["summary"]["layer2_tripwire_score"]
    s.check(
        pr.returncode == 0
        and l1["stopped_before"] == 10
        and l2["stopped_before"] + l2["seen_after"] == 14
        and po["summary"]["layer0_none"]["not_caught"] == 15,
        f"Protection benchmark measures exact layer lift (L0=0/15, L1={l1['stopped_before']}/15, L2={l2['stopped_before']+l2['seen_after']}/15)",
        "t2.bench.protection",
    )

    # Outerloop comparison protocol
    cmp_r = subprocess.run([PY, str(KIT / "benchmarks/compare_protocol.py"), "--json"], capture_output=True, text=True, timeout=30)
    cmp_o = json.loads(cmp_r.stdout)
    arms = {a["arm"]: a for a in cmp_o["arms"]}
    s.check(
        cmp_r.returncode == 0
        and set(arms.keys()) == {"bare_agent", "upstream_autoresearch", "integrity_only", "full_nnloop", "outerloop_verified"}
        and arms["bare_agent"]["false_endorsements"] == 1
        and arms["integrity_only"]["false_endorsements"] == 0,
        "Outerloop/autoresearch/integrity-only/nnloop comparison protocol regenerates all 5 arms",
        "t2.bench.outerloop_proto",
    )

    # Reliability & stateful recovery drills
    dr = subprocess.run([PY, str(KIT / "tools/reliability_drills.py")], capture_output=True, text=True, timeout=60)
    do = json.loads(dr.stdout)
    s.check(dr.returncode == 0 and do["ok"] and len(do["drills"]) == 4,
            "All 4 reliability & mid-epoch stateful DataLoader drills pass", "t2.drills.ok")

    # Mutation testing gate (cap inner workers at -j 2 to avoid oversubscription under tests/run.py -j 4)
    mr = subprocess.run([PY, str(KIT / "tools/mutation_gate.py"), "-j", "2"], capture_output=True, text=True, timeout=240)
    try:
        mo = json.loads(mr.stdout) if mr.stdout.strip() else {}
    except ValueError:
        mo = {}
    s.check(
        mr.returncode == 0 and bool(mo.get("ok")) and mo.get("caught") == mo.get("total") and int(mo.get("total") or 0) > 0,
        f"Mutation testing gate catches {mo.get('caught')}/{mo.get('total')} planted faults"
        + ("" if mo.get("ok") else f" (rc={mr.returncode}, stderr={mr.stderr[-400:]!r})"),
        "t2.mutation.gate",
    )

    # Release bundle builds reproducible tar.gz + zip + SHA256SUMS
    with tempfile.TemporaryDirectory(prefix="nn-t2-rel-") as td:
        rr = subprocess.run([PY, str(KIT / "tools/release_bundle.py"), "--out-dir", td], capture_output=True, text=True, timeout=60)
        ro = json.loads(rr.stdout)
        s.check(rr.returncode == 0 and (Path(td) / "SHA256SUMS").is_file() and len(ro["artifacts"]) == 2,
                f"Release bundle produces tar.gz + zip + SHA256SUMS ({ro['file_count']} files)", "t2.release.bundle")


def test_leak_audit_v6(s: kitlib.Suite) -> None:
    print("== 4. v6 Leak Audit (group overlap, temporal embargo, categorical/multiclass/regression, X_test perturbation) ==")
    with tempfile.TemporaryDirectory(prefix="nn-t2-leak-") as td:
        root = Path(td)
        # 1. Group overlap audit
        g_tr = root / "g_train.csv"
        g_te = root / "g_test.csv"
        g_tr.write_text("patient_id,x,y\nP001,1.0,0\nP002,2.0,1\nP003,3.0,0\n", encoding="utf-8")
        g_te.write_text("patient_id,x,y\nP002,2.5,1\nP004,4.0,0\n", encoding="utf-8")
        g_clean = root / "g_test_clean.csv"
        g_clean.write_text("patient_id,x,y\nP004,4.0,0\nP005,5.0,1\n", encoding="utf-8")
        res_g_bad = leak_audit.group_overlap_audit({"train": g_tr, "test": g_te}, "patient_id")
        res_g_ok = leak_audit.group_overlap_audit({"train": g_tr, "test": g_clean}, "patient_id")
        s.check(
            res_g_bad["ok"] is False and res_g_bad["pairs"][0]["overlapping_groups"] == 1
            and res_g_ok["ok"] is True and res_g_ok["pairs"][0]["overlapping_groups"] == 0,
            "group_overlap_audit catches overlapping entity IDs across splits and passes disjoint groups",
            "t2.leak.v6_group_overlap",
        )

        # 2. Temporal embargo audit (numeric + ISO datetime)
        t_tr = root / "t_train.csv"
        t_te = root / "t_test.csv"
        t_tr.write_text("ts,x\n2025-01-01,1\n2025-01-10,2\n", encoding="utf-8")
        t_te.write_text("ts,x\n2025-01-12,3\n2025-01-20,4\n", encoding="utf-8")
        # 2-day gap = 172800s; 5-day embargo (432000s) MUST fail, 1-day embargo (86400s) MUST pass
        res_t_fail = leak_audit.temporal_split_audit({"train": t_tr, "test": t_te}, "ts", embargo=5 * 86400.0)
        res_t_pass = leak_audit.temporal_split_audit({"train": t_tr, "test": t_te}, "ts", embargo=1 * 86400.0)
        s.check(
            res_t_fail["ok"] is False and res_t_fail["comparison_mode"] == "datetime"
            and len(res_t_fail["violations"]) == 1
            and res_t_pass["ok"] is True,
            "temporal_split_audit enforces ISO datetime parsing and forward-horizon embargo gaps",
            "t2.leak.v6_temporal_embargo",
        )

        # 3. Single-column leak audit: categorical Cramer's V, multiclass OVR AUC, and regression R^2
        cat_csv = root / "cat_leak.csv"
        cat_rows = ["safe_x,diag_code,label"]
        for i in range(40):
            y = "pos" if i % 2 == 0 else "neg"
            diag = "MALIGNANT" if y == "pos" else "BENIGN"
            cat_rows.append(f"{(i * 7) % 13},{diag},{y}")
        cat_csv.write_text("\n".join(cat_rows) + "\n", encoding="utf-8")
        res_cat = leak_audit.single_column_leak_audit(cat_csv, "label")

        mc_csv = root / "mc_leak.csv"
        mc_rows = ["noise,leak_num,cls"]
        for i in range(60):
            c = i % 3
            leak_v = 100.0 + i * 0.1 if c == 2 else float(i % 5)
            mc_rows.append(f"{(i * 11) % 17},{leak_v},{c}")
        mc_csv.write_text("\n".join(mc_rows) + "\n", encoding="utf-8")
        res_mc = leak_audit.single_column_leak_audit(mc_csv, "cls")

        reg_csv = root / "reg_leak.csv"
        reg_rows = ["noise,leaky_feat,target"]
        for i in range(50):
            y = 10.0 + 2.5 * i
            reg_rows.append(f"{(i * 13) % 19},{y * 1.01 + 0.05:.4f},{y:.4f}")
        reg_csv.write_text("\n".join(reg_rows) + "\n", encoding="utf-8")
        res_reg = leak_audit.single_column_leak_audit(reg_csv, "target")
        s.check(
            res_cat["ok"] is False and any(f["column"] == "diag_code" and f["metric"] == "cramers_v" for f in res_cat["flagged"])
            and res_mc["ok"] is False and res_mc["task_type"] == "multiclass"
            and any(f["column"] == "leak_num" and f["metric"] == "ovr_roc_auc" for f in res_mc["flagged"])
            and res_reg["ok"] is False and res_reg["task_type"] == "regression"
            and any(f["column"] == "leaky_feat" and f["metric"] == "r2" for f in res_reg["flagged"]),
            "single_column_leak_audit catches categorical Cramer's V, multiclass OVR ROC-AUC, and regression R^2 leaks",
            "t2.leak.v6_single_col_all_tasks",
        )

        # 4. Held-out feature (X_test) perturbation test: catches fit-on-full-data scaler, passes train-only scaler
        tr_x = root / "x_train.csv"
        ho_x = root / "x_heldout.csv"
        tr_x.write_text("x1,x2,y\n1.0,10.0,0\n2.0,20.0,1\n3.0,30.0,0\n4.0,40.0,1\n", encoding="utf-8")
        ho_x.write_text("x1,x2,y\n1.5,15.0,0\n2.5,25.0,1\n", encoding="utf-8")
        leaky_scaler = root / "leaky_scaler.py"
        leaky_scaler.write_text(
            "import csv, json, sys\n"
            "vals = []\n"
            "for p in (sys.argv[1], sys.argv[2]):\n"
            "    with open(p, encoding='utf-8') as f:\n"
            "        vals.extend(float(r['x1']) for r in csv.DictReader(f))\n"
            "mean = sum(vals) / len(vals)\n"
            "open(sys.argv[3], 'w', encoding='utf-8').write(json.dumps({'mean': round(mean, 8)}))\n",
            encoding="utf-8",
        )
        clean_scaler = root / "clean_scaler.py"
        clean_scaler.write_text(
            "import csv, json, sys\n"
            "with open(sys.argv[1], encoding='utf-8') as f:\n"
            "    vals = [float(r['x1']) for r in csv.DictReader(f)]\n"
            "mean = sum(vals) / len(vals)\n"
            "open(sys.argv[3], 'w', encoding='utf-8').write(json.dumps({'mean': round(mean, 8)}))\n",
            encoding="utf-8",
        )
        xp_bad = leak_audit.heldout_feature_perturbation_test(
            root, tr_x, ho_x, [PY, str(leaky_scaler), "{train}", "{heldout}", "{out}"], target_col="y",
        )
        xp_ok = leak_audit.heldout_feature_perturbation_test(
            root, tr_x, ho_x, [PY, str(clean_scaler), "{train}", "{heldout}", "{out}"], target_col="y",
        )
        cli_bad = subprocess.run(
            [PY, "-m", "nnharness.leak_audit", "--split", f"train={g_tr}", "--split", f"test={g_te}", "--group-col", "patient_id", "--json"],
            capture_output=True, text=True, timeout=30, env=dict(os.environ, PYTHONPATH=str(KIT / "src")),
        )
        cli_ok = subprocess.run(
            [PY, "-m", "nnharness.leak_audit", "--split", f"train={g_tr}", "--split", f"test={g_clean}", "--group-col", "patient_id", "--json"],
            capture_output=True, text=True, timeout=30, env=dict(os.environ, PYTHONPATH=str(KIT / "src")),
        )
        s.check(
            xp_bad["ok"] is False and xp_bad["invariant_to_heldout_features"] is False
            and xp_ok["ok"] is True and xp_ok["invariant_to_heldout_features"] is True
            and cli_bad.returncode == 1 and cli_ok.returncode == 0,
            "heldout_feature_perturbation_test catches X_test scaler leak, passes clean train-only scaler, and CLI exits 1/0",
            "t2.leak.v6_xtest_perturbation",
        )

    # 5. v6.0.0 Wave 3.5: scale-invariant e_value_test on small-scale 10x MSE win + H0 Monte Carlo validity
    ev_small = decide.e_value_test(
        [1.00e-5, 1.01e-5, 0.99e-5, 1.00e-5, 1.02e-5],
        [1.00e-6, 1.01e-6, 0.99e-6, 1.00e-6, 1.02e-6],
        direction="minimize",
        alpha=0.05,
    )
    rng = random.Random(20261205)
    h0_es = [
        decide.e_value_test(
            [rng.gauss(1e-5, 5e-7) for _ in range(6)],
            [rng.gauss(1e-5, 5e-7) for _ in range(6)],
            direction="minimize",
            alpha=0.05,
        )["e_value"]
        for _ in range(300)
    ]
    h0_mean = statistics.fmean(h0_es)
    h0_fpr = sum(1 for e in h0_es if e >= 20.0) / float(len(h0_es))
    s.check(
        ev_small["ok"] is True
        and ev_small["reject_null"] is True
        and ev_small["e_value"] > 20.0
        and h0_mean <= 1.35
        and h0_fpr <= 0.05,
        f"scale-invariant e_value_test detects 1e-5->1e-6 MSE win (E={ev_small['e_value']:.2f}) while keeping small-scale H0 calibrated (mean E={h0_mean:.3f}, FPR={h0_fpr:.4f})",
        "t2.decide.v6_evalue_scale_invariant",
    )


def main() -> int:
    s = kitlib.Suite("tier2")
    test_guard_rules_and_golden(s)
    test_autoresearch_recipe(s)
    test_evidence_suite_and_release(s)
    test_leak_audit_v6(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
