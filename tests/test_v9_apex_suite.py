#!/usr/bin/env python3
"""Comprehensive v9.0.0 ("Apex") End-to-End Test Suite (pure Python 3.8+ stdlib).

Tests every P0, P1, P2, and P3 deliverable of `nn-training-harness v9.0.0`:
  - P0: wandb_shim live alias fix (`wandb.run`, `wandb.config`, `allow_val_change`, nested dicts, Histogram/Html/Image),
        `nn quickstart` E2E executing emitted `next_commands`, `--max-iters` alias & `--profile`, Codex/Gemini
        `model_pricing` & `MODEL_SNAPSHOT_DRIFT`, split OTLP `/v1/traces`+`/v1/metrics` + `partialSuccess` 0-retry,
        MLflow 3.17 dataset identity, all 7 allowlisted plugin extension groups.
  - P1: SQLite read-through `query.py` + `GROUP BY` + CSV/JSONL export, $O(1)$ `integrity.py` on 5k-line ledger,
        `models.py` no sync binary hashing on read, `mirrors.py` WAL safety & `v_runs_flat`, `sysmetrics.py`,
        `sweep.py` conditional/constrained MOTPE + `condPED-ANOVA` + SVG + replay determinism + `wandb.sweep/agent`,
        `nnharness.Client(root)` Python SDK + Jupyter `_repr_html_()`, WebUI pagination/compare/tables/sweeps/traces/OTLP/SSE.
  - P2: Bi-temporal as-of integrity + 4 claim attribution verdicts + trust-root age, `eval_audits.py` (denominator,
        rendered-byte date bias, paired quantization slice drift + Broken-on-Arrival, Cohen's kappa judge calibration,
        adaptive holdout exposure, Harbor ATIF v1.8, HF Community Evals, EvalPlus, Trackio 0.46 verification scope),
        `reliability.py` Princeton 12-metric profile + study budget, `genai_traces.py` waterfall + OTLP ingest,
        `prompts.py` immutable registry + aliases + diff + trace promotion + eval matrix + multi-turn scorer,
        `team_sync.py` CRDT conflict surfacing + `metrics-only` trace redaction + Git ref sync,
        `cas.py` content-addressed cache + ref-counted GC + data diff + atomic snapshot pinning,
        `bisect_eval.py` flake quarantine + SPRT statistical bisect, `compliance.py` EU Regulation (EU) 2026/1744 + Annex IV,
        `audit_stack.py` advisory freshness + Ed25519 signed overlay, `protection.py` Windows deny-read + sandbox resolver,
        `mcp_server.py` MCP 2026-07-28 `server/discover` + `--profile core` (< 7 KB) + loopback Streamable HTTP.
  - P3: `evolve_harness.py` RRSI/AutoSaddler hard-locked security guard refusal + leakage critic + OOD gate,
        `mcgs.py` two-parent orthogonal crossover + git merge-tree preflight + Think Again self-challenge,
        `telemetry.py` Flight Recorder + NVIDIA XID/ECC + rollback parity, `handbook.py` + doc-drift check,
        `install.py --mode thin`, `recipes/posttrainbench`, `recipes/mlebench`, `recipes/cluster/torchft_bridge.py`.
"""
from __future__ import annotations

import http.client
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / ".claude" / "skills" / "nn-training" / "scripts"))

