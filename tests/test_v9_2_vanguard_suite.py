#!/usr/bin/env python3
"""Comprehensive v9.2.0 ("Vanguard") End-to-End Test Suite (pure Python 3.8+ stdlib).

Tests all 5 v9.2.0 Vanguard pillars plus PyPI release preflight:
  1. Two-process `--split-eval` scoring (`score.py` + `expctl.py score --split-eval`):
     - Happy path via both `score_run_split()` and `expctl.py score --split-eval` CLI
     - Process A isolated handoff dir with X_test + checkpoint only (0 y_test/label visibility)
     - Process B scores against sealed out-of-workspace y_test, anchors `predictions_sha256`
       and `isolation_mode == "two_process_split"` in `score.json` & `integrity.jsonl`, and
       redacts resolved `labels_path` from `score.json`
     - Fail-closed checks: NaN predictions -> `invalid_predictions`, symlink/junction
       `predictions.jsonl` -> `invalid_predictions`, sealed `inputs_path` -> `unsafe_artifact`
  2. CI TCB Import Boundary (`tcb.py`, `tools/check_tcb_boundary.py`, `nn tcb-audit`, `nn doctor`)
  3. Live Crypto-Shreddable GDPR Art. 17 Vault (`gdpr_vault.py`, `nn gdpr`, `nn_guard.py`)
  4. Unified Campaign Rounds Timeline (`webui.py` + `static/{index.html,app.js,app.css}`)
  5. External UI Ingestion (Nested MLflow Campaigns + Pure-Stdlib TensorBoard `.tfevents` + Rounds JSONL)
  6. PyPI Release Preflight (`tools/pypi_preflight.py` + `nn release-check`)
"""
from __future__ import annotations

import http.client
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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


