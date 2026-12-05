#!/usr/bin/env python3
"""v8 Science, Statistics, Diagnostics, Surrogate Search, Attribution, Cards & Plugins Suite (Python 3.8+, stdlib only)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import random
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402

KIT = kitlib.KIT
SRC = KIT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _make_proj(td: Path, extra_cfg: Dict[str, Any] = None) -> Path:
    (td / ".claude" / "state").mkdir(parents=True, exist_ok=True)
    cfg: Dict[str, Any] = {
        "runs_dir": "runs",
        "metric": {"name": "val/loss", "direction": "minimize"},
    }
    if extra_cfg:
        cfg.update(extra_cfg)
    (td / ".claude" / "nn-training.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return td


# --------------------------------------------------------------------------- 1. Decide & Parsimony

def test_decide_and_parsimony(s: kitlib.Suite) -> None:
    from nnharness import decide, parsimony

    # 1a. holm_stepdown, bh_fdr, ebh_fdr
    pvals = [0.001, 0.015, 0.04, 0.50, 0.90]
    holm = decide.holm_stepdown(pvals, alpha=0.05)
    bh = decide.bh_fdr(pvals, alpha=0.05)
    ebh = decide.ebh_fdr([150.0, 80.0, 1.2, 0.8, 0.5], alpha=0.05)
    s.check(
        holm["rejected"][0] is True
        and holm["rejected"][-1] is False
        and sum(1 for r in bh["rejected"] if r) >= sum(1 for r in holm["rejected"] if r)
        and ebh["rejected"][0] is True
        and ebh["rejected"][-1] is False,
        f"holm ({sum(holm['rejected'])}), bh ({sum(bh['rejected'])}), ebh ({sum(ebh['rejected'])}) calibrated",
        "v8.sci.multiplicity_holm_bh_ebh",
    )

    # 1b. CampaignAlphaLedger record + evaluate + save/load round-trip
    with tempfile.TemporaryDirectory(prefix="v8-ledger-") as td:
        lp = Path(td) / "alpha_ledger.json"
        led = decide.CampaignAlphaLedger(alpha=0.05, method="ebh")
        led.record(candidate_id="c1", p_value=0.002, e_value=120.0)
        led.record(candidate_id="c2", p_value=0.40, e_value=0.9)
        led.record(candidate_id="c3", p_value=0.01, e_value=80.0)
        ev1 = led.evaluate(method="ebh")
        ev_bh = led.evaluate(method="bh")
        led.save(lp)
        led2 = decide.CampaignAlphaLedger.load(lp)
        ev2 = led2.evaluate(method="ebh")
        s.check(
            led.total_queries() == 3
            and led2.total_queries() == 3
            and ev1["result"]["rejected"] == ev2["result"]["rejected"]
            and "c1" in ev1["accepted_ids"]
            and ev_bh["result"]["rejected"][0] is True,
            f"CampaignAlphaLedger round-trip & ebh/bh evaluate OK (queries={led.total_queries()})",
            "v8.sci.alpha_ledger",
        )

    # 1c. tost_equivalence & non_inferiority_test
    base = [0.800, 0.801, 0.799, 0.802, 0.798]
    equiv = [0.801, 0.800, 0.800, 0.801, 0.799]
    worse = [0.700, 0.705, 0.695, 0.702, 0.698]
    tost_ok = decide.tost_equivalence(base, equiv, rope=0.02, alpha=0.05, paired=True, direction="maximize")
    tost_no = decide.tost_equivalence(base, worse, rope=0.02, alpha=0.05, paired=True, direction="maximize")
    ni_ok = decide.non_inferiority_test(base, equiv, margin=0.02, alpha=0.05, paired=True, direction="maximize")
    ni_no = decide.non_inferiority_test(base, worse, margin=0.02, alpha=0.05, paired=True, direction="maximize")
    s.check(
        tost_ok["equivalent"] is True
        and tost_no["equivalent"] is False
        and ni_ok["non_inferior"] is True
        and ni_no["non_inferior"] is False,
        "tost_equivalence & non_inferiority_test separate equivalent vs degraded runs",
        "v8.sci.tost_and_ni",
    )

    # 1d. exact small-n mde_power, required_n, optimal_seed_panel
    req = decide.required_n(sd=0.02, target_mde=0.05, alpha=0.05, power=0.80, paired=True)
    mde = decide.mde_power(sd=0.02, n_seeds=req or 5, alpha=0.05, power=0.80, paired=True)
    panel = decide.optimal_seed_panel(pilot_var=0.0004, seed_corr=0.6, target_mde=0.03, alpha=0.05, power=0.80)
    s.check(
        isinstance(req, int) and 2 <= req <= 20
        and mde["mde"] <= 0.05 + 1e-6
        and isinstance(panel, dict) and int(panel.get("n_paired", 0)) >= 2
        and int(panel.get("n_paired", 999)) <= int(panel.get("n_unpaired", 0)),
        f"small-n required_n={req}, mde={mde['mde']:.4f}, optimal_seed_panel paired={panel.get('n_paired')} <= unpaired={panel.get('n_unpaired')}",
        "v8.sci.power_and_seed_panel",
    )

    # 1e. parsimony TOST non-inferiority gate
    long_code = "def f(x):\n" + "".join(f"    v{i} = x + {i}\n" for i in range(40)) + "    return v39\n"
    short_code = "def f(x):\n    return x + 39\n"
    p_simp = parsimony.parsimony_decision(
        [1.000, 1.001, 0.999, 1.000, 1.000],
        [1.000, 1.000, 1.001, 0.999, 1.000],
        base_text=long_code,
        cand_text=short_code,
        direction="minimize",
        paired=True,
    )
    p_bad_syn = parsimony.parsimony_decision(
        [1.0, 1.0, 1.0],
        [0.5, 0.5, 0.5],
        base_text=short_code,
        cand_text="def broken(:\n",
        direction="minimize",
    )
    s.check(
        p_simp.get("keep") is True and p_bad_syn.get("keep") is False,
        f"parsimony TOST keeps equivalent simplification ({p_simp.get('reason')}) and rejects invalid syntax",
        "v8.sci.parsimony_tost",
    )


# --------------------------------------------------------------------------- 2. eval_bridge compare

def test_eval_bridge_compare(s: kitlib.Suite) -> None:
    from nnharness.eval_bridge import compare_eval_imports

    # Strongly asymmetric discordant pairs (18 cand-only wins, 1 base-only win) across 10 clusters
    base_items = []
    cand_items = []
    for i in range(40):
        cid = f"doc_{i // 4}"
        if i < 15:
            bp, cp = True, True
        elif i < 33:
            bp, cp = False, True  # 18 candidate wins
        elif i == 33:
            bp, cp = True, False  # 1 baseline win
        else:
            bp, cp = False, False
        base_items.append({"id": f"q{i}", "doc_id": cid, "passed": bp, "score": 1.0 if bp else 0.0})
        cand_items.append({"id": f"q{i}", "doc_id": cid, "passed": cp, "score": 1.0 if cp else 0.0})

    rep = compare_eval_imports(
        {"items": base_items},
        {"items": cand_items},
        cluster_key="doc_id",
        n_bootstrap=400,
        seed=20261205,
    )
    mcn = rep.get("mcnemar") or {}
    ci = rep.get("ci") or [0.0, 0.0]
    s.check(
        rep.get("ok") is True
        and int(mcn.get("b_cand_wins", 0)) == 18
        and int(mcn.get("c_base_wins", 0)) == 1
        and float(mcn.get("p_value", 1.0)) < 0.001
        and float(ci[0]) > 0.0,
        f"compare_eval_imports exact McNemar p={mcn.get('p_value')} & cluster bootstrap CI={ci}",
        "v8.sci.eval_compare_mcnemar_bootstrap",
    )


# --------------------------------------------------------------------------- 3. Telemetry & Alerts (8 Pathologies + Plugin Isolation)

def test_telemetry_and_alerts_8_pathologies(s: kitlib.Suite) -> None:
    from nnharness import alerts, telemetry

    # 3a. Sparse-MoE MFU + multi-silicon peaks (NVIDIA, AMD, Apple Silicon, TPU) + GPU metrics ingestion
    moe_mfu = telemetry.compute_mfu_hfu(
        num_params=671e9,
        active_params=37e9,
        tokens_per_sec=120000.0,
        gpu_model="H100_SXM5",
        precision="bf16",
        num_gpus=8,
    )
    dense_mfu = telemetry.compute_mfu_hfu(
        num_params=671e9,
        tokens_per_sec=120000.0,
        gpu_model="H100_SXM5",
        precision="bf16",
        num_gpus=8,
    )
    sparse_rejected = telemetry.compute_mfu_hfu(
        num_params=7e9,
        tokens_per_sec=5000.0,
        gpu_model="CUSTOM_GPU",
        peak_tflops_override=1979.0,
        is_sparse_spec=True,
    )
    silicon_ok = True
    for gm in ("H100_SXM5", "B200", "MI300X", "M4_MAX", "TPU_V5P"):
        r_g = telemetry.compute_mfu_hfu(num_params=7e9, tokens_per_sec=5000.0, gpu_model=gm, precision="bf16")
        if not (r_g.get("ok") and float(r_g.get("dense_peak_tflops_per_gpu") or 0.0) > 0.0):
            silicon_ok = False
    ing_amd = telemetry.ingest_gpu_metrics_json({"usage": {"gfx_activity": 88, "umc_activity": 72}, "mem_usage": {"used_vram": 40960, "total_vram": 196608}})
    ing_apple = telemetry.ingest_gpu_metrics_json({"metal_gpu_util_pct": 81.5, "mlx_active_memory_gb": 24.0, "unified_memory_total_gb": 128.0})
    s.check(
        moe_mfu.get("ok") and dense_mfu.get("ok")
        and moe_mfu["is_moe"] is True
        and moe_mfu["mfu_pct"] < dense_mfu["mfu_pct"]
        and sparse_rejected.get("ok") is False and "sparse" in str(sparse_rejected.get("error", "")).lower()
        and silicon_ok
        and ing_amd["backend"] == "amd" and ing_amd["gpu_util_pct"] == 88.0
        and ing_apple["backend"] == "apple_metal" and ing_apple["memory_used_gb"] == 24.0,
        f"Sparse-MoE MFU ({moe_mfu['mfu_pct']:.2f}% vs dense {dense_mfu['mfu_pct']:.2f}%), 2:4 sparse refusal, multi-silicon peaks & AMD/Apple metric ingest OK",
        "v8.sci.telemetry_moe_silicon_ingest",
    )

    # 3b. All 8 precursor training pathologies via telemetry.detect_training_pathologies AND alerts.scan_alerts
    steps = [
        {
            "step": 10,
            "train/loss": 2.0,
            "rlvr": {"mean_response_len": 100.0, "mean_reward": 0.40},
        },
        {
            "step": 20,
            "train/loss": 1.9,
            "rlvr": {"mean_response_len": 110.0, "mean_reward": 0.41},
        },
        {
            "step": 30,
            "train/loss": 1.85,
            "moe": {"expert_loads": [0.95, 0.049, 0.0005, 0.0005], "token_drop_rate": 0.22},
            "layers": {"layer_0": {"update_ratio": 0.25}},
            "attn": {"min_head_entropy": 0.02, "max_qk_logit": 125.0},
            "quant": {"underflow_pct": 25.0, "clipping_pct": 18.0},
            "rlvr": {"zero_adv_group_frac": 0.90, "mean_response_len": 260.0, "mean_reward": 0.39},
        },
    ]
    want_codes = {
        "MOE_ROUTER_COLLAPSE",
        "DEAD_EXPERTS",
        "LAYER_UPDATE_RATIO_OUT_OF_BAND",
        "ATTN_ENTROPY_COLLAPSE",
        "LOGIT_Z_BLOWUP",
        "QUANT_UNDERFLOW_SATURATION",
        "RLVR_ADVANTAGE_COLLAPSE",
        "RLVR_LENGTH_HACKING",
    }
    pres = telemetry.detect_training_pathologies(steps)
    got_t_codes = set(pres.get("codes") or [p["code"] for p in (pres.get("findings") or [])])
    s.check(
        want_codes.issubset(got_t_codes),
        f"detect_training_pathologies caught all 8/8 precursor pathologies (got {sorted(got_t_codes)})",
        "v8.sci.telemetry_8_pathologies",
    )

    with tempfile.TemporaryDirectory(prefix="v8-alerts-") as td:
        p = _make_proj(Path(td))
        rdir = p / "runs" / "r1"
        rdir.mkdir(parents=True)
        (rdir / "manifest.json").write_text(json.dumps({"run_id": "r1", "name": "patho"}), encoding="utf-8")
        (rdir / "metrics.jsonl").write_text("\n".join(json.dumps(x) for x in steps) + "\n", encoding="utf-8")

        def _crashing_rule(*_args: Any, **_kwargs: Any) -> List[Dict[str, Any]]:
            raise RuntimeError("simulated plugin crash")

        def _custom_rule(*_args: Any, **_kwargs: Any) -> List[Dict[str, Any]]:
            return [{"code": "CUSTOM_PLUGIN_OK", "severity": "info", "run_id": "r1", "message": "plugin ran", "details": {}}]

        ares = alerts.scan_alerts(p, extra_rules=[_crashing_rule, _custom_rule])
        got_a_codes = {a["code"] for a in (ares.get("alerts") or [])}
        s.check(
            want_codes.issubset(got_a_codes) and "CUSTOM_PLUGIN_OK" in got_a_codes,
            f"alerts.scan_alerts surfaced all 8 pathologies + isolated crashing plugin rule (codes={len(got_a_codes)})",
            "v8.sci.alerts_8_pathologies_and_plugin_isolation",
        )


# --------------------------------------------------------------------------- 4. Scaling Laws, Coordinate Check & MoE 3D Partition

def test_scaling_laws_and_coord_check(s: kitlib.Suite) -> None:
    from nnharness import scaling

    # Synthetic Chinchilla curve: L(N, D) = 1.69 + 406.4 * N^-0.34 + 410.7 * D^-0.28
    runs = []
    for n_val in (1e7, 3e7, 1e8, 3e8):
        for d_val in (2e8, 6e8, 2e9, 6e9):
            loss = 1.69 + 406.4 * (n_val ** -0.34) + 410.7 * (d_val ** -0.28)
            runs.append({"N": n_val, "D": d_val, "loss": loss})
    fit = scaling.fit_scaling_law(runs, target_N=1e9, target_D=2e10, target_flops=1e20, n_bootstrap=30, seed=20261205)
    true_target = 1.69 + 406.4 * (1e9 ** -0.34) + 410.7 * (2e10 ** -0.28)
    pred_target = float((fit.get("forecast") or {}).get("predicted_loss", 0.0))

    # Coordinate check: O(1) invariant widths -> ok=True; exploding sqrt(width) -> ok=False
    good_cc = scaling.verify_coordinate_check([
        {"width": 128, "activations": {"h1": 1.00}, "updates": {"h1": 0.050}},
        {"width": 256, "activations": {"h1": 1.02}, "updates": {"h1": 0.051}},
        {"width": 512, "activations": {"h1": 0.99}, "updates": {"h1": 0.049}},
    ])
    bad_cc = scaling.verify_coordinate_check([
        {"width": 128, "activations": {"h1": 1.0}},
        {"width": 256, "activations": {"h1": 2.0}},
        {"width": 512, "activations": {"h1": 4.0}},
    ])

    # MoE 3D expert routing
    part = scaling.partition_params_by_geometry(
        {
            "embed_tokens.weight": [32000, 1024],
            "layers.0.attn.q_proj.weight": [1024, 1024],
            "layers.0.moe.experts.w1": [8, 1024, 4096],
            "layers.0.norm.weight": [1024],
        },
        moe_3d_expert_patterns=[r"moe\.experts"],
    )
    s.check(
        fit.get("ok") is True
        and abs(pred_target - true_target) < 0.15
        and (fit.get("isoflop") or {}).get("optimal_N", 0) > 0
        and good_cc.get("ok") is True
        and bad_cc.get("ok") is False
        and "layers.0.moe.experts.w1" in part["muon_expert_3d"]
        and "embed_tokens.weight" in part["embed_head"]
        and "layers.0.norm.weight" in part["vector_1d"],
        f"fit_scaling_law (pred={pred_target:.3f} vs true={true_target:.3f}), coordinate_check & MoE 3D partition OK",
        "v8.sci.scaling_coord_moe3d",
    )


# --------------------------------------------------------------------------- 5. Leak Audit (MinHash + Covariate Shift)

def test_leak_audit_v8(s: kitlib.Suite) -> None:
    from nnharness.leak_audit import covariate_shift_audit, minhash_decontamination_audit

    shared_doc = "the quick brown fox jumps over the lazy dog repeatedly in benchmark decontamination test alpha beta gamma delta"
    train_texts = [f"unique training corpus document number {i} with distinct vocabulary alpha{i} beta{i} gamma{i} delta{i} epsilon{i} zeta{i} eta{i} theta{i} iota{i} kappa{i}" for i in range(40)]
    train_texts.append(shared_doc)
    eval_texts = [f"completely disjoint heldout eval item {i} talking about orbital mechanics star{i} planet{i} nebula{i} comet{i} pulsar{i} quasar{i} galaxy{i} eclipse{i}" for i in range(20)]
    eval_texts.append(shared_doc)

    mh = minhash_decontamination_audit(train_texts, eval_texts, ngram=8, threshold=0.5)
    rng = random.Random(20261205)
    tr_rows = [{"f1": rng.gauss(0.0, 1.0), "f2": rng.gauss(0.0, 1.0)} for _ in range(150)]
    ev_iid = [{"f1": rng.gauss(0.0, 1.0), "f2": rng.gauss(0.0, 1.0)} for _ in range(150)]
    ev_shift = [{"f1": rng.gauss(3.5, 1.0), "f2": rng.gauss(-3.0, 1.0)} for _ in range(150)]
    cs_ok = covariate_shift_audit(tr_rows, ev_iid, auc_threshold=0.70, seed=20261205)
    cs_bad = covariate_shift_audit(tr_rows, ev_shift, auc_threshold=0.70, seed=20261205)
    s.check(
        mh.get("ok") is False and int(mh.get("contaminated_eval", mh.get("matches_count", len(mh.get("matches") or [])))) >= 1
        and cs_ok.get("ok") is True and float(cs_ok.get("auc", 1.0)) < 0.70
        and cs_bad.get("ok") is False and float(cs_bad.get("auc", 0.0)) > 0.85,
        f"minhash detected contamination; covariate_shift IID auc={cs_ok.get('auc'):.3f} vs shifted auc={cs_bad.get('auc'):.3f}",
        "v8.sci.leak_minhash_and_covshift",
    )


# --------------------------------------------------------------------------- 6. Search Surrogates & Probabilistic Pareto

def test_search_surrogates_and_pareto(s: kitlib.Suite) -> None:
    from nnharness.search import (
        BanditModelRouter,
        ParetoArchive,
        PowerLawCurveExtrapolator,
        SafeHalvingScheduler,
        TpeSurrogate,
    )

    # 6a. TpeSurrogate optimizes quadratic f(x) = (x - 0.3)^2 + round-trip serialization
    space = {"x": {"type": "float", "low": -2.0, "high": 2.0}}
    tpe = TpeSurrogate(space, direction="minimize", n_startup=6, seed=20261205)
    best_y = float("inf")
    for _ in range(28):
        cand = tpe.suggest()
        y = (float(cand["x"]) - 0.3) ** 2
        tpe.observe(cand, y)
        best_y = min(best_y, y)
    tpe2 = TpeSurrogate.from_dict(tpe.to_dict())
    s.check(
        best_y < 0.05 and len(tpe2.to_dict().get("trials") or []) == 28,
        f"TpeSurrogate converged on (x-0.3)^2 (best={best_y:.5f}) & serialized cleanly",
        "v8.sci.search_tpe",
    )

    # 6b. PowerLawCurveExtrapolator + SafeHalvingScheduler promotes crossing late-bloomer
    ext = PowerLawCurveExtrapolator(direction="minimize")
    pred_late = ext.predict([(10, 2.0), (20, 1.4), (40, 0.95), (80, 0.65)], target_step=320)
    pred_plat = ext.predict([(10, 1.15), (20, 1.12), (40, 1.11), (80, 1.10)], target_step=320)
    sh = SafeHalvingScheduler([10, 20, 40, 80, 320], keep_top_k=1, direction="minimize", use_curve_extrapolation=True)
    for rung, val in ((10, 1.15), (20, 1.12), (40, 1.11), (80, 1.10)):
        sh.register("plateau_early", rung, val)
    for rung, val in ((10, 2.2), (20, 1.65), (40, 1.32), (80, 1.12)):
        sh.register("late_bloomer", rung, val)
    dec_rung = sh.decide_rung(80, use_extrapolation=True)
    promoted = dec_rung.get("promoted") or []
    s.check(
        pred_late is not None and pred_plat is not None
        and float(pred_late["predicted"]) < float(pred_plat["predicted"])
        and "late_bloomer" in promoted,
        f"PowerLawCurveExtrapolator ({pred_late['predicted']:.3f} < {pred_plat['predicted']:.3f}) promoted late_bloomer={promoted}",
        "v8.sci.search_curve_extrap",
    )

    # 6c. BanditModelRouter discounted Thompson adapts across regime shift
    router = BanditModelRouter(["fast", "strong"], gamma=0.92, seed=20261205)
    for _ in range(12):
        router.record("fast", gain=0.01, usd=0.05, improved=False)
        router.record("strong", gain=0.15, usd=0.05, improved=True)
    for _ in range(20):
        router.record("fast", gain=0.25, usd=0.05, improved=True)
        router.record("strong", gain=0.0, usd=0.05, improved=False)
    picks = [router.select() for _ in range(25)]
    router2 = BanditModelRouter.from_dict(router.to_dict())
    s.check(
        picks.count("fast") > picks.count("strong") and isinstance(router2.select(), str),
        f"BanditModelRouter adapted to regime shift (fast={picks.count('fast')}/25) & serialized",
        "v8.sci.search_bandit_router",
    )

    # 6d. ParetoArchive probabilistic dominance + frontier_shift_curve
    pa = ParetoArchive([("loss", "minimize"), ("latency", "minimize")], ref_point=[2.0, 200.0], dominance_mode="probabilistic")
    pa.add("r1", {"loss": 1.0, "latency": 100.0}, ci_metrics={"loss": (0.95, 1.05), "latency": (95.0, 105.0)}, cost_gpu_hours=1.0, cost_usd=4.0)
    pa.add("r2", {"loss": 0.98, "latency": 98.0}, ci_metrics={"loss": (0.93, 1.03), "latency": (93.0, 103.0)}, cost_gpu_hours=1.5, cost_usd=6.0)
    pa.add("r3", {"loss": 0.50, "latency": 50.0}, ci_metrics={"loss": (0.48, 0.52), "latency": (48.0, 52.0)}, cost_gpu_hours=2.0, cost_usd=8.0)
    fsc = pa.frontier_shift_curve()
    front_ids = {p["item_id"] for p in pa.frontier()}
    s.check(
        "r3" in front_ids and "r1" not in front_ids and len(fsc) == 3 and float(fsc[-1]["hypervolume"]) > float(fsc[0]["hypervolume"]),
        f"probabilistic ParetoArchive frontier={sorted(front_ids)}, HV curve {fsc[0]['hypervolume']:.2f}->{fsc[-1]['hypervolume']:.2f}",
        "v8.sci.search_pareto_prob_curve",
    )


# --------------------------------------------------------------------------- 7. Ablate, Cards, Plugins, OTLP & Lineage

def test_ablate_cards_plugins_lineage(s: kitlib.Suite) -> None:
    from nnharness import ablate, cards, mirrors, plugins

    # 7a. ablate.py LOO hunk planning on real temp git repo + TOST classification
    with tempfile.TemporaryDirectory(prefix="v8-ablate-") as td:
        repo = Path(td)
        subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
        base_src = (
            "def f1(x):\n"
            "    return x + 1\n\n\n"
            "def f2(x):\n"
            "    return x * 2\n"
        )
        cand_src = (
            "def f1(x):\n"
            "    return x + 10\n\n\n"
            "def f2(x):\n"
            "    return x * 20\n"
        )
        (repo / "model.py").write_text(base_src, encoding="utf-8")
        subprocess.run(["git", "add", "model.py"], cwd=str(repo), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=str(repo), check=True)
        base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(repo), text=True).strip()
        (repo / "model.py").write_text(cand_src, encoding="utf-8")
        subprocess.run(["git", "commit", "-q", "-am", "cand"], cwd=str(repo), check=True)
        cand_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(repo), text=True).strip()

        plan = ablate.plan_loo_ablations(repo, base_sha, cand_sha)
        hunks = plan.get("hunks") or []
        rev0 = ablate.apply_reverse_hunk_to_text(cand_src, hunks[0]) if hunks else ""
        ev = ablate.evaluate_ablation_results(
            [0.90, 0.90, 0.90, 0.90, 0.90],
            [
                {"hunk_id": "h0", "symbol": "f1", "scores": [0.70, 0.70, 0.70, 0.70, 0.70]},  # removing drops score -> ESSENTIAL
                {"hunk_id": "h1", "symbol": "f2", "scores": [0.90, 0.90, 0.90, 0.90, 0.90]},  # removing keeps score -> PASSENGER_PRUNED
                {"hunk_id": "h2", "symbol": "f3", "scores": [0.96, 0.96, 0.96, 0.96, 0.96]},  # removing improves score -> HARMFUL_PRUNED
            ],
            direction="maximize",
            rope=0.02,
        )
        cats = {r["hunk_id"]: r["verdict"] for r in (ev.get("attributions") or [])}
        md = ablate.render_attribution_markdown(ev)
        s.check(
            len(hunks) >= 1 and "return x + 1" in rev0
            and cats.get("h0") == "ESSENTIAL"
            and cats.get("h1") == "PASSENGER_PRUNED"
            and cats.get("h2") == "HARMFUL_PRUNED"
            and "ESSENTIAL" in md,
            f"ablate.py planned {len(hunks)} hunk(s), reversed cleanly, classified {cats}",
            "v8.sci.ablate_loo_tost",
        )

    # 7b. cards.py all 4 formats + mirrors.export_otlp_json + tools/export_lineage.py (OpenLineage v2 + Croissant)
    with tempfile.TemporaryDirectory(prefix="v8-cards-") as td:
        p = _make_proj(Path(td))
        rdir = p / "runs" / "r1"
        rdir.mkdir(parents=True)
        (rdir / "manifest.json").write_text(json.dumps({"run_id": "r1", "name": "card_run", "created_ts": 1700000100}), encoding="utf-8")
        (rdir / "result.json").write_text(json.dumps({"run_id": "r1", "status": "ok", "val/loss": 0.42}), encoding="utf-8")
        (rdir / "metrics.jsonl").write_text('{"step": 1, "train/loss": 0.9, "val/loss": 0.42}\n', encoding="utf-8")
        (p / "experiments").mkdir(exist_ok=True)
        (p / "experiments" / "data_manifest.json").write_text(
            json.dumps({"schema": "nnharness.data_manifest/v1", "data_license": "Apache-2.0", "splits": {"train": {"rows": 100}}}),
            encoding="utf-8",
        )

        c_md = cards.generate_card(p, fmt="md")
        c_hf = cards.generate_card(p, fmt="hf-model-card")
        c_tex = cards.generate_card(p, fmt="latex")
        c_nips = cards.generate_card(p, fmt="neurips-checklist")
        s.check(
            c_md.get("ok") and "Disclosure" in c_md["content"]
            and c_hf.get("ok") and c_hf["content"].startswith("---") and "model-index:" in c_hf["content"]
            and c_tex.get("ok") and "\\toprule" in c_tex["content"]
            and c_nips.get("ok") and "NeurIPS" in c_nips["content"],
            "cards.generate_card rendered md, hf-model-card, latex (booktabs), and neurips-checklist",
            "v8.sci.cards_4_formats",
        )

        otlp = mirrors.export_otlp_json(p, out_path=p / "otlp.json")
        spec_lin = importlib.util.spec_from_file_location("v8_exp_lin", str(KIT / "tools" / "export_lineage.py"))
        assert spec_lin is not None and spec_lin.loader is not None
        lin_mod = importlib.util.module_from_spec(spec_lin)
        sys.modules["v8_exp_lin"] = lin_mod
        spec_lin.loader.exec_module(lin_mod)
        ol_ev = lin_mod.to_openlineage_event(p, rdir)
        crois = lin_mod.to_croissant_metadata(p)
        s.check(
            otlp.get("ok") and (p / "otlp.json").is_file()
            and "openlineage.io" in str(ol_ev.get("schemaURL", ""))
            and "mlcommons.org/croissant" in json.dumps(crois),
            "mirrors.export_otlp_json + OpenLineage v2 + MLCommons Croissant JSON-LD verified",
            "v8.sci.otlp_openlineage_croissant",
        )

    # 7c. plugins.py fail-closed zero-exec SHA-256 allowlist
    with tempfile.TemporaryDirectory(prefix="v8-plug-ws-") as td_ws, tempfile.TemporaryDirectory(prefix="v8-plug-ext-") as td_ext:
        ws = _make_proj(Path(td_ws))
        ext = Path(td_ext)
        sentinel = ext / "executed.flag"

        # Malicious plugin that writes sentinel if imported
        evil_py = ext / "evil_plug.py"
        evil_py.write_text(f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('PWNED')\ndef factory(): return 1\n", encoding="utf-8")
        # Valid plugin
        good_py = ext / "good_plug.py"
        good_py.write_text("def factory():\n    return 'GOOD_PLUGIN_LOADED'\n", encoding="utf-8")
        good_sha = hashlib.sha256(good_py.read_bytes()).hexdigest()

        # Workspace-local plugin (must NEVER be loaded even with matching SHA!)
        ws_py = ws / "ws_plug.py"
        ws_py.write_text(f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('WS_PWNED')\ndef factory(): return 2\n", encoding="utf-8")
        ws_sha = hashlib.sha256(ws_py.read_bytes()).hexdigest()

        class _FakeEP:
            def __init__(self, name: str, value: str, group: str) -> None:
                self.name = name
                self.value = value
                self.group = group

        cfg_p = ws / ".claude" / "nn-training.json"
        cfg_d = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg_d["allowed_plugins"] = [
            {"group": "nnharness.drivers", "name": "evil_badsha", "sha256": "0" * 64},
            {"group": "nnharness.drivers", "name": "ws_local", "sha256": ws_sha},
            {"group": "nnharness.drivers", "name": "good_drv", "sha256": good_sha},
        ]
        cfg_p.write_text(json.dumps(cfg_d), encoding="utf-8")

        eps = {
            "nnharness.drivers": [
                _FakeEP("unlisted", "evil_plug:factory", "nnharness.drivers"),
                _FakeEP("evil_badsha", "evil_plug:factory", "nnharness.drivers"),
                _FakeEP("ws_local", "ws_plug:factory", "nnharness.drivers"),
                _FakeEP("good_drv", "good_plug:factory", "nnharness.drivers"),
            ]
        }
        blocked_count = 0
        for bad_name in ("unlisted", "evil_badsha", "ws_local"):
            try:
                plugins.load_plugin(ws, "nnharness.drivers", bad_name, entry_points_override=eps, search_paths=[str(ext), str(ws)])
            except plugins.PluginSecurityError:
                blocked_count += 1
        zero_exec = not sentinel.exists()
        loaded = plugins.load_plugin(ws, "nnharness.drivers", "good_drv", entry_points_override=eps, search_paths=[str(ext)])
        audit_p = plugins.audit_plugins(ws, entry_points_override=eps, search_paths=[str(ext)])
        closure_p = plugins.plugin_closure_manifest(ws, entry_points_override=eps, search_paths=[str(ext)])
        s.check(
            blocked_count == 3 and zero_exec and loaded() == "GOOD_PLUGIN_LOADED"
            and isinstance(audit_p, dict) and isinstance(closure_p, dict),
            "plugins.py blocked unlisted/bad-SHA/workspace plugins with ZERO code execution & loaded SHA-verified external plugin",
            "v8.sci.plugins_zero_exec_allowlist",
        )


def main() -> int:
    s = kitlib.Suite("v8_science_diagnostics")
    test_decide_and_parsimony(s)
    test_eval_bridge_compare(s)
    test_telemetry_and_alerts_8_pathologies(s)
    test_scaling_laws_and_coord_check(s)
    test_leak_audit_v8(s)
    test_search_surrogates_and_pareto(s)
    test_ablate_cards_plugins_lineage(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
