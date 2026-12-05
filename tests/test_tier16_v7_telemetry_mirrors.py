#!/usr/bin/env python3
"""Tier 16 v7.0.0 Tests — Frontier MFU/HFU/Goodput, Pre-Spike Rollback, WAL Mirrors & Upgraded WebUI.

Covers Pillar 2 & Pillar 4 (pure Python 3.8+ stdlib only):
  1. Dense-peak MFU / HFU / Goodput exact math + sparse-spec rejection (`nnharness.telemetry`)
  2. All 4 bottleneck classifications + synthetic 5x straggler grey-failure & goodput alerts
  3. Rolling MAD `GRAD_NORM_SPIKE` detection + poison-aware K-step rollback + corrupt fallback + batch quarantine
  4. 50-thread WAL SQLite concurrency stress test + metric schema consistency validator (`nnharness.mirrors`)
  5. Crash-isolated tarpit/500/queue-cap mirror, MLflow `<3.18` / AI Gateway / SSRF fencing & `SPLIT_BRAIN_DRIFT`
  6. Upgraded standalone `runlog.py` (`preflight_check`, `record_healthy_checkpoint`, `quarantine_batch`, `log`)
  7. Upgraded `webui.py` + air-gapped static assets (MFU/Goodput, spikes, OSPO audit, mirror drift, zero innerHTML/CDN)
"""
from __future__ import annotations