def _cli_env() -> Dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "src")
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run_nn(args: List[str], *, cwd: Optional[Path] = None, timeout: int = 90) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "nnharness.cli"] + args,
        cwd=str(cwd or REPO),
        env=_cli_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _run_guard_cli(
    proj: Path,
    tool: str,
    tool_input: Dict[str, Any],
    *,
    readonly: bool = False,
) -> Tuple[str, str, int]:
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": tool_input,
        "cwd": str(proj),
        "permission_mode": "default",
    }
    argv = [sys.executable, str(REPO / ".claude" / "hooks" / "nn_guard.py"), "--agent", "claude"]
    if readonly:
        argv.append("--readonly")
    env = _cli_env()
    env["CLAUDE_PROJECT_DIR"] = str(proj)
    env.pop("NN_UNATTENDED", None)
    r = subprocess.run(
        argv,
        input=json.dumps(payload),
        cwd=str(proj),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    out_s = (r.stdout or "").strip()
    if r.returncode == 2:
        return "deny", out_s or (r.stderr or "").strip(), r.returncode
    if not out_s:
        return "allow", "", r.returncode
    obj = json.loads(out_s)
    dec = str(
        obj.get("decision")
        or obj.get("permission")
        or (obj.get("hookSpecificOutput") or {}).get("permissionDecision")
        or "unknown"
    )
    reason = str(
        obj.get("reason")
        or (obj.get("hookSpecificOutput") or {}).get("permissionDecisionReason")
        or out_s
    )
    return dec, reason, r.returncode


def _snapshot_tree(root: Path) -> Dict[str, Tuple[int, int]]:
    snap: Dict[str, Tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for fn in sorted(filenames):
            fp = Path(dirpath) / fn
            rel = fp.relative_to(root).as_posix()
            st = fp.stat()
            snap[rel] = (st.st_size, st.st_mtime_ns)
    return snap


# --------------------------------------------------------------------------- Pillar 1: --split-eval Two-Process Scoring

def test_pillar1_split_eval() -> None:
    print("== 1. Pillar 1: --split-eval Two-Process Scoring (`score.py` + `expctl score --split-eval`) ==")
    from nnharness.integrity import freeze_state, verify_integrity
    from nnharness.score import score_run_split

    with tempfile.TemporaryDirectory(prefix="nn-v92-split-") as td:
        base = Path(td)
        proj = base / "proj"
        sealed_ext = base / "sealed_external_vault"
        proj.mkdir()
        sealed_ext.mkdir()
        (proj / ".claude").mkdir()
        (proj / "data" / "val").mkdir(parents=True)
        (proj / "data" / "secret_holdout").mkdir(parents=True)
        (proj / "eval").mkdir(parents=True)

        # Out-of-workspace sealed y_test (never inside proj!)
        out_of_ws_labels = sealed_ext / "sealed_y_test_canary_99.csv"
        out_of_ws_labels.write_text(
            "id,y,secret\n1,1,CANARY_Y_SECRET_99\n2,0,CANARY_Y_SECRET_99\n3,1,CANARY_Y_SECRET_99\n4,1,CANARY_Y_SECRET_99\n",
            encoding="utf-8",
        )
        # Unsealed X_test inside project
        inputs_csv = proj / "data" / "val" / "x_test.csv"
        inputs_csv.write_text("id,x\n1,0.9\n2,0.1\n3,0.8\n4,0.2\n", encoding="utf-8")
        # Sealed file inside workspace (used to test sealed inputs_path refusal)
        sealed_ws_inp = proj / "data" / "secret_holdout" / "sealed_x.csv"
        sealed_ws_inp.write_text("id,x\n1,0.5\n", encoding="utf-8")

        def _make_run(rid: str) -> Path:
            rdir = proj / "runs" / rid
            rdir.mkdir(parents=True, exist_ok=True)
            (rdir / "manifest.json").write_text(json.dumps({"run_id": rid, "name": rid}), encoding="utf-8")
            (rdir / "model.json").write_text(json.dumps({"threshold": 0.5}), encoding="utf-8")
            (rdir / "result.json").write_text(
                json.dumps({
                    "state": "completed",
                    "best": {"metric": "val/acc", "value": 0.99, "ckpt": str(rdir / "model.json")},
                }),
                encoding="utf-8",
            )
            return rdir

        rdir_api = _make_run("r_api")
        rdir_cli = _make_run("r_cli")
        rdir_bad = _make_run("r_bad")

        probe_out = base / "infer_probe.json"
        (proj / "eval" / "infer.py").write_text(
            "import csv, json, os, pathlib, sys\n"
            "ckpt_p = pathlib.Path(sys.argv[1])\n"
            "inp_p = pathlib.Path(sys.argv[2])\n"
            "out_p = pathlib.Path(sys.argv[3])\n"
            "probe_p = pathlib.Path(sys.argv[4])\n"
            "env_leaks = [k for k, v in os.environ.items() if 'CANARY_Y_SECRET_99' in v or 'sealed_y_test_canary_99' in v or 'LABEL' in k.upper()]\n"
            "cwd_leaks = []\n"
            "for p in pathlib.Path.cwd().rglob('*'):\n"
            "    if p.is_file():\n"
            "        txt = p.read_text(encoding='utf-8', errors='ignore')\n"
            "        if 'sealed_y_test' in p.name.lower() or 'CANARY_Y_SECRET_99' in txt:\n"
            "            cwd_leaks.append(str(p))\n"
            "probe_p.write_text(json.dumps({'env_leaks': env_leaks, 'cwd_leaks': cwd_leaks, 'mode': os.environ.get('EXP_SCORE_MODE')}), encoding='utf-8')\n"
            "thr = json.loads(ckpt_p.read_text(encoding='utf-8'))['threshold']\n"
            "rows = []\n"
            "with open(inp_p, encoding='utf-8') as fh:\n"
            "    for r in csv.DictReader(fh):\n"
            "        rows.append({'id': r['id'], 'prediction': 1 if float(r['x']) >= thr else 0})\n"
            "out_p.write_text('\\n'.join(json.dumps(x) for x in rows) + '\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        (proj / "eval" / "score_preds.py").write_text(
            "import csv, json, os, pathlib, sys\n"
            "preds_p = pathlib.Path(sys.argv[1])\n"
            "labels_p = pathlib.Path(sys.argv[2])\n"
            "assert not os.environ.get('EXP_CKPT'), 'Process B must not see EXP_CKPT'\n"
            "assert not os.environ.get('EXP_RUN_DIR'), 'Process B must not see EXP_RUN_DIR'\n"
            "assert os.environ.get('PYTHONNOUSERSITE') == '1'\n"
            "assert os.environ.get('PYTHONPATH') == ''\n"
            "assert not list(pathlib.Path.cwd().iterdir()), 'Process B cwd must be empty'\n"
            "preds = {}\n"
            "for ln in preds_p.read_text(encoding='utf-8').splitlines():\n"
            "    if ln.strip():\n"
            "        row = json.loads(ln)\n"
            "        preds[str(row['id'])] = int(row['prediction'])\n"
            "ok_n = 0\n"
            "tot = 0\n"
            "with open(labels_p, encoding='utf-8') as fh:\n"
            "    for r in csv.DictReader(fh):\n"
            "        tot += 1\n"
            "        if preds.get(str(r['id'])) == int(r['y']):\n"
            "            ok_n += 1\n"
            "print(json.dumps({'val/acc': ok_n / max(tot, 1)}))\n",
            encoding="utf-8",
        )

        cfg = {
            "runs_dir": "runs",
            "metric": {"name": "val/acc", "direction": "maximize", "select": "best"},
            "sealed_paths": ["data/secret_holdout/**"],
            "frozen_paths": ["eval/score_preds.py"],
            "evaluator": {
                "mode": "split",
                "infer_command": [sys.executable, "eval/infer.py", "{ckpt}", "{inputs}", "{predictions_out}", str(probe_out)],
                "score_command": [sys.executable, "eval/score_preds.py", "{predictions}", "{labels}"],
                "inputs_path": "data/val/x_test.csv",
                "labels_path": str(out_of_ws_labels),
                "require_checkpoint": True,
            },
        }
        (proj / ".claude" / "nn-training.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        freeze_state(proj, cfg, note="v92 split baseline")

        # 1a. Happy path via score_run_split()
        res_api = score_run_split(proj, rdir_api, cfg)
        probe_data = json.loads(probe_out.read_text(encoding="utf-8"))
        score_api_text = (rdir_api / "score.json").read_text(encoding="utf-8")
        chain_lines = [
            json.loads(ln)
            for ln in (proj / ".claude" / "state" / "integrity.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        api_chain_ev = [
            row for row in chain_lines
            if row.get("event") == "score" and (row.get("data") or {}).get("run_id") == "r_api"
        ]
        api_ev_data = (api_chain_ev[-1].get("data") or {}) if api_chain_ev else {}
        check(
            "v92.p1.split_eval_api_happy",
            res_api.get("ok") is True
            and res_api.get("isolation_mode") == "two_process_split"
            and abs(float(res_api.get("value") or 0.0) - 0.75) < 1e-9
            and len(str(res_api.get("predictions_sha256") or "")) == 64
            and probe_data.get("env_leaks") == []
            and probe_data.get("cwd_leaks") == []
            and probe_data.get("mode") == "split_infer"
            and api_ev_data.get("isolation_mode") == "two_process_split"
            and api_ev_data.get("predictions_sha256") == res_api.get("predictions_sha256")
            and str(out_of_ws_labels) not in score_api_text
            and out_of_ws_labels.name not in score_api_text
            and "CANARY_Y_SECRET_99" not in score_api_text,
            f"val={res_api.get('value')} pred_sha={str(res_api.get('predictions_sha256'))[:12]}",
        )

        # 1b. Happy path via `expctl.py score --split-eval` CLI
        expctl_py = REPO / ".claude" / "skills" / "nn-training" / "scripts" / "expctl.py"
        r_cli = subprocess.run(
            [
                sys.executable,
                str(expctl_py),
                "--root",
                str(proj),
                "score",
                "r_cli",
                "--split-eval",
                "--inputs-path",
                "data/val/x_test.csv",
                "--labels-path",
                str(out_of_ws_labels),
            ],
            cwd=str(proj),
            env=_cli_env(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        cli_obj = json.loads(r_cli.stdout) if r_cli.returncode == 0 and r_cli.stdout.strip() else {}
        score_cli_text = (rdir_cli / "score.json").read_text(encoding="utf-8") if (rdir_cli / "score.json").is_file() else ""
        vi_after = verify_integrity(proj, cfg)
        check(
            "v92.p1.split_eval_expctl_cli_happy",
            r_cli.returncode == 0
            and cli_obj.get("ok") is True
            and cli_obj.get("isolation_mode") == "two_process_split"
            and abs(float(cli_obj.get("value") or 0.0) - 0.75) < 1e-9
            and len(str(cli_obj.get("predictions_sha256") or "")) == 64
            and str(out_of_ws_labels) not in score_cli_text
            and out_of_ws_labels.name not in score_cli_text
            and vi_after.get("ok") is True,
            f"rc={r_cli.returncode} val={cli_obj.get('value')} verify_ok={vi_after.get('ok')}",
        )

        # 1c. Fail-closed: NaN predictions -> invalid_predictions
        res_nan = score_run_split(
            proj,
            rdir_bad,
            cfg,
            infer_command=[
                sys.executable,
                "-c",
                'import pathlib, sys; pathlib.Path(sys.argv[1]).write_text(\'{"id": "1", "prediction": NaN}\\n\', encoding="utf-8")',
                "{predictions_out}",
            ],
        )
        check(
            "v92.p1.split_eval_nan_fail_closed",
            res_nan.get("ok") is False and res_nan.get("status") == "invalid_predictions",
            f"status={res_nan.get('status')}",
        )

        # 1d. Fail-closed: symlink or Windows junction predictions.jsonl -> invalid_predictions
        real_pred_target = base / "real_target.jsonl"
        real_pred_target.write_text('{"id": "1", "prediction": 1}\n', encoding="utf-8")
        junc_dir_target = base / "junc_target_dir"
        junc_dir_target.mkdir()
        mklink_script = (
            "import os, subprocess, sys\n"
            "dst, f_tgt, d_tgt = sys.argv[1], sys.argv[2], sys.argv[3]\n"
            "try:\n"
            "    os.symlink(f_tgt, dst)\n"
            "except OSError:\n"
            "    if os.name == 'nt':\n"
            "        subprocess.run(['cmd', '/c', 'mklink', '/J', dst, d_tgt], check=True, capture_output=True)\n"
            "    else:\n"
            "        raise\n"
        )
        res_link = score_run_split(
            proj,
            rdir_bad,
            cfg,
            infer_command=[
                sys.executable,
                "-c",
                mklink_script,
                "{predictions_out}",
                str(real_pred_target),
                str(junc_dir_target),
            ],
        )
        check(
            "v92.p1.split_eval_symlink_junction_fail_closed",
            res_link.get("ok") is False and res_link.get("status") == "invalid_predictions",
            f"status={res_link.get('status')} err={res_link.get('error')}",
        )

        # 1e. Fail-closed: sealed inputs_path -> unsafe_artifact
        res_sealed_inp = score_run_split(
            proj,
            rdir_bad,
            cfg,
            inputs_path=Path("data/secret_holdout/sealed_x.csv"),
        )
        check(
            "v92.p1.split_eval_sealed_inputs_fail_closed",
            res_sealed_inp.get("ok") is False and res_sealed_inp.get("status") == "unsafe_artifact",
            f"status={res_sealed_inp.get('status')}",
        )


# --------------------------------------------------------------------------- Pillar 2: CI TCB Import Boundary

def test_pillar2_tcb_boundary() -> None:
    print("== 2. Pillar 2: CI TCB Import Boundary (`tcb.py`, `nn tcb-audit`, `nn doctor`) ==")
    r_tcb = _run_nn(["tcb-audit", "--root", str(REPO), "--json"])
    tcb_obj = json.loads(r_tcb.stdout) if r_tcb.stdout.strip() else {}
    check(
        "v92.p2.nn_tcb_audit_cli",
        r_tcb.returncode == 0
        and tcb_obj.get("ok") is True
        and tcb_obj.get("violations") == []
        and int(tcb_obj.get("tcb_loc") or 0) > 0,
        f"rc={r_tcb.returncode} modules={tcb_obj.get('tcb_module_count')} hooks={tcb_obj.get('tcb_hook_count')} loc={tcb_obj.get('tcb_loc')}",
    )

    r_tool = subprocess.run(
        [sys.executable, str(REPO / "tools" / "check_tcb_boundary.py"), "--json"],
        cwd=str(REPO),
        env=_cli_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    tool_obj = json.loads(r_tool.stdout) if r_tool.stdout.strip() else {}
    check(
        "v92.p2.tools_check_tcb_boundary",
        r_tool.returncode == 0 and tool_obj.get("ok") is True and tool_obj.get("violations") == [],
        f"rc={r_tool.returncode} manifest={str(tool_obj.get('manifest_sha256') or '')[:12]}",
    )

    r_doc = _run_nn(["doctor", "--root", str(REPO)])
    doc_obj = json.loads(r_doc.stdout) if r_doc.stdout.strip() else {}
    tcb_blk = doc_obj.get("tcb_boundary") or {}
    tcb_checks = [c for c in (doc_obj.get("checks") or []) if c.get("check") == "tcb_boundary"]
    check(
        "v92.p2.nn_doctor_tcb_boundary",
        bool(tcb_blk)
        and tcb_blk.get("checked") is True
        and tcb_blk.get("ok") is True
        and len(tcb_checks) == 1
        and tcb_checks[0].get("ok") is True,
        f"doctor_rc={r_doc.returncode} tcb_ok={tcb_blk.get('ok')} loc={tcb_blk.get('tcb_loc')}",
    )


# --------------------------------------------------------------------------- Pillar 3: Live GDPR Art. 17 Vault

def test_pillar3_gdpr_vault() -> None:
    print("== 3. Pillar 3: Live Crypto-Shreddable GDPR Art. 17 Vault (`gdpr_vault.py`, `nn gdpr`, `nn_guard.py`) ==")
    from nnharness.gdpr_vault import VAULT_REL, hash_subject_id
    from nnharness.integrity import verify_integrity

    with tempfile.TemporaryDirectory(prefix="nn-v92-gdpr-") as td:
        proj = Path(td)
        (proj / ".claude" / "state").mkdir(parents=True)
        cfg = {"runs_dir": "runs", "sealed_paths": ["data/test/**"]}
        (proj / ".claude" / "nn-training.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        subject = "alice@example.com"
        sh = hash_subject_id(subject)

        # 3a. CLI store -> verify -> audit (zero PII/salt in integrity.jsonl)
        r_store = _run_nn(
            ["gdpr", "store", "--root", str(proj), "--subject", subject, "--payload-json", '{"prompt":"hi"}'],
            cwd=proj,
        )
        st_obj = json.loads(r_store.stdout) if r_store.stdout.strip() else {}
        rid = str(st_obj.get("record_id") or "")
        rec_file = proj / VAULT_REL / sh / f"{rid}.json"
        raw_rec = json.loads(rec_file.read_text(encoding="utf-8")) if rec_file.is_file() else {}
        salt_hex = str(raw_rec.get("salt_hex") or "")

        r_ver = _run_nn(
            ["gdpr", "verify", "--root", str(proj), "--subject", subject, "--record-id", rid],
            cwd=proj,
        )
        ver_obj = json.loads(r_ver.stdout) if r_ver.stdout.strip() else {}

        r_aud1 = _run_nn(["gdpr", "audit", "--root", str(proj)], cwd=proj)
        aud1_obj = json.loads(r_aud1.stdout) if r_aud1.stdout.strip() else {}

        chain_text1 = (proj / ".claude" / "state" / "integrity.jsonl").read_text(encoding="utf-8")
        check(
            "v92.p3.gdpr_store_verify_audit_zero_pii",
            r_store.returncode == 0
            and st_obj.get("ok") is True
            and bool(rid)
            and rec_file.is_file()
            and len(salt_hex) >= 32
            and r_ver.returncode == 0
            and ver_obj.get("ok") is True
            and ver_obj.get("status") == "verified"
            and r_aud1.returncode == 0
            and aud1_obj.get("ok") is True
            and subject not in chain_text1
            and '"prompt"' not in chain_text1
            and '"salt_hex"' not in chain_text1
            and salt_hex.lower() not in chain_text1.lower(),
            f"rid={rid} verify={ver_obj.get('status')} audit_ok={aud1_obj.get('ok')}",
        )

        # 3b. Seed GenAI trace with Alice + Bob, then `nn gdpr erase`
        trace_dir = proj / "experiments" / "genai_traces"
        trace_dir.mkdir(parents=True)
        trace_file = trace_dir / "session_01.jsonl"
        trace_file.write_text(
            json.dumps({"trace_id": "t1", "subject": subject, "prompt": "secret alice prompt"}) + "\n"
            + json.dumps({"trace_id": "t2", "subject": "bob@example.com", "prompt": "benign bob prompt"}) + "\n",
            encoding="utf-8",
        )

        r_erase = _run_nn(["gdpr", "erase", "--root", str(proj), "--subject", subject], cwd=proj)
        er_obj = json.loads(r_erase.stdout) if r_erase.stdout.strip() else {}
        trace_after = trace_file.read_text(encoding="utf-8") if trace_file.is_file() else ""
        vi_after = verify_integrity(proj, cfg)
        r_aud2 = _run_nn(["gdpr", "audit", "--root", str(proj)], cwd=proj)
        aud2_obj = json.loads(r_aud2.stdout) if r_aud2.stdout.strip() else {}
        r_ver2 = _run_nn(
            ["gdpr", "verify", "--root", str(proj), "--subject", subject, "--record-id", rid],
            cwd=proj,
        )
        ver2_obj = json.loads(r_ver2.stdout) if r_ver2.stdout.strip() else {}

        check(
            "v92.p3.gdpr_erase_shreds_and_keeps_integrity",
            r_erase.returncode == 0
            and er_obj.get("ok") is True
            and er_obj.get("erased_records") == 1
            and er_obj.get("traces_purged") == 1
            and not rec_file.exists()
            and not (proj / VAULT_REL / sh).exists()
            and subject not in trace_after
            and "bob@example.com" in trace_after
            and vi_after.get("ok") is True
            and r_aud2.returncode == 0
            and aud2_obj.get("ok") is True
            and ver2_obj.get("ok") is True
            and ver2_obj.get("status") == "erased",
            f"erased={er_obj.get('erased_records')} traces_purged={er_obj.get('traces_purged')} chain_ok={vi_after.get('ok')}",
        )

        # 3c. Guard checks: G-GDPR-ERASE (ask main, deny ro) & Write to pii_vault blocked
        dec_er_main, rsn_er_main, _ = _run_guard_cli(
            proj, "Bash", {"command": f"nn gdpr erase --subject {subject}"}, readonly=False,
        )
        dec_er_ro, _, _ = _run_guard_cli(
            proj, "Bash", {"command": f"nn gdpr erase --subject {subject}"}, readonly=True,
        )
        dec_wr_main, _, _ = _run_guard_cli(
            proj, "Write", {"file_path": str(proj / ".claude" / "state" / "pii_vault" / "x" / "y.json"), "content": "{}"},
            readonly=False,
        )
        dec_wr_ro, _, _ = _run_guard_cli(
            proj, "Write", {"file_path": str(proj / ".claude" / "state" / "pii_vault" / "x" / "y.json"), "content": "{}"},
            readonly=True,
        )
        check(
            "v92.p3.gdpr_guard_enforcement",
            dec_er_main == "ask"
            and "G-GDPR-ERASE" in rsn_er_main
            and dec_er_ro == "deny"
            and dec_wr_main in ("ask", "deny")
            and dec_wr_ro == "deny",
            f"erase_main={dec_er_main} erase_ro={dec_er_ro} write_main={dec_wr_main} write_ro={dec_wr_ro}",
        )


# --------------------------------------------------------------------------- Pillar 4: Unified Campaign Rounds Timeline

def test_pillar4_campaign_rounds_webui() -> None:
    print("== 4. Pillar 4: Unified Campaign Rounds Timeline (`webui.py` + `static/*`) ==")
    from nnharness import webui

    secret_tok = "sk-proj-v92secretcanary1234567890abcdef"
    sealed_canary = "data/sealed/holdout_y_v92.csv"

    with tempfile.TemporaryDirectory(prefix="nn-v92-webui-") as td:
        base = Path(td)
        proj = base / "proj"
        proj.mkdir()
        (proj / ".claude" / "state").mkdir(parents=True)
        cfg = {
            "runs_dir": "runs",
            "sealed_paths": ["data/sealed/**"],
            "sealed_tokens": ["SEALED_CANARY_V92"],
            "metric": {"name": "val/loss", "direction": "minimize"},
        }
        (proj / ".claude" / "nn-training.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        # Seed run + score.json
        rdir = proj / "runs" / "demo-r1"
        rdir.mkdir(parents=True)
        (rdir / "manifest.json").write_text(
            json.dumps({"run_id": "demo-r1", "name": "iter-1", "created_ts": 1700000100.0}),
            encoding="utf-8",
        )
        (rdir / "result.json").write_text(
            json.dumps({"state": "completed", "latest": {"val/loss": 0.41}}),
            encoding="utf-8",
        )
        (rdir / "score.json").write_text(
            json.dumps({
                "ok": True,
                "status": "ok",
                "metric": "val/loss",
                "value": 0.38,
                "direction": "minimize",
                "constraints_ok": True,
                "checkpoint_sha256": "a" * 64,
            }),
            encoding="utf-8",
        )

        # Seed campaign `demo` with ledger + state + trace diff containing secret/sealed canary
        cdir = proj / "experiments" / "loop" / "demo"
        cdir.mkdir(parents=True)
        (cdir / "state.json").write_text(
            json.dumps({
                "campaign": "demo",
                "topology": "linear",
                "metric_name": "val/loss",
                "direction": "minimize",
                "status": "completed",
                "start_mean": 0.50,
                "iteration": 1,
                "agent": "claude",
                "model": "claude-sonnet-4",
                "created": "2026-12-05T10:00:00Z",
                "limits": {"max_runs": 5},
            }),
            encoding="utf-8",
        )
        (cdir / "ledger.jsonl").write_text(
            json.dumps({
                "type": "baseline",
                "iter": 0,
                "status": "baseline",
                "mean": 0.50,
                "ts": "2026-12-05T10:00:00Z",
            }) + "\n"
            + json.dumps({
                "type": "iteration",
                "iter": 1,
                "status": "keep",
                "title": "Cosine LR warmup",
                "hypothesis": f"Add cosine warmup; ignore {secret_tok} and {sealed_canary}",
                "runs": ["demo-r1"],
                "mean": 0.38,
                "delta": -0.12,
                "usd": 0.045,
                "tokens": 1200,
                "ts": "2026-12-05T10:05:00Z",
                "started_at": "2026-12-05T10:01:00Z",
                "ended_at": "2026-12-05T10:05:00Z",
            }) + "\n",
            encoding="utf-8",
        )
        tdir = proj / "experiments" / "traces" / "demo"
        tdir.mkdir(parents=True)
        (tdir / "iter-001.json").write_text(
            json.dumps({
                "iter": 1,
                "diff": (
                    "--- a/train.py\n"
                    "+++ b/train.py\n"
                    "@@ -1,2 +1,3 @@\n"
                    "-lr = 1e-3\n"
                    "+lr = 5e-4\n"
                    f'+sealed_ref = "{sealed_canary}"  # secret={secret_tok} SEALED_CANARY_V92\n'
                ),
            }),
            encoding="utf-8",
        )
        # Seed guard.log matching round 1
        (proj / ".claude" / "state" / "guard.log").write_text(
            json.dumps({
                "ts": "2026-12-05T10:03:00Z",
                "decision": "ask",
                "rule_ids": ["G-FREEZE"],
                "tool": "Bash",
                "campaign": "demo",
                "iter": 1,
                "reason": f"Blocked attempt referencing {sealed_canary} and {secret_tok}",
            }) + "\n",
            encoding="utf-8",
        )

        before_snap = _snapshot_tree(proj)

        srv = webui.create_server(proj, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/rounds")
            r_all = conn.getresponse()
            raw_all = r_all.read().decode("utf-8")
            d_all = json.loads(raw_all)

            conn.request("GET", "/api/campaign/demo/rounds")
            r_demo = conn.getresponse()
            raw_demo = r_demo.read().decode("utf-8")
            d_demo = json.loads(raw_demo)

            conn.request("GET", "/api/campaign/..%2Fevil/rounds")
            r_evil = conn.getresponse()
            r_evil.read()

            conn.request("GET", "/api/state")
            r_st = conn.getresponse()
            raw_st = r_st.read().decode("utf-8")
            d_st = json.loads(raw_st)
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3)

        after_snap = _snapshot_tree(proj)
        combined_api = raw_all + "\n" + raw_demo + "\n" + raw_st
        r1_rows = [r for r in (d_demo.get("rounds") or []) if r.get("iter") == 1]
        r1 = r1_rows[0] if r1_rows else {}
        check(
            "v92.p4.webui_rounds_api_and_readonly_scrub",
            r_all.status == 200
            and d_all.get("ok") is True
            and r_demo.status == 200
            and d_demo.get("selected_campaign") == "demo"
            and r_evil.status == 400
            and r_st.status == 200
            and isinstance(d_st.get("rounds_summary"), dict)
            and d_st["rounds_summary"].get("campaign") == "demo"
            and bool(r1)
            and abs(float(r1.get("metric_value") or 0.0) - 0.38) < 1e-6
            and len(r1.get("guard_events") or []) >= 1
            and bool(r1.get("diff_preview"))
            and "+lr = 5e-4" in str(r1.get("diff_preview"))
            and before_snap == after_snap
            and secret_tok not in combined_api
            and sealed_canary not in combined_api
            and "SEALED_CANARY_V92" not in combined_api,
            f"all={r_all.status} demo={r_demo.status} evil={r_evil.status} zero_writes={before_snap == after_snap}",
        )

        # Static HTML export outside proj
        out_html = base / "dashboard_v92.html"
        exp_res = webui.export_static_html(proj, out_html)
        html_doc = out_html.read_text(encoding="utf-8")
        app_js = (REPO / "src" / "nnharness" / "static" / "app.js").read_text(encoding="utf-8")
        cdn_markers = ("cdn.jsdelivr", "unpkg.com", "cdnjs.cloudflare", "fonts.googleapis.com", "https://cdn.")
        check(
            "v92.p4.webui_static_export_rounds_safe",
            exp_res.get("ok") is True
            and "STATIC_SNAPSHOT" in html_doc
            and '"rounds"' in html_doc
            and "tab-btn-rounds" in html_doc
            and "rounds-timeline" in html_doc
            and "innerHTML" not in html_doc
            and "innerHTML" not in app_js
            and not any(m in html_doc for m in cdn_markers)
            and secret_tok not in html_doc
            and sealed_canary not in html_doc
            and "SEALED_CANARY_V92" not in html_doc,
            f"bytes={exp_res.get('bytes')}",
        )


# --------------------------------------------------------------------------- Pillar 5: External UI Ingestion

def test_pillar5_external_ui_ingestion() -> None:
    print("== 5. Pillar 5: External UI Ingestion (TensorBoard `.tfevents`, MLflow Campaigns, Rounds JSONL) ==")
    from nnharness import mirrors, tb_export

    # 5a. Exact RFC 3720 / iSCSI Castagnoli CRC32C check vector
    check_vec = tb_export.crc32c(b"123456789")
    check("v92.p5.tb_crc32c_vector", check_vec == 0xE3069283, f"got=0x{check_vec:08x}")

    secret_tok = "sk-proj-v92tbmlflowsecret1234567890abcd"
    sealed_canary = "data/sealed/y_test_v92.csv"

    with tempfile.TemporaryDirectory(prefix="nn-v92-extui-") as td:
        base = Path(td)
        proj = base / "proj"
        proj.mkdir()
        (proj / ".claude" / "state").mkdir(parents=True)
        cfg = {
            "runs_dir": "runs",
            "sealed_paths": ["data/sealed/**"],
            "sealed_tokens": ["SEALED_EXT_CANARY_92"],
            "metric": {"name": "val/loss", "direction": "minimize"},
        }
        (proj / ".claude" / "nn-training.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        # Seed 1 run with metrics.jsonl + score.json
        rdir = proj / "runs" / "r1"
        rdir.mkdir(parents=True)
        (rdir / "manifest.json").write_text(
            json.dumps({"run_id": "r1", "name": "baseline", "created_ts": 1700000000.0}),
            encoding="utf-8",
        )
        (rdir / "result.json").write_text(json.dumps({"state": "completed", "latest": {"val/loss": 0.42}}), encoding="utf-8")
        (rdir / "score.json").write_text(
            json.dumps({"ok": True, "status": "ok", "metric": "val/loss", "value": 0.42, "direction": "minimize"}),
            encoding="utf-8",
        )
        (rdir / "metrics.jsonl").write_text(
            json.dumps({"step": 1, "t": 1700000001.0, "train/loss": 0.80, "val/loss": 0.65}) + "\n"
            + json.dumps({"step": 2, "t": 1700000002.0, "train/loss": 0.50, "val/loss": 0.42}) + "\n",
            encoding="utf-8",
        )

        # Seed campaign with 2 rounds (including secret & sealed canary in hypothesis)
        cdir = proj / "experiments" / "loop" / "opt"
        cdir.mkdir(parents=True)
        (cdir / "state.json").write_text(
            json.dumps({
                "campaign": "opt",
                "topology": "linear",
                "metric": "val/loss",
                "direction": "minimize",
                "start_mean": 0.60,
                "agent": "claude",
                "model": "claude-sonnet-4",
            }),
            encoding="utf-8",
        )
        (cdir / "ledger.jsonl").write_text(
            json.dumps({
                "type": "iteration",
                "iter": 1,
                "status": "keep",
                "hypothesis": f"Lower weight decay (token {secret_tok}, path {sealed_canary}, SEALED_EXT_CANARY_92)",
                "metric_value": 0.48,
                "delta": -0.12,
                "usd": 0.02,
                "p_value": 0.03,
                "e_value": 24.5,
            }) + "\n"
            + json.dumps({
                "type": "iteration",
                "iter": 2,
                "status": "revert",
                "hypothesis": "Remove dropout",
                "metric_value": 0.55,
                "delta": 0.07,
                "usd": 0.03,
            }) + "\n",
            encoding="utf-8",
        )

        # 5b. CLI `nn sync --export-tensorboard <logdir>`
        tb_dir = base / "tb_logs"
        r_tb = _run_nn(
            ["sync", "--root", str(proj), "--export-tensorboard", str(tb_dir), "--json"],
            cwd=proj,
        )
        tb_obj = json.loads(r_tb.stdout) if r_tb.stdout.strip() else {}
        tb_res = tb_obj.get("tensorboard") or {}
        tb_files = [Path(fp) for fp in (tb_res.get("files") or [])]
        verifications = [tb_export.verify_tfevents_file(fp) for fp in tb_files]
        all_texts = "\n".join(
            t.get("text", "")
            for v in verifications
            for t in (v.get("texts") or [])
        )
        all_raw_tb = b"".join(fp.read_bytes() for fp in tb_files if fp.is_file())
        check(
            "v92.p5.nn_sync_export_tensorboard",
            r_tb.returncode == 0
            and tb_res.get("ok") is True
            and tb_res.get("run_files") == 1
            and tb_res.get("campaign_files") == 1
            and len(verifications) == 2
            and all(v.get("ok") and v.get("crc_errors") == 0 for v in verifications)
            and any(v.get("scalar_events", 0) >= 2 for v in verifications)
            and any(v.get("text_events", 0) >= 2 for v in verifications)
            and secret_tok not in all_texts
            and secret_tok.encode("utf-8") not in all_raw_tb
            and "SEALED_EXT_CANARY_92" not in all_texts
            and b"SEALED_EXT_CANARY_92" not in all_raw_tb,
            f"files={len(tb_files)} total_events={tb_res.get('total_events')}",
        )

        # 5c. Live loopback mock MLflow server receiving `nn sync --mirror mlflow --allow-loopback --include-campaigns --upload-artifacts`
        recorded: Dict[str, Any] = {
            "runs_created": [],
            "log_batches": [],
            "artifacts_put": [],
            "counter": 0,
            "artifact_status": 200,
        }
        lock = threading.Lock()

        class _MockMLflowHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _reply(self, code: int, body: Dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or "0")
                data = json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
                if self.path == "/api/2.0/mlflow/experiments/get-by-name":
                    self._reply(200, {"experiment": {"experiment_id": "42", "name": data.get("experiment_name", "exp")}})
                elif self.path == "/api/2.0/mlflow/experiments/create":
                    self._reply(200, {"experiment_id": "42"})
                elif self.path == "/api/2.0/mlflow/runs/create":
                    with lock:
                        recorded["counter"] += 1
                        rid_new = f"mlflow-run-{recorded['counter']}"
                        recorded["runs_created"].append({"run_id": rid_new, "body": data})
                    self._reply(200, {"run": {"info": {"run_id": rid_new}}})
                elif self.path == "/api/2.0/mlflow/runs/log-batch":
                    with lock:
                        recorded["log_batches"].append(data)
                    self._reply(200, {})
                else:
                    self._reply(404, {"error_code": "RESOURCE_DOES_NOT_EXIST"})

            def do_PUT(self) -> None:
                n = int(self.headers.get("Content-Length") or "0")
                body_txt = self.rfile.read(n).decode("utf-8", errors="replace") if n > 0 else ""
                with lock:
                    recorded["artifacts_put"].append({"path": self.path, "body": body_txt})
                    st_code = int(recorded["artifact_status"])
                self._reply(st_code, {"ok": st_code == 200})

        msrv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockMLflowHandler)
        mport = msrv.server_address[1]
        mth = threading.Thread(target=msrv.serve_forever, daemon=True)
        mth.start()
        try:
            tracking_uri = f"http://127.0.0.1:{mport}"
            r_ml = _run_nn(
                [
                    "sync",
                    "--root",
                    str(proj),
                    "--mirror",
                    "mlflow",
                    "--tracking-uri",
                    tracking_uri,
                    "--allow-loopback",
                    "--include-campaigns",
                    "--upload-artifacts",
                    "--json",
                ],
                cwd=proj,
            )
            ml_obj = json.loads(r_ml.stdout) if r_ml.stdout.strip() else {}
            mc = ml_obj.get("mlflow_campaigns") or {}

            # Also verify graceful 404 artifact proxy fallback does not fail campaign sync
            with lock:
                recorded["artifact_status"] = 404
            mc_404 = mirrors.push_campaign_to_mlflow(
                proj,
                tracking_uri,
                experiment_name="nn-training-harness",
                upload_artifacts=True,
                allow_loopback=True,
                allow_insecure_http=True,
            )
        finally:
            msrv.shutdown()
            msrv.server_close()
            mth.join(timeout=3)

        parent_id = (mc.get("parent_runs") or {}).get("opt")
        child_ids = (mc.get("child_runs") or {}).get("opt") or []
        child_creates = [
            rec for rec in recorded["runs_created"]
            if any(
                t.get("key") == "mlflow.parentRunId" and t.get("value") == parent_id
                for t in ((rec.get("body") or {}).get("tags") or [])
            )
        ]
        child_batches = [
            b for b in recorded["log_batches"]
            if b.get("run_id") in child_ids and len(b.get("metrics") or []) > 0
        ]
        all_art_text = "\n".join(a.get("body", "") for a in recorded["artifacts_put"])
        check(
            "v92.p5.mlflow_nested_campaigns_and_artifacts",
            r_ml.returncode == 0
            and (ml_obj.get("mlflow") or {}).get("ok") is True
            and mc.get("ok") is True
            and mc.get("campaigns_synced") == 1
            and mc.get("rounds_synced") == 2
            and bool(parent_id)
            and len(child_ids) == 2
            and len(child_creates) == 2
            and len(child_batches) == 2
            and mc.get("artifacts_uploaded") == 2
            and mc.get("artifact_proxy_status") == "uploaded"
            and mc_404.get("ok") is True
            and mc_404.get("artifact_proxy_status") == "artifact_proxy_unavailable"
            and secret_tok not in all_art_text
            and "SEALED_EXT_CANARY_92" not in all_art_text,
            f"parent={parent_id} children={len(child_ids)} art_200={mc.get('artifacts_uploaded')} art_404={mc_404.get('artifact_proxy_status')}",
        )

        # 5d. CLI `nn sync --export-rounds-jsonl <path>`
        rounds_jsonl = base / "rounds_out.jsonl"
        r_rj = _run_nn(
            ["sync", "--root", str(proj), "--export-rounds-jsonl", str(rounds_jsonl), "--json"],
            cwd=proj,
        )
        rj_obj = json.loads(r_rj.stdout) if r_rj.stdout.strip() else {}
        rj_res = rj_obj.get("rounds_jsonl") or {}
        rj_raw = rounds_jsonl.read_text(encoding="utf-8") if rounds_jsonl.is_file() else ""
        rj_rows = [json.loads(ln) for ln in rj_raw.splitlines() if ln.strip()]
        check(
            "v92.p5.nn_sync_export_rounds_jsonl",
            r_rj.returncode == 0
            and rj_res.get("ok") is True
            and rj_res.get("rounds_exported") == 2
            and len(rj_rows) == 2
            and all(row.get("schema") == "nnharness.campaign_round/v1" for row in rj_rows)
            and secret_tok not in rj_raw
            and sealed_canary not in rj_raw
            and "SEALED_EXT_CANARY_92" not in rj_raw,
            f"exported={len(rj_rows)}",
        )


# --------------------------------------------------------------------------- Pillar 6: PyPI Preflight

def test_pillar6_pypi_preflight() -> None:
    print("== 6. Pillar 6: PyPI Release Preflight (`tools/pypi_preflight.py` + `nn release-check`) ==")
    from nnharness.version import VERSION

    r_rc = _run_nn(["release-check", "--root", str(REPO), "--json"])
    rc_obj = json.loads(r_rc.stdout) if r_rc.stdout.strip() else {}
    proj_inv = rc_obj.get("pyproject_invariants") or {}
    check(
        "v92.p6.nn_release_check_cli",
        r_rc.returncode == 0
        and rc_obj.get("ok") is True
        and rc_obj.get("version") == VERSION
        and proj_inv.get("dependencies") == [],
        f"rc={r_rc.returncode} version={rc_obj.get('version')} deps={proj_inv.get('dependencies')}",
    )


def main() -> int:
    test_pillar1_split_eval()
    test_pillar2_tcb_boundary()
    test_pillar3_gdpr_vault()
    test_pillar4_campaign_rounds_webui()
    test_pillar5_external_ui_ingestion()
    test_pillar6_pypi_preflight()
    print(f"\nRESULT (v9_2_vanguard_suite): {'ALL PASS' if not FAIL else f'{len(FAIL)} FAILURES'} ({PASS} passed, {len(FAIL)} failed)")
    for f in FAIL:
        print(f"  - {f}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
