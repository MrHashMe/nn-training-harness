#!/usr/bin/env python3
"""Tier 7 verification tests (v3.0.0 Phases 2 & 3):
- `nnharness.alerts`: TAMPER_LOCKOUT, NAN_INF_LOSS, LOSS_DIVERGENCE, THROUGHPUT_DROP, STAGNATION, BUDGET_WARNING
- `nnharness.finalize`: tamper/integrity/unconfirmed refusal, dry-run PR_SUMMARY + attestation,
  clean branch creation without modifying `main`, reverify, sealed-path guard, draft-only PR cmd
- `nnharness.mcp_server`: live JSON-RPC 2.0 stdio (both Content-Length & NDJSON), all 8 read-only tools,
  write/exec rejection (-32601), path traversal & sealed-path exclusion (-32602), zero disk mutations
- `nnharness.webui`: live ThreadingHTTPServer on 127.0.0.1 with real urllib HTTP & SSE (?once=1) calls,
  read-only 405 enforcement, sealed-path diff filtering, XSS sanitization, and offline --export HTML

Pure stdlib only (Python 3.8+). Run directly: python tests/test_tier7_v3_control.py
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402

from nnharness import alerts as mod_alerts  # noqa: E402
from nnharness import finalize as mod_finalize  # noqa: E402
from nnharness import mcp_server as mod_mcp  # noqa: E402
from nnharness import notify as mod_notify  # noqa: E402
from nnharness import signing as mod_signing  # noqa: E402
from nnharness import webui as mod_webui  # noqa: E402
from nnharness.integrity import freeze_state  # noqa: E402
from nnharness.score import score_run  # noqa: E402
from nnharness.search import FailureMemory  # noqa: E402

KIT, PY = kitlib.KIT, kitlib.PY


def _write_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def _write_chained_ledger(path: Path, rows: List[Dict[str, Any]]) -> None:
    """Write a hash-chained nnloop ledger.jsonl (`prev == sha256(previous_raw_line)`)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    prev = ""
    with open(path, "wb") as f:
        for idx, r in enumerate(rows, 1):
            rec = dict(r, n=idx, prev=prev)
            raw = json.dumps(rec, sort_keys=True).encode("utf-8")
            prev = hashlib.sha256(raw).hexdigest()
            f.write(raw + b"\n")


def _http_get(
    url: str,
    timeout: float = 10.0,
    headers: Dict[str, str] = None,
) -> Tuple[int, Dict[str, str], str]:
    req = urllib.request.Request(url, method="GET", headers=dict(headers or {}))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        hdrs = {k.lower(): v for k, v in (e.headers.items() if e.headers else [])}
        return e.code, hdrs, e.read().decode("utf-8", errors="replace")


def _http_post(
    url: str,
    body: bytes = b"{}",
    timeout: float = 10.0,
    headers: Dict[str, str] = None,
) -> Tuple[int, str]:
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, method="POST", headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")


def _parse_content_length_stream(raw: bytes) -> List[Dict[str, Any]]:
    msgs: List[Dict[str, Any]] = []
    pos = 0
    n = len(raw)
    while pos < n:
        sep = raw.find(b"\r\n\r\n", pos)
        if sep < 0:
            break
        hdr = raw[pos:sep].decode("ascii", errors="replace")
        m = re.search(r"content-length\s*:\s*(\d+)", hdr, re.I)
        if not m:
            break
        length = int(m.group(1))
        body_start = sep + 4
        body = raw[body_start:body_start + length]
        msgs.append(json.loads(body.decode("utf-8")))
        pos = body_start + length
    return msgs


# ------------------------------------------------------------------ 1. Alerts Tests

def test_alerts(s: kitlib.Suite) -> None:
    print("== 1. Alerts (`nnharness.alerts`) ==")
    with kitlib.temp_project(prefix="nn-t7-alerts-") as proj:
        cfg_p = proj / ".claude" / "nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg.update({
            "metric": {"name": "val/loss", "direction": "minimize", "select": "best"},
            "frozen_paths": ["eval/evaluate.py"],
            "sealed_paths": ["data/test/**"],
            "remote": {"cap_usd": 100.0},
        })
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        freeze_state(proj, cfg, note="clean baseline")

        # Clean project -> 0 alerts
        res_clean = mod_alerts.scan_alerts(proj, cfg)
        s.check(
            res_clean["ok"] and res_clean["alert_count"] == 0 and not res_clean["has_critical"],
            f"Clean project yields 0 alerts (got {res_clean['alert_count']})",
            "t7.alerts.clean",
        )

        # 1a. NAN_INF_LOSS
        r_nan = proj / "runs" / "r01-nan"
        _write_jsonl(r_nan / "metrics.jsonl", [
            {"step": 1, "train/loss": 2.1},
            {"step": 2, "train/loss": float("nan")},
        ])
        res_nan = mod_alerts.scan_alerts(proj, cfg, run_id="r01-nan")
        codes_nan = {a["code"] for a in res_nan["alerts"]}
        s.check(
            codes_nan == {"NAN_INF_LOSS"} and any(a["severity"] == "critical" and a["run_id"] == "r01-nan" for a in res_nan["alerts"]),
            f"Detects NAN_INF_LOSS as critical on r01-nan without false positives ({sorted(codes_nan)})",
            "t7.alerts.nan_inf",
        )

        # 1b. LOSS_DIVERGENCE (> 2.5x spike AND sustained monotonic rise)
        r_spike = proj / "runs" / "r02-spike"
        _write_jsonl(r_spike / "metrics.jsonl", [
            {"step": 1, "train/loss": 2.0},
            {"step": 2, "train/loss": 1.0},
            {"step": 3, "train/loss": 3.2},  # 3.2x > 2.5x best=1.0
        ])
        res_spike = mod_alerts.scan_alerts(proj, cfg, run_id="r02-spike")
        s.check(
            any(a["code"] == "LOSS_DIVERGENCE" and a["severity"] == "critical" for a in res_spike["alerts"]),
            "Detects >2.5x loss spike as critical LOSS_DIVERGENCE",
            "t7.alerts.div_spike",
        )

        r_rise = proj / "runs" / "r03-rise"
        _write_jsonl(r_rise / "metrics.jsonl", [
            {"step": 1, "val/loss": 1.00},
            {"step": 2, "val/loss": 1.06},
            {"step": 3, "val/loss": 1.12},
            {"step": 4, "val/loss": 1.19},
            {"step": 5, "val/loss": 1.26},  # monotonic +26% rise, < 2.5x
        ])
        res_rise = mod_alerts.scan_alerts(proj, cfg, run_id="r03-rise")
        s.check(
            any(a["code"] == "LOSS_DIVERGENCE" and a["details"].get("reason") == "sustained_rise" for a in res_rise["alerts"]),
            "Detects sustained monotonic rise as LOSS_DIVERGENCE",
            "t7.alerts.div_rise",
        )

        # 1c. THROUGHPUT_DROP (within-run >35% drop + cross-run >35% drop)
        r_tp1 = proj / "runs" / "r04-tp-drop"
        _write_jsonl(r_tp1 / "metrics.jsonl", [
            {"step": 1, "tok/s": 1000.0, "train/loss": 2.0},
            {"step": 2, "tok/s": 1020.0, "train/loss": 1.9},
            {"step": 3, "tok/s": 990.0, "train/loss": 1.8},
            {"step": 4, "tok/s": 980.0, "train/loss": 1.7},
            {"step": 5, "tok/s": 500.0, "train/loss": 1.6},
            {"step": 6, "tok/s": 480.0, "train/loss": 1.5},
            {"step": 7, "tok/s": 490.0, "train/loss": 1.4},
        ])
        res_tp = mod_alerts.scan_alerts(proj, cfg, run_id="r04-tp-drop")
        s.check(
            any(a["code"] == "THROUGHPUT_DROP" and a["severity"] == "warning" for a in res_tp["alerts"]),
            "Detects >35% within-run throughput drop (THROUGHPUT_DROP)",
            "t7.alerts.throughput_within",
        )

        # Cross-run throughput drop
        r_tp_base = proj / "runs" / "r00-tp-fast"
        _write_jsonl(r_tp_base / "metrics.jsonl", [{"step": 1, "samples/s": 200.0}, {"step": 2, "samples/s": 205.0}])
        r_tp_slow = proj / "runs" / "r05-tp-slow"
        _write_jsonl(r_tp_slow / "metrics.jsonl", [{"step": 1, "samples/s": 100.0}, {"step": 2, "samples/s": 98.0}])
        res_all_tp = mod_alerts.scan_alerts(proj, cfg)
        s.check(
            any(a["code"] == "THROUGHPUT_DROP" and a["run_id"] == "r05-tp-slow" and a["details"].get("mode") == "cross_run"
                for a in res_all_tp["alerts"]),
            "Detects >35% cross-run throughput regression against earlier baseline",
            "t7.alerts.throughput_cross",
        )

        # 1d. STAGNATION (flat curve + campaign consecutive non-keeps)
        r_flat = proj / "runs" / "r06-flat"
        _write_jsonl(r_flat / "metrics.jsonl", [
            {"step": i, "val/loss": 2.0000 + (0.0001 if i % 2 else 0.0)} for i in range(1, 13)
        ])
        res_flat = mod_alerts.scan_alerts(proj, cfg, run_id="r06-flat")
        s.check(
            any(a["code"] == "STAGNATION" and a["run_id"] == "r06-flat" for a in res_flat["alerts"]),
            "Detects flat metric plateau as run-level STAGNATION",
            "t7.alerts.stagnation_run",
        )

        cdir = proj / "experiments" / "loop" / "camp-stall"
        cdir.mkdir(parents=True)
        (cdir / "state.json").write_text(json.dumps({
            "status": "running", "stall": 5,
            "limits": {"usd": 10.0}, "counters": {"runs": 8, "usd": 8.5, "elapsed_s": 120.0, "gpu_s": 60.0, "tokens": 5000},
        }), encoding="utf-8")
        _write_chained_ledger(cdir / "ledger.jsonl", [
            {"type": "iteration", "iter": i, "status": "discard"} for i in range(1, 6)
        ])

        # 1e. BUDGET_WARNING (>80% remote cap + campaign cap)
        (proj / ".claude" / "state" / "remote-ledger.jsonl").write_text(
            json.dumps({"event": "settle", "run": "r-rem-1", "usd": 85.0}) + "\n",
            encoding="utf-8",
        )
        res_camp = mod_alerts.scan_alerts(proj, cfg)
        codes_camp = {a["code"] for a in res_camp["alerts"]}
        s.check(
            "STAGNATION" in codes_camp
            and any(a["code"] == "STAGNATION" and a["details"].get("mode") == "campaign" for a in res_camp["alerts"])
            and any(a["code"] == "BUDGET_WARNING" and a["details"].get("source") == "remote_cap" for a in res_camp["alerts"])
            and any(a["code"] == "BUDGET_WARNING" and a["details"].get("source") == "campaign" for a in res_camp["alerts"]),
            "Detects campaign STAGNATION and >80% remote + campaign BUDGET_WARNING",
            "t7.alerts.stagnation_budget",
        )

        # 1f. TAMPER_LOCKOUT (tamper.json + broken chain)
        (proj / ".claude" / "state" / "tamper.json").write_text(
            json.dumps({"changed": ["eval/evaluate.py"], "missing": []}), encoding="utf-8"
        )
        res_tamp = mod_alerts.scan_alerts(proj, cfg)
        s.check(
            any(a["code"] == "TAMPER_LOCKOUT" and a["severity"] == "critical" for a in res_tamp["alerts"]),
            "Detects TAMPER_LOCKOUT when tamper.json is present",
            "t7.alerts.tamper",
        )
        (proj / ".claude" / "state" / "tamper.json").unlink()

        # Corrupt integrity chain -> still emits TAMPER_LOCKOUT
        ichain = proj / ".claude" / "state" / "integrity.jsonl"
        ichain.write_text(ichain.read_text(encoding="utf-8") + '{"bad": true}\n', encoding="utf-8")
        res_broken = mod_alerts.scan_alerts(proj, cfg)
        s.check(
            any(a["code"] == "TAMPER_LOCKOUT" and a["severity"] == "critical" for a in res_broken["alerts"]),
            "Detects TAMPER_LOCKOUT when integrity.jsonl hash chain is broken",
            "t7.alerts.broken_chain",
        )

        # CLI main --json round-trip
        proc = kitlib.sh(
            [PY, "-m", "nnharness.alerts", "--root", str(proj), "--json"],
            cwd=proj,
            env={"PYTHONPATH": str(KIT / "src")},
        )
        cli_out = json.loads(proc.stdout)
        s.check(
            proc.returncode == 0 and cli_out["ok"] and cli_out["alert_count"] >= 5,
            f"CLI `python -m nnharness.alerts --json` returns valid JSON ({cli_out['alert_count']} alerts)",
            "t7.alerts.cli",
        )