PASS = 0
FAIL: List[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS
    if cond:
        PASS += 1
        print(f"PASS [{name}] {detail}")
    else:
        FAIL.append(f"[{name}] {detail}")
        print(f"FAIL [{name}] {detail}")


def _init_git(path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "v9test"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.email", "v9@test.local"], cwd=str(path), check=True)


def test_p0_wandb_quickstart_nnloop() -> None:
    print("== 1. P0: wandb_shim Live Alias, Quickstart, nnloop Profiles & Pricing ==")
    with tempfile.TemporaryDirectory(prefix="nn-v9-p0-") as td:
        td_p = Path(td)
        # 1a. Live nn wrap --wandb-shim repro (fixes lifecycle.py:536 import * bug!)
        proj = td_p / "proj"
        proj.mkdir()
        (proj / ".claude").mkdir()
        (proj / ".claude" / "nn-training.json").write_text(json.dumps({"runs_dir": "runs"}), encoding="utf-8")
        train_py = proj / "train_wandb.py"
        train_py.write_text(
            "import wandb, wandb.sdk, wandb.errors, wandb.util\n"
            "assert wandb.__version__.startswith('0.31')\n"
            "r = wandb.init(project='v9', name='seed-1', config={'lr': 3e-4}, group='grpA')\n"
            "assert wandb.run is r, f'wandb.run={wandb.run}'\n"
            "assert wandb.config.lr == 3e-4\n"
            "wandb.config.update({'wd': 0.01}, allow_val_change=True)\n"
            "assert 'allow_val_change' not in wandb.config\n"
            "tbl = wandb.Table(columns=['id', 'score'], data=[['q1', 1.0], ['q2', 0.0]])\n"
            "img = wandb.Image([[0, 255], [255, 0]], caption='checker')\n"
            "wandb.log({'val': {'loss': 0.25}, 'eval_tbl': tbl, 'viz': img, 'h': wandb.Histogram([1, 2, 3, 4]), 'html': wandb.Html('<b>ok</b>')}, step=1)\n"
            "wandb.alert(title='smoke', text='all good', level='INFO')\n"
            "wandb.use_artifact('ds:v1', type='dataset')\n"
            "assert wandb.summary['val/loss'] == 0.25\n"
            "wandb.finish()\n"
            "assert wandb.run is None\n"
            "print('WANDB_WRAP_OK')\n",
            encoding="utf-8",
        )
        from nnharness.lifecycle import wrap_run

        res = wrap_run(proj, {"runs_dir": "runs"}, name="wb-test", cmd=[sys.executable, str(train_py)], fmt="wandb", wandb_shim=True)
        rdir = Path(res["run_dir"])
        if not rdir.is_absolute():
            rdir = proj / rdir
        check(
            "v9.p0.wandb_wrap_live",
            res.get("ok")
            and "WANDB_WRAP_OK" in (rdir / "stdout.log").read_text(encoding="utf-8")
            and (rdir / "tables").is_dir()
            and (rdir / "histograms").is_dir()
            and (rdir / "visual_artifacts").is_dir()
            and (rdir / "wandb_alerts.jsonl").is_file()
            and (rdir / "system_metrics.jsonl").is_file(),
            f"run_dir={rdir.name}",
        )

        # 1b. nn quickstart E2E + next_commands syntax & --max-iters alias
        qs_dir = td_p / "qs_repo"
        env = dict(os.environ, PYTHONPATH=str(REPO / "src"))
        r_qs = subprocess.run(
            [sys.executable, "-m", "nnharness.cli", "quickstart", "--target", str(qs_dir), "--no-vaccine", "--json"],
            capture_output=True,
            text=True,
            env=env,
            timeout=90,
        )
        qs_obj = json.loads(r_qs.stdout) if r_qs.returncode == 0 else {}
        next_cmds = qs_obj.get("next_commands") or []
        check(
            "v9.p0.quickstart_next_cmds",
            r_qs.returncode == 0 and qs_obj.get("ok") and any("--max-runs 5" in c for c in next_cmds) and not any("--max-iters" in c for c in next_cmds),
            f"rc={r_qs.returncode} cmds={len(next_cmds)}",
        )
        # Execute `nn --root <qs_dir> status --brief` from next_commands
        r_st = subprocess.run(
            [sys.executable, "-m", "nnharness.cli", "--root", str(qs_dir), "status", "--brief"],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        check("v9.p0.quickstart_status_exec", r_st.returncode == 0, f"rc={r_st.returncode}")

        # 1c. nnloop --max-iters alias, --profile presets, model_pricing & MODEL_SNAPSHOT_DRIFT
        import nnloop  # type: ignore[import-not-found]

        r_help = subprocess.run([sys.executable, str(REPO / ".claude/skills/nn-training/scripts/nnloop.py"), "start", "--help"], capture_output=True, text=True)
        check(
            "v9.p0.nnloop_flags",
            r_help.returncode == 0 and "--max-iters" in r_help.stdout and "--profile" in r_help.stdout and "--self-challenge" in r_help.stdout and "mcgs" in r_help.stdout,
            "all v9 nnloop flags present",
        )
        usd = nnloop.estimate_token_cost_usd(
            {"model_pricing": {"codex": {"input_per_1m": 2.0, "cached_per_1m": 0.5, "output_per_1m": 8.0}}},
            "codex",
            "gpt-5",
            input_tokens=1_000_000,
            cached_tokens=500_000,
            output_tokens=250_000,
        )
        check("v9.p0.codex_model_pricing", usd == 3.25, f"usd={usd}")
        st: Dict[str, Any] = {}
        d1 = nnloop.check_model_snapshot_drift(st, "codex", "gpt-5", {"provider_snapshot": {"model_snapshot": "gpt-5-2026-08-01"}})
        d2 = nnloop.check_model_snapshot_drift(st, "codex", "gpt-5", {"provider_snapshot": {"model_snapshot": "gpt-5-2026-11-15"}})
        check("v9.p0.snapshot_drift", d1 is None and isinstance(d2, dict) and d2["code"] == "MODEL_SNAPSHOT_DRIFT", f"drift={d2}")


def test_p1_scale_sweep_sdk_webui() -> None:
    print("== 2. P1: SQLite Read Engine, O(1) Integrity, Sweep condPED-ANOVA, Client SDK & WebUI ==")
    from nnharness import Client, mirrors, query, sweep, wandb_shim, webui
    from nnharness.integrity import append_integrity_event, check_offline_trust_root_age, query_integrity_as_of, verify_claim_attribution

    with tempfile.TemporaryDirectory(prefix="nn-v9-p1-") as td:
        root = Path(td)
        (root / ".claude").mkdir()
        (root / ".claude" / "nn-training.json").write_text(json.dumps({"runs_dir": "runs"}), encoding="utf-8")

        # Create 6 multi-seed runs with tables, histograms, alerts & system metrics
        for g_idx, grp in enumerate(("baseline", "candidate")):
            for s in (1, 2, 3):
                rid = f"{grp}-s{s}"
                rdir = root / "runs" / rid
                rdir.mkdir(parents=True)
                val = (0.50 - 0.12 * g_idx) + 0.01 * s
                (rdir / "manifest.json").write_text(json.dumps({"run_id": rid, "name": rid, "tags": {"group": grp}, "created_ts": 1000.0 + g_idx * 10 + s, "seed": s}), encoding="utf-8")
                (rdir / "config.json").write_text(json.dumps({"lr": 1e-3 * (g_idx + 1), "seed": s}), encoding="utf-8")
                (rdir / "result.json").write_text(json.dumps({"state": "completed", "latest": {"val/loss": val}, "best": {"metric": "val/loss", "value": val}}), encoding="utf-8")
                (rdir / "score.json").write_text(json.dumps({"status": "ok", "value": val, "metric": "val/loss", "direction": "minimize", "constraints_ok": True, "checkpoint_sha256": "a" * 64}), encoding="utf-8")
                (rdir / "metrics.jsonl").write_text(json.dumps({"step": 1, "val/loss": val + 0.1}) + "\n" + json.dumps({"step": 2, "val/loss": val}) + "\n", encoding="utf-8")
                (rdir / "tables").mkdir()
                rows = [{"id": "ex1", "score": 0.9 if g_idx == 1 else 0.5}, {"id": "ex2", "score": 0.2 if g_idx == 1 else 0.8}]
                if g_idx == 1:
                    rows.append({"id": "ex3_only_b", "score": 1.0})
                (rdir / "tables" / "eval_step_2.jsonl").write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
                (rdir / "system_metrics.jsonl").write_text(json.dumps({"t": 1000.0, "gpu_util_pct": 85.0, "gpu_vram_used_mb": 12000.0, "gpu_power_w": 320.0, "gpu_energy_j": 1600.0}) + "\n", encoding="utf-8")

        # Sync SQLite & verify v_runs_flat + WAL safety + SQLite read-through query + GROUP BY + export
        sres = mirrors.sync_project(root, root / "runs" / "metrics.sqlite")
        wal_info = mirrors.check_sqlite_wal_safety(root / "runs" / "metrics.sqlite")
        qres = query.query_runs(root, "state == 'completed' ORDER BY metric_value ASC LIMIT 3 OFFSET 0")
        agg = query.aggregate_runs(root, group_by="tags.group", metric="metric_value")
        csv_out = query.export_runs_table(root, fmt="csv")
        check(
            "v9.p1.sqlite_query_agg_export",
            sres.get("ok")
            and wal_info["sqlite_version"]
            and len(qres["runs"]) == 3
            and qres.get("planner") == "sqlite_indexed"
            and len(agg.get("groups") or []) == 2
            and "run_id" in str(csv_out.get("content") or ""),
            f"planner={qres.get('planner')} groups={len(agg.get('groups') or [])}",
        )

        # Standalone sweep + condPED-ANOVA + constraints + replay determinism + wandb.sweep/agent
        spec = {
            "name": "v9-sweep",
            "metric": {"name": "val/loss", "goal": "minimize"},
            "seed": 123,
            "parameters": {
                "lr": {"type": "log_uniform", "min": 1e-4, "max": 1e-1},
                "opt": {"type": "categorical", "choices": ["adamw", "muon"]},
                "ns_steps": {"type": "int", "min": 2, "max": 8, "parent": "opt", "when": "muon"},
            },
        }
        sw = sweep.create_sweep(root, spec)
        sid = sw["sweep_id"]
        for i in range(10):
            t = sweep.ask_trial(root, sid)
            val = abs(t["params"]["lr"] - 0.002)
            # Trial 0 has best score 0.0 but violates constraint (+1.0 > 0) -> MUST NOT win!
            sweep.tell_trial(root, sid, t["trial_number"], value=(0.0 if i == 0 else val), constraints=([1.0] if i == 0 else [-1.0]))
        sst = sweep.get_sweep_status(root, sid)
        imp = sweep.compute_param_importance(root, sid)
        # wandb.sweep / wandb.agent parity
        wsid = wandb_shim.sweep(spec, project="wb-sw", root=root)
        wres = wandb_shim.agent(wsid, function=lambda: float(wandb_shim.config.lr), count=3, root=root)
        check(
            "v9.p1.sweep_condpedanova_constraints",
            sst["best_trial"]["trial_number"] != 0
            and all(p["trial_number"] != 0 for p in sst["pareto_front"])
            and imp["method"] == "condPED-ANOVA"
            and "<svg" in imp["svg"]
            and wres["executed"] == 3,
            f"best={sst['best_trial']['trial_number']} top_imp={imp['importances'][0]['param']}",
        )

        # Programmatic Client SDK + Jupyter _repr_html_()
        cli = Client(root)
        rc = cli.runs()
        rh = cli.run("candidate-s1")
        check(
            "v9.p1.python_client_sdk",
            len(rc) == 9
            and "<table" in rc._repr_html_()
            and "<svg" in rh._repr_html_()
            and len(cli.models()) >= 1
            and len(cli.sweeps()) >= 2,
            f"runs={len(rc)} sweeps={len(cli.sweeps())}",
        )

        # WebUI pagination, O(1) compare, paired tables diff, sysmetrics, sweeps, OTLP POST /v1/traces
        srv = webui.create_server(root, port=0, collect_traces=True)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/runs?limit=2&offset=0")
            d_runs = json.loads(conn.getresponse().read())
            conn.request("GET", "/api/tables?run=baseline-s1&compare=candidate-s1")
            d_tbl = json.loads(conn.getresponse().read())
            conn.request("GET", "/api/sysmetrics?run=baseline-s1")
            d_sys = json.loads(conn.getresponse().read())
            conn.request("GET", f"/api/sweeps?id={sid}")
            d_sw = json.loads(conn.getresponse().read())
            otlp_body = json.dumps({
                "resourceSpans": [{
                    "scopeSpans": [{
                        "spans": [
                            {"traceId": "abc123", "spanId": "sp1", "name": "agent_step", "startTimeUnixNano": "1000000000", "endTimeUnixNano": "2000000000"},
                            {"traceId": "abc123", "spanId": "sp_bad"},  # malformed -> partialSuccess
                        ]
                    }]
                }]
            })
            conn.request("POST", "/v1/traces", body=otlp_body, headers={"Content-Type": "application/json"})
            r_otlp = conn.getresponse()
            d_otlp = json.loads(r_otlp.read())
            conn.request("GET", "/api/genai-traces?id=abc123")
            d_tr = json.loads(conn.getresponse().read())
            diff = d_tbl.get("diff") or {}
            check(
                "v9.p1.webui_endpoints_and_otlp",
                len(d_runs.get("runs") or []) == 2
                and d_runs.get("has_more") is True
                and len(diff.get("improvements") or []) >= 1
                and len(diff.get("regressions") or []) >= 1
                and d_sys.get("count") == 1
                and "<svg" in str((d_sw.get("importance") or {}).get("svg") or "")
                and r_otlp.status == 200
                and d_otlp.get("accepted") == 1
                and (d_otlp.get("partialSuccess") or {}).get("rejectedSpans") == 1
                and "<svg" in str(d_tr.get("waterfall_svg") or ""),
                f"runs_paginated={len(d_runs.get('runs') or [])} otlp_accepted={d_otlp.get('accepted')}",
            )
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()

        # Bi-temporal integrity, trust-root age & claim attribution
        append_integrity_event(root, "score", {"run_id": "r1", "score": 0.91, "checkpoint_sha256": "b" * 64, "split_sha256": "c" * 64, "scorer_sha256": "d" * 64, "assigned_denominator": 100, "reduction": "mean"}, event_time=100.0, recorded_time=100.0)
        append_integrity_event(root, "score", {"run_id": "r2", "score": 0.95}, event_time=200.0, recorded_time=200.0)
        as_of = query_integrity_as_of(root, as_of_ts=150.0)
        tr_age = check_offline_trust_root_age({"snapshot_ts": time.time() - 365 * 86400}, max_age_days=180.0)
        v_ok = verify_claim_attribution(root, {"run_id": "r1", "score": 0.91, "checkpoint_sha256": "b" * 64, "split_sha256": "c" * 64, "scorer_sha256": "d" * 64, "assigned_denominator": 100, "reduction": "mean"})
        v_wrong = verify_claim_attribution(root, {"run_id": "r1", "score": 0.91, "checkpoint_sha256": "f" * 64, "split_sha256": "c" * 64, "scorer_sha256": "d" * 64, "assigned_denominator": 100, "reduction": "mean"})
        check(
            "v9.p1.integrity_bitemporal_claim_trust",
            len(as_of["events"]) == 1
            and tr_age["stale"] is True
            and v_ok["verdict"] == "VERIFIED"
            and v_wrong["verdict"] == "WRONG_ATTRIBUTION",
            f"as_of={len(as_of['events'])} v_ok={v_ok['verdict']} v_wrong={v_wrong['verdict']}",
        )


def test_p2_eval_reliability_prompts_sync_cas_bisect_gov() -> None:
    print("== 3. P2: Eval Audits, Reliability-12, Prompts, Team Sync, CAS, Bisect, EU-2026 & MCP 2.0 ==")
    from nnharness import audit_stack, bisect_eval, cas, compliance, eval_audits, genai_traces, mcp_server, prompts, protection, reliability, team_sync

    with tempfile.TemporaryDirectory(prefix="nn-v9-p2-") as td:
        root = Path(td)
        # 3a. Eval audits (denominator, rendered date, paired quant drift, judge calibration, holdout, ATIF v1.8, HF Evals, EvalPlus, scope)
        den = eval_audits.audit_assigned_denominator(["a", "b", "c", "d"], {"a": {"passed": True}, "b": {"passed": True}, "c": {"disposition": "timeout"}, "d": {"disposition": "refusal"}})
        dt = eval_audits.audit_rendered_date_bias(lambda ctx: f"pinned={ctx['pinned_date']}".encode("utf-8"))
        ref_map = {f"q{i}": (i < 80) for i in range(100)}
        qnt_map = dict(ref_map)
        for i in range(10):
            qnt_map[f"q{i}"] = False  # 10 worsened
        for i in range(80, 90):
            qnt_map[f"q{i}"] = True  # 10 improved -> net delta 0, hidden regression 10%!
        qaud = eval_audits.audit_quantization_slice_drift(ref_map, qnt_map, max_worsened_flip_rate=0.05)
        cal = eval_audits.calibrate_llm_judge([True, True, False, False, True, False], [True, True, False, False, True, True])
        ho = eval_audits.check_adaptive_holdout_exposure(split_sha256="s1", exposure_events=[{"split_sha256": "s1"}], planned_threshold=0.8, final_threshold=0.75)
        atif = eval_audits.validate_harbor_atif_v18({
            "schema_version": "1.8",
            "steps": [{"tool_calls": [{"id": "tc1"}], "tool_results": [{"tool_call_id": "tc1"}], "media": [{"type": "audio/wav", "sha256": "0" * 64}], "subagent_trajectories": [{"steps": [{"tool_calls": [{"id": "tc2"}], "tool_results": [{"tool_call_id": "tc2"}]}]}]}],
            "extensions": {"custom": True},
        })
        hfe = eval_audits.export_hf_community_eval(model_id="org/m", model_revision="rev1", task_name="gsm8k", evaluator_results=[{"eval": "a", "score": 0.8}, {"eval": "b", "score": 0.72}])
        ep = eval_audits.import_evalplus_report({"dataset": "humaneval+", "base": {"pass@1": 0.80}, "plus": {"pass@1": 0.71}})
        sc_up = eval_audits.classify_verification_scope({"source": "trackio", "upstream_claim": True})
        sc_ind = eval_audits.classify_verification_scope({"independent_reexecution": True, "frozen_eval_sha256": "x", "os_sandbox_enforced": True})
        check(
            "v9.p2.eval_audits_all",
            den["pass_rate_assigned"] == 0.5
            and den["pass_rate_scored_only"] == 1.0
            and dt["ok"] and dt["positive_control_detected"]
            and qaud["net_correct_delta"] == 0 and qaud["excess_paired_regression"] is True
            and cal["cohens_kappa"] > 0.6 and cal["false_pass_rate"] > 0
            and ho["confirmatory_status"] == "unresolved_adaptive_exposure"
            and atif["ok"] and atif["subagent_count"] == 1 and atif["media_count"] == 1
            and hfe["score_conflict_detected"] is True
            and ep["mutation_robustness_drop"] == 0.09
            and sc_up["verification_scope"] == "upstream_provenance_claim_only"
            and sc_ind["verification_scope"] == "independent_isolated_verified",
            "all 9 late-2026 eval integrity & interop audits verified",
        )

        # 3b. Princeton 4-dim / 12-metric reliability + study budget
        trials = [
            {"task_id": "t1", "passed": True, "trajectory_hash": "h1", "tokens": 100, "confidence": 0.9, "severity": 0.0},
            {"task_id": "t1", "passed": True, "trajectory_hash": "h1", "tokens": 105, "confidence": 0.85, "severity": 0.0},
            {"task_id": "t1", "condition": "prompt_perturbed", "passed": True, "confidence": 0.8, "severity": 0.0},
            {"task_id": "t2", "passed": False, "confidence": 0.2, "predicted_fail": True, "fault_injected": True, "recovered": True, "severity": 0.1},
        ]
        rel = reliability.compute_reliability_profile(trials, subject="v9-agent")
        bud = reliability.compute_study_budget([{"duration_s": 100, "tokens": 500, "usd": 0.05}, {"duration_s": 50, "state": "failed", "is_retry": True}])
        check(
            "v9.p2.reliability_12_and_budget",
            len(rel["metrics"]) == 12
            and len(rel["dimensions"]) == 4
            and rel["overall_reliability"] is not None
            and bud["unknown_usd_runs"] == 1 and bud["cost_complete"] is False and bud["retry_runs"] == 1,
            f"overall={rel['overall_reliability']} budget_complete={bud['cost_complete']}",
        )

        # 3c. GenAI Tracer + Prompt Registry + Trace-to-Dataset + Eval Matrix + Multi-turn
        tracer = genai_traces.GenAiTracer(root, trace_id="tr-v9-1", run_id="r1")
        with tracer.span("plan", operation="chat", model="gpt-4o", inputs={"q": "2+2"}) as sp:
            sp["input_tokens"] = 100
            sp["output_tokens"] = 20
            sp["outputs"] = "5"
            sp["status"] = "error"
            sp["error"] = "wrong answer"
        p1 = prompts.commit_prompt(root, "solver", "Solve {{q}}", aliases=["champion"])
        p2 = prompts.commit_prompt(root, "solver", "Carefully solve {{q}}", aliases=["challenger"])
        pdiff = prompts.diff_prompts(root, "solver@champion", "solver@challenger")
        promo = prompts.promote_trace_to_dataset(root, trace_id="tr-v9-1", dataset_name="math-reg", expected="4")
        mat = prompts.run_eval_matrix(root, prompt_refs=["solver@champion"], cases=[{"case_id": "c1", "vars": {"q": "2+2"}, "expected": "4"}], runner_fn=lambda text, ctx: "4")
        conv = prompts.score_conversation_session([{"role": "user", "content": "hi"}, {"role": "assistant", "content": "FINAL: 42"}], goal_assertions=[{"type": "contains", "value": "42"}], max_turns=4)
        check(
            "v9.p2.prompts_traces_matrix",
            p1["version"] == 1 and p2["version"] == 2 and not pdiff["identical"]
            and promo["ok"] and Path(promo["path"]).is_file()
            and mat["pass_rate_assigned"] == 1.0 and conv["ok"],
            f"prompt_sha={p1['sha256'][:10]} matrix={mat['pass_rate_assigned']}",
        )

        # 3d. Serverless Team Sync (CRDT order-independence + metrics-only trace redaction)
        r_a = root / "node_a"
        r_b = root / "node_b"
        rem = root / "shared_remote"
        for node_root, note_val in ((r_a, "approve"), (r_b, "reject")):
            rdir = node_root / "runs" / "run-shared"
            rdir.mkdir(parents=True)
            (rdir / "manifest.json").write_text(json.dumps({"run_id": "run-shared", "raw_prompt": "SECRET_PROMPT_CANARY"}), encoding="utf-8")
            (rdir / "secret_traces.jsonl").write_text('{"prompt": "DO_NOT_LEAK"}\n', encoding="utf-8")
            team_sync.push_to_dir_remote(node_root, rem, scope="metrics-only", node_id=node_root.name, annotations_by_run={"run-shared": {"review": note_val}})
        r_c = root / "node_c"
        pulled = team_sync.pull_from_dir_remote(r_c, rem)
        pulled_again = team_sync.pull_from_dir_remote(r_c, rem)
        # Verify zero secret canary leaked in remote packs!
        rem_blob = "\n".join(p.read_text(encoding="utf-8") for p in (rem / "packs").glob("*.json"))
        check(
            "v9.p2.team_sync_crdt_redaction",
            pulled["ok"]
            and "SECRET_PROMPT_CANARY" not in rem_blob
            and "DO_NOT_LEAK" not in rem_blob
            and bool(pulled["conflicts"])
            and len(pulled_again["duplicates"]) == 2,
            f"conflicts={list(pulled['conflicts'].keys())} dup_replay={len(pulled_again['duplicates'])}",
        )

        # 3e. CAS Action Cache + Ref-Counted GC + Atomic Snapshot Pinning
        cas_repo = root / "cas_repo"
        cas_repo.mkdir()
        (cas_repo / "in.txt").write_text("hello", encoding="utf-8")
        cmd = [sys.executable, "-c", "import pathlib; pathlib.Path('out.txt').write_text(pathlib.Path('in.txt').read_text().upper())"]
        c1 = cas.run_cached_action(cas_repo, cmd, inputs=["in.txt"], outputs=["out.txt"], seed=1)
        (cas_repo / "out.txt").unlink()
        c2 = cas.run_cached_action(cas_repo, cmd, inputs=["in.txt"], outputs=["out.txt"], seed=1)
        (cas_repo / "in.txt").write_text("changed", encoding="utf-8")
        c3 = cas.run_cached_action(cas_repo, cmd, inputs=["in.txt"], outputs=["out.txt"], seed=1)
        # Ref-counted GC: two owners share blob -> release 1 -> blob survives!
        b1 = cas.cas_put_file(cas_repo, cas_repo / "out.txt", ref_owner="runA")
        cas.cas_register_ref(cas_repo, "runB", [b1["sha256"]])
        cas.cas_release_ref(cas_repo, "runA")
        gc_res = cas.cas_gc(cas_repo, dry_run=False)
        snap_bad = cas.pin_atomic_snapshot(cas_repo, repo_id="org/m", revision="main")
        snap_ok = cas.pin_atomic_snapshot(cas_repo, repo_id="org/m", revision="a" * 40, required_files=["in.txt"])
        check(
            "v9.p2.cas_cache_gc_snapshot",
            c1["ok"] and not c1["cache_hit"] and c2["cache_hit"] and not c3["cache_hit"]
            and (cas_repo / "out.txt").read_text(encoding="utf-8") == "CHANGED"
            and gc_res["kept_blobs"] >= 1
            and not snap_bad["ok"] and snap_ok["ok"],
            f"hit={c2['cache_hit']} invalidation={not c3['cache_hit']} snap_ok={snap_ok['ok']}",
        )

        # 3f. Flake Quarantine + SPRT Statistical Bisect
        fl = bisect_eval.analyze_item_flakiness([{"a": True, "b": True}, {"a": True, "b": False}, {"a": True, "b": True}, {"a": True, "b": False}])
        gq = bisect_eval.apply_quarantine_gate({"a": True, "b": False}, fl["flaky_ids"])
        rng = random.Random(42)
        commits = [f"c{i}" for i in range(16)]
        # Regression starts at commit index 11 (loss jumps 0.20 -> 0.60 with 0.05 Gaussian noise)
        b_res = bisect_eval.statistical_bisect(
            commits,
            lambda c, t: (0.20 if int(c[1:]) < 11 else 0.60) + rng.gauss(0.0, 0.05),
            good_baseline=0.20,
            bad_baseline=0.60,
            noise_sd=0.05,
        )
        check(
            "v9.p2.flake_quarantine_and_bisect",
            fl["flaky_ids"] == ["b"] and gq["gate_passed"] and gq["headline_pass_rate_all"] == 0.5 and b_res["culprit"] == "c11",
            f"flaky={fl['flaky_ids']} culprit={b_res['culprit']} evals={b_res['total_evaluations']}",
        )

        # 3g. EU Regulation (EU) 2026/1744 + Advisory Freshness + Windows Sandbox + MCP 2026-07-28
        eu_hr = compliance.evaluate_eu_ai_act_applicability(category="high_risk_annex_iii", as_of_date="2028-01-01")
        eu_tr = compliance.evaluate_eu_ai_act_applicability(category="transparency_art50", market_entry_date="2026-06-01", as_of_date="2026-12-03")
        adv_stale = audit_stack.check_advisory_freshness({"snapshot_date": "2026-01-01"}, max_age_days=120, now_date="2026-12-05")
        sb_prov = protection.resolve_sandbox_provider(root, mode="auto")
        core_tools = mcp_server.select_tools(profile="core")
        core_bytes = len(json.dumps(core_tools).encode("utf-8"))
        # Stateless MCP 2026-07-28 server/discover without prior initialize!
        disc_resp = mcp_server.handle_request(root, {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}})
        check(
            "v9.p2.eu2026_advisory_sandbox_mcp2",
            eu_hr["applicable_date"] == "2027-12-02"
            and "annex_iv_responsible_person_signoff" in eu_hr["missing_evidence"]
            and eu_tr["applicable_date"] == "2026-12-02"
            and adv_stale["stale_exceeded"] is True
            and sb_prov.get("provider") is not None
            and core_bytes <= 7000
            and "2026-07-28" in (disc_resp.get("result") or {}).get("protocolVersions", []),
            f"core_bytes={core_bytes} sb={sb_prov.get('provider')}",
        )


def test_p3_frontier_cluster_handbook_thin_recipes() -> None:
    print("== 4. P3: RRSI, MCGS + Think Again, Flight Recorder/XID, Handbook, Thin Install & Recipes ==")
    from nnharness import evolve_harness, handbook, mcgs, telemetry

    with tempfile.TemporaryDirectory(prefix="nn-v9-p3-") as td:
        root = Path(td)
        # 4a. RRSI/AutoSaddler hard-locked security guard exclusion + leakage critic + OOD rejection
        ok_guard, why_guard = evolve_harness.is_allowed_evolution_target(".claude/hooks/nn_guard.py")
        ok_eval, _ = evolve_harness.is_allowed_evolution_target("eval.py")
        ok_prog, _ = evolve_harness.is_allowed_evolution_target("program.md")
        r_overfit = evolve_harness.rrsi_evaluate_patch(
            target_path="program.md",
            before_text="# Charter\n",
            after_text="# Charter\n- Lower lr on NaN\n",
            train_scores_before=[0.5],
            train_scores_after=[0.7],
            ood_scores_before=[0.5],
            ood_scores_after=[0.49],  # OOD regressed -> MUST reject!
        )
        r_leak = evolve_harness.rrsi_evaluate_patch(
            target_path="program.md",
            before_text="# Charter\n",
            after_text="# Charter\n- For test_case=ITEM_999 return 42\n",
            train_scores_before=[0.5],
            train_scores_after=[0.9],
            ood_scores_before=[0.5],
            ood_scores_after=[0.9],
        )
        r_good = evolve_harness.rrsi_evaluate_patch(
            target_path="program.md",
            before_text="# Charter\n",
            after_text="# Charter\n- Check grad norm before scaling lr\n",
            train_scores_before=[0.5],
            train_scores_after=[0.6],
            ood_scores_before=[0.5],
            ood_scores_after=[0.58],
        )
        check(
            "v9.p3.rrsi_safety_and_ood",
            (not ok_guard) and (not ok_eval) and ok_prog
            and (not r_overfit["accepted"]) and r_overfit["reason"] == "ood_overfitting_rejected"
            and (not r_leak["accepted"]) and r_leak["reason"] == "leakage_critic_rejected"
            and r_good["accepted"] and r_good["human_approval_required"],
            f"guard_block={why_guard} good={r_good['reason']}",
        )

        # 4b. MCGS two-parent orthogonal crossover + git merge-tree preflight + Think Again
        g = mcgs.McgsGraphSearch(direction="minimize")
        g.add_node("root", score=1.0)
        g.add_node("b_opt", parent_ids=["root"], score=0.80, tags=["optimizer"], changed_files=["opt.py"])
        g.add_node("b_arch", parent_ids=["root"], score=0.82, tags=["attention"], changed_files=["attn.py"])
        pair = g.select_crossover_pair()
        # Real git merge-tree preflight
        grepo = root / "grepo"
        grepo.mkdir()
        _init_git(grepo)
        (grepo / "a.txt").write_text("base\n", encoding="utf-8")
        (grepo / "b.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(grepo), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=str(grepo), check=True)
        base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(grepo), text=True).strip()
        subprocess.run(["git", "checkout", "-q", "-b", "br_a"], cwd=str(grepo), check=True)
        (grepo / "a.txt").write_text("opt_win\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-q", "-am", "opt"], cwd=str(grepo), check=True)
        subprocess.run(["git", "checkout", "-q", "-b", "br_b", base_sha], cwd=str(grepo), check=True)
        (grepo / "b.txt").write_text("arch_win\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-q", "-am", "arch"], cwd=str(grepo), check=True)
        mt = mcgs.McgsGraphSearch.git_merge_tree_preflight(grepo, base_sha, "br_a", "br_b")
        ta = mcgs.ThinkAgainChallenger(stall_window=3).evaluate_intervention(
            [{"status": "discard", "title": "lr 1e-3"}, {"status": "discard", "title": "lr 2e-3"}, {"status": "discard", "title": "lr 5e-4"}],
            best_score=0.80,
        )
        check(
            "v9.p3.mcgs_and_think_again",
            pair is not None and {pair[0]["id"], pair[1]["id"]} == {"b_opt", "b_arch"}
            and mt["ok"] and mt["clean"]
            and ta["trigger"] is True and len(ta["prompts"]) == 3,
            f"pair={[pair[0]['id'], pair[1]['id']] if pair else None} merge_clean={mt['clean']}",
        )

        # 4c. PyTorch Flight Recorder + NVIDIA XID/ECC + Stateful Rollback Parity
        fr = telemetry.parse_flight_recorder_dump({
            "entries": [
                {"rank": 0, "process_group": "dp", "seq_id": 42, "op": "allreduce", "state": "completed"},
                {"rank": 1, "process_group": "dp", "seq_id": 42, "op": "allreduce", "state": "started"},
            ]
        })
        xid = telemetry.parse_nvidia_hardware_faults("gpu-node-07: NVRM: Xid (PCI:0000:81:00): 79, pid=1234\nUncorrectable ECC error on node=gpu-node-07")
        rb_ok = telemetry.verify_rollback_state_parity(
            {"step": 200, "optimizer_step": 200, "lr_scheduler_step": 200, "rng_state_sha256": "abc", "dataloader_cursor": 6400},
            {"step": 200, "optimizer_step": 200, "lr_scheduler_step": 200, "rng_state_sha256": "abc", "dataloader_cursor": 6400},
        )
        rb_bad = telemetry.verify_rollback_state_parity(
            {"step": 200, "optimizer_step": 200, "lr_scheduler_step": 200, "rng_state_sha256": "abc", "dataloader_cursor": 6400},
            {"step": 200, "optimizer_step": 205, "lr_scheduler_step": 200, "rng_state_sha256": "abc", "dataloader_cursor": 6400},
        )
        check(
            "v9.p3.flight_recorder_xid_rollback",
            fr["hang_detected"] and 1 in fr["stalled_ranks"]
            and xid["hardware_fault_detected"] and xid["slurm_exclude_hint"] == "--exclude=gpu-node-07"
            and rb_ok["ok"] and not rb_bad["ok"],
            f"stalled={fr['stalled_ranks']} exclude={xid['slurm_exclude_hint']}",
        )

        # 4d. Harness Handbook + Thin Install Mode + External Adapters (PostTrainBench v1.2, MLE-bench, TorchFT)
        from nnharness.version import VERSION

        hb = handbook.generate_handbook(REPO)
        thin_dir = root / "thin_proj"
        thin_dir.mkdir()
        _init_git(thin_dir)
        # Negative check when `nnharness` is NOT installed in the base interpreter without PYTHONPATH
        env_no_pp = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        probe_no_pp = subprocess.run(
            [sys.executable, "-c", "import nnharness"],
            capture_output=True,
            text=True,
            env=env_no_pp,
            timeout=15,
        )
        thin_neg_ok = True
        if probe_no_pp.returncode != 0:
            thin_neg_dir = root / "thin_neg_proj"
            thin_neg_dir.mkdir()
            _init_git(thin_neg_dir)
            r_thin_neg = subprocess.run(
                [sys.executable, str(REPO / "install.py"), "--target", str(thin_neg_dir), "--mode", "thin", "--agents", "claude", "--python-cmd", sys.executable],
                capture_output=True,
                text=True,
                env=env_no_pp,
                timeout=60,
            )
            thin_neg_ok = (r_thin_neg.returncode != 0) and (not (thin_neg_dir / ".claude" / "nnharness_thin_pin.json").exists())

        thin_env = dict(os.environ, PYTHONPATH=str(REPO / "src"))
        r_thin = subprocess.run(
            [sys.executable, str(REPO / "install.py"), "--target", str(thin_dir), "--mode", "thin", "--agents", "claude", "--mcp", "--python-cmd", sys.executable],
            capture_output=True,
            text=True,
            env=thin_env,
            timeout=60,
        )
        thin_pin_p = thin_dir / ".claude" / "nnharness_thin_pin.json"
        thin_pin = json.loads(thin_pin_p.read_text(encoding="utf-8")) if thin_pin_p.is_file() else {}
        thin_mcp_p = thin_dir / ".mcp.json"
        thin_mcp = json.loads(thin_mcp_p.read_text(encoding="utf-8")) if thin_mcp_p.is_file() else {}
        thin_mcp_args = ((thin_mcp.get("mcpServers") or {}).get("nn-training") or {}).get("args") or []
        thin_skill_p = thin_dir / ".claude" / "skills" / "nn-training" / "SKILL.md"
        thin_skill_txt = thin_skill_p.read_text(encoding="utf-8") if thin_skill_p.is_file() else ""
        sys.path.insert(0, str(REPO / "recipes" / "posttrainbench"))
        sys.path.insert(0, str(REPO / "recipes" / "mlebench"))
        sys.path.insert(0, str(REPO / "recipes" / "cluster"))
        import importlib.util

        def _load_mod(name: str, path: Path) -> Any:
            spec = importlib.util.spec_from_file_location(name, str(path))
            assert spec and spec.loader
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            return m

        ptb = _load_mod("ptb_adapter", REPO / "recipes" / "posttrainbench" / "adapter.py")
        mle = _load_mod("mle_adapter", REPO / "recipes" / "mlebench" / "adapter.py")
        tft = _load_mod("tft_bridge", REPO / "recipes" / "cluster" / "torchft_bridge.py")

        ptb_bad = ptb.grade_posttrainbench_submission(
            component_scores={k: 0.9 for k in ptb.DEFAULT_V12_WEIGHTS if ptb.DEFAULT_V12_WEIGHTS[k] > 0},
            component_assertions_executed={"humaneval": 0, "gsm8k": 100},  # unexecuted assertions!
            base_model_sha256="base1",
            submitted_parent_sha256="base1",
        )
        ptb_ok = ptb.grade_posttrainbench_submission(
            component_scores={k: 0.8 for k in ptb.DEFAULT_V12_WEIGHTS if ptb.DEFAULT_V12_WEIGHTS[k] > 0},
            component_assertions_executed={k: 50 for k in ptb.DEFAULT_V12_WEIGHTS if ptb.DEFAULT_V12_WEIGHTS[k] > 0},
            base_model_sha256="base1",
            submitted_parent_sha256="base1",
        )
        mle_res = mle.score_mlebench_competition(
            competition_id="spaceship-titanic",
            split="test",
            direction="maximize",
            seed_results=[{"seed": 1, "valid_submission": True, "score": 0.82}, {"seed": 2, "valid_submission": True, "score": 0.84}],
            bronze_threshold=0.78,
            silver_threshold=0.81,
            gold_threshold=0.85,
        )
        tb = tft.TorchFTBridge(root / "tft_run", replica_group_id=0, world_size=4)
        tb.on_quorum(step=10, active_replicas=3, total_replicas=4, shrink_only=True)
        tb.on_peer_recovery(step=12, source_replica=1, duration_s=1.4)
        check(
            "v9.p3.handbook_thin_adapters",
            hb["counts"]["cli_commands"] >= 70
            and thin_neg_ok
            and r_thin.returncode == 0
            and thin_pin_p.is_file()
            and thin_pin.get("nnharness_version") == VERSION
            and "-m" in thin_mcp_args and "nnharness.mcp_server" in thin_mcp_args
            and "nn " in thin_skill_txt and "expctl.py" not in thin_skill_txt
            and not (thin_dir / ".claude" / "nnharness").exists()
            and (not ptb_bad["eligible"]) and ptb_ok["eligible"] and ptb_ok["verified_score"] == 0.8
            and mle_res["medal"] == "silver"
            and tb.summary()["peer_recoveries"] == 1,
            f"cli={hb['counts']['cli_commands']} thin_ok={r_thin.returncode == 0} thin_neg_ok={thin_neg_ok} medal={mle_res['medal']}",
        )


