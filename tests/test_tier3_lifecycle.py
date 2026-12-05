#!/usr/bin/env python3
"""Tier 3 verification tests: Unified decision engine (`nnharness.decide`, `expctl decide`,
`tools/sim_decide.py`), 4-stage FLoRa lifecycle (`plan`, `profile`, `runlog.preflight_check`,
`export-check`), zero-edit `wrap` (HF, Lightning, regex), indexed `ls`, `report` (MD+HTML),
`doctor`, 1-minute CPU `demo_cpu.py`, enhanced `audit-splits` (near-dup, single-column AUC,
temporal split, held-out-label perturbation test), `notify`, and OpenLineage/MLflow export.

Stdlib only (Python 3.8+). Run directly: python tests/test_tier3_lifecycle.py
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402
from nnharness.decide import decide_comparison, mde_power, staged_alpha_spending  # noqa: E402
from nnharness.notify import send_notification  # noqa: E402

KIT, PY = kitlib.KIT, kitlib.PY
SCRIPTS = KIT / ".claude" / "skills" / "nn-training" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import runlog  # noqa: E402


def test_decide_and_simulator(s: kitlib.Suite) -> None:
    print("== 1. Unified Decision Engine (`decide`) & Keep-Rule Simulator ==")
    # Real gain detected
    d1 = decide_comparison([0.70, 0.71, 0.72, 0.70], [0.80, 0.81, 0.79, 0.82], direction="maximize")
    s.check(d1["decision"] == "keep" and d1["better"] == "b" and d1["p"] < 0.01,
            f"decide keeps real gain (p={d1['p']}, mde={d1['mde_80pct']})", "t3.decide.real_gain")

    # Equal / tied zero-spread returns undecided (Codex Rank 6)
    d_tie = decide_comparison([0.80, 0.80, 0.80], [0.80, 0.80, 0.80], direction="maximize")
    s.check(d_tie["decision"] == "undecided" and d_tie["better"] is None,
            "decide retains uncertainty on zero-spread tied scores", "t3.decide.tie")

    # Hard constraint violation rejects candidate even with higher quality; infeasible baseline loses to feasible candidate!
    d_con = decide_comparison([0.70, 0.71, 0.72], [0.95, 0.96, 0.97], direction="maximize",
                              b_feasible=[True, False, True])
    d_a_infeas = decide_comparison([0.95, 0.96, 0.97], [0.70, 0.71, 0.72], direction="maximize",
                                   a_feasible=[False, True, True], b_feasible=[True, True, True])
    s.check(d_con["decision"] == "reject" and d_con["better"] is None
            and d_a_infeas["decision"] == "keep" and d_a_infeas["better"] == "b",
            "decide enforces both a_feasible and b_feasible hard feasibility constraints", "t3.decide.constraint")

    # Time-to-quality: faster run failing target_quality CANNOT win (Codex Rank 9)
    d_ttq_fail = decide_comparison(
        [0.85, 0.86, 0.87], [0.70, 0.72, 0.71],
        direction="maximize", objective_mode="time_to_quality", target_quality=0.82,
        a_times=[100.0, 105.0, 102.0], b_times=[20.0, 21.0, 19.0],
    )
    s.check(d_ttq_fail["decision"] == "reject" and d_ttq_fail["better"] == "a",
            "time_to_quality rejects faster candidate that never reaches target quality", "t3.decide.ttq_reject")

    # Time-to-quality: faster run reaching target_quality on all seeds WINS
    d_ttq_win = decide_comparison(
        [0.85, 0.86, 0.87], [0.85, 0.86, 0.85],
        direction="maximize", objective_mode="time_to_quality", target_quality=0.82,
        a_times=[100.0, 105.0, 102.0], b_times=[50.0, 52.0, 49.0],
    )
    s.check(d_ttq_win["decision"] == "keep" and d_ttq_win["better"] == "b",
            "time_to_quality keeps faster candidate reaching target quality on all seeds", "t3.decide.ttq_win")

    # Staged alpha spending monotonicity + MDE
    a1 = staged_alpha_spending(0.05, 1, 3, "obf")
    a3 = staged_alpha_spending(0.05, 3, 3, "obf")
    mde = mde_power(0.01, 3, alpha=0.05, power=0.80)
    s.check(0 < a1 < a3 <= 0.05 + 1e-9 and mde["mde"] > 0.02,
            f"staged OBF alpha spending ({a1:.4f}->{a3:.4f}) & MDE ({mde['mde']}) sound", "t3.decide.staged_mde")

    # Monte Carlo simulator reproduces ~2-3% false-keep rate on normal noise
    sim_r = subprocess.run([PY, str(KIT / "tools/sim_decide.py"), "--trials", "800", "--json"],
                           capture_output=True, text=True, timeout=60)
    sim_o = json.loads(sim_r.stdout)
    norm_fk = next(r["false_keep_rate_pct"] for r in sim_o["regimes"] if r["regime"] == "normal")
    s.check(sim_r.returncode == 0 and 0.5 <= norm_fk <= 6.0 and len(sim_o["regimes"]) == 4,
            f"sim_decide reproduces bounded null false-keep rate ({norm_fk}% on normal, 4 regimes)", "t3.decide.sim")


def test_runlog_preflight_and_stateful(s: kitlib.Suite) -> None:
    print("== 2. RunLog preflight_check (100% weight mutation) & stateful_resume_check ==")

    # Minimal pure-Python mock tensor & model (works with or without PyTorch!)
    class MockParam:
        def __init__(self, val, req_grad=True, frozen_bug=False):
            self.val = float(val)
            self.requires_grad = req_grad
            self.frozen_bug = frozen_bug
            self.grad = 0.0

        def numel(self):
            return 1

        def detach(self):
            return self

        def clone(self):
            return MockParam(self.val, self.requires_grad)

        def __sub__(self, other):
            return MockParam(self.val - other.val, False)

        def abs(self):
            return MockParam(abs(self.val), False)

        def max(self):
            return self.val

    class MockLoss:
        def __init__(self, val, params):
            self._v = val
            self._params = params

        def item(self):
            return self._v

        def backward(self):
            for p in self._params:
                if p.requires_grad and not p.frozen_bug:
                    p.grad = 0.5

    class MockModel:
        def __init__(self, freeze_layer2=False):
            self.p1 = MockParam(1.0, True, False)
            self.p2 = MockParam(2.0, True, freeze_layer2)

        def named_parameters(self):
            return [("layer1.w", self.p1), ("layer2.w", self.p2)]

        def __call__(self, batch):
            return MockLoss(3.5, [self.p1, self.p2])

    class MockOpt:
        def __init__(self, model):
            self.m = model

        def zero_grad(self):
            for _, p in self.m.named_parameters():
                p.grad = 0.0

        def step(self):
            for _, p in self.m.named_parameters():
                if p.requires_grad:
                    p.val -= 0.1 * p.grad

    good_m = MockModel(freeze_layer2=False)
    rep_ok = runlog.preflight_check(good_m, MockOpt(good_m), lambda out, _b: out, [1, 2], unigram_floor=7.66)
    s.check(rep_ok["ok"] and rep_ok["mutated_tensors"] == 2 and rep_ok["unigram_floor_ok"],
            "runlog.preflight_check passes when 100% requires_grad tensors mutate & beat unigram floor", "t3.runlog.preflight_ok")

    bad_m = MockModel(freeze_layer2=True)
    rep_bad = runlog.preflight_check(bad_m, MockOpt(bad_m), lambda out, _b: out, [1, 2], strict=False)
    s.check(not rep_bad["ok"] and rep_bad["unchanged_names"] == ["layer2.w"],
            "runlog.preflight_check catches silently frozen layer2.w after step 1", "t3.runlog.preflight_catches_frozen")

    sr_exact = runlog.stateful_resume_check([10, 11, 12], [10, 11, 12], expected_step=5, resumed_step=5,
                                            expected_opt_digest="abc", resumed_opt_digest="abc")
    sr_approx = runlog.stateful_resume_check([10, 11, 12], [0, 1, 2], expected_step=5, resumed_step=5)
    s.check(sr_exact["mode"] == "exact_replay" and sr_approx["mode"] == "approximate_restart",
            "stateful_resume_check distinguishes exact_replay from approximate_restart", "t3.runlog.stateful")


def test_lifecycle_cli_and_leak_audit(s: kitlib.Suite) -> None:
    print("== 3. 4-Stage Lifecycle (plan/profile/export-check), wrap, ls, report, doctor, leak audit & demo ==")
    with kitlib.temp_project(prefix="nn-t3-life-") as proj:
        cfg_p = proj / ".claude/nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg.update({"metric": {"name": "val/acc", "direction": "maximize", "select": "best"}, "min_free_disk_gb": 0})
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        # Stage 1: plan
        pr = kitlib.expctl(proj, "plan", "--task", "flora-demo", "--metric", "val/acc", "--direction", "maximize",
                           "--baseline-sd", "0.01", "--constraint", "max_vram_gb=16")
        po = kitlib.jout(pr)
        s.check(pr.returncode == 0 and po["ok"] and (proj / "experiments/PLAN.json").is_file()
                and (proj / "experiments/PLAN.md").is_file() and po["plan"]["power_analysis"]["mde"] > 0,
                "expctl plan creates PLAN.json & PLAN.md with MDE power analysis", "t3.cli.plan")

        # Stage 2: profile
        pfr = kitlib.expctl(proj, "profile", "--steps", "20", "--", PY, "-c", "sum(range(10000))")
        pfo = kitlib.jout(pfr)
        s.check(pfr.returncode == 0 and pfo["ok"] and pfo["steps_per_s"] > 0,
                f"expctl profile measures throughput ({pfo['steps_per_s']} steps/s)", "t3.cli.profile")

        # Zero-edit wrap: HF Trainer, Lightning CSV, and stdout regex!
        wr_hf = kitlib.expctl(
            proj, "wrap", "--name", "hf-wrap", "--format", "hf", "--log-path", "hf_state.json",
            "--metric", "eval_acc", "--direction", "maximize", "--",
            PY, "-c",
            "import json, pathlib; pathlib.Path('hf_state.json').write_text("
            "json.dumps({'log_history': [{'step': 10, 'loss': 0.8}, {'step': 20, 'eval_acc': 0.91}]}))",
        )
        wo_hf = kitlib.jout(wr_hf)
        s.check(wr_hf.returncode == 0 and wo_hf["rows_ingested"] == 2 and wo_hf["best"]["value"] == 0.91,
                "expctl wrap --format hf ingests trainer_state.json without editing script", "t3.wrap.hf")

        wr_pl = kitlib.expctl(
            proj, "wrap", "--name", "pl-wrap", "--format", "lightning", "--log-path", "pl_metrics.csv",
            "--metric", "val_acc", "--direction", "maximize", "--",
            PY, "-c",
            "import pathlib; pathlib.Path('pl_metrics.csv').write_text('step,train_loss,val_acc\\n1,0.9,0.7\\n2,0.5,0.88\\n')",
        )
        wo_pl = kitlib.jout(wr_pl)
        s.check(wr_pl.returncode == 0 and wo_pl["rows_ingested"] == 2 and wo_pl["best"]["value"] == 0.88,
                "expctl wrap --format lightning ingests metrics.csv without editing script", "t3.wrap.lightning")

        wr_rx = kitlib.expctl(
            proj, "wrap", "--name", "rx-wrap", "--format", "regex",
            "--pattern", r"step=(?P<step>\d+)\s+acc=(?P<acc>[0-9.]+)", "--metric", "acc", "--direction", "maximize", "--",
            PY, "-c", "print('step=1 acc=0.72'); print('step=2 acc=0.84')",
        )
        wo_rx = kitlib.jout(wr_rx)
        s.check(wr_rx.returncode == 0 and wo_rx["rows_ingested"] == 2 and wo_rx["best"]["value"] == 0.84,
                "expctl wrap --format regex ingests stdout without editing script", "t3.wrap.regex")

        # Stage 4: export-check (pass & fail parity)
        rid = wo_hf["run_id"]
        (proj / "runs" / rid / "artifact.json").write_text(json.dumps({"weights": [1.0, 2.0]}), encoding="utf-8")
        ec_ok = kitlib.expctl(proj, "export-check", rid, "--tol", "1e-4",
                              "--verify-cmd", f'{PY} -c "import json; print(json.dumps({{\'max_abs_diff\': 1e-6, \'latency_ms\': 4.2}}))"')
        s.check(ec_ok.returncode == 0 and kitlib.jout(ec_ok)["ok"],
                "expctl export-check passes lossless parity (1e-6 <= 1e-4) and anchors receipt", "t3.export.pass")
        ec_bad = kitlib.expctl(proj, "export-check", rid, "--tol", "1e-4",
                               "--verify-cmd", f'{PY} -c "import json; print(json.dumps({{\'max_abs_diff\': 0.05}}))"')
        s.check(ec_bad.returncode != 0 and kitlib.jout(ec_bad)["status"] == "parity_failed",
                "expctl export-check rejects degraded export parity (0.05 > 1e-4)", "t3.export.fail")
        # Without --verify-cmd, export-check MUST NOT fabricate max_abs_diff=0.0!
        ec_nover = kitlib.expctl(proj, "export-check", rid, "--tol", "1e-4")
        eo_nover = kitlib.jout(ec_nover)
        s.check(eo_nover.get("parity_measured") is False and eo_nover.get("parity_ok") is None
                and "max_abs_diff" not in (eo_nover.get("measured") or {}),
                "expctl export-check without --verify-cmd does not fabricate max_abs_diff=0.0", "t3.export.no_fake_zero")

        # Indexed ls, report, doctor, OpenLineage & MLflow export, notify
        ls_r = kitlib.expctl(proj, "ls", "--state", "completed")
        ls_o = kitlib.jout(ls_r)
        s.check(ls_r.returncode == 0 and ls_o["total_matched"] == 3 and (proj / ".claude/state/run-index.json").is_file(),
                "expctl ls returns 3 runs and populates O(1) run-index.json", "t3.cli.ls")

        rep_r = kitlib.expctl(proj, "report")
        rep_o = kitlib.jout(rep_r)
        html_txt = (proj / "experiments/REPORT.html").read_text(encoding="utf-8")
        s.check(rep_r.returncode == 0 and rep_o.get("ok") and (proj / "experiments/REPORT.md").is_file()
                and "<table" in html_txt and "http://" not in html_txt and "https://" not in html_txt,
                "expctl report generates standalone REPORT.md & zero-external-load REPORT.html", "t3.cli.report")

        doc_r = kitlib.expctl(proj, "doctor")
        doc_o = kitlib.jout(doc_r)
        s.check(doc_r.returncode == 0 and doc_o["ok"] and "protection_banner" in doc_o and "accelerators" in doc_o,
                f"expctl doctor passes ({doc_o['protection_banner']})", "t3.cli.doctor")

        ol_r = subprocess.run([PY, str(KIT / "tools/export_lineage.py"), "--root", str(proj), "--format", "openlineage"],
                              capture_output=True, text=True, timeout=30)
        ml_r = subprocess.run([PY, str(KIT / "tools/export_lineage.py"), "--root", str(proj), "--format", "mlflow"],
                              capture_output=True, text=True, timeout=30)
        s.check(ol_r.returncode == 0 and json.loads(ol_r.stdout)["count"] == 3
                and ml_r.returncode == 0 and json.loads(ml_r.stdout)["count"] == 3,
                "export_lineage produces valid OpenLineage & MLflow JSON for all runs", "t3.lineage.export")

        nf = send_notification({"notify": {"command": [PY, "-c", "import sys; sys.exit(0)"]}}, "completed", {"run_id": rid})
        s.check(nf["sent"] is True, "nnharness.notify invokes configured notification hook", "t3.notify.ok")

        # Enhanced audit-splits: near-dup, single-column ROC-AUC >= 0.90, temporal violation, held-out-label perturbation
        (proj / "data").mkdir(exist_ok=True)
        # Clean train & leaky train/val datasets
        train_csv = proj / "data/train.csv"
        val_csv = proj / "data/val.csv"
        train_csv.write_text(
            "text,ts,feat_ok,feat_leak,y\n"
            + "\n".join(f"sample record alpha {i},2026-01-{i:02d},{i % 5},{100 if i % 2 else 0},{i % 2}" for i in range(1, 21))
            + "\n",
            encoding="utf-8",
        )
        val_csv.write_text(
            "text,ts,feat_ok,feat_leak,y\n"
            "sample record alpha 1!,2026-01-10,1,100,1\n"  # near-duplicate + earlier timestamp than train max!
            "brand new unseen record,2026-02-05,2,0,0\n",
            encoding="utf-8",
        )
        cfg["splits"] = {"train": "data/train.csv", "val": "data/val.csv"}
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        ar = kitlib.expctl(proj, "audit-splits", "--key", "text", "--near-dup", "--target-col", "y", "--time-col", "ts")
        ao = kitlib.jout(ar)
        s.check(
            ar.returncode == 1
            and ao["near_duplicates"]["ok"] is False
            and ao["single_column_leak"]["ok"] is False
            and ao["single_column_leak"]["max_col_auc"] >= 0.99
            and ao["temporal_order"]["ok"] is False,
            "audit-splits flags near-duplicate, single-column AUC=1.0 leak, and temporal split violation",
            "t3.leak.combined",
        )

        # Held-out-label perturbation test: clean transform PASSES, leaky transform FAILS!
        clean_script = proj / "clean_featurize.py"
        clean_script.write_text(
            "import pathlib, sys\n"
            "pathlib.Path(sys.argv[3]).write_bytes(pathlib.Path(sys.argv[1]).read_bytes())\n",
            encoding="utf-8",
        )
        leaky_script = proj / "leaky_featurize.py"
        leaky_script.write_text(
            "import pathlib, sys\n"
            "pathlib.Path(sys.argv[3]).write_bytes(pathlib.Path(sys.argv[1]).read_bytes() + pathlib.Path(sys.argv[2]).read_bytes())\n",
            encoding="utf-8",
        )
        ll_ok = kitlib.expctl(proj, "audit-splits", "--target-col", "y", "--auc-threshold", "1.1",
                              "--label-leak-cmd", f"{PY} clean_featurize.py {{train}} {{heldout}} {{out}}")
        ll_bad = kitlib.expctl(proj, "audit-splits", "--target-col", "y", "--auc-threshold", "1.1",
                               "--label-leak-cmd", f"{PY} leaky_featurize.py {{train}} {{heldout}} {{out}}")
        s.check(
            kitlib.jout(ll_ok)["heldout_label_perturbation"]["ok"] is True
            and kitlib.jout(ll_bad)["heldout_label_perturbation"]["ok"] is False,
            "held-out-label perturbation test passes clean featurizer and catches leaky featurizer",
            "t3.leak.label_perturbation",
        )

        # Numeric temporal ordering ("9" < "10" passes, "100" > "20" fails) & exact PPJoin prefix-shifted near-dup
        from nnharness.leak_audit import heldout_label_perturbation_test, near_duplicate_audit, temporal_split_audit
        t_num1 = proj / "data/num_tr.csv"
        t_num2 = proj / "data/num_va.csv"
        t_num1.write_text("ts,x\n1,a\n9,b\n", encoding="utf-8")
        t_num2.write_text("ts,x\n10,c\n20,d\n", encoding="utf-8")
        ta_ok = temporal_split_audit({"train": t_num1, "val": t_num2}, "ts")
        t_num1.write_text("ts,x\n100,a\n", encoding="utf-8")
        ta_bad = temporal_split_audit({"train": t_num1, "val": t_num2}, "ts")

        base_sent = "the quick brown fox jumps over the lazy sleeping dog in the sunny afternoon meadow near the river"
        nd1 = proj / "data/nd1.txt"
        nd2 = proj / "data/nd2.txt"
        nd1.write_text(base_sent + "\n", encoding="utf-8")
        nd2.write_text("000000 " + base_sent + "\n", encoding="utf-8")  # prefix shifts first 6 lexicographic shingles!
        nd_res = near_duplicate_audit({"train": nd1, "val": nd2}, threshold=0.85)

        jl_bad = proj / "data/ho.jsonl"
        jl_bad.write_text('{"x": 1}\n{"x": 2}\n', encoding="utf-8")
        ll_miss = heldout_label_perturbation_test(proj, train_csv, jl_bad, "nonexistent_col", [PY, "-c", "pass"])
        s.check(
            ta_ok["ok"] is True and ta_ok["comparison_mode"] == "numeric" and ta_bad["ok"] is False
            and nd_res["ok"] is False and ll_miss["ok"] is False,
            "leak_audit handles numeric timestamps, exact PPJoin prefix-shifted near-dups, and missing jsonl target_col",
            "t3.leak.edge_cases",
        )

    # 1-minute CPU-only zero-PyTorch end-to-end demo
    dr = subprocess.run([PY, str(KIT / "benchmarks/demo_cpu.py"), "--json"], capture_output=True, text=True, timeout=240)
    do = json.loads(dr.stdout)
    s.check(dr.returncode == 0 and do["ok"] and do["sealed_read_decision"] == "deny" and do["verify_ok"],
            f"1-min CPU zero-PyTorch demo passes end-to-end ({do['protection_banner']})", "t3.demo.cpu")


def main() -> int:
    s = kitlib.Suite("tier3")
    test_decide_and_simulator(s)
    test_runlog_preflight_and_stateful(s)
    test_lifecycle_cli_and_leak_audit(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