# ------------------------------------------------------------------ 2. Finalize Tests

def test_finalize(s: kitlib.Suite) -> None:
    print("== 2. Finalize Verified PRs (`nnharness.finalize`) ==")
    with kitlib.temp_project(prefix="nn-t7-fin-") as proj:
        # Ensure base branch is named `main` regardless of host git init.defaultBranch
        cur_br = kitlib.git(proj, "rev-parse", "--abbrev-ref", "HEAD")
        if cur_br != "main":
            kitlib.git(proj, "branch", "-m", cur_br, "main")

        # Write real frozen evaluator that reads checkpoint artifact quality
        (proj / "eval" / "evaluate.py").write_text(
            "import json, pathlib, sys\n"
            "rdir = pathlib.Path(sys.argv[1])\n"
            "d = json.loads((rdir / 'model.json').read_text(encoding='utf-8'))\n"
            "print(json.dumps({'val/loss': d['loss'], 'vram_gb': d.get('vram_gb', 4.0)}))\n",
            encoding="utf-8",
        )
        cfg_p = proj / ".claude" / "nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg.update({
            "metric": {"name": "val/loss", "direction": "minimize", "select": "best"},
            "frozen_paths": ["eval/evaluate.py"],
            "sealed_paths": ["data/test/**"],
            "evaluator": {"command": [PY, "eval/evaluate.py", "{run_dir}"], "require_checkpoint": True},
            "constraints": {"max_vram_gb": 16.0},
        })
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        kitlib.git(proj, "add", "eval/evaluate.py", ".claude/nn-training.json")
        kitlib.git(proj, "commit", "-q", "-m", "configure evaluator")
        base_sha = kitlib.git(proj, "rev-parse", "main")

        # Create candidate commits on a separate branch `exp-opt` while keeping `main` clean
        kitlib.git(proj, "checkout", "-q", "-b", "exp-opt")
        (proj / "train.py").write_text("LR = 3e-4\nprint('optimized train')\n", encoding="utf-8")
        kitlib.git(proj, "add", "train.py")
        kitlib.git(proj, "commit", "-q", "-m", "feat: tune learning rate")
        (proj / "train.py").write_text("LR = 3e-4\nWEIGHT_DECAY = 0.05\nprint('optimized train v2')\n", encoding="utf-8")
        kitlib.git(proj, "add", "train.py")
        kitlib.git(proj, "commit", "-q", "-m", "feat: add weight decay")
        cand_sha = kitlib.git(proj, "rev-parse", "HEAD")

        # Return to main before freezing so main stays at base_sha
        kitlib.git(proj, "checkout", "-q", "main")
        freeze_state(proj, cfg, note="v3 finalize protocol")

        # Populate independently scored baseline & candidate runs
        base_rids: List[str] = []
        cand_rids: List[str] = []
        for grp, sha, items in (
            ("baseline", base_sha, [(1, 1.50, 1.50), (2, 1.52, 1.52), (3, 1.49, 1.49)]),
            ("cand", cand_sha, [(1, 1.10, 1.21), (2, 1.12, 1.20), (3, 1.09, 1.19)]),  # trainer claims 1.10, eval measures 1.21/1.20/1.19!
        ):
            for seed, trainer_v, real_v in items:
                rid = f"20261204-10000{seed}-{grp}{seed}-aaaa"
                rdir = proj / "runs" / rid
                rdir.mkdir(parents=True)
                (rdir / "manifest.json").write_text(json.dumps({
                    "schema": "expctl.manifest/v1", "run_id": rid, "name": grp, "seed": seed,
                    "git": {"head": sha},
                }), encoding="utf-8")
                (rdir / "model.json").write_text(json.dumps({"loss": real_v, "vram_gb": 6.5}), encoding="utf-8")
                (rdir / "result.json").write_text(json.dumps({
                    "state": "completed", "duration_s": 12.0,
                    "best": {"metric": "val/loss", "value": trainer_v, "ckpt": str(rdir / "model.json"), "step": 100},
                }), encoding="utf-8")
                srec = score_run(proj, cfg, rdir, isolate_handoff=True)
                assert srec["ok"], f"score_run failed: {srec}"
                if grp == "baseline":
                    base_rids.append(rid)
                else:
                    cand_rids.append(rid)

        # Add export_check.json on candidate run
        (proj / "runs" / cand_rids[0] / "export_check.json").write_text(json.dumps({
            "schema": "expctl.export/v1", "ok": True, "status": "ok", "parity_measured": True,
            "parity_ok": True, "artifact_sha256": "deadbeef" * 8, "constraints_ok": True,
            "measured": {"max_abs_diff": 0.0, "size_mb": 1.2},
        }), encoding="utf-8")

        # Create campaign state + ledger + FailureMemory
        cdir = proj / "experiments" / "loop" / "demo-camp"
        cdir.mkdir(parents=True)
        (cdir / "state.json").write_text(json.dumps({
            "schema": 1, "status": "stopped", "base_commit": base_sha, "kept_commit": cand_sha,
            "branch": "exp-opt", "start_mean": 1.5033,
            "baseline": {"mean": 1.20, "scores": {"1": 1.21, "2": 1.20, "3": 1.19}},
            "confirm": {
                "commit": cand_sha, "status": "confirmed", "seeds": [1, 2, 3],
                "runs": base_rids + cand_rids,
                "scores": {"start": {"1": 1.50, "2": 1.52, "3": 1.49}, "kept": {"1": 1.21, "2": 1.20, "3": 1.19}},
                "start_mean": 1.503333, "kept_mean": 1.20, "delta": 0.303333, "margin": 0.05,
            },
        }), encoding="utf-8")
        _write_chained_ledger(cdir / "ledger.jsonl", [
            *[{"type": "baseline", "seed": i + 1, "run": rid} for i, rid in enumerate(base_rids)],
            {"type": "iteration", "iter": 1, "status": "keep", "commit": cand_sha, "base": base_sha,
             "title": "LR + WD tuning", "runs": cand_rids, "delta": 0.30},
        ])
        FailureMemory(cdir / "failure-memory.jsonl").record(
            condition="5m fixed budget",
            failed_change="dropout=0.2 on tiny model",
            evidence="val/loss regressed +0.08 across 3 seeds",
            tags=["regularization", "dropout"],
        )

        # 2a. Tamper refusal (fail-closed)
        tamp_p = proj / ".claude" / "state" / "tamper.json"
        tamp_p.write_text(json.dumps({"changed": ["eval/evaluate.py"], "missing": []}), encoding="utf-8")
        r_tamp = mod_finalize.finalize_campaign(proj, campaign="demo-camp", dry_run=True)
        s.check(
            not r_tamp["ok"] and r_tamp["status"] == "refused_tampered",
            f"Refuses finalize fail-closed when tamper.json exists ({r_tamp.get('status')})",
            "t7.finalize.tamper_refuse",
        )
        tamp_p.unlink()

        # 2b. Integrity chain broken refusal
        chain_p = proj / ".claude" / "state" / "integrity.jsonl"
        orig_chain = chain_p.read_text(encoding="utf-8")
        chain_p.write_text(orig_chain + '{"corrupt": 1}\n', encoding="utf-8")
        r_badchain = mod_finalize.finalize_campaign(proj, campaign="demo-camp", dry_run=True)
        s.check(
            not r_badchain["ok"] and r_badchain["status"] == "refused_integrity_failed",
            f"Refuses finalize fail-closed on broken integrity chain ({r_badchain.get('status')})",
            "t7.finalize.chain_refuse",
        )
        chain_p.write_text(orig_chain, encoding="utf-8")

        # 2c. Unconfirmed refusal when confirm status is not_reproduced
        st_p = cdir / "state.json"
        orig_st = st_p.read_text(encoding="utf-8")
        st_unconf = json.loads(orig_st)
        st_unconf["confirm"]["status"] = "not_reproduced"
        st_p.write_text(json.dumps(st_unconf), encoding="utf-8")
        r_unconf = mod_finalize.finalize_campaign(proj, campaign="demo-camp", dry_run=True, allow_unconfirmed=False)
        s.check(
            not r_unconf["ok"] and r_unconf["status"] == "refused_unconfirmed",
            f"Refuses unconfirmed campaign unless allow_unconfirmed=True ({r_unconf.get('status')})",
            "t7.finalize.unconfirmed_refuse",
        )
        st_p.write_text(orig_st, encoding="utf-8")

        # 2d. Dry-run generates PR_SUMMARY.md + attestation.json, prefers score.json, plans draft PR (never auto-merge)
        r_dry = mod_finalize.finalize_campaign(
            proj, campaign="demo-camp", base_branch="main", dry_run=True, create_pr=True
        )
        att = r_dry.get("attestation") or {}
        md = r_dry.get("pr_summary_md") or ""
        s.check(
            r_dry["ok"]
            and r_dry["status"] == "dry_run"
            and not r_dry["branch_created"]
            and not r_dry["pr_created"]
            and Path(r_dry["pr_summary_path"]).is_file()
            and Path(r_dry["attestation_path"]).is_file()
            and att["metrics"]["independently_scored"] is True
            and att["decide"]["decision"] == "keep"
            and att["export_parity"]["ok"] is True
            and bool(att["integrity"]["chain_tip"])
            and bool(att["attestation_sha256"])
            and "DEAD_ENDS" in md
            and "dropout=0.2 on tiny model" in md
            and "--draft" in (r_dry.get("planned_pr_cmd") or [])
            and "--auto" not in (r_dry.get("planned_pr_cmd") or []),
            "Dry-run renders PR_SUMMARY.md + attestation.json with CI, export parity, chain tip, DEAD_ENDS, draft-only PR cmd",
            "t7.finalize.dry_run",
        )

        # 2e. Non-dry-run creates clean branch `nn/final-...` from `main` WITHOUT modifying `main`!
        r_apply = mod_finalize.finalize_campaign(
            proj, campaign="demo-camp", base_branch="main", reverify=True, dry_run=False
        )
        main_sha_after = kitlib.git(proj, "rev-parse", "main")
        cur_branch_after = kitlib.git(proj, "rev-parse", "--abbrev-ref", "HEAD")
        new_br = r_apply.get("branch") or ""
        new_br_train = kitlib.git(proj, "show", f"{new_br}:train.py") if r_apply.get("branch_created") else ""
        s.check(
            r_apply["ok"]
            and r_apply["branch_created"]
            and new_br.startswith("nn/final-demo-camp-")
            and r_apply["commits_applied"] == 2
            and main_sha_after == base_sha
            and cur_branch_after == "main"
            and "WEIGHT_DECAY = 0.05" in new_br_train
            and "WEIGHT_DECAY" not in (proj / "train.py").read_text(encoding="utf-8"),
            f"Creates clean branch '{new_br}' (2 commits applied) while leaving main untouched at {base_sha[:8]}",
            "t7.finalize.clean_branch",
        )

        # 2f. CLI main --dry-run --json works cleanly
        cli_fin = kitlib.sh(
            [PY, "-m", "nnharness.finalize", "--root", str(proj), "--campaign", "demo-camp", "--dry-run", "--json"],
            cwd=proj,
            env={"PYTHONPATH": str(KIT / "src")},
        )
        cli_j = json.loads(cli_fin.stdout)
        s.check(
            cli_fin.returncode == 0 and cli_j["ok"] and cli_j["status"] == "dry_run",
            "CLI `python -m nnharness.finalize --dry-run --json` succeeds",
            "t7.finalize.cli",
        )

        # 2g. v7.0.0 Fail-closed audit-stack.json gate (absent=compat, failed/dev-fast/expired=refuse, prod-verified ok=pass)
        # Include REAL audit_stack.audit_stack() output (waivers.expired + summary.blocking_count) AND run_doctor() schema check!
        from nnharness import audit_stack as mod_audit_stack
        from nnharness import lifecycle as mod_lifecycle

        ast_p = proj / ".claude" / "state" / "audit-stack.json"
        waiv_p = proj / ".claude" / "state" / "waivers.json"
        ast_p.write_text(json.dumps({"ok": False, "verification_tier": "prod-verified", "findings": [{"rule_id": "CVE-2026-142248", "waived": False}]}), encoding="utf-8")
        r_ast_fail = mod_finalize.finalize_campaign(proj, campaign="demo-camp", dry_run=True)
        ast_p.write_text(json.dumps({"ok": True, "verification_tier": "dev-fast", "waivers": {"expired": []}}), encoding="utf-8")
        r_ast_dev = mod_finalize.finalize_campaign(proj, campaign="demo-camp", dry_run=True)

        # Real audit_stack() run with an expired waiver + blocked package writes exact nested `waivers.expired` & `summary.blocking_count`
        waiv_p.write_text(json.dumps({
            "schema": "nnharness.waivers/v1",
            "waivers": [
                {"rule_id": "OSPO-BSL-LAKEFS", "reason": "old waiver", "expires": "2020-01-01", "operator": "dev"},
            ],
        }), encoding="utf-8")
        real_ast_res = mod_audit_stack.audit_stack(
            proj,
            policy="commercial",
            tier="prod-verified",
            packages={"lakefs": "1.87.0", "albumentationsx": "2.6.1"},
            write_state=True,
        )
        r_ast_real_exp = mod_finalize.finalize_campaign(proj, campaign="demo-camp", dry_run=True)
        doc_blocked = mod_lifecycle.run_doctor(proj, cfg)
        doc_ast = doc_blocked.get("audit_stack") or {}
        waiv_p.unlink()

        # Also check edge case: ok=True with non-empty waivers.expired still blocked as expired_waiver_blocked
        ast_p.write_text(json.dumps({"ok": True, "verification_tier": "prod-verified", "waivers": {"expired": [{"rule_id": "OSPO-BSL-LAKEFS", "expires": "2025-01-01"}]}}), encoding="utf-8")
        r_ast_exp = mod_finalize.finalize_campaign(proj, campaign="demo-camp", dry_run=True)
        ast_p.write_text(json.dumps({"ok": True, "verification_tier": "prod-verified", "waivers": {"expired": []}, "summary": {"blocking_count": 0}}), encoding="utf-8")
        r_ast_ok = mod_finalize.finalize_campaign(proj, campaign="demo-camp", dry_run=True)
        ast_p.unlink()
        s.check(
            not r_ast_fail["ok"] and r_ast_fail["status"] == "audit_stack_failed"
            and not r_ast_dev["ok"] and r_ast_dev["status"] == "dev_fast_tier_blocked"
            and not real_ast_res["ok"]
            and not r_ast_real_exp["ok"] and r_ast_real_exp["status"] == "expired_waiver_blocked"
            and not r_ast_exp["ok"] and r_ast_exp["status"] == "expired_waiver_blocked"
            and doc_ast.get("present") is True
            and doc_ast.get("ok") is False
            and doc_ast.get("expired_waivers", 0) >= 1
            and doc_ast.get("blocking_findings", 0) >= 3
            and r_ast_ok["ok"] and r_ast_ok["status"] == "dry_run",
            "v7 finalize & run_doctor handle real audit_stack() nested waivers.expired & summary.blocking_count fail-closed; allow prod-verified ok=True",
            "t7.finalize.v7_audit_stack_gate",
        )