import ast
import concurrent.futures
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPTS_DIR = ROOT / ".claude" / "skills" / "nn-training" / "scripts"
TOOLS_DIR = ROOT / "tools"
for p in (str(ROOT / "tests"), str(SRC), str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import kitlib  # noqa: E402
import runlog  # noqa: E402
import sync_trackio  # noqa: E402
from nnharness import alerts as mod_alerts  # noqa: E402
from nnharness import integrity as mod_integrity  # noqa: E402
from nnharness import mirrors as mod_mirrors  # noqa: E402
from nnharness import telemetry as mod_tel  # noqa: E402
from nnharness import webui as mod_webui  # noqa: E402

PY = sys.executable


def test_mfu_hfu_goodput_and_bottlenecks(s: kitlib.Suite) -> None:
    print("== 1. Dense-Peak MFU / HFU / Goodput & Bottleneck Classifier ==")

    # 1a. Exact MFU math on H100_SXM5 BF16 (989.5 TFLOPS dense) + HFU checkpointing ratios
    # N=7e9, 6*N = 4.2e10 FLOPs/tok; tok/s = 7067.857 -> achieved = 296.85 TFLOPS -> MFU = 30.00%
    n_params = 7_000_000_000
    tok_s = (0.30 * 989.5 * 1e12) / (6.0 * n_params)
    res_none = mod_tel.compute_mfu_hfu(n_params, tok_s, gpu_model="H100_SXM5", precision="bf16", num_gpus=1, activation_checkpointing="none")
    res_sel = mod_tel.compute_mfu_hfu(n_params, tok_s, gpu_model="H100_SXM5", precision="bf16", num_gpus=1, activation_checkpointing="selective")
    res_full = mod_tel.compute_mfu_hfu(n_params, tok_s, gpu_model="H100_SXM5", precision="bf16", num_gpus=1, activation_checkpointing="full")
    res_attn = mod_tel.compute_mfu_hfu(
        n_params, tok_s, gpu_model="H100_SXM5", precision="bf16", num_gpus=1,
        num_layers=32, seq_len=4096, hidden_dim=4096,
    )
    proj = res_none["savings_projection"]
    s.check(
        res_none["ok"]
        and abs(res_none["mfu"] - 0.30) < 1e-5
        and abs(res_none["hfu"] - 0.30) < 1e-5
        and abs(res_sel["hfu"] - 0.30 * 1.12) < 1e-5
        and abs(res_full["hfu"] - 0.30 * (4.0 / 3.0)) < 1e-5
        and res_full["hfu"] > res_sel["hfu"] > res_none["mfu"]
        and res_attn["mfu"] > res_none["mfu"]
        and res_attn["attention_flops_per_token"] == float(12 * 32 * 4096 * 4096)
        and proj["ok"]
        and abs(proj["target_mfu"] - 0.45) < 1e-6
        and abs(proj["gpu_hour_delta_pct"] - (-33.33)) < 0.05
        and abs(proj["speedup_factor"] - 1.5) < 1e-4,
        f"Exact dense-peak MFU=30.0%, HFU(full)={res_full['hfu_pct']:.2f}% > HFU(sel)={res_sel['hfu_pct']:.2f}% > MFU, 30%->45% = {proj['gpu_hour_delta_pct']}% GPU-h",
        "t16.tel.mfu_hfu_exact",
    )

    # 1b. Dense catalog coverage + GPU alias normalization + explicit 2:4 sparse spec rejection
    res_5090 = mod_tel.compute_mfu_hfu(1e9, 10000.0, gpu_model="NVIDIA GeForce RTX 5090", precision="bf16")
    res_b200 = mod_tel.compute_mfu_hfu(70e9, 5000.0, gpu_model="B200", precision="fp8", num_gpus=8)
    res_mi355 = mod_tel.compute_mfu_hfu(70e9, 5000.0, gpu_model="MI355X", precision="fp4", num_gpus=8)
    res_sparse = mod_tel.compute_mfu_hfu(n_params, tok_s, gpu_model="H100_SXM5", precision="bf16", is_sparse_spec=True)
    rc_sparse = mod_tel.main(["--params", "7e9", "--tokens-per-sec", "7000", "--sparse-spec", "--json"])
    s.check(
        res_5090["ok"] and res_5090["gpu_model"] == "RTX_5090" and res_5090["dense_peak_tflops_per_gpu"] == 209.5
        and res_b200["ok"] and res_b200["dense_peak_tflops_per_gpu"] == 4500.0
        and res_mi355["ok"] and res_mi355["dense_peak_tflops_per_gpu"] == 10000.0
        and res_sparse["ok"] is False
        and "never 2:4 sparse peak" in str(res_sparse.get("error", ""))
        and rc_sparse == 1,
        "Dense GPU catalog (H100/B200/RTX_5090/MI355X) works and is_sparse_spec=True is explicitly rejected (rc=1)",
        "t16.tel.sparse_rejected",
    )

    # 1c. Goodput accounting
    gp_ok = mod_tel.compute_goodput(95.0, 100.0, restart_events=1, rollback_steps=50)
    gp_deg = mod_tel.compute_goodput(78.0, 100.0, restart_events=3)
    gp_col = mod_tel.compute_goodput(52.0, 100.0, restart_events=9, rollback_steps=1200)
    gp_bad = mod_tel.compute_goodput(120.0, 100.0)
    s.check(
        gp_ok["ok"] and gp_ok["status"] == "healthy" and abs(gp_ok["wasted_gpu_hours"] - 5.0) < 1e-6
        and gp_deg["ok"] and gp_deg["status"] == "degraded"
        and gp_col["ok"] and gp_col["status"] == "collapsed" and abs(gp_col["goodput_ratio"] - 0.52) < 1e-6
        and gp_bad["ok"] is False,
        "compute_goodput classifies healthy/degraded/collapsed accurately and rejects valid > total",
        "t16.tel.goodput",
    )

    # 1d. All 4 bottleneck classifications
    b_mem = mod_tel.classify_bottleneck(
        {"compute_ms": 82.0, "comm_ms": 8.0, "data_wait_ms": 5.0, "stall_ms": 5.0},
        gpu_util_pct=94.0,
        tensor_active_pct=22.0,
    )
    b_data = mod_tel.classify_bottleneck(
        {"compute_ms": 55.0, "comm_ms": 10.0, "data_wait_ms": 30.0, "stall_ms": 5.0},
        gpu_util_pct=65.0,
        tensor_active_pct=45.0,
    )
    b_strag = mod_tel.classify_bottleneck(
        {"compute_ms": 70.0, "comm_ms": 15.0, "data_wait_ms": 5.0, "stall_ms": 10.0},
        per_rank_step_ms=[100.0, 102.0, 99.0, 510.0, 101.0, 100.0, 98.0, 103.0],
    )
    b_comm = mod_tel.classify_bottleneck(
        {"compute_ms": 50.0, "comm_ms": 38.0, "data_wait_ms": 4.0, "stall_ms": 8.0},
    )
    b_healthy = mod_tel.classify_bottleneck(
        {"compute_ms": 84.0, "comm_ms": 10.0, "data_wait_ms": 4.0, "stall_ms": 2.0},
        gpu_util_pct=96.0,
        tensor_active_pct=78.0,
        per_rank_step_ms=[100.0, 102.0, 101.0, 99.0],
    )
    s.check(
        b_mem["bottleneck"] == "memory_bound_unfused_ops"
        and any("Liger" in r or "torch.compile" in r for r in b_mem["recommendations"])
        and b_data["bottleneck"] == "dataloader_starvation"
        and any("msc://" in r or "prefetch" in r for r in b_data["recommendations"])
        and b_strag["bottleneck"] == "comm_straggler_or_hang" and b_strag["straggler_rank"] == "3" and b_strag["straggler_ratio"] > 5.0
        and b_comm["bottleneck"] == "comm_straggler_or_hang"
        and b_healthy["bottleneck"] == "healthy_compute_bound",
        f"classify_bottleneck distinguishes all 4 classes (5x straggler rank={b_strag['straggler_rank']} ratio={b_strag['straggler_ratio']}x)",
        "t16.tel.bottleneck_4classes",
    )


def test_grad_norm_rollback_and_v7_alerts(s: kitlib.Suite) -> None:
    print("== 2. Grad-Norm Spike Detection, Poison-Aware K-Step Rollback & v7 Alerts ==")
    with tempfile.TemporaryDirectory(prefix="nn-t16-rb-") as td:
        root = Path(td)
        (root / ".claude" / "state").mkdir(parents=True)
        (root / ".claude" / "nn-training.json").write_text(
            json.dumps({"runs_dir": "runs", "metric": {"name": "val/loss", "direction": "minimize"}}),
            encoding="utf-8",
        )

        # Run 1: pre-divergence grad_norm spike (loss still flat/normal!) + healthy checkpoints + 1 corrupt ckpt
        r1 = root / "runs" / "r1-spike"
        (r1 / "ckpt").mkdir(parents=True)
        lines: List[str] = []
        for i in range(36):
            step = i * 10
            gn = 1.0 + ((i % 3) - 1) * 0.04
            loss = 2.0 - 0.01 * i
            bid = f"shard0-b{step:04d}"
            if step == 350:
                gn = 18.5  # huge pre-divergence grad_norm spike while loss is still 1.65!
                bid = "shard3-toxic-0350"
            lines.append(json.dumps({
                "t": 1700000000.0 + step,
                "step": step,
                "train/loss": round(loss, 4),
                "grad_norm": round(gn, 4),
                "batch_id": bid,
            }))
        (r1 / "metrics.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

        # Write 4 checkpoints: step 200 (valid), step 240 (corrupted on disk!), step 320 (poison window), step 360 (post-spike)
        hc_rows: List[str] = []
        for st, payload, corrupt in (
            (100, b"ckpt-step-100-healthy", False),
            (200, b"ckpt-step-200-healthy-verified", False),
            (240, b"ckpt-step-240-original-bytes", True),
            (320, b"ckpt-step-320-inside-k-window", False),
            (360, b"ckpt-step-360-post-spike-poisoned", False),
        ):
            cp = r1 / "ckpt" / f"step_{st:04d}.pt"
            cp.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            if corrupt:
                # 1-byte bit-rot after recording SHA-256 -> plan_rollback MUST skip step 240 and select step 200!
                cp.write_bytes(payload[:-1] + b"X")
            hc_rows.append(json.dumps({
                "schema": "nnharness.healthy_checkpoint/v1",
                "run_id": "r1-spike",
                "path": f"ckpt/step_{st:04d}.pt",
                "step": st,
                "sha256": digest,
                "grad_norm": 1.0,
            }))
        (r1 / "healthy_checkpoints.jsonl").write_text("\n".join(hc_rows) + "\n", encoding="utf-8")

        # Verify rolling MAD spike detector directly + via alerts.scan_alerts()
        clean_det = mod_tel.detect_grad_norm_spike([1.0 + ((i % 3) - 1) * 0.03 for i in range(30)])
        spike_det = mod_tel.detect_grad_norm_spike([1.0 + ((i % 3) - 1) * 0.03 for i in range(25)] + [14.2])
        s.check(
            clean_det["spiked"] is False
            and spike_det["spiked"] is True
            and spike_det["first_spike"]["index"] == 25
            and spike_det["max_z"] > 50.0,
            f"detect_grad_norm_spike has 0 false positives on normal jitter and catches pre-divergence spike (z={spike_det['max_z']})",
            "t16.tel.grad_norm_spike_det",
        )

        # Execute poison-aware K=100 rollback -> must skip corrupt step 240, reject 320/360, select step 200, quarantine toxic batch & anchor integrity.jsonl
        rb = mod_tel.plan_rollback(root, r1, k_steps=100, execute=True)
        q_lines = [json.loads(ln) for ln in (r1 / "quarantined_batches.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        chain_rows = [json.loads(ln) for ln in (root / mod_integrity.INTEGRITY_REL).read_text(encoding="utf-8").splitlines() if ln.strip()]
        chain_ok = mod_integrity.verify_chain(root).get("ok", False) if hasattr(mod_integrity, "verify_chain") else True
        s.check(
            rb["ok"] is True
            and rb["status"] == "executed"
            and rb["spike_step"] == 350
            and rb["selected_checkpoint"]["step"] == 200
            and len(rb["rejected_candidates"]) == 1 and rb["rejected_candidates"][0]["step"] == 240
            and any(q["batch_id"] == "shard3-toxic-0350" for q in q_lines)
            and any(r.get("event") == "rollback" and r.get("data", {}).get("selected_step") == 200 for r in chain_rows)
            and chain_ok,
            "plan_rollback(k_steps=100, execute=True) skipped corrupt step 240, avoided poisoned >=251, selected step 200, quarantined batch & anchored integrity.jsonl",
            "t16.tel.poison_aware_rollback",
        )

        # Run 2: synthetic 5x straggler rank + Goodput collapse -> alerts must emit GREY_FAILURE_HANG & GOODPUT_COLLAPSE
        r2 = root / "runs" / "r2-straggler"
        r2.mkdir(parents=True)
        (r2 / "metrics.jsonl").write_text(
            json.dumps({"t": 1700001000.0, "step": 10, "train/loss": 1.8, "per_rank_step_ms": [100.0, 101.0, 99.0, 520.0]}) + "\n",
            encoding="utf-8",
        )
        (r2 / "result.json").write_text(
            json.dumps({"state": "completed", "valid_gpu_hours": 4.0, "total_gpu_hours": 10.0}),
            encoding="utf-8",
        )

        # Run 3: active GPU >= 80% with collapsed Tensor Core active <= 15% -> GREY_FAILURE_HANG
        r3 = root / "runs" / "r3-grey-tensor"
        r3.mkdir(parents=True)
        (r3 / "metrics.jsonl").write_text(
            json.dumps({"t": 1700002000.0, "step": 1, "gpu_util_pct": 94.0, "tensor_active_pct": 7.0}) + "\n"
            + json.dumps({"t": 1700002010.0, "step": 2, "gpu_util_pct": 96.0, "tensor_active_pct": 6.0}) + "\n",
            encoding="utf-8",
        )

        al_res = mod_alerts.scan_alerts(root)
        codes_by_run = {(a["run_id"], a["code"]) for a in al_res["alerts"]}
        s.check(
            ("r1-spike", "GRAD_NORM_SPIKE") in codes_by_run
            and ("r2-straggler", "GREY_FAILURE_HANG") in codes_by_run
            and ("r2-straggler", "GOODPUT_COLLAPSE") in codes_by_run
            and ("r3-grey-tensor", "GREY_FAILURE_HANG") in codes_by_run,
            f"alerts.scan_alerts detects GRAD_NORM_SPIKE, 5x straggler & idle-tensor GREY_FAILURE_HANG, and GOODPUT_COLLAPSE ({sorted((str(r), str(c)) for r, c in codes_by_run)})",
            "t16.alerts.v7_telemetry_alerts",
        )


def test_wal_sqlite_concurrency_and_schema(s: kitlib.Suite) -> None:
    print("== 3. 50-Thread WAL SQLite Concurrency Stress & Metric Schema Validator ==")
    with tempfile.TemporaryDirectory(prefix="nn-t16-wal-") as td:
        root = Path(td)
        (root / ".claude").mkdir(parents=True)
        (root / ".claude" / "nn-training.json").write_text(json.dumps({"runs_dir": "runs"}), encoding="utf-8")

        for i in range(6):
            rdir = root / "runs" / f"run-{i:02d}"
            rdir.mkdir(parents=True)
            (rdir / "manifest.json").write_text(json.dumps({"run_id": f"run-{i:02d}", "name": f"r{i}", "seed": i}), encoding="utf-8")
            (rdir / "metrics.jsonl").write_text(
                json.dumps({"t": 1700000000.0 + i, "step": 0, "train/loss": 2.0 - 0.1 * i}) + "\n"
                + json.dumps({"t": 1700000010.0 + i, "step": 10, "train/loss": 1.2 - 0.05 * i}) + "\n",
                encoding="utf-8",
            )
            (rdir / "score.json").write_text(
                json.dumps({"status": "ok", "metric": "val/loss", "direction": "minimize", "value": 1.1 - 0.05 * i}),
                encoding="utf-8",
            )

        db_p = root / "runs" / "metrics.sqlite"

        # 50 concurrent threads simultaneously syncing + reading leaderboard in WAL mode
        errors: List[str] = []

        def _worker(wid: int) -> bool:
            try:
                res = mod_mirrors.sync_project(root, db_p)
                lb = mod_mirrors.query_leaderboard(db_p, limit=10)
                return bool(res.get("ok")) and len(lb) == 6 and res.get("journal_mode") == "wal"
            except Exception as exc:  # noqa: BLE001
                errors.append(f"w{wid}: {type(exc).__name__}: {exc}")
                return False

        with concurrent.futures.ThreadPoolExecutor(max_workers=50) as pool:
            oks = list(pool.map(_worker, range(50)))

        conn = sqlite3.connect(str(db_p))
        try:
            jm = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            n_runs = int(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
            n_steps = int(conn.execute("SELECT COUNT(*) FROM metric_steps").fetchone()[0])
        finally:
            conn.close()

        s.check(
            all(oks) and len(errors) == 0 and jm == "wal" and n_runs == 6 and n_steps == 12,
            f"50-thread WAL SQLite stress test passed with 0 lock errors (journal_mode={jm}, runs={n_runs}, steps={n_steps})",
            "t16.mirrors.wal_50threads",
        )

        # Schema drift validator: clean DB passes, dynamic string/numeric type drift + naming collision caught
        clean_schema = mod_mirrors.validate_metric_schema(db_p)
        r_drift = root / "runs" / "run-06-drift"
        r_drift.mkdir(parents=True)
        (r_drift / "manifest.json").write_text(json.dumps({"run_id": "run-06-drift", "name": "drift"}), encoding="utf-8")
        (r_drift / "metrics.jsonl").write_text(
            json.dumps({"t": 1700000100.0, "step": 0, "train/loss": "unexpected_text_label", "train_loss": 1.5}) + "\n",
            encoding="utf-8",
        )
        mod_mirrors.sync_project(root, db_p)
        bad_schema = mod_mirrors.validate_metric_schema(db_p)
        s.check(
            clean_schema["ok"] is True
            and bad_schema["ok"] is False
            and any(c["metric_key"] == "train/loss" for c in bad_schema["type_conflicts"])
            and any("train/loss" in w["variants"] and "train_loss" in w["variants"] for w in bad_schema["naming_warnings"]),
            "validate_metric_schema passes on consistent runs and catches type drift + slash/underscore key collisions",
            "t16.mirrors.schema_validator",
        )


def test_crash_isolated_mlflow_trackio_and_drift(s: kitlib.Suite) -> None:
    print("== 4. Crash-Isolated Mirrors, MLflow CVE/SSRF Fence & Split-Brain Drift Audit ==")
    with tempfile.TemporaryDirectory(prefix="nn-t16-mir-") as td:
        root = Path(td)
        (root / ".claude" / "state").mkdir(parents=True)
        (root / ".claude" / "nn-training.json").write_text(json.dumps({"runs_dir": "runs"}), encoding="utf-8")
        mod_integrity.append_integrity_event(root, "score", {"run_id": "r1-good", "value": 1.25})

        for idx, (rid, st, sc) in enumerate((
            ("r1-good", "completed", 1.25),
            ("r2-good", "completed", 1.18),
            ("r3-fail", "failed", None),
            ("r4-extra", "completed", 1.30),
            ("r5-extra", "completed", 1.35),
        )):
            rd = root / "runs" / rid
            rd.mkdir(parents=True)
            (rd / "manifest.json").write_text(json.dumps({"run_id": rid, "name": rid, "seed": idx}), encoding="utf-8")
            (rd / "metrics.jsonl").write_text(json.dumps({"t": 1700000000.0 + idx, "step": 1, "train/loss": 1.5}) + "\n", encoding="utf-8")
            (rd / "result.json").write_text(json.dumps({"state": st, "duration_s": 5.0}), encoding="utf-8")
            if sc is not None:
                (rd / "score.json").write_text(
                    json.dumps({
                        "status": "ok",
                        "metric": "val/bpb",
                        "direction": "minimize",
                        "value": sc,
                        "checkpoint_sha256": f"sha_{rid}",
                        "constraints_ok": True,
                    }),
                    encoding="utf-8",
                )
        (root / "runs" / "r1-good" / "attestation.json.sig").write_text("-----BEGIN SSH SIGNATURE-----\n", encoding="utf-8")

        db_p = root / "runs" / "metrics.sqlite"
        sync_res = sync_trackio.sync_project(root, db_p)
        s.check(sync_res["ok"] and sync_res["runs_synced"] == 5, "sync_trackio shim delegates cleanly to WAL mirrors", "t16.mirrors.shim_compat")

        # 4a. MLflow SSRF & CVE fencing (must block BEFORE any transport call!)
        called_on_blocked = [0]

        def _should_never_run(method: str, url: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            called_on_blocked[0] += 1
            return {}

        b_meta = mod_mirrors.push_to_mlflow(db_p, "http://169.254.169.254/latest/meta-data/", allow_loopback=True, server_version="3.18.0", transport_fn=_should_never_run)
        b_priv = mod_mirrors.push_to_mlflow(db_p, "http://10.0.0.12:5000", allow_loopback=True, server_version="3.18.0", transport_fn=_should_never_run)
        b_loop = mod_mirrors.push_to_mlflow(db_p, "http://127.0.0.1:5000", allow_loopback=False, server_version="3.18.0", transport_fn=_should_never_run)
        b_file = mod_mirrors.push_to_mlflow(db_p, "file:///etc/passwd", allow_loopback=True, server_version="3.18.0", transport_fn=_should_never_run)
        b_old = mod_mirrors.push_to_mlflow(db_p, "http://127.0.0.1:5000", allow_loopback=True, server_version="3.17.9", transport_fn=_should_never_run)
        b_gw = mod_mirrors.push_to_mlflow(db_p, "http://127.0.0.1:5000", allow_loopback=True, server_version="3.18.0", ai_gateway_enabled=True, transport_fn=_should_never_run)
        b_wh = mod_mirrors.push_to_mlflow(db_p, "http://127.0.0.1:5000", allow_loopback=True, server_version="3.18.0", webhooks_enabled=True, transport_fn=_should_never_run)
        b_cgnat = mod_mirrors.push_to_mlflow(db_p, "http://100.64.0.1/", allow_loopback=True, server_version="3.18.0", transport_fn=_should_never_run)
        # Wave 5.5 SSRF regression: RFC 6598 CGNAT (100.64.0.0/10) blocked + [::ffff:127.0.0.1] loopback parity
        fb_cgnat_ok, _ = mod_mirrors._validate_remote_uri_ssrf_fallback("http://100.64.0.1/", allow_loopback=True)
        fb_cgnat_v6_ok, _ = mod_mirrors._validate_remote_uri_ssrf_fallback("http://[::ffff:100.64.0.1]:5000", allow_loopback=True)
        fb_v6_loop_deny, _ = mod_mirrors._validate_remote_uri_ssrf_fallback("http://[::ffff:127.0.0.1]:5000", allow_loopback=False)
        fb_v6_loop_allow, _ = mod_mirrors._validate_remote_uri_ssrf_fallback("http://[::ffff:127.0.0.1]:5000", allow_loopback=True)
        fb_nat64_meta, _ = mod_mirrors._validate_remote_uri_ssrf_fallback("http://[64:ff9b::169.254.169.254]/", allow_loopback=True)
        fb_6to4_cgnat, _ = mod_mirrors._validate_remote_uri_ssrf_fallback("http://[2002:6440:0001::]/", allow_loopback=True)
        pub_cgnat_ok, _ = mod_mirrors.validate_remote_uri_ssrf("http://100.64.0.1/", allow_loopback=True)
        pub_v6_loop_deny, _ = mod_mirrors.validate_remote_uri_ssrf("http://[::ffff:127.0.0.1]:5000", allow_loopback=False)
        pub_v6_loop_allow, _ = mod_mirrors.validate_remote_uri_ssrf("http://[::ffff:127.0.0.1]:5000", allow_loopback=True)
        s.check(
            called_on_blocked[0] == 0
            and all(x.get("blocked") is True and x.get("ok") is False for x in (b_meta, b_priv, b_loop, b_file, b_old, b_gw, b_wh, b_cgnat))
            and "CVE-2026-53995" in str(b_old.get("error", ""))
            and "CVE-2026-142248" in str(b_gw.get("error", ""))
            and "CVE-2026-64849" in str(b_wh.get("error", ""))
            and fb_cgnat_ok is False and fb_cgnat_v6_ok is False
            and fb_nat64_meta is False and fb_6to4_cgnat is False
            and fb_v6_loop_deny is False and fb_v6_loop_allow is True
            and pub_cgnat_ok is False and pub_v6_loop_deny is False and pub_v6_loop_allow is True,
            "MLflow security gate & SSRF fallback block CGNAT 100.64.0.1, metadata/private/loopback/NAT64/6to4, allow [::ffff:127.0.0.1] only with allow_loopback=True, and block CVEs with 0 transport calls",
            "t16.mirrors.mlflow_cve_ssrf_fence",
        )

        # 4b. Crash-isolated tarpit (timeout) + HTTP 500 + bounded max_queue overflow watermark
        def _tarpit_transport(method: str, url: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            if "experiments/get-by-name" in url:
                return {"experiment": {"experiment_id": "1"}}
            time.sleep(2.0)
            return {}

        t0 = time.perf_counter()
        tarpit_res = mod_mirrors.push_to_mlflow(
            db_p, "http://127.0.0.1:5000",
            run_ids=["r1-good"],
            allow_loopback=True,
            server_version="3.18.0",
            ai_gateway_enabled=False,
            timeout_s=0.06,
            transport_fn=_tarpit_transport,
        )
        tarpit_elapsed = time.perf_counter() - t0

        def _http500_transport(method: str, url: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            if "experiments/get-by-name" in url:
                return {"experiment": {"experiment_id": "1"}}
            raise RuntimeError("HTTP 500 Internal Server Error")

        err500_res = mod_mirrors.push_to_mlflow(
            db_p, "http://127.0.0.1:5000",
            run_ids=["r1-good"],
            allow_loopback=True,
            server_version="3.18.0",
            ai_gateway_enabled=False,
            timeout_s=0.5,
            transport_fn=_http500_transport,
        )

        sent_calls: List[Dict[str, Any]] = []

        def _ok_transport(method: str, url: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            sent_calls.append({"method": method, "url": url, "payload": payload})
            if "experiments/get-by-name" in url:
                return {"experiment": {"experiment_id": "42"}}
            if "runs/create" in url:
                return {"run": {"info": {"run_id": f"mlf-{len(sent_calls)}"}}}
            return {}

        qcap_res = mod_mirrors.push_to_mlflow(
            db_p, "http://127.0.0.1:5000",
            allow_loopback=True,
            server_version="3.18.0",
            ai_gateway_enabled=False,
            max_queue=2,
            root=root,
            transport_fn=_ok_transport,
        )
        # Subsequent full push pushes remaining 3 and skips the 2 already pushed (idempotent!)
        full_res = mod_mirrors.push_to_mlflow(
            db_p, "http://127.0.0.1:5000",
            allow_loopback=True,
            server_version="3.18.0",
            ai_gateway_enabled=False,
            max_queue=50,
            root=root,
            transport_fn=_ok_transport,
        )
        repeat_res = mod_mirrors.push_to_mlflow(
            db_p, "http://127.0.0.1:5000",
            allow_loopback=True,
            server_version="3.18.0",
            ai_gateway_enabled=False,
            root=root,
            transport_fn=_ok_transport,
        )
        r1_create = next(
            c["payload"] for c in sent_calls
            if "runs/create" in c["url"] and (c["payload"] or {}).get("run_name") == "r1-good"
        )
        r1_tags = {t["key"]: t["value"] for t in r1_create["tags"]}
        s.check(
            tarpit_res["ok"] is False and tarpit_res["timed_out"] == 1 and tarpit_res["dropped_events"] >= 1 and tarpit_elapsed < 1.0
            and err500_res["ok"] is False and err500_res["failed"] == 1
            and qcap_res["pushed"] == 2 and qcap_res["dropped_events"] == 3
            and full_res["ok"] is True and full_res["pushed"] == 3 and full_res["skipped"] == 2
            and repeat_res["ok"] is True and repeat_res["pushed"] == 0 and repeat_res["skipped"] == 5
            and r1_tags.get("nnharness.authoritative") == "local"
            and r1_tags.get("nnharness.verified_score") == "1.25"
            and r1_tags.get("nnharness.ed25519_signed") == "true"
            and bool(r1_tags.get("nnharness.integrity_chain_tip")),
            f"Crash-isolated mirror survived tarpit ({tarpit_elapsed*1000:.0f}ms), HTTP 500, queue cap (dropped=3), and pushed verified/signed MLflow tags idempotently",
            "t16.mirrors.isolation_and_mlflow_push",
        )

        # 4c. Trackio SIGTERM flag verification
        os.environ.pop("TRACKIO_HANDLE_SIGTERM", None)
        tr_miss = mod_mirrors.push_to_trackio(db_p, "demo-proj")
        s.check(
            os.environ.get("TRACKIO_HANDLE_SIGTERM") == "1" and tr_miss["ok"] is False and "trackio" in tr_miss["error"],
            "push_to_trackio enables TRACKIO_HANDLE_SIGTERM=1 and fails gracefully when trackio is not installed",
            "t16.mirrors.trackio_sigterm",
        )

        # 4d. Split-brain drift audit: UI alters r1-good score, flips r3-fail -> FINISHED, adds phantom run
        local_r1_before = (root / "runs" / "r1-good" / "score.json").read_text(encoding="utf-8")
        remote_snapshot = [
            {
                "info": {"run_id": "mlf-1", "run_name": "r1-good", "status": "FINISHED"},
                "data": {
                    "metrics": [{"key": "verified/val/bpb", "value": 0.99}],  # edited in remote UI!
                    "tags": [
                        {"key": "nnharness.run_id", "value": "r1-good"},
                        {"key": "nnharness.checkpoint_sha256", "value": "tampered_sha"},
                    ],
                },
            },
            {
                "run_id": "r3-fail",
                "status": "FINISHED",  # edited failed -> finished in remote UI!
            },
            {
                "run_id": "phantom-ui-run",
                "status": "FINISHED",
                "verified_score": 0.5,
            },
        ]
        drift_rep = mod_mirrors.audit_mirror_drift(root, db_p, remote_snapshot, write_state=True)
        local_r1_after = (root / "runs" / "r1-good" / "score.json").read_text(encoding="utf-8")
        kinds = {f["kind"] for f in drift_rep["findings"]}
        al_after_drift = mod_alerts.scan_alerts(root)
        s.check(
            drift_rep["ok"] is False
            and drift_rep["has_drift"] is True
            and {"score_mismatch", "checkpoint_sha_mismatch", "status_mismatch", "phantom_remote_run"}.issubset(kinds)
            and local_r1_before == local_r1_after
            and any(a["code"] == "SPLIT_BRAIN_DRIFT" for a in al_after_drift["alerts"]),
            f"audit_mirror_drift flags SPLIT_BRAIN_DRIFT ({sorted(kinds)}) without mutating local truth & surfaces alert",
            "t16.mirrors.split_brain_drift",
        )


def test_upgraded_standalone_runlog(s: kitlib.Suite) -> None:
    print("== 5. Upgraded Standalone runlog.py (Zero-Import Preflight & Rollback Hooks) ==")
    # 5a. Assert zero nnharness imports in runlog.py (must remain 100% copy-paste standalone!)
    rl_src = (SCRIPTS_DIR / "runlog.py").read_text(encoding="utf-8")
    tree = ast.parse(rl_src)
    bad_imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if "nnharness" in alias.name:
                    bad_imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module and "nnharness" in node.module:
                bad_imports.append(node.module)
    s.check(len(bad_imports) == 0, "runlog.py remains 100% standalone with zero nnharness imports", "t16.runlog.standalone")

    # Minimal pure-Python mock model/optimizer/loss for deterministic cross-platform tests
    class _Param:
        def __init__(self, val: float, req_grad: bool = True) -> None:
            self.val = float(val)
            self.requires_grad = req_grad
            self.grad = 0.0

        def numel(self) -> int:
            return 1

        def detach(self) -> "_Param":
            return self

        def clone(self) -> "_Param":
            return _Param(self.val, self.requires_grad)

        def __sub__(self, other: "_Param") -> "_Param":
            return _Param(self.val - other.val, False)

        def abs(self) -> "_Param":
            return _Param(abs(self.val), False)

        def max(self) -> float:
            return self.val

    class _Loss:
        def __init__(self, val: float, params: List[_Param]) -> None:
            self._v = float(val)
            self._params = params

        def item(self) -> float:
            return self._v

        def backward(self) -> None:
            for p in self._params:
                if p.requires_grad:
                    p.grad = 1.0

    class _Model:
        def __init__(self, init_loss: float = 6.9, drop_per_step: float = 0.4) -> None:
            self.w = _Param(1.0, True)
            self.init_loss = init_loss
            self.drop_per_step = drop_per_step
            self.calls = 0

        def named_parameters(self) -> List[Any]:
            return [("w", self.w)]

        def __call__(self, batch: Any) -> _Loss:
            val = max(0.1, self.init_loss - self.drop_per_step * self.calls)
            self.calls += 1
            return _Loss(val, [self.w])

    class _Opt:
        def __init__(self, m: _Model) -> None:
            self.m = m

        def zero_grad(self) -> None:
            self.m.w.grad = 0.0

        def step(self) -> None:
            self.m.w.val -= 0.1 * self.m.w.grad

    with tempfile.TemporaryDirectory(prefix="nn-t16-rl-") as td:
        tmp = Path(td)
        ckpt_ok_dir = tmp / "ckpts_ok"
        not_a_dir = tmp / "regular_file.txt"
        not_a_dir.write_text("file", encoding="utf-8")

        # 5b. Healthy pass with vocab_size=1000 (ln(1000)=6.907), overfit=3, valid labels, writable ckpt_dir, pad==eos warning
        m_ok = _Model(init_loss=6.9, drop_per_step=0.5)
        rep_ok = runlog.preflight_check(
            m_ok, _Opt(m_ok), lambda out, _b: out, {"x": [1, 2], "labels": [10, 20, -100]},
            vocab_size=1000,
            check_overfit_steps=3,
            ckpt_dir=ckpt_ok_dir,
            min_free_disk_gb=0.0001,
            pad_id=2,
            eos_id=2,
            strict=True,
        )

        # 5c. All -100 labels -> fails
        m_lbl = _Model(init_loss=6.9)
        rep_lbl = runlog.preflight_check(
            m_lbl, _Opt(m_lbl), lambda out, _b: out, [1, 2],
            labels=[[-100, -100], [-100, -100]],
            strict=False,
        )

        # 5d. Bad step-0 CE vs -ln(1/V) (loss=45.0 >> ln(1000)=6.9) -> fails
        m_ce = _Model(init_loss=45.0)
        rep_ce = runlog.preflight_check(
            m_ce, _Opt(m_ce), lambda out, _b: out, [1, 2],
            vocab_size=1000,
            strict=False,
        )

        # 5e. Overfit check fails when loss does not drop
        m_flat = _Model(init_loss=6.9, drop_per_step=0.0)
        rep_flat = runlog.preflight_check(
            m_flat, _Opt(m_flat), lambda out, _b: out, [1, 2],
            check_overfit_steps=3,
            strict=False,
        )

        # 5f. Unwritable ckpt_dir (regular file) & impossible free disk headroom -> fails
        m_disk = _Model(init_loss=6.9)
        rep_disk = runlog.preflight_check(
            m_disk, _Opt(m_disk), lambda out, _b: out, [1, 2],
            ckpt_dir=not_a_dir,
            min_free_disk_gb=1e9,
            strict=False,
        )

        s.check(
            rep_ok["ok"] is True
            and rep_ok["vocab_ce_ok"] is True
            and rep_ok["labels_ok"] is True
            and rep_ok["overfit_ok"] is True
            and rep_ok["overfit_final_loss"] < rep_ok["overfit_initial_loss"]
            and rep_ok["ckpt_dir_writable"] is True and rep_ok["disk_ok"] is True
            and rep_ok["pad_eos_equal"] is True and len(rep_ok["warnings"]) >= 1
            and rep_lbl["ok"] is False and rep_lbl["labels_ok"] is False
            and rep_ce["ok"] is False and rep_ce["vocab_ce_ok"] is False
            and rep_flat["ok"] is False and rep_flat["overfit_ok"] is False
            and rep_disk["ok"] is False and rep_disk["ckpt_dir_writable"] is False and rep_disk["disk_ok"] is False,
            "runlog.preflight_check validates -ln(1/V), all--100 labels, pad==eos warning, tiny-batch overfit, ckpt_dir writeability & disk headroom",
            "t16.runlog.preflight_v7",
        )

        # 5g. RunLog.log(grad_norm, batch_id, timing_split), record_healthy_checkpoint, quarantine_batch
        run_d = tmp / "runs" / "rl-v7"
        with runlog.RunLog(run_dir=run_d, metric="val/loss", direction="minimize", handle_signals=False) as rl:
            rl.log(
                10,
                **{
                    "train/loss": 1.8,
                    "grad_norm": 1.05,
                    "batch_id": "shard1-0010",
                    "timing_split": {"compute_ms": 42.0, "comm_ms": 4.0, "data_wait_ms": 2.0, "stall_ms": 1.0},
                },
            )
            ck = rl.path("ckpt", "step_10.pt")
            ck.write_bytes(b"healthy-weights-10")
            hc_rec = rl.record_healthy_checkpoint(ck, step=10, grad_norm=1.05)
            qb_rec = rl.quarantine_batch("shard1-0011", step=11, reason="grad_norm_spike")

        mlines = [json.loads(ln) for ln in (run_d / "metrics.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        hclines = [json.loads(ln) for ln in (run_d / "healthy_checkpoints.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        qblines = [json.loads(ln) for ln in (run_d / "quarantined_batches.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        s.check(
            mlines[0].get("grad_norm") == 1.05
            and mlines[0].get("batch_id") == "shard1-0010"
            and mlines[0].get("timing_split", {}).get("compute_ms") == 42.0
            and hc_rec["sha256"] == hashlib.sha256(b"healthy-weights-10").hexdigest()
            and len(hclines) == 1 and hclines[0]["step"] == 10
            and qb_rec["batch_id"] == "shard1-0011" and len(qblines) == 1,
            "RunLog records grad_norm, batch_id, timing_split, auto-SHA healthy checkpoints & quarantined batches",
            "t16.runlog.hooks_v7",
        )


def test_upgraded_webui_v7_panels(s: kitlib.Suite) -> None:
    print("== 6. Upgraded WebUI (MFU/Goodput, Spikes, OSPO Audit & Mirror Drift) ==")
    with tempfile.TemporaryDirectory(prefix="nn-t16-ui-") as td:
        root = Path(td)
        (root / ".claude" / "state").mkdir(parents=True)
        (root / ".claude" / "nn-training.json").write_text(
            json.dumps({"runs_dir": "runs", "metric": {"name": "val/loss", "direction": "minimize"}}),
            encoding="utf-8",
        )
        r1 = root / "runs" / "r1-v7"
        r1.mkdir(parents=True)
        (r1 / "manifest.json").write_text(json.dumps({"run_id": "r1-v7", "name": "v7-demo"}), encoding="utf-8")
        (r1 / "telemetry.json").write_text(json.dumps({
            "mfu": 0.42,
            "hfu": 0.56,
            "goodput_ratio": 0.91,
            "timing_split": {"compute_ms": 80.0, "comm_ms": 10.0, "data_wait_ms": 5.0, "stall_ms": 5.0},
        }), encoding="utf-8")
        (r1 / "metrics.jsonl").write_text(
            "\n".join(json.dumps({"step": i, "train/loss": 2.0 - 0.02 * i, "grad_norm": 1.0 if i < 12 else 19.0}) for i in range(13)) + "\n",
            encoding="utf-8",
        )
        (r1 / "score.json").write_text(json.dumps({"status": "ok", "metric": "val/loss", "direction": "minimize", "value": 1.72}), encoding="utf-8")

        # Seed OSPO audit state + mirror drift state + WAL SQLite DB
        (root / ".claude" / "state" / "audit-stack.json").write_text(json.dumps({
            "ok": False,
            "policy": "commercial",
            "verification_tier": "prod-verified",
            "findings": [
                {"rule_id": "CVE-2026-142248", "severity": "critical"},
                {"rule_id": "OSPO-AGPL-ALBUMENTATIONSX", "severity": "high"},
            ],
            "active_waivers": 1,
            "expired_waivers": 0,
            "scanned_at": "2026-12-05T06:00:00Z",
        }), encoding="utf-8")
        mod_mirrors.sync_project(root, root / "runs" / "metrics.sqlite")
        mod_mirrors.audit_mirror_drift(root, root / "runs" / "metrics.sqlite", [{"run_id": "r1-v7", "verified_score": 0.11}])

        srv = mod_webui.create_server(root, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as resp:
                st = json.loads(resp.read().decode("utf-8"))
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                html_doc = resp.read().decode("utf-8")
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=5.0)

        out_html = root / "exports" / "v7-dashboard.html"
        exp = mod_webui.export_static_html(root, out_html)
        exp_doc = out_html.read_text(encoding="utf-8")
        app_js = (SRC / "nnharness" / "static" / "app.js").read_text(encoding="utf-8")
        ext_urls = [
            u for u in re.findall(r"https?://[^\s'\"<>]+", html_doc + "\n" + exp_doc)
            if not u.startswith("http://www.w3.org/2000/svg")
        ]

        # Also test cache invalidation when audit-stack.json updates from FAIL -> PASS
        (root / ".claude" / "state" / "audit-stack.json").write_text(json.dumps({
            "ok": True,
            "policy": "commercial",
            "verification_tier": "prod-verified",
            "findings": [],
            "active_waivers": 0,
            "expired_waivers": 0,
        }), encoding="utf-8")
        st_updated = mod_webui.collect_dashboard_state(root)

        s.check(
            abs((st.get("telemetry") or {}).get("latest_mfu", 0.0) - 0.42) < 1e-6
            and abs((st.get("telemetry") or {}).get("latest_hfu", 0.0) - 0.56) < 1e-6
            and abs((st.get("telemetry") or {}).get("goodput_ratio", 0.0) - 0.91) < 1e-6
            and (st.get("grad_norm_spikes") or {}).get("count") == 1
            and (st.get("ospo_audit") or {}).get("critical_count") == 1
            and (st.get("ospo_audit") or {}).get("high_count") == 1
            and (st.get("mirror_sync") or {}).get("has_drift") is True
            and (st.get("mirror_sync") or {}).get("sqlite_journal_mode") == "wal"
            and (st_updated.get("ospo_audit") or {}).get("ok") is True
            and 'id="card-telemetry"' in html_doc
            and 'id="card-ospo-audit"' in html_doc
            and 'id="card-mirror-drift"' in html_doc
            and 'id="pill-ospo"' in html_doc
            and "innerHTML" not in app_js
            and exp["ok"] is True
            and len(ext_urls) == 0,
            "WebUI surfaces MFU/HFU/Goodput, grad-norm spikes, OSPO audit & WAL mirror drift, invalidates cache immediately, zero innerHTML, zero CDN URLs",
            "t16.ui.v7_panels_and_static",
        )


def test_cli_smoke(s: kitlib.Suite) -> None:
    print("== 7. CLI Subprocess Smoke (`telemetry`, `mirrors`, `sync_trackio`) ==")
    env = dict(os.environ, PYTHONPATH=str(SRC))
    p_mfu = subprocess.run(
        [PY, "-m", "nnharness.telemetry", "--params", "7e9", "--tokens-per-sec", "7067.857", "--gpu", "H100_SXM5", "--checkpointing", "full", "--json"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    mfu_out = json.loads(p_mfu.stdout) if p_mfu.returncode == 0 and p_mfu.stdout.strip() else {}
    with tempfile.TemporaryDirectory(prefix="nn-t16-cli-") as td:
        root = Path(td)
        (root / ".claude").mkdir(parents=True)
        (root / ".claude" / "nn-training.json").write_text(json.dumps({"runs_dir": "runs"}), encoding="utf-8")
        p_sync = subprocess.run(
            [PY, str(TOOLS_DIR / "sync_trackio.py"), "--root", str(root), "--db", "runs/metrics.sqlite", "--validate-schema", "--json"],
            capture_output=True, text=True, timeout=30,
        )
        sync_out = json.loads(p_sync.stdout) if p_sync.returncode == 0 and p_sync.stdout.strip() else {}
    s.check(
        p_mfu.returncode == 0 and mfu_out.get("ok") is True and abs(mfu_out.get("mfu", 0.0) - 0.30) < 1e-4
        and p_sync.returncode == 0 and sync_out.get("ok") is True and sync_out.get("journal_mode") == "wal"
        and (sync_out.get("schema_validation") or {}).get("ok") is True,
        "CLI smoke passes for `python -m nnharness.telemetry` and `tools/sync_trackio.py --validate-schema`",
        "t16.cli.smoke",
    )


def main() -> int:
    s = kitlib.Suite("tier16_v7_telemetry_mirrors")
    test_mfu_hfu_goodput_and_bottlenecks(s)
    test_grad_norm_rollback_and_v7_alerts(s)
    test_wal_sqlite_concurrency_and_schema(s)
    test_crash_isolated_mlflow_trackio_and_drift(s)
    test_upgraded_standalone_runlog(s)
    test_upgraded_webui_v7_panels(s)
    test_cli_smoke(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