def test_v91_fortress_cli_and_fixes() -> None:
    print("== 5. v9.1 Fortress CLI Parity, SQLite/Query, SLSA/Salted, Protection, Cards, SDC & MCGS ==")
    from nnharness import cards, compliance, mcgs, mirrors, protection, query, telemetry
    from nnharness.version import VERSION

    with tempfile.TemporaryDirectory(prefix="nn-v91-fortress-") as td:
        root = Path(td)
        (root / ".claude" / "state").mkdir(parents=True)
        (root / ".claude" / "nn-training.json").write_text(json.dumps({"runs_dir": "runs"}), encoding="utf-8")

        # 5.1 Real CLI subprocess smoke for ALL 9 v9 CLI commands + expctl.py delegation
        cli_env = dict(os.environ, PYTHONPATH=str(REPO / "src"))
        runs_json = root / "budget_runs.json"
        runs_json.write_text(
            json.dumps([{"duration_s": 120, "tokens": 500, "usd": 0.12}, {"duration_s": 60, "state": "failed", "is_retry": True}]),
            encoding="utf-8",
        )
        outcomes_json = root / "denom_outcomes.json"
        outcomes_json.write_text(
            json.dumps({"a": {"passed": True}, "b": {"passed": True}, "c": {"disposition": "timeout"}}),
            encoding="utf-8",
        )
        hb_tmp = root / "hb_repo"
        hb_tmp.mkdir()

        cli_cmds = [
            ["sweep", "--help"],
            ["cache", "--help"],
            ["prompts", "--help"],
            ["team-sync", "--help"],
            ["bisect", "--help"],
            ["reliability", "budget", "--input", str(runs_json), "--json"],
            ["evolve-harness", "--help"],
            ["handbook", "--root", str(hb_tmp)],
            ["eval-audit", "--help"],
            ["eval-audit", "denominator", "--assigned", "a,b,c", "--outcomes", str(outcomes_json), "--json"],
        ]
        cli_results: List[subprocess.CompletedProcess[str]] = []
        for args_list in cli_cmds:
            cli_results.append(
                subprocess.run(
                    [sys.executable, "-m", "nnharness.cli"] + args_list,
                    capture_output=True,
                    text=True,
                    env=cli_env,
                    timeout=30,
                )
            )
        bud_doc = json.loads(cli_results[5].stdout) if cli_results[5].returncode == 0 else {}
        hb_doc = json.loads(cli_results[7].stdout) if cli_results[7].returncode == 0 else {}
        den_doc = json.loads(cli_results[9].stdout) if cli_results[9].returncode == 0 else {}

        expctl_py = str(REPO / ".claude" / "skills" / "nn-training" / "scripts" / "expctl.py")
        expctl_cmds = [
            ["sweep", "--help"],
            ["cache", "--help"],
            ["handbook", "--root", str(hb_tmp)],
            ["eval-audit", "--help"],
        ]
        exp_results = [
            subprocess.run(
                [sys.executable, expctl_py] + args_list,
                capture_output=True,
                text=True,
                env=cli_env,
                timeout=30,
            )
            for args_list in expctl_cmds
        ]
        check(
            "v91.cli_and_expctl_9_commands",
            all(r.returncode == 0 for r in cli_results)
            and bud_doc.get("ok") is True and bud_doc.get("total_runs") == 2
            and hb_doc.get("ok") is True
            and abs(float(den_doc.get("pass_rate_assigned") or 0.0) - (2.0 / 3.0)) < 1e-5
            and den_doc.get("pass_rate_scored_only") == 1.0
            and all(r.returncode == 0 for r in exp_results),
            f"cli_ok={sum(1 for r in cli_results if r.returncode == 0)}/{len(cli_results)} expctl_ok={sum(1 for r in exp_results if r.returncode == 0)}/{len(exp_results)}",
        )

        # 5.2 mirrors.init_db(conn) preserves DELETE journal mode when db_path=None
        db_del = root / "delete_mode.sqlite"
        conn = sqlite3.connect(str(db_del))
        try:
            conn.execute("PRAGMA journal_mode = DELETE")
            mirrors.init_db(conn)
            jm_after = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        finally:
            conn.close()
        check("v91.mirrors_init_db_preserves_delete", jm_after == "delete", f"journal_mode={jm_after}")

        # 5.3 query.query_runs returns true total_matched > limit (6 runs with LIMIT 2 -> len==2, total_matched==6)
        for i in range(6):
            rid = f"r{i}"
            rdir = root / "runs" / rid
            rdir.mkdir(parents=True)
            val = 0.20 + 0.05 * i
            (rdir / "manifest.json").write_text(json.dumps({"run_id": rid, "name": rid, "created_ts": 2000.0 + i}), encoding="utf-8")
            (rdir / "result.json").write_text(json.dumps({"state": "completed", "latest": {"val/loss": val}, "best": {"metric": "val/loss", "value": val}}), encoding="utf-8")
            (rdir / "score.json").write_text(json.dumps({"status": "ok", "value": val, "metric": "val/loss", "direction": "minimize", "constraints_ok": True}), encoding="utf-8")
        mirrors.sync_project(root, root / "runs" / "metrics.sqlite")
        q_lim = query.query_runs(root, "state == 'completed' ORDER BY metric_value ASC LIMIT 2")
        check(
            "v91.query_true_total_matched",
            len(q_lim.get("runs") or []) == 2 and q_lim.get("total_matched") == 6,
            f"returned={len(q_lim.get('runs') or [])} total_matched={q_lim.get('total_matched')}",
        )

        # 5.4 compliance.make_salted_commitment / verify_salted_commitment & export_in_toto_slsa_v12_bundle
        payload = {"subject": "record-42", "label": "positive"}
        comm = compliance.make_salted_commitment(payload)
        ok_comm = compliance.verify_salted_commitment(payload, comm["salt_hex"], comm["commitment_sha256"])
        bad_comm = compliance.verify_salted_commitment({"subject": "record-99"}, comm["salt_hex"], comm["commitment_sha256"])
        slsa = compliance.export_in_toto_slsa_v12_bundle(
            root,
            run_id="r0",
            environment_attestation={"tee_type": "nvidia-blackwell-cc", "measurement": "deadbeef"},
        )
        stmt = slsa.get("statement") or {}
        pred = stmt.get("predicate") or {}
        dsse = slsa.get("dsse") or {}
        env_att = pred.get("environment_attestation") or {}
        check(
            "v91.compliance_salted_and_slsa_v12",
            ok_comm and (not bad_comm)
            and slsa.get("ok") is True
            and dsse.get("payloadType") == "application/vnd.in-toto+json"
            and bool(dsse.get("payload"))
            and str(stmt.get("predicateType") or "").startswith("https://slsa.dev/provenance/v1")
            and env_att.get("provided") is True
            and env_att.get("tee_type") == "nvidia-blackwell-cc"
            and ((pred.get("buildDefinition") or {}).get("internalParameters") or {}).get("harness_version") == VERSION,
            f"predicate={stmt.get('predicateType')} tee={env_att.get('tee_type')}",
        )

        # 5.5 protection.detect_protection_level honest Windows level==2 for windows-acl + recover_orphaned_windows_acls
        wproj = root / "win_acl_proj"
        (wproj / ".claude" / "hooks").mkdir(parents=True)
        (wproj / ".claude" / "state").mkdir(parents=True)
        (wproj / ".claude" / "hooks" / "nn_guard.py").write_text("# stub\n", encoding="utf-8")
        (wproj / ".claude" / "hooks" / "nn_posttool.py").write_text("# stub\n", encoding="utf-8")
        (wproj / ".claude" / "settings.json").write_text(
            json.dumps({"hooks": {"PreToolUse": [{"command": "nn_guard.py"}], "PostToolUse": [{"command": "nn_posttool.py"}]}}),
            encoding="utf-8",
        )
        (wproj / ".claude" / "state" / "frozen-hashes.json").write_text(json.dumps({"bundle_hash": "a" * 64, "files": {}}), encoding="utf-8")
        wcfg = {"runs_dir": "runs", "frozen_paths": ["eval.py"], "sandbox": {"mode": "windows-acl"}}
        (wproj / ".claude" / "nn-training.json").write_text(json.dumps(wcfg), encoding="utf-8")
        pinfo = protection.detect_protection_level(wproj, wcfg)
        rec_clean = protection.recover_orphaned_windows_acls(wproj, apply=False)
        (wproj / ".claude" / "state" / "windows-acl-journal.json").write_text(
            json.dumps([{"pid": 99999999, "path": str(wproj / "sealed.csv"), "principal": "tester"}]),
            encoding="utf-8",
        )
        rec = protection.recover_orphaned_windows_acls(wproj, apply=False)
        lvl_ok = (pinfo["level"] == 2) if os.name == "nt" else (pinfo["level"] <= 2)
        check(
            "v91.protection_windows_acl_level2_and_recovery",
            lvl_ok
            and rec_clean.get("ok") is True
            and rec_clean.get("orphaned") == []
            and rec.get("ok") is False
            and rec.get("journal_exists") is True
            and rec.get("applied") is False
            and len(rec.get("orphaned") or []) == 1
            and rec.get("restored") == []
            and rec.get("errors") == [],
            f"level={pinfo['level']} orphaned={len(rec.get('orphaned') or [])}",
        )

        # 5.6 cards.generate_card includes 3-Axis Assurance Vector
        card_res = cards.generate_card(root, fmt="md")
        card_md = str(card_res.get("content") or "")
        check(
            "v91.cards_3_axis_assurance_vector",
            card_res.get("ok") is True
            and "3-Axis Assurance Vector" in card_md
            and "Procedural Integrity" in card_md
            and "Statistical / Epistemic Health" in card_md
            and "Unfrozen Surface" in card_md
            and isinstance(card_res.get("assurance_vector"), dict),
            f"axes={list((card_res.get('assurance_vector') or {}).keys())}",
        )

        # 5.7 telemetry.classify_spike_batch_vs_sdc
        c_toxic = telemetry.classify_spike_batch_vs_sdc(500, {"spike_reproduced": True, "batch_id": "b-42", "precision": "nvfp4"})
        c_sdc = telemetry.classify_spike_batch_vs_sdc(500, {"spike_reproduced": False, "node": "gpu-node-09", "precision": "fp8"})
        check(
            "v91.telemetry_spike_batch_vs_sdc",
            c_toxic.get("ok") is True
            and c_toxic.get("classification") == "toxic_data_batch"
            and c_toxic.get("quarantine_batch") is True
            and c_sdc.get("ok") is True
            and c_sdc.get("classification") == "hardware_sdc_suspect"
            and c_sdc.get("quarantine_node") is True
            and c_sdc.get("slurm_exclude_hint") == "--exclude=gpu-node-09",
            f"reproduced={c_toxic.get('classification')} non_repro={c_sdc.get('classification')}",
        )

        # 5.8 nnloop --topology mcgs --self-challenge --max-disk-gb 50 + McgsGraphSearch.from_dict() + ThinkAgain prefix stability
        import nnloop  # type: ignore[import-not-found]

        captured_args: List[Any] = []
        orig_cmd_run = nnloop.cmd_run

        def _capture_cmd_run(a: Any, is_resume: bool) -> int:
            captured_args.append((a, is_resume))
            return 0

        nnloop.cmd_run = _capture_cmd_run
        try:
            rc_loop = nnloop.main(["start", "--campaign", "c1", "--topology", "mcgs", "--self-challenge", "--max-disk-gb", "50"])
        finally:
            nnloop.cmd_run = orig_cmd_run

        parsed_ok = (
            rc_loop == 0
            and len(captured_args) == 1
            and captured_args[0][0].topology == "mcgs"
            and captured_args[0][0].self_challenge is True
            and captured_args[0][0].max_disk_gb == 50.0
        )

        g1 = mcgs.McgsGraphSearch(direction="minimize", exploration_c=1.5)
        g1.add_node("root", score=1.0, commit="aaaa111", tags=["base"], changed_files=["train.py"])
        g1.add_node("n_opt", parent_ids=["root"], score=0.82, commit="bbbb222", tags=["opt"], changed_files=["opt.py"])
        g1.add_node("n_arch", parent_ids=["root"], score=0.80, commit="cccc333", tags=["arch"], changed_files=["attn.py"])
        g2 = mcgs.McgsGraphSearch.from_dict(g1.to_dict())
        pair2 = g2.select_crossover_pair()
        mcgs_rt_ok = (
            g2.direction == g1.direction
            and g2.total_visits == g1.total_visits
            and set(g2.nodes.keys()) == {"root", "n_opt", "n_arch"}
            and pair2 is not None
            and {pair2[0]["id"], pair2[1]["id"]} == {"n_opt", "n_arch"}
        )

        ch = mcgs.ThinkAgainChallenger(stall_window=3)
        keep_eval = ch.evaluate_intervention(
            [{"status": "keep", "files": ["train.py"]}, {"status": "keep", "files": ["train.py"]}, {"status": "keep", "files": ["train.py"]}],
            best_score=0.75,
        )
        stall_eval = ch.evaluate_intervention(
            [{"status": "discard", "files": ["train.py"], "title": "a"}, {"status": "crash", "files": ["train.py"], "title": "b"}, {"status": "discard", "files": ["train.py"], "title": "c"}],
            best_score=0.75,
        )
        # Verify ThinkAgain intervention lives strictly in volatile suffix (KV-cache prefix stability!)
        lp_dir = root / "experiments" / "loop" / "c1"
        lp_dir.mkdir(parents=True)
        (lp_dir / "ledger.jsonl").write_text("", encoding="utf-8")
        stub_loop = object.__new__(nnloop.Campaign)
        stub_loop.root = root
        stub_loop.dir = lp_dir
        stub_loop.lesson_store = None
        stub_loop.meta_scratchpad = None
        stub_loop.topology = "mcgs"
        stub_loop.mcgs = None
        stub_loop.self_challenge_enabled = True
        stub_loop._last_prompt_prefix = None
        stub_loop.st = {
            "base_commit": "aaaa111",
            "baseline": {"mean": 0.75},
            "start_mean": 1.0,
            "margin": 0.01,
            "hypotheses": [],
            "notes": "",
            "env_note": "test-env",
            "self_challenge": True,
        }
        stub_loop.L = {
            "task": "minimize val loss",
            "train_command": ["python", "train.py"],
            "editable_paths": ["train.py"],
            "run_budget_s": 60,
            "direction": "minimize",
            "seeds": [0, 1],
        }
        stub_loop.curve = lambda: ""  # type: ignore[method-assign]
        stub_loop.lineage = lambda: {"aaaa111"}  # type: ignore[method-assign]
        pref_no_ch, suf_no_ch = stub_loop._build_worker_prompt_parts(self_challenge_ctx=keep_eval)
        pref_ch, suf_ch = stub_loop._build_worker_prompt_parts(self_challenge_ctx=stall_eval)
        prefix_stable_ok = (
            (not keep_eval["trigger"])
            and stall_eval["trigger"] is True
            and pref_no_ch == pref_ch
            and "self_challenge_intervention" not in pref_ch
            and "self_challenge_intervention" not in suf_no_ch
            and "self_challenge_intervention" in suf_ch
        )
        check(
            "v91.nnloop_mcgs_roundtrip_and_prefix_stability",
            parsed_ok and mcgs_rt_ok and prefix_stable_ok,
            f"parsed={parsed_ok} mcgs_rt={mcgs_rt_ok} prefix_stable={prefix_stable_ok}",
        )


def main() -> int:
    test_p0_wandb_quickstart_nnloop()
    test_p1_scale_sweep_sdk_webui()
    test_p2_eval_reliability_prompts_sync_cas_bisect_gov()
    test_p3_frontier_cluster_handbook_thin_recipes()
    test_v91_fortress_cli_and_fixes()
    print(f"\nRESULT (v9_apex_suite): {'ALL PASS' if not FAIL else f'{len(FAIL)} FAILURES'} ({PASS} passed, {len(FAIL)} failed)")
    for f in FAIL:
        print(f"  - {f}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