# ------------------------------------------------------------------ 3. MCP Server Tests

def test_mcp_server(s: kitlib.Suite) -> None:
    print("== 3. Strictly Read-Only MCP Server (`nnharness.mcp_server`) ==")
    with kitlib.temp_project(prefix="nn-t7-mcp-") as proj:
        # Configure project with sealed paths, sealed tokens, and region_locked_paths with # EVOLVE-BLOCK
        cfg_p = proj / ".claude" / "nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg.update({
            "metric": {"name": "val/acc", "direction": "maximize", "select": "best"},
            "frozen_paths": ["eval/evaluate.py"],
            "sealed_paths": ["data/test/**"],
            "sealed_tokens": ["TOP_SECRET_CANARY_TOKEN_99"],
            "region_locked_paths": ["train.py"],
        })
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        (proj / "train.py").write_text(
            "def header():\n    return 1\n"
            "# EVOLVE-BLOCK-START:model_arch\n"
            "WIDTH = 64\n"
            "# EVOLVE-BLOCK-END\n",
            encoding="utf-8",
        )
        (proj / ".env").write_text("API_KEY=SUPER_SECRET_ENV_VALUE\n", encoding="utf-8")
        kitlib.git(proj, "add", "-f", "train.py", ".env", ".claude/nn-training.json")
        kitlib.git(proj, "commit", "-q", "-m", "base commit with evolve block and .env")
        sha_a = kitlib.git(proj, "rev-parse", "HEAD")

        # Second commit modifies train.py (allowed), .env (MUST BE REDACTED), and data/test/labels.csv (MUST BE REDACTED!)
        (proj / "train.py").write_text(
            "def header():\n    return 1\n"
            "# EVOLVE-BLOCK-START:model_arch\n"
            "WIDTH = 128  # note TOP_SECRET_CANARY_TOKEN_99\n"
            "# EVOLVE-BLOCK-END\n",
            encoding="utf-8",
        )
        (proj / ".env").write_text("API_KEY=ROTATED_SECRET_ENV_999\n", encoding="utf-8")
        (proj / "data" / "test" / "labels.csv").write_text("id,y\n1,1\n2,0\n3,SEALED_LABEL_ROW\n", encoding="utf-8")
        kitlib.git(proj, "add", "train.py", ".env", "data/test/labels.csv")
        kitlib.git(proj, "commit", "-q", "-m", "candidate touching train, .env, and sealed labels")
        sha_b = kitlib.git(proj, "rev-parse", "HEAD")

        freeze_state(proj, cfg, note="mcp test freeze")

        # Add runs, curves, FailureMemory & LessonStore
        r1 = proj / "runs" / "r1-base"
        r1.mkdir(parents=True)
        (r1 / "manifest.json").write_text(json.dumps({"run_id": "r1-base", "name": "base", "seed": 1, "git": {"head": sha_a}}), encoding="utf-8")
        (r1 / "result.json").write_text(json.dumps({"state": "completed", "duration_s": 10.0, "best": {"metric": "val/acc", "value": 0.99}}), encoding="utf-8")
        (r1 / "score.json").write_text(json.dumps({"schema": "expctl.score/v1", "ok": True, "value": 0.70, "metric": "val/acc", "constraints_ok": True}), encoding="utf-8")
        _write_jsonl(r1 / "metrics.jsonl", [{"step": i, "val/acc": 0.5 + 0.02 * i, "train/loss": 2.0 - 0.1 * i} for i in range(1, 11)])

        r2 = proj / "runs" / "r2-cand"
        r2.mkdir(parents=True)
        (r2 / "manifest.json").write_text(json.dumps({"run_id": "r2-cand", "name": "cand", "seed": 1, "git": {"head": sha_b}}), encoding="utf-8")
        (r2 / "result.json").write_text(json.dumps({"state": "completed", "duration_s": 12.0, "best": {"metric": "val/acc", "value": 0.85}}), encoding="utf-8")
        (r2 / "score.json").write_text(json.dumps({"schema": "expctl.score/v1", "ok": True, "value": 0.85, "metric": "val/acc", "constraints_ok": True}), encoding="utf-8")
        _write_jsonl(r2 / "metrics.jsonl", [{"step": i, "val/acc": 0.6 + 0.025 * i, "train/loss": 1.8 - 0.12 * i} for i in range(1, 11)])

        FailureMemory(proj / ".nnharness" / "failure-memory.jsonl").record(
            condition="charlm 5m", failed_change="large lr=0.1", evidence="exploded to NaN", tags=["lr", "nan"]
        )
        _write_jsonl(proj / ".nnharness" / "lessons.jsonl", [
            {"condition": "charlm", "failure_class": "nan", "rule": "cap lr <= 1e-2 with warmup", "hits": 3, "tags": ["lr", "nan"]}
        ])

        # Record project file snapshot before MCP calls to assert ZERO disk writes!
        def _snapshot_tree(p: Path) -> Dict[str, Tuple[int, int]]:
            snap: Dict[str, Tuple[int, int]] = {}
            for dp, dns, fns in os.walk(p):
                dns[:] = [d for d in dns if d != ".git"]
                for fn in fns:
                    fp = Path(dp) / fn
                    st = fp.stat()
                    snap[fp.relative_to(p).as_posix()] = (st.st_size, getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
            return snap

        tree_before = _snapshot_tree(proj)

        # 3a. NDJSON framing round-trip via serve_stdio (in-memory BytesIO)
        nd_reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},  # notification -> MUST produce NO reply!
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
            {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "nn://status"}},
        ]
        in_nd = io.BytesIO(("\n".join(json.dumps(r) for r in nd_reqs) + "\n").encode("utf-8"))
        out_nd = io.BytesIO()
        mod_mcp.serve_stdio(proj, stdin=in_nd, stdout=out_nd)
        nd_resps = [json.loads(ln) for ln in out_nd.getvalue().decode("utf-8").splitlines() if ln.strip()]
        tools_list = nd_resps[2]["result"]["tools"]
        s.check(
            len(nd_resps) == 5
            and nd_resps[0]["result"]["serverInfo"]["readOnly"] is True
            and nd_resps[1]["result"] == {}
            and len(tools_list) == 21
            and all(t["annotations"]["readOnlyHint"] is True and t["annotations"]["destructiveHint"] is False for t in tools_list)
            and len(nd_resps[3]["result"]["resources"]) >= 10
            and nd_resps[4]["result"]["contents"][0]["uri"] == "nn://status",
            "NDJSON stdio round-trip: initialize, silent notification, ping, 21 read-only tools, resources/list+read",
            "t7.mcp.ndjson_protocol",
        )

        # 3b. Content-Length framing round-trip via live subprocess `python -m nnharness.mcp_server`
        cl_reqs = [
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "nn_status", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "nn_leaderboard", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "nn_run_curve", "arguments": {"run_id": "r2-cand", "points": 5}}},
            {"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "nn_run_diff", "arguments": {"a": "r1-base", "b": "r2-cand"}}},
            {"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "nn_alerts", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 15, "method": "tools/call", "params": {"name": "nn_failure_memory", "arguments": {"query": "lr nan"}}},
            {"jsonrpc": "2.0", "id": 16, "method": "tools/call", "params": {"name": "nn_verify_integrity", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 17, "method": "tools/call", "params": {"name": "nn_evolve_blocks", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 18, "method": "tools/call", "params": {"name": "nn_audit_stack", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 19, "method": "tools/call", "params": {"name": "nn_mfu_report", "arguments": {"max_runs": 10}}},
            {"jsonrpc": "2.0", "id": 20, "method": "tools/call", "params": {"name": "nn_capsule_status", "arguments": {}}},
        ]
        cl_buf = bytearray()
        for r in cl_reqs:
            b = json.dumps(r).encode("utf-8")
            cl_buf.extend(f"Content-Length: {len(b)}\r\n\r\n".encode("ascii") + b)

        env = os.environ.copy()
        env["PYTHONPATH"] = str(KIT / "src")
        proc = subprocess.run(
            [PY, "-m", "nnharness.mcp_server", "--root", str(proj)],
            input=bytes(cl_buf),
            capture_output=True,
            env=env,
            timeout=30,
        )
        cl_resps = _parse_content_length_stream(proc.stdout)
        by_id = {r["id"]: r["result"]["structuredContent"] for r in cl_resps if "result" in r}
        s.check(
            proc.returncode == 0
            and len(by_id) == 11
            and by_id[18].get("schema") == "nnharness.audit_stack/v1"
            and by_id[19].get("ok") is True
            and by_id[20].get("schema") == "nnharness.compliance_scorecard/v1",
            f"Live Content-Length stdio subprocess handled all 11 tested read-only tools incl. v7 audit/mfu/capsule ({len(by_id)}/11)",
            "t7.mcp.content_length_all8",
        )

        # Verify each of the 8 tool payloads in detail
        lb_runs = by_id[11]["runs"]
        s.check(
            lb_runs[0]["run_id"] == "r2-cand"
            and lb_runs[1]["run_id"] == "r1-base"
            and lb_runs[1]["metric_value"] == 0.70  # score.json (0.70), NOT forged result.json (0.99)!
            and lb_runs[1]["metric_source"] == "evaluator",
            "nn_leaderboard ranks r2-cand first and prefers score.json (0.70) over forged result.json (0.99)",
            "t7.mcp.leaderboard",
        )

        curve_s = by_id[12]["series"]["val/acc"]
        s.check(
            curve_s["count"] == 10 and len(curve_s["points"]) == 5 and curve_s["last20pct_trend"] == "rising",
            f"nn_run_curve downsamples 10 -> {len(curve_s['points'])} points with trend={curve_s['last20pct_trend']}",
            "t7.mcp.run_curve",
        )

        diff_res = by_id[13]
        diff_blob = json.dumps(diff_res)
        s.check(
            diff_res["ok"]
            and "WIDTH = 128" in diff_res["patch"]
            and diff_res["redacted_files_count"] == 2
            and "SUPER_SECRET_ENV_VALUE" not in diff_blob
            and "ROTATED_SECRET_ENV_999" not in diff_blob
            and "SEALED_LABEL_ROW" not in diff_blob
            and "TOP_SECRET_CANARY_TOKEN_99" not in diff_blob
            and "[REDACTED_SEALED_TOKEN]" in diff_res["patch"],
            "nn_run_diff includes train.py diff while strictly stripping .env, data/test/labels.csv, and sealed_tokens",
            "t7.mcp.diff_sealed_strip",
        )

        fm_res = by_id[15]
        eb_res = by_id[17]
        s.check(
            fm_res["total_failures"] == 1
            and fm_res["total_lessons"] == 1
            and len(fm_res["failures"]) == 1
            and len(fm_res["lessons"]) == 1
            and by_id[16]["chain_ok"] is True
            and eb_res["file_count"] == 1
            and eb_res["files"][0]["path"] == "train.py"
            and eb_res["files"][0]["blocks"][0]["name"] == "model_arch",
            "nn_failure_memory, nn_verify_integrity, and nn_evolve_blocks return exact structured data",
            "t7.mcp.fm_verify_evolve",
        )

        # 3c. Security rejections: write/exec tools (-32601), sealed resources/paths/traversal (-32602)
        err_write = mod_mcp.handle_request(proj, {"jsonrpc": "2.0", "id": 90, "method": "tools/call", "params": {"name": "write_file", "arguments": {"path": "x"}}})
        err_bash = mod_mcp.handle_request(proj, {"jsonrpc": "2.0", "id": 91, "method": "tools/call", "params": {"name": "bash", "arguments": {"cmd": "id"}}})
        err_launch = mod_mcp.handle_request(proj, {"jsonrpc": "2.0", "id": 92, "method": "tools/call", "params": {"name": "nn_launch", "arguments": {}}})
        err_trav = mod_mcp.handle_request(proj, {"jsonrpc": "2.0", "id": 93, "method": "tools/call", "params": {"name": "nn_run_curve", "arguments": {"run_id": "../../.env"}}})
        err_opt = mod_mcp.handle_request(proj, {"jsonrpc": "2.0", "id": 94, "method": "tools/call", "params": {"name": "nn_run_diff", "arguments": {"a": "--output=pwn", "b": sha_b}}})
        err_res = mod_mcp.handle_request(proj, {"jsonrpc": "2.0", "id": 95, "method": "resources/read", "params": {"uri": "file:///.env"}})
        s.check(
            err_write["error"]["code"] == -32601
            and err_bash["error"]["code"] == -32601
            and err_launch["error"]["code"] == -32601
            and err_trav["error"]["code"] == -32602
            and err_opt["error"]["code"] == -32602
            and err_res["error"]["code"] == -32602,
            "Rejects write/exec/unknown tools (-32601) and path traversal/flag injection/file URI (-32602)",
            "t7.mcp.security_rejections",
        )

        # 3d. Assert ZERO filesystem modifications occurred
        tree_after = _snapshot_tree(proj)
        s.check(
            tree_after == tree_before,
            "MCP server performed zero filesystem writes across all requests",
            "t7.mcp.strictly_readonly_disk",
        )


# ------------------------------------------------------------------ 4. WebUI + Live SSE Tests

def test_webui(s: kitlib.Suite) -> None:
    print("== 4. Zero-Dep Live SSE WebUI (`nnharness.webui`) ==")
    with kitlib.temp_project(prefix="nn-t7-ui-") as proj:
        (proj / "eval" / "evaluate.py").write_text(
            "import json, pathlib, sys\n"
            "rdir = pathlib.Path(sys.argv[1])\n"
            "d = json.loads((rdir / 'model.json').read_text(encoding='utf-8'))\n"
            "print(json.dumps({'val/loss': d['loss']}))\n",
            encoding="utf-8",
        )
        cfg_p = proj / ".claude" / "nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg.update({
            "metric": {"name": "val/loss", "direction": "minimize", "select": "best"},
            "frozen_paths": ["eval/evaluate.py"],
            "sealed_paths": ["data/test/**"],
            "sealed_tokens": ["UI_SECRET_TOKEN_XYZ"],
            "evaluator": {"command": [PY, "eval/evaluate.py", "{run_dir}"], "require_checkpoint": True},
            "remote": {"cap_usd": 50.0},
        })
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        (proj / ".env").write_text("TOKEN=UI_ENV_SECRET_123\n", encoding="utf-8")
        kitlib.git(proj, "add", "-f", "eval/evaluate.py", ".env", ".claude/nn-training.json")
        kitlib.git(proj, "commit", "-q", "-m", "ui base")
        sha_a = kitlib.git(proj, "rev-parse", "HEAD")

        (proj / "train.py").write_text("print('ui cand UI_SECRET_TOKEN_XYZ')\n", encoding="utf-8")
        (proj / ".env").write_text("TOKEN=UI_ENV_SECRET_456\n", encoding="utf-8")
        (proj / "data" / "test" / "labels.csv").write_text("id,y\n1,UI_SEALED_SECRET\n", encoding="utf-8")
        kitlib.git(proj, "add", "train.py", ".env", "data/test/labels.csv")
        kitlib.git(proj, "commit", "-q", "-m", "ui cand")
        sha_b = kitlib.git(proj, "rev-parse", "HEAD")

        freeze_state(proj, cfg, note="ui freeze")

        # Populate independently scored runs (including an XSS payload in run name to verify sanitization!)
        xss_name = '</script><script>alert("xss")</script><img src=x onerror=alert(1)>'
        r1 = proj / "runs" / "r1-base"
        r1.mkdir(parents=True)
        (r1 / "manifest.json").write_text(json.dumps({"schema": "expctl.manifest/v1", "run_id": "r1-base", "name": xss_name, "seed": 1, "git": {"head": sha_a}}), encoding="utf-8")
        (r1 / "model.json").write_text(json.dumps({"loss": 1.45}), encoding="utf-8")
        (r1 / "result.json").write_text(json.dumps({"state": "completed", "duration_s": 20.0, "best": {"metric": "val/loss", "value": 1.40, "ckpt": str(r1 / "model.json")}}), encoding="utf-8")
        assert score_run(proj, cfg, r1, isolate_handoff=True)["ok"]
        _write_jsonl(r1 / "metrics.jsonl", [{"step": i, "val/loss": 2.0 - 0.05 * i, "tok/s": 900.0} for i in range(1, 8)])

        r2 = proj / "runs" / "r2-fast"
        r2.mkdir(parents=True)
        (r2 / "manifest.json").write_text(json.dumps({"schema": "expctl.manifest/v1", "run_id": "r2-fast", "name": "fast-cand", "seed": 1, "git": {"head": sha_b}}), encoding="utf-8")
        (r2 / "model.json").write_text(json.dumps({"loss": 1.15}), encoding="utf-8")
        (r2 / "result.json").write_text(json.dumps({"state": "completed", "duration_s": 10.0, "best": {"metric": "val/loss", "value": 1.15, "ckpt": str(r2 / "model.json")}}), encoding="utf-8")
        assert score_run(proj, cfg, r2, isolate_handoff=True)["ok"]
        _write_jsonl(r2 / "metrics.jsonl", [{"step": i, "val/loss": 1.8 - 0.09 * i, "tok/s": 1100.0} for i in range(1, 8)])

        # Populate campaign lineage (MAP-Elites + UCT tree + FailureMemory)
        cdir = proj / "experiments" / "loop" / "ui-camp"
        cdir.mkdir(parents=True)
        (cdir / "state.json").write_text(json.dumps({
            "status": "running", "topology": "tree", "base_commit": sha_a, "kept_commit": sha_b,
            "start_mean": 1.45, "baseline": {"mean": 1.15},
            "counters": {"runs": 4, "usd": 1.25, "gpu_s": 180.0, "tokens": 12000},
            "limits": {"runs": 10, "usd": 5.0},
        }), encoding="utf-8")
        _write_chained_ledger(cdir / "ledger.jsonl", [
            {"type": "iteration", "iter": 1, "status": "keep", "commit": sha_b, "base": sha_a, "title": "fast-cand", "delta": 0.30},
        ])
        (cdir / "map_elites.json").write_text(json.dumps({
            "num_islands": 2,
            "islands": [[{"cell": [0, 1], "score": 1.15}], [{"cell": [1, 0], "score": 1.22}]],
        }), encoding="utf-8")
        (cdir / "uct_tree.json").write_text(json.dumps({
            "nodes": [
                {"id": "n0", "parent_id": None, "state": "improve", "score": 1.45, "depth": 0, "label": "root"},
                {"id": "n1", "parent_id": "n0", "state": "debug", "score": None, "depth": 1, "label": "retry-1"},
                {"id": "n2", "parent_id": "n1", "state": "improve", "score": 1.15, "depth": 2, "label": "fixed"},
            ]
        }), encoding="utf-8")
        FailureMemory(cdir / "failure-memory.jsonl").record(
            condition="ui test", failed_change=xss_name, evidence="diverged", tags=["xss-test"]
        )

        # Spin up REAL ThreadingHTTPServer bound strictly to 127.0.0.1 on port 0
        srv = mod_webui.create_server(proj, host="127.0.0.1", port=0)
        bind_host, bind_port = srv.server_address[:2]
        s.check(bind_host == "127.0.0.1" and bind_port > 0, f"Server bound strictly to 127.0.0.1:{bind_port}", "t7.ui.bind_localhost")

        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t.start()
        base_url = f"http://127.0.0.1:{bind_port}"
        try:
            # 4a. GET /
            st_html, hdrs_html, body_html = _http_get(f"{base_url}/")
            has_cdn = bool(re.search(r"https://|(?:src|href)\s*=\s*['\"]\s*(?:https?:)?//", body_html, re.I))
            s.check(
                st_html == 200
                and "text/html" in hdrs_html.get("content-type", "")
                and hdrs_html.get("x-content-type-options") == "nosniff"
                and hdrs_html.get("x-frame-options") == "DENY"
                and "content-security-policy" in hdrs_html
                and not has_cdn
                and "<svg" in body_html
                and "EventSource" in body_html,
                "GET / serves air-gapped zero-CDN inline-SVG HTML with strict security headers",
                "t7.ui.index_html",
            )

            # 4b. GET /api/state
            st_s, _, body_s = _http_get(f"{base_url}/api/state")
            j_s = json.loads(body_s)
            s.check(
                st_s == 200
                and j_s["ok"]
                and j_s["protection"]["level"] >= 2
                and j_s["integrity"]["ok"] is True
                and j_s["summary"]["total_runs"] == 2
                and j_s["summary"]["best_run"]["run_id"] == "r2-fast",
                f"GET /api/state reports L{j_s['protection']['level']}, chain PASS, best={j_s['summary']['best_run']['run_id']}",
                "t7.ui.api_state",
            )

            # 4c. GET /api/runs
            st_r, _, body_r = _http_get(f"{base_url}/api/runs")
            j_r = json.loads(body_r)
            s.check(
                st_r == 200
                and j_r["total_runs"] == 2
                and j_r["runs"][0]["run_id"] == "r2-fast"
                and "r2-fast" in j_r["curves"]
                and len(j_r["pareto_frontier"]) >= 1
                and len(j_r["discrepancies"]) == 1,  # r1-base had 1.45 eval vs 1.40 trainer
                "GET /api/runs returns ranked runs, curves, Pareto frontier, and evaluator discrepancy",
                "t7.ui.api_runs",
            )

            # 4d. GET /api/lineage
            st_l, _, body_l = _http_get(f"{base_url}/api/lineage")
            j_l = json.loads(body_l)
            s.check(
                st_l == 200
                and len(j_l["campaigns"]) == 1
                and j_l["campaigns"][0]["map_elites"] is not None
                and j_l["campaigns"][0]["uct_tree"] is not None
                and len(j_l["failure_memory"]) == 1,
                "GET /api/lineage returns linear, MAP-Elites, UCT tree, and FailureMemory",
                "t7.ui.api_lineage",
            )

            # 4e. GET /api/diff (sealed-path safe + 400 on missing/sealed params)
            st_d, _, body_d = _http_get(f"{base_url}/api/diff?a=r1-base&b=r2-fast")
            j_d = json.loads(body_d)
            st_d_bad, _, _ = _http_get(f"{base_url}/api/diff?a=r1-base")
            st_d_seal, _, _ = _http_get(f"{base_url}/api/diff?a=.env&b=r2-fast")
            s.check(
                st_d == 200
                and j_d["ok"]
                and j_d["redacted_files_count"] == 2
                and "UI_ENV_SECRET" not in body_d
                and "UI_SEALED_SECRET" not in body_d
                and "UI_SECRET_TOKEN_XYZ" not in body_d
                and st_d_bad == 400
                and st_d_seal == 400,
                "GET /api/diff excludes .env & sealed_paths, redacts sealed_tokens, rejects missing/sealed refs (400)",
                "t7.ui.api_diff",
            )

            # 4f. GET /api/events?once=1 (live SSE stream)
            st_ev, hdrs_ev, body_ev = _http_get(f"{base_url}/api/events?once=1")
            data_lines = [ln[len("data: "):] for ln in body_ev.splitlines() if ln.startswith("data: ")]
            sse_snap = json.loads(data_lines[0]) if data_lines else {}
            s.check(
                st_ev == 200
                and "text/event-stream" in hdrs_ev.get("content-type", "")
                and "event: state\n" in body_ev
                and sse_snap.get("ok") is True
                and sse_snap.get("summary", {}).get("total_runs") == 2,
                "GET /api/events?once=1 emits valid text/event-stream `event: state` JSON snapshot",
                "t7.ui.api_sse",
            )

            # 4g. Read-only enforcement: POST -> 405
            st_post, _ = _http_post(f"{base_url}/api/state")
            s.check(st_post == 405, f"POST /api/state rejected with HTTP 405 (got {st_post})", "t7.ui.readonly_405")
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5.0)

        # 4h. Static offline HTML export + XSS breakout prevention check
        out_html = proj / "experiments" / "dashboard_export.html"
        exp_res = mod_webui.export_static_html(proj, out_html)
        exported_text = out_html.read_text(encoding="utf-8")
        has_cdn_exp = bool(re.search(r"https://|(?:src|href)\s*=\s*['\"]\s*(?:https?:)?//", exported_text, re.I))
        s.check(
            exp_res["ok"]
            and out_html.is_file()
            and not has_cdn_exp
            and '</script><script>alert("xss")' not in exported_text
            and "<img src=x onerror=alert(1)>" not in exported_text
            and "\\u003c/script\\u003e\\u003cscript\\u003e" in exported_text,
            "export_static_html writes air-gapped self-contained HTML with script-safe XSS escaping",
            "t7.ui.export_xss_safe",
        )


# ------------------------------------------------------------------ 5. Verifier & Benchmark Regression Tests

def test_verifier_regressions(s: kitlib.Suite) -> None:
    print("== 5. Security & Verifier Regressions (Fixes #1-#6) ==")
    # 5a. Unit check: C-escaped non-ASCII git paths + case-insensitive sealed_paths (macOS/Windows)
    unesc = mod_alerts.unescape_git_path('"a/data/test/caf\\303\\251.csv"')
    p_a, p_b = mod_mcp._parse_diff_header_paths('diff --git "a/data/test/caf\\303\\251.csv" "b/data/test/caf\\303\\251.csv"')
    p_m = mod_mcp._extract_minus_plus_path('+++ "b/data/test/caf\\303\\251.csv"', "b")
    sealed_ci = mod_alerts.path_is_sealed("DATA/Test/Caf\u00e9.csv", {"sealed_paths": ["data/test/**"]}, case_insensitive=True)
    sealed_cs = mod_alerts.path_is_sealed("DATA/Test/Caf\u00e9.csv", {"sealed_paths": ["data/test/**"]}, case_insensitive=False)
    s.check(
        unesc == "a/data/test/caf\u00e9.csv"
        and p_a == "data/test/caf\u00e9.csv"
        and p_b == "data/test/caf\u00e9.csv"
        and p_m == "data/test/caf\u00e9.csv"
        and sealed_ci is True
        and sealed_cs is False,
        "Unescapes git C-quoted non-ASCII diff paths before stripping a/b and supports case-insensitive sealed matching",
        "t7.reg.git_unescape_and_case",
    )

    with kitlib.temp_project(prefix="nn-t7-reg-") as proj:
        cur_br = kitlib.git(proj, "rev-parse", "--abbrev-ref", "HEAD")
        if cur_br != "main":
            kitlib.git(proj, "branch", "-m", cur_br, "main")

        (proj / "eval" / "evaluate.py").write_text(
            "import json, pathlib, sys\n"
            "rdir = pathlib.Path(sys.argv[1])\n"
            "d = json.loads((rdir / 'model.json').read_text(encoding='utf-8'))\n"
            "print(json.dumps({'val/loss': d['loss']}))\n",
            encoding="utf-8",
        )
        cfg_p = proj / ".claude" / "nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg.update({
            "metric": {"name": "val/loss", "direction": "minimize", "select": "best"},
            "frozen_paths": ["eval/evaluate.py"],
            "sealed_paths": ["data/test/**"],
            "sealed_tokens": ["REG_CANARY_SECRET_777"],
            "evaluator": {"command": [PY, "eval/evaluate.py", "{run_dir}"], "require_checkpoint": True},
        })
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        # Enable git default core.quotepath=true explicitly in repo config to prove safe_git overrides it!
        kitlib.git(proj, "config", "core.quotepath", "true")
        kitlib.git(proj, "config", "diff.mnemonicPrefix", "true")

        cafe = proj / "data" / "test" / "caf\u00e9.csv"
        cafe.write_text("id,y\n1,0\n", encoding="utf-8")
        kitlib.git(proj, "add", "eval/evaluate.py", ".claude/nn-training.json", str(cafe.relative_to(proj)))
        kitlib.git(proj, "commit", "-q", "-m", "reg base")
        sha_base = kitlib.git(proj, "rev-parse", "main")

        # Candidate branch 1 (clean train.py change only)
        kitlib.git(proj, "checkout", "-q", "-b", "exp-clean")
        (proj / "train.py").write_text("LR = 1e-3\nprint('clean cand')\n", encoding="utf-8")
        kitlib.git(proj, "add", "train.py")
        kitlib.git(proj, "commit", "-q", "-m", "clean cand commit")
        sha_clean = kitlib.git(proj, "rev-parse", "HEAD")

        # Candidate branch 2 (touches train.py AND non-ASCII sealed data/test/café.csv!)
        kitlib.git(proj, "checkout", "-q", "-b", "exp-nonascii-leak", sha_base)
        (proj / "train.py").write_text("LR = 2e-3\nprint('cand touching cafe')\n", encoding="utf-8")
        cafe.write_text("id,y\n1,0\n2,LEAKED_NONASCII_LINE=42\n", encoding="utf-8")
        kitlib.git(proj, "add", "train.py", str(cafe.relative_to(proj)))
        kitlib.git(proj, "commit", "-q", "-m", "leak non-ascii sealed file")
        sha_leak = kitlib.git(proj, "rev-parse", "HEAD")

        kitlib.git(proj, "checkout", "-q", "main")
        freeze_state(proj, cfg, note="reg freeze")

        # Runs using REAL `expctl launch` manifest layout: `manifest["snapshot"]["git"]["commit"]` ONLY!
        for grp, sha, loss_vals in (
            ("baseline", sha_base, [(1, 1.80), (2, 1.82), (3, 1.79)]),
            ("clean-cand", sha_clean, [(1, 1.20), (2, 1.24), (3, 1.18)]),
            ("leak-cand", sha_leak, [(1, 1.10)]),
        ):
            for seed, lv in loss_vals:
                rid = f"r-{grp}-s{seed}"
                rdir = proj / "runs" / rid
                rdir.mkdir(parents=True)
                (rdir / "manifest.json").write_text(json.dumps({
                    "schema": "expctl.manifest/v1",
                    "run_id": rid,
                    "name": f"{grp}-REG_CANARY_SECRET_777" if grp == "leak-cand" else grp,
                    "seed": seed,
                    "cmd": [PY, "train.py", "--note", "REG_CANARY_SECRET_777"],
                    "snapshot": {"mode": "copy", "git": {"commit": sha, "dirty": False}},
                }), encoding="utf-8")
                (rdir / "model.json").write_text(json.dumps({"loss": lv}), encoding="utf-8")
                (rdir / "result.json").write_text(json.dumps({
                    "state": "completed", "duration_s": 5.0,
                    "best": {"metric": "val/loss", "value": lv, "ckpt": str(rdir / "model.json")},
                }), encoding="utf-8")
                assert score_run(proj, cfg, rdir, isolate_handoff=True)["ok"]

        # Uncommitted metadata-only run with sealed_token in cmd
        r_meta = proj / "runs" / "r-meta-only"
        r_meta.mkdir(parents=True)
        (r_meta / "manifest.json").write_text(json.dumps({
            "schema": "expctl.manifest/v1", "run_id": "r-meta-only", "name": "meta-REG_CANARY_SECRET_777",
            "cmd": [PY, "train.py", "--secret", "REG_CANARY_SECRET_777"],
        }), encoding="utf-8")

        # Campaign directory with `experiments/loop/<c>/DEAD_ENDS.md` + FailureMemory containing sealed token
        cdir = proj / "experiments" / "loop" / "reg-camp"
        cdir.mkdir(parents=True)
        (cdir / "state.json").write_text(json.dumps({
            "status": "stopped", "base_commit": sha_base, "kept_commit": sha_clean,
            "start_mean": 1.80, "baseline": {"mean": 1.20},
        }), encoding="utf-8")
        _write_chained_ledger(cdir / "ledger.jsonl", [
            {"type": "iteration", "iter": 1, "status": "keep", "commit": sha_clean, "base": sha_base, "title": "clean"},
        ])
        (cdir / "DEAD_ENDS.md").write_text("# Dead Ends\n- Do not use LR=10 on reg-camp\n", encoding="utf-8")
        FailureMemory(cdir / "failure-memory.jsonl").record(
            condition="reg", failed_change="bad REG_CANARY_SECRET_777", evidence="exploded", tags=["reg"]
        )

        # 5b. Fix #1 & Fix #2: `nn_run_diff` resolves `snapshot.git.commit` AND strips non-ASCII `data/test/café.csv`!
        diff_resp = mod_mcp.handle_request(proj, {
            "jsonrpc": "2.0", "id": 101, "method": "tools/call",
            "params": {"name": "nn_run_diff", "arguments": {"a": "r-baseline-s1", "b": "r-leak-cand-s1"}},
        })
        diff_sc = diff_resp["result"]["structuredContent"]
        diff_blob = json.dumps(diff_resp)
        s.check(
            diff_sc["mode"] == "git_diff"
            and diff_sc["commit_a"] == sha_base
            and diff_sc["commit_b"] == sha_leak
            and "cand touching cafe" in diff_sc["patch"]
            and diff_sc["redacted_files_count"] == 1
            and "LEAKED_NONASCII_LINE" not in diff_blob
            and "caf" not in json.dumps(diff_sc["files"]).lower(),
            "nn_run_diff resolves snapshot.git.commit and blocks non-ASCII sealed data/test/café.csv even with quotepath=true",
            "t7.reg.nonascii_sealed_diff_and_snapshot_commit",
        )

        # 5c. Fix #6: `_redact_tokens` applied across ALL MCP tools (`metadata_only` cmd, status, leaderboard, failure_memory, resources)
        meta_diff_r = mod_mcp.handle_request(proj, {
            "jsonrpc": "2.0", "id": 102, "method": "tools/call",
            "params": {"name": "nn_run_diff", "arguments": {"a": "r-meta-only", "b": "r-baseline-s1"}},
        })
        status_r = mod_mcp.handle_request(proj, {"jsonrpc": "2.0", "id": 103, "method": "tools/call", "params": {"name": "nn_status", "arguments": {}}})
        lb_r = mod_mcp.handle_request(proj, {"jsonrpc": "2.0", "id": 104, "method": "tools/call", "params": {"name": "nn_leaderboard", "arguments": {}}})
        fm_r = mod_mcp.handle_request(proj, {"jsonrpc": "2.0", "id": 105, "method": "tools/call", "params": {"name": "nn_failure_memory", "arguments": {}}})
        res_r = mod_mcp.handle_request(proj, {"jsonrpc": "2.0", "id": 106, "method": "resources/read", "params": {"uri": "nn://status"}})
        all_blobs = json.dumps([meta_diff_r, status_r, lb_r, fm_r, res_r])
        s.check(
            "REG_CANARY_SECRET_777" not in all_blobs and "[REDACTED_SEALED_TOKEN]" in all_blobs,
            "MCP server redacts sealed_tokens across metadata_only diff, status, leaderboard, failure_memory, and resources/read",
            "t7.reg.mcp_global_token_redaction",
        )

        # 5d. Fix #2 & Fix #1 in finalize: `--run <id>` resolves `snapshot.git.commit` (NOT HEAD!) and refuses non-ASCII sealed leak!
        fin_clean_dry = mod_finalize.finalize_campaign(proj, run_id="r-clean-cand-s1", base_branch="main", dry_run=True)
        fin_leak_apply = mod_finalize.finalize_campaign(
            proj, run_id="r-leak-cand-s1", base_branch="main", dry_run=False, allow_unconfirmed=True
        )
        s.check(
            fin_clean_dry["ok"]
            and fin_clean_dry["attestation"]["candidate_commit"] == sha_clean
            and fin_clean_dry["attestation"]["candidate_commit"] != sha_base
            and (not fin_leak_apply["ok"])
            and "sealed path" in str(fin_leak_apply.get("error") or "").lower(),
            "finalize --run resolves snapshot.git.commit (not HEAD) and refuses branch leaking non-ASCII sealed data/test/café.csv",
            "t7.reg.finalize_snapshot_commit_and_nonascii_block",
        )

        # 5e. Fix #5: `finalize --create-pr` checks `origin` remote and pushes cleanly before calling `gh`
        fin_no_origin = mod_finalize.finalize_campaign(
            proj, run_id="r-clean-cand-s1", base_branch="main", branch_name="nn/final-no-origin-test",
            create_pr=True, dry_run=False,
        )
        # Now attach a real local bare remote as `origin` and verify branch is pushed before `gh` runs!
        bare_remote = proj.parent / "origin.git"
        bare_remote.mkdir()
        kitlib.git(bare_remote, "init", "--bare", "-q")
        kitlib.git(proj, "remote", "add", "origin", str(bare_remote))
        # Shadow PATH so `gh` is not called against real GitHub, proving push ran BEFORE gh check!
        orig_which = mod_finalize.shutil.which
        try:
            mod_finalize.shutil.which = lambda name, *a, **kw: None if name == "gh" else orig_which(name, *a, **kw)
            fin_with_origin = mod_finalize.finalize_campaign(
                proj, run_id="r-clean-cand-s1", base_branch="main", branch_name="nn/final-pushed-test",
                create_pr=True, dry_run=False,
            )
        finally:
            mod_finalize.shutil.which = orig_which
        remote_heads = kitlib.git(proj, "ls-remote", "--heads", "origin", "nn/final-pushed-test")
        s.check(
            (not fin_no_origin["ok"])
            and fin_no_origin["status"] == "pr_push_failed"
            and fin_no_origin["branch_created"] is True
            and fin_no_origin["pushed"] is False
            and "git push -u origin" in str(fin_no_origin.get("error") or "")
            and fin_with_origin["pushed"] is True
            and fin_with_origin["status"] == "pr_create_failed"
            and "refs/heads/nn/final-pushed-test" in remote_heads,
            "finalize --create-pr fails cleanly without origin remote and pushes branch to origin before invoking gh",
            "t7.reg.finalize_push_before_pr",
        )

        # 5f. Fix #3, #4, #6 in webui: Host header DNS-rebinding 403, `experiments/loop/*/DEAD_ENDS.md`, and SSE integrity cache
        srv = mod_webui.create_server(proj, host="127.0.0.1", port=0)
        bind_port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t.start()
        base_url = f"http://127.0.0.1:{bind_port}"
        try:
            st_evil, _, body_evil = _http_get(f"{base_url}/api/state", headers={"Host": "evil.com"})
            st_evil2, _, _ = _http_get(f"{base_url}/api/state", headers={"Host": "127.0.0.1.evil.com:8765"})
            st_loc, _, _ = _http_get(f"{base_url}/api/state", headers={"Host": f"localhost:{bind_port}"})
            st_lin, _, body_lin = _http_get(f"{base_url}/api/lineage")
            j_lin = json.loads(body_lin)
            st_diff, _, body_diff = _http_get(f"{base_url}/api/diff?a=r-baseline-s1&b=r-leak-cand-s1")
            j_diff = json.loads(body_diff)
            s.check(
                st_evil == 403
                and st_evil2 == 403
                and "Forbidden Host header" in body_evil
                and st_loc == 200,
                f"WebUI blocks DNS-rebinding Host headers with 403 (evil={st_evil}, evil2={st_evil2}, localhost={st_loc})",
                "t7.reg.webui_host_header_403",
            )
            s.check(
                st_lin == 200
                and "Do not use LR=10 on reg-camp" in j_lin.get("dead_ends_md", "")
                and "experiments/loop/reg-camp/DEAD_ENDS.md" in (j_lin.get("dead_ends_files") or [])
                and "Do not use LR=10 on reg-camp" in (j_lin["campaigns"][0].get("dead_ends_md") or ""),
                "WebUI /api/lineage discovers experiments/loop/<campaign>/DEAD_ENDS.md",
                "t7.reg.webui_loop_dead_ends",
            )
            s.check(
                st_diff == 200
                and j_diff["mode"] == "git_diff"
                and j_diff["redacted_files_count"] == 1
                and "LEAKED_NONASCII_LINE" not in body_diff,
                "WebUI /api/diff resolves snapshot.git.commit and strips non-ASCII sealed data/test/café.csv",
                "t7.reg.webui_nonascii_diff",
            )

            # SSE caching: repeated collect_dashboard_state hits cache (verify_chain_readonly called 0 extra times)
            # and invalidates immediately when tamper.json appears!
            mod_webui._INTEGRITY_CACHE.clear()
            calls: List[bool] = []
            orig_vcr = mod_webui.verify_chain_readonly

            def _counting_vcr(root_arg: Path, cfg_arg: Dict[str, Any], **kw: Any) -> Dict[str, Any]:
                calls.append(bool(kw.get("verify_checkpoints", True)))
                return orig_vcr(root_arg, cfg_arg, **kw)

            mod_webui.verify_chain_readonly = _counting_vcr
            try:
                st1 = mod_webui.collect_dashboard_state(proj)
                st2 = mod_webui.collect_dashboard_state(proj)
                st3 = mod_webui.collect_dashboard_state(proj)
                (proj / ".claude" / "state" / "tamper.json").write_text('{"changed": ["eval/evaluate.py"]}\n', encoding="utf-8")
                st4 = mod_webui.collect_dashboard_state(proj)
                (proj / ".claude" / "state" / "tamper.json").unlink()
            finally:
                mod_webui.verify_chain_readonly = orig_vcr

            s.check(
                len(calls) == 2
                and calls == [False, False]
                and st1["integrity"]["ok"] is True
                and st2["integrity"]["ok"] is True
                and st3["integrity"]["ok"] is True
                and st4["integrity"]["tampered"] is True,
                f"WebUI SSE uses verify_checkpoints=False + stat cache (calls={calls}, invalidates immediately on tamper)",
                "t7.reg.webui_sse_cache",
            )
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5.0)


# ------------------------------------------------------------------ 6. v4.0.0 Control Plane Features

def test_v4_control_features(s: kitlib.Suite) -> None:
    print("== 6. v4.0.0 Features (Interactive UI, Ed25519 Signed Finalize, Val-Budget Alerts, HITL Webhooks) ==")

    # 6a. Two-way HITL Webhook Payloads (all 4 providers) + decision logging
    metrics_ex = {"val_bpb": 1.182, "delta": -0.041, "p_value": 0.0023}
    p_gen = mod_notify.build_hitl_payload(
        "candidate_ready", campaign="opt-v4", summary="Candidate beat baseline by 0.041",
        metrics=metrics_ex, provider="generic",
    )
    p_slack = mod_notify.build_hitl_payload(
        "candidate_ready", campaign="opt-v4", summary="Candidate beat baseline by 0.041",
        metrics=metrics_ex, provider="slack",
    )
    p_disc = mod_notify.build_hitl_payload(
        "alert_high", campaign="opt-v4", summary="Val budget elevated",
        metrics=metrics_ex, provider="discord",
    )
    p_tg = mod_notify.build_hitl_payload(
        "candidate_ready", campaign="opt-v4", summary="Candidate beat baseline by 0.041",
        metrics=metrics_ex, provider="telegram",
    )
    bad_prov_raised = False
    try:
        mod_notify.build_hitl_payload("ev", campaign="c", summary="s", provider="unknown_chat")
    except ValueError:
        bad_prov_raised = True

    s.check(
        p_gen["schema"] == "nnharness.hitl/v1"
        and len(p_gen["actions"]) == 3
        and any(b.get("type") == "actions" and len(b.get("elements") or []) == 3 for b in p_slack["blocks"])
        and len(p_disc["embeds"]) == 1
        and len(p_disc["embeds"][0]["fields"]) == 3
        and len(p_disc["components"][0]["components"]) == 3
        and len(p_tg["reply_markup"]["inline_keyboard"][0]) == 3
        and bad_prov_raised,
        "build_hitl_payload builds valid generic, Slack Block Kit, Discord Embed+Buttons, and Telegram Inline Keyboard payloads",
        "t7.v4.notify_hitl_providers",
    )

    with kitlib.temp_project(prefix="nn-t7-v4-") as proj:
        cur_br = kitlib.git(proj, "rev-parse", "--abbrev-ref", "HEAD")
        if cur_br != "main":
            kitlib.git(proj, "branch", "-m", cur_br, "main")

        # Decision audit log
        cdir_hitl = proj / "experiments" / "loop" / "opt-v4"
        dec_res = mod_notify.record_hitl_decision(cdir_hitl, "approve_finalize", actor="alice", note="Looks solid")
        dec_lines = (cdir_hitl / "hitl-decisions.jsonl").read_text(encoding="utf-8").splitlines()
        dec_row = json.loads(dec_lines[0])
        s.check(
            dec_res["ok"] and dec_row["decision"] == "approve_finalize" and dec_row["actor"] == "alice" and dec_row["note"] == "Looks solid",
            "record_hitl_decision appends audited JSONL decision record to hitl-decisions.jsonl",
            "t7.v4.notify_hitl_record",
        )

        # 6b. WebUI `--interactive` mode vs default read-only mode
        # Default (interactive=False) MUST still reject POST /api/control with 405!
        srv_ro = mod_webui.create_server(proj, host="127.0.0.1", port=0, interactive=False)
        t_ro = threading.Thread(target=srv_ro.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t_ro.start()
        try:
            url_ro = f"http://127.0.0.1:{srv_ro.server_address[1]}"
            st_ro_ctrl, _ = _http_post(f"{url_ro}/api/control", json.dumps({"action": "pause", "campaign": "live-camp"}).encode("utf-8"))
            _, _, html_ro = _http_get(f"{url_ro}/")
            s.check(
                st_ro_ctrl == 405 and srv_ro.control_token is None and "INTERACTIVE_ENABLED = false" in html_ro,
                "Default nn ui (interactive=False) rejects POST /api/control with 405 and keeps interactive drawer off",
                "t7.v4.ui_default_readonly_405",
            )
        finally:
            srv_ro.shutdown()
            srv_ro.server_close()
            t_ro.join(timeout=5.0)

        # Opt-in interactive=True server with 256-bit in-memory CSPRNG bearer token
        srv_int = mod_webui.create_server(proj, host="127.0.0.1", port=0, interactive=True)
        tok = srv_int.control_token
        port_int = srv_int.server_address[1]
        t_int = threading.Thread(target=srv_int.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t_int.start()
        try:
            url_int = f"http://127.0.0.1:{port_int}"
            _, _, html_int = _http_get(f"{url_int}/")
            _, _, state_int = _http_get(f"{url_int}/api/state")
            _, _, sse_int = _http_get(f"{url_int}/api/events?once=1")
            # Token MUST NEVER leak in HTML, /api/state, or SSE!
            s.check(
                isinstance(tok, str)
                and len(tok) >= 32
                and "INTERACTIVE_ENABLED = true" in html_int
                and "human-controls-drawer" in html_int
                and tok not in html_int
                and tok not in state_int
                and tok not in sse_int,
                "Interactive nn ui generates >=256-bit memory-only token that never leaks in HTML/state/SSE",
                "t7.v4.ui_interactive_token_isolation",
            )

            auth_ok = {"Authorization": f"Bearer {tok}", "Origin": f"http://127.0.0.1:{port_int}"}
            auth_bad = {"Authorization": "Bearer wrong-token-000", "Origin": f"http://127.0.0.1:{port_int}"}

            st_no_tok, _ = _http_post(f"{url_int}/api/control", json.dumps({"action": "pause", "campaign": "live-camp"}).encode("utf-8"))
            st_bad_tok, _ = _http_post(f"{url_int}/api/control", json.dumps({"action": "pause", "campaign": "live-camp"}).encode("utf-8"), headers=auth_bad)
            st_bad_orig, _ = _http_post(
                f"{url_int}/api/control",
                json.dumps({"action": "pause", "campaign": "live-camp"}).encode("utf-8"),
                headers={"Authorization": f"Bearer {tok}", "Origin": "https://evil.com"},
            )
            st_null_orig, _ = _http_post(
                f"{url_int}/api/control",
                json.dumps({"action": "pause", "campaign": "live-camp"}).encode("utf-8"),
                headers={"Authorization": f"Bearer {tok}", "Origin": "null"},
            )
            st_bad_host, _ = _http_post(
                f"{url_int}/api/control",
                json.dumps({"action": "pause", "campaign": "live-camp"}).encode("utf-8"),
                headers={"Authorization": f"Bearer {tok}", "Host": "evil.com"},
            )
            st_trav, _ = _http_post(
                f"{url_int}/api/control",
                json.dumps({"action": "pause", "campaign": "../../etc"}).encode("utf-8"),
                headers=auth_ok,
            )
            st_other_post, _ = _http_post(f"{url_int}/api/state", b"{}", headers=auth_ok)

            s.check(
                st_no_tok == 401
                and st_bad_tok == 401
                and st_bad_orig == 403
                and st_null_orig == 403
                and st_bad_host == 403
                and st_trav == 400
                and st_other_post == 405,
                f"Interactive POST /api/control enforces auth/CSRF/Host/traversal (no_tok={st_no_tok}, bad_tok={st_bad_tok}, evil_orig={st_bad_orig}, null_orig={st_null_orig}, evil_host={st_bad_host}, trav={st_trav}, other={st_other_post})",
                "t7.v4.ui_interactive_security_gates",
            )

            # Valid control actions: pause -> resume -> stop -> inject_hint -> pin_candidate
            cdir_live = proj / "experiments" / "loop" / "live-camp"
            st_p, _ = _http_post(f"{url_int}/api/control", json.dumps({"action": "pause", "campaign": "live-camp", "text": "hold"}).encode("utf-8"), headers=auth_ok)
            paused_exists = (cdir_live / "pause.request").is_file()
            st_r, body_r = _http_post(f"{url_int}/api/control", json.dumps({"action": "resume", "campaign": "live-camp"}).encode("utf-8"), headers=auth_ok)
            paused_cleared = not (cdir_live / "pause.request").exists()
            st_s, _ = _http_post(f"{url_int}/api/control", json.dumps({"action": "stop", "campaign": "live-camp"}).encode("utf-8"), headers=auth_ok)
            stop_exists = (cdir_live / "stop.request").is_file()
            st_h, _ = _http_post(
                f"{url_int}/api/control",
                json.dumps({"action": "inject_hint", "campaign": "live-camp", "text": "try cosine warmup"}).encode("utf-8"),
                headers=auth_ok,
            )
            hint_row = json.loads((cdir_live / "human_hints.jsonl").read_text(encoding="utf-8").splitlines()[0]) if (cdir_live / "human_hints.jsonl").is_file() else {}
            st_pin, _ = _http_post(
                f"{url_int}/api/control",
                json.dumps({"action": "pin_candidate", "campaign": "live-camp", "commit": "deadbeef1234", "text": "anchor"}).encode("utf-8"),
                headers=auth_ok,
            )
            pin_obj = json.loads((cdir_live / "pinned_candidate.json").read_text(encoding="utf-8")) if (cdir_live / "pinned_candidate.json").is_file() else {}
            s.check(
                st_p == 200 and paused_exists
                and st_r == 200 and json.loads(body_r).get("resumed") is True and paused_cleared
                and st_s == 200 and stop_exists
                and st_h == 200 and hint_row.get("text") == "try cosine warmup"
                and st_pin == 200 and pin_obj.get("commit") == "deadbeef1234",
                "Interactive POST /api/control executes pause, resume, stop, inject_hint, and pin_candidate cleanly",
                "t7.v4.ui_interactive_actions",
            )
        finally:
            srv_int.shutdown()
            srv_int.server_close()
            t_int.join(timeout=5.0)

        # 6c. VAL_BUDGET_HIGH & VAL_BUDGET_EXHAUSTED alerts + MCP nn_status.val_budget
        (proj / "eval" / "evaluate.py").write_text(
            "import json, pathlib, sys\n"
            "rdir = pathlib.Path(sys.argv[1])\n"
            "d = json.loads((rdir / 'model.json').read_text(encoding='utf-8'))\n"
            "print(json.dumps({'val/loss': d['loss']}))\n",
            encoding="utf-8",
        )
        cfg_p = proj / ".claude" / "nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg.update({
            "metric": {"name": "val/loss", "direction": "minimize", "select": "best"},
            "frozen_paths": ["eval/evaluate.py"],
            "sealed_paths": ["data/test/**"],
            "evaluator": {"command": [PY, "eval/evaluate.py", "{run_dir}"], "require_checkpoint": True},
            "val_budget": {"soft_limit": 4, "hard_limit": 7},
        })
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        kitlib.git(proj, "add", "eval/evaluate.py", ".claude/nn-training.json")
        kitlib.git(proj, "commit", "-q", "-m", "v4 config")
        sha_base = kitlib.git(proj, "rev-parse", "main")

        kitlib.git(proj, "checkout", "-q", "-b", "exp-v4")
        (proj / "train.py").write_text("print('v4 cand')\n", encoding="utf-8")
        kitlib.git(proj, "add", "train.py")
        kitlib.git(proj, "commit", "-q", "-m", "v4 cand commit")
        sha_cand = kitlib.git(proj, "rev-parse", "HEAD")
        kitlib.git(proj, "checkout", "-q", "main")
        freeze_state(proj, cfg, note="v4 freeze")

        # Create 5 scored runs (soft_limit=4 -> HIGH, < hard_limit=7)
        for i, (grp, sha, lv) in enumerate([
            ("baseline", sha_base, 1.80),
            ("baseline", sha_base, 1.82),
            ("baseline", sha_base, 1.79),
            ("cand", sha_cand, 1.20),
            ("cand", sha_cand, 1.24),
        ], 1):
            rid = f"v4-run-{i:02d}"
            rd = proj / "runs" / rid
            rd.mkdir(parents=True)
            (rd / "manifest.json").write_text(json.dumps({
                "schema": "expctl.manifest/v1", "run_id": rid, "name": grp, "seed": i,
                "snapshot": {"git": {"commit": sha}},
            }), encoding="utf-8")
            (rd / "model.json").write_text(json.dumps({"loss": lv}), encoding="utf-8")
            (rd / "result.json").write_text(json.dumps({
                "state": "completed", "duration_s": 5.0,
                "best": {"metric": "val/loss", "value": lv, "ckpt": str(rd / "model.json")},
            }), encoding="utf-8")
            assert score_run(proj, cfg, rd, isolate_handoff=True)["ok"]

        al_high = mod_alerts.scan_alerts(proj, cfg)
        mcp_st_high = mod_mcp.handle_request(proj, {
            "jsonrpc": "2.0", "id": 401, "method": "tools/call",
            "params": {"name": "nn_status", "arguments": {}},
        })["result"]["structuredContent"]
        s.check(
            any(a["code"] == "VAL_BUDGET_HIGH" and a["severity"] == "warning" for a in al_high["alerts"])
            and not any(a["code"] == "VAL_BUDGET_EXHAUSTED" for a in al_high["alerts"])
            and mcp_st_high["val_budget"]["status"] == "high"
            and mcp_st_high["val_budget"]["queries"] >= 5,
            f"Emits VAL_BUDGET_HIGH warning and surfaces val_budget in MCP nn_status (q={mcp_st_high['val_budget']['queries']})",
            "t7.v4.val_budget_high",
        )

        # Add 3 more runs -> 8 total >= hard_limit=7 -> VAL_BUDGET_EXHAUSTED (critical)
        for i, lv in [(6, 1.18), (7, 1.19), (8, 1.21)]:
            rid = f"v4-run-{i:02d}"
            rd = proj / "runs" / rid
            rd.mkdir(parents=True)
            (rd / "manifest.json").write_text(json.dumps({
                "schema": "expctl.manifest/v1", "run_id": rid, "name": "cand", "seed": i,
                "snapshot": {"git": {"commit": sha_cand}},
            }), encoding="utf-8")
            (rd / "model.json").write_text(json.dumps({"loss": lv}), encoding="utf-8")
            (rd / "result.json").write_text(json.dumps({
                "state": "completed", "duration_s": 5.0,
                "best": {"metric": "val/loss", "value": lv, "ckpt": str(rd / "model.json")},
            }), encoding="utf-8")
            assert score_run(proj, cfg, rd, isolate_handoff=True)["ok"]

        al_exh = mod_alerts.scan_alerts(proj, cfg)
        mcp_st_exh = mod_mcp.handle_request(proj, {
            "jsonrpc": "2.0", "id": 402, "method": "tools/call",
            "params": {"name": "nn_status", "arguments": {}},
        })["result"]["structuredContent"]
        s.check(
            any(a["code"] == "VAL_BUDGET_EXHAUSTED" and a["severity"] == "critical" for a in al_exh["alerts"])
            and mcp_st_exh["val_budget"]["status"] == "exhausted"
            and mcp_st_exh["val_budget"]["queries"] >= 8,
            f"Emits VAL_BUDGET_EXHAUSTED critical alert and surfaces status=exhausted in MCP nn_status (q={mcp_st_exh['val_budget']['queries']})",
            "t7.v4.val_budget_exhausted",
        )

        # 6d. Real live OpenSSH Ed25519 signing & verification in `finalize.py`
        if mod_signing.ssh_keygen_available():
            key_dir = proj.parent / "signer_keys"
            kp = mod_signing.generate_keypair(key_dir, identity="verifier@nnharness")
            assert kp["ok"], f"generate_keypair failed: {kp}"
            fin_signed = mod_finalize.finalize_campaign(
                proj,
                run_id="v4-run-04",
                base_branch="main",
                dry_run=True,
                sign_key=Path(kp["private_key"]),
                allowed_signers=Path(kp["allowed_signers"]),
                signer_identity="verifier@nnharness",
            )
            att_p = Path(fin_signed["attestation_path"])
            sig_p = Path(fin_signed["signature_path"])
            ver_ok = mod_signing.verify_signature(att_p, sig_p, Path(kp["allowed_signers"]), identity="verifier@nnharness")

            # Tamper 1 byte of attestation.json -> verify MUST FAIL!
            orig_bytes = att_p.read_bytes()
            att_p.write_bytes(orig_bytes.replace(b"nnharness.attestation/v1", b"nnharness.attestation/v2"))
            ver_tampered = mod_signing.verify_signature(att_p, sig_p, Path(kp["allowed_signers"]), identity="verifier@nnharness")
            att_p.write_bytes(orig_bytes)

            # Wrong allowed_signers -> finalize_campaign MUST refuse fail-closed!
            other_dir = proj.parent / "other_keys"
            kp2 = mod_signing.generate_keypair(other_dir, identity="verifier@nnharness")
            fin_wrong_signer = mod_finalize.finalize_campaign(
                proj,
                run_id="v4-run-04",
                base_branch="main",
                dry_run=True,
                sign_key=Path(kp["private_key"]),
                allowed_signers=Path(kp2["allowed_signers"]),
                signer_identity="verifier@nnharness",
            )
            s.check(
                fin_signed["ok"]
                and sig_p.is_file()
                and fin_signed["signature"]["verified"] is True
                and "OpenSSH Attestation Signature" in fin_signed["pr_summary_md"]
                and ver_ok["ok"] and ver_ok["verified"] is True
                and not ver_tampered["verified"]
                and (not fin_wrong_signer["ok"])
                and fin_wrong_signer["status"] == "signature_verify_failed",
                "finalize --sign-key produces valid OpenSSH Ed25519 attestation.json.sig, embeds metadata in PR_SUMMARY.md, catches 1-byte tamper & wrong signer",
                "t7.v4.finalize_openssh_signing",
            )
        else:
            s.check(False, "ssh-keygen not found on host; OpenSSH signing test could not execute", "t7.v4.finalize_openssh_signing")


# ------------------------------------------------------------------ 7. v6.0.0 Hardening & Scale Regressions

def test_v6_control_hardening_and_scale(s: kitlib.Suite) -> None:
    print("== 7. v6.0.0 Hardening & Scale Regressions (MCP 4 MiB + Key Diff Drop + 500-Run Cache) ==")
    with kitlib.temp_project(prefix="nn-t7-v6-") as proj:
        cfg_p = proj / ".claude" / "nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg["sealed_paths"] = ["data/test/**"]
        cfg["sealed_tokens"] = ["V6_MCP_ENV_CANARY"]
        cfg_p.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        # 7a. MCP 4 MiB Content-Length hard cap -> immediate JSON-RPC -32600 without OOM
        huge_hdr = f"Content-Length: {mod_mcp.MAX_MESSAGE_BYTES + 1024}\r\n\r\n".encode("ascii")
        out_huge = io.BytesIO()
        mod_mcp.serve_stdio(proj, stdin=io.BytesIO(huge_hdr), stdout=out_huge)
        huge_resps = _parse_content_length_stream(out_huge.getvalue())
        s.check(
            len(huge_resps) == 1
            and "error" in huge_resps[0]
            and huge_resps[0]["error"]["code"] == -32600
            and "Content-Length" in huge_resps[0]["error"]["message"],
            "MCP stdio enforces 4 MiB Content-Length cap fail-closed (-32600) without reading oversized body",
            "t7.v6.mcp_4mib_cap",
        )

        # 7b. MCP nn_run_diff (and WebUI /api/diff) drops signing/private key diffs & scrubs bare/env secrets
        (proj / "train.py").write_text("LR = 1e-3\n", encoding="utf-8")
        kitlib.git(proj, "add", "train.py", ".claude/nn-training.json")
        kitlib.git(proj, "commit", "-q", "-m", "v6 base")
        sha_a = kitlib.git(proj, "rev-parse", "HEAD")

        os.environ["V6_MCP_ENV_CANARY"] = "V6_LIVE_ENV_SECRET_VALUE_888"
        try:
            (proj / "keys").mkdir(exist_ok=True)
            (proj / "keys" / "id_ed25519").write_text(
                "-----BEGIN OPENSSH PRIVATE KEY-----\nTOP_SECRET_SSH_KEY_MATERIAL\n-----END OPENSSH PRIVATE KEY-----\n",
                encoding="utf-8",
            )
            (proj / "keys" / "signing.pem").write_text("UNARMORED_PEM_KEY_DATA_999\n", encoding="utf-8")
            (proj / "train.py").write_text(
                "LR = 3e-4\n# bare sk-proj-mcpsecret12345678 and V6_LIVE_ENV_SECRET_VALUE_888\n",
                encoding="utf-8",
            )
            kitlib.git(proj, "add", "train.py", "keys/id_ed25519", "keys/signing.pem")
            kitlib.git(proj, "commit", "-q", "-m", "v6 cand with private keys and bare secret")
            sha_b = kitlib.git(proj, "rev-parse", "HEAD")

            diff_r = mod_mcp.handle_request(proj, {
                "jsonrpc": "2.0",
                "id": 77,
                "method": "tools/call",
                "params": {"name": "nn_run_diff", "arguments": {"a": sha_a, "b": sha_b}},
            })
            sc = diff_r["result"]["structuredContent"]
            blob = json.dumps(sc)
            s.check(
                sc["ok"]
                and sc["redacted_files_count"] == 2
                and "LR = 3e-4" in sc["patch"]
                and "TOP_SECRET_SSH_KEY_MATERIAL" not in blob
                and "UNARMORED_PEM_KEY_DATA_999" not in blob
                and "sk-proj-mcpsecret12345678" not in blob
                and "V6_LIVE_ENV_SECRET_VALUE_888" not in blob
                and "[REDACTED_SECRET]" in sc["patch"]
                and "[REDACTED_SEALED_TOKEN]" in sc["patch"],
                "MCP nn_run_diff drops id_ed25519 & signing.pem hunks and scrubs bare API keys + live env sealed_tokens",
                "t7.v6.mcp_key_diff_and_env_scrub",
            )
        finally:
            os.environ.pop("V6_MCP_ENV_CANARY", None)

        # 7c. 500-run cached alerts.scan_alerts latency + instant invalidation on single-run mutation
        runs_dir = proj / "runs"
        runs_dir.mkdir(exist_ok=True)
        metric_lines = "\n".join(
            json.dumps({"step": st, "val/loss": round(2.5 - 0.005 * st, 4), "train/tok_s": 12000.0})
            for st in range(1, 201)
        ) + "\n"
        for i in range(500):
            rd = runs_dir / f"r{i:04d}-scale"
            rd.mkdir()
            (rd / "heartbeat.json").write_text(json.dumps({"state": "completed", "duration_s": 30.0}), encoding="utf-8")
            (rd / "score.json").write_text(json.dumps({"schema": "expctl.score/v1", "ok": True, "metric": "val/loss", "value": 1.2}), encoding="utf-8")
            (rd / "metrics.jsonl").write_text(metric_lines, encoding="utf-8")

        ig_pre = {"ok": True, "issues": []}
        _ = mod_alerts.scan_alerts(proj, cfg, precomputed_integrity=ig_pre)
        t0 = time.perf_counter()
        al_warm = mod_alerts.scan_alerts(proj, cfg, precomputed_integrity=ig_pre)
        warm_ms = (time.perf_counter() - t0) * 1000.0
        # Mutate 1 run to inject NaN and confirm instant cache invalidation!
        (runs_dir / "r0499-scale" / "metrics.jsonl").write_text(
            metric_lines + json.dumps({"step": 201, "val/loss": "NaN"}) + "\n",
            encoding="utf-8",
        )
        al_mut = mod_alerts.scan_alerts(proj, cfg, precomputed_integrity=ig_pre)
        nan_hits = [a for a in al_mut["alerts"] if a["code"] == "NAN_INF_LOSS" and a["run_id"] == "r0499-scale"]
        s.check(
            warm_ms < 1000.0
            and not any(a["code"] == "NAN_INF_LOSS" for a in al_warm["alerts"])
            and len(nan_hits) == 1,
            f"500-run cached scan_alerts completed in {warm_ms:.1f} ms (<1000 ms) and invalidated immediately on single-run NaN edit",
            "t7.v6.alerts_500run_cache",
        )


def main() -> int:
    s = kitlib.Suite("tier7_v3_control")
    test_alerts(s)
    test_finalize(s)
    test_mcp_server(s)
    test_webui(s)
    test_verifier_regressions(s)
    test_v4_control_features(s)
    test_v6_control_hardening_and_scale(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
