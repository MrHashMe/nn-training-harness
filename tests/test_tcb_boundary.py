#!/usr/bin/env python3
"""Tests for TCB import-boundary enforcement (`nnharness.tcb`, `tools/check_tcb_boundary.py`)
and two-process split inference vs sealed-label scoring (`nnharness.score.score_run_split`).

Stdlib only (Python 3.8+). Run directly: python tests/test_tcb_boundary.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402

from nnharness.integrity import freeze_state, verify_integrity  # noqa: E402
from nnharness.score import score_run, score_run_split, validate_predictions_jsonl  # noqa: E402
from nnharness.tcb import SCHEMA_TCB_AUDIT, TCB_HOOK_FILES, TCB_MODULES, audit_tcb_boundary  # noqa: E402

REPO, PY = kitlib.KIT, kitlib.PY


def _copy_tcb_tree(dst: Path) -> Path:
    """Copy ONLY the TCB modules and TCB hook files into a clean temporary repo tree."""
    for mod in sorted(TCB_MODULES):
        src_p = REPO / "src" / "nnharness" / f"{mod}.py"
        out_p = dst / "src" / "nnharness" / f"{mod}.py"
        out_p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_p, out_p)
    for rel_h in TCB_HOOK_FILES:
        src_h = REPO / rel_h
        out_h = dst / rel_h
        out_h.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_h, out_h)
    return dst


def test_tcb_boundary_positive_and_negatives(s: kitlib.Suite) -> None:
    print("== 1. TCB Boundary Auditor (live repo, negative mutants, CLI) ==")
    live = audit_tcb_boundary(REPO)
    s.check(
        live["ok"] is True
        and live["violations"] == []
        and live["schema"] == SCHEMA_TCB_AUDIT
        and live["tcb_module_count"] == len(TCB_MODULES)
        and live["tcb_hook_count"] == len(TCB_HOOK_FILES)
        and live["tcb_loc"] > 0
        and len(str(live["manifest_sha256"])) == 64,
        f"Live repo passes audit_tcb_boundary (modules={live['tcb_module_count']}, "
        f"hooks={live['tcb_hook_count']}, loc={live['tcb_loc']}, violations={len(live['violations'])})",
        "tcb.live.pass",
    )

    # Negative test 1: score.py imports non-TCB relative module `.webui`
    with tempfile.TemporaryDirectory(prefix="nn-tcb-neg1-") as td:
        troot = _copy_tcb_tree(Path(td))
        sp = troot / "src" / "nnharness" / "score.py"
        sp.write_text(
            sp.read_text(encoding="utf-8") + "\nfrom .webui import collect_dashboard_state\n",
            encoding="utf-8",
        )
        res1 = audit_tcb_boundary(troot)
        s.check(
            res1["ok"] is False
            and any(
                v["file"] == "src/nnharness/score.py"
                and v["kind"] == "non_tcb_import"
                and "webui" in v["target"]
                for v in res1["violations"]
            ),
            f"Negative 1 catches `from .webui import collect_dashboard_state` in score.py ({res1['violations']})",
            "tcb.neg.relative_non_tcb",
        )

    # Negative test 2: nn_guard.py calls importlib.import_module("nnharness.sweep")
    with tempfile.TemporaryDirectory(prefix="nn-tcb-neg2-") as td:
        troot = _copy_tcb_tree(Path(td))
        gp = troot / ".claude" / "hooks" / "nn_guard.py"
        gp.write_text(
            gp.read_text(encoding="utf-8")
            + '\nimport importlib\ndef _bad():\n    return importlib.import_module("nnharness.sweep")\n',
            encoding="utf-8",
        )
        res2 = audit_tcb_boundary(troot)
        s.check(
            res2["ok"] is False
            and any(
                v["file"] == ".claude/hooks/nn_guard.py"
                and v["kind"] == "non_tcb_import"
                and v["target"] == "nnharness.sweep"
                for v in res2["violations"]
            ),
            f"Negative 2 catches dynamic importlib.import_module('nnharness.sweep') in nn_guard.py ({res2['violations']})",
            "tcb.neg.dynamic_import_module",
        )

    # Negative test 3: integrity.py imports third-party package `requests`
    with tempfile.TemporaryDirectory(prefix="nn-tcb-neg3-") as td:
        troot = _copy_tcb_tree(Path(td))
        ip = troot / "src" / "nnharness" / "integrity.py"
        ip.write_text(
            ip.read_text(encoding="utf-8") + "\nimport requests\n",
            encoding="utf-8",
        )
        res3 = audit_tcb_boundary(troot)
        s.check(
            res3["ok"] is False
            and any(
                v["file"] == "src/nnharness/integrity.py"
                and v["kind"] == "non_stdlib_import"
                and v["target"] == "requests"
                for v in res3["violations"]
            ),
            f"Negative 3 catches third-party `import requests` in integrity.py ({res3['violations']})",
            "tcb.neg.third_party",
        )

    # Negative test 4: `from . import webui` and hook importing `expctl` and LOC budget exceeded
    with tempfile.TemporaryDirectory(prefix="nn-tcb-neg4-") as td:
        troot = _copy_tcb_tree(Path(td))
        fp = troot / "src" / "nnharness" / "fencing.py"
        fp.write_text(fp.read_text(encoding="utf-8") + "\nfrom . import webui\n", encoding="utf-8")
        hp = troot / ".claude" / "hooks" / "nn_posttool.py"
        hp.write_text(hp.read_text(encoding="utf-8") + "\nimport expctl\n", encoding="utf-8")
        res4 = audit_tcb_boundary(troot, max_tcb_loc=100)
        kinds = {(v["file"], v["kind"], v["target"]) for v in res4["violations"]}
        s.check(
            res4["ok"] is False
            and ("src/nnharness/fencing.py", "non_tcb_import", "nnharness.webui") in kinds
            and (".claude/hooks/nn_posttool.py", "non_stdlib_import", "expctl") in kinds
            and any(v["kind"] == "tcb_loc_budget_exceeded" for v in res4["violations"]),
            f"Negative 4 catches `from . import webui`, hook `import expctl`, and LOC budget ({len(res4['violations'])} violations)",
            "tcb.neg.extra_boundaries",
        )

    # Subprocess CLI check: `python tools/check_tcb_boundary.py --json`
    cli = subprocess.run(
        [PY, str(REPO / "tools" / "check_tcb_boundary.py"), "--json"],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=30,
    )
    cli_obj = json.loads(cli.stdout) if cli.stdout.strip() else {}
    s.check(
        cli.returncode == 0
        and cli_obj.get("ok") is True
        and cli_obj.get("violations") == []
        and cli_obj.get("schema") == SCHEMA_TCB_AUDIT,
        f"CLI tools/check_tcb_boundary.py --json exits 0 with valid JSON (loc={cli_obj.get('tcb_loc')})",
        "tcb.cli.json_ok",
    )


def test_split_eval_and_predictions_validation(s: kitlib.Suite) -> None:
    print("== 2. Two-Process Split Eval (`score_run_split`) & `validate_predictions_jsonl` ==")
    with tempfile.TemporaryDirectory(prefix="nn-split-unit-") as td:
        root = Path(td)
        (root / ".claude").mkdir(parents=True)
        (root / "data" / "val").mkdir(parents=True)
        (root / "data" / "test").mkdir(parents=True)
        (root / "eval").mkdir(parents=True)
        run_dir = root / "runs" / "r_split_1"
        run_dir.mkdir(parents=True)

        # Direct unit checks for validate_predictions_jsonl
        good_p = root / "good.jsonl"
        good_p.write_text(
            '{"id": "1", "prediction": 1}\n{"id": "2", "prediction": 0.25}\n',
            encoding="utf-8",
        )
        vr_good = validate_predictions_jsonl(good_p)
        s.check(
            vr_good["ok"] is True and vr_good["count"] == 2 and len(vr_good["sha256"]) == 64,
            f"validate_predictions_jsonl accepts valid JSONL (count={vr_good.get('count')})",
            "split.val.good",
        )

        nan_p = root / "nan.jsonl"
        nan_p.write_text('{"id": "1", "prediction": NaN}\n', encoding="utf-8")
        inf_p = root / "inf.jsonl"
        inf_p.write_text('{"id": "1", "prediction": 1e999}\n', encoding="utf-8")
        bad_utf8 = root / "bad_utf8.jsonl"
        bad_utf8.write_bytes(b"\xff\xfe\x00\n")
        missing_key = root / "missing_key.jsonl"
        missing_key.write_text('{"id": "1"}\n', encoding="utf-8")
        non_dict = root / "non_dict.jsonl"
        non_dict.write_text("[1, 2, 3]\n", encoding="utf-8")
        oversize_ok = validate_predictions_jsonl(good_p, max_bytes=10)
        s.check(
            not validate_predictions_jsonl(nan_p)["ok"]
            and not validate_predictions_jsonl(inf_p)["ok"]
            and not validate_predictions_jsonl(bad_utf8)["ok"]
            and not validate_predictions_jsonl(missing_key)["ok"]
            and not validate_predictions_jsonl(non_dict)["ok"]
            and not oversize_ok["ok"]
            and not validate_predictions_jsonl(root / "does_not_exist.jsonl")["ok"],
            "validate_predictions_jsonl rejects NaN, Inf overflow, non-UTF-8, missing key, non-dict, oversize, missing",
            "split.val.rejects_malformed",
        )

        # Symlink or Windows directory junction rejection
        link_p = root / "pred_link.jsonl"
        link_created = False
        try:
            os.symlink(good_p, link_p)
            link_created = True
        except OSError:
            if os.name == "nt":
                j_target = root / "j_target_dir"
                j_target.mkdir()
                jr = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link_p), str(j_target)],
                    capture_output=True,
                    text=True,
                )
                link_created = jr.returncode == 0
        if link_created:
            vr_link = validate_predictions_jsonl(link_p)
            s.check(
                vr_link["ok"] is False and "symlink" in str(vr_link.get("error", "")).lower(),
                f"validate_predictions_jsonl rejects symlink/reparse point ({vr_link.get('error')})",
                "split.val.rejects_symlink",
            )

        # Full two-process split evaluation: Process A cannot see sealed labels; Process B cannot see ckpt/run_dir
        (root / "data" / "val" / "inputs.csv").write_text("id,x\n1,0.9\n2,0.1\n3,0.8\n4,0.2\n", encoding="utf-8")
        (root / "data" / "test" / "labels.csv").write_text(
            "id,y,note\n1,1,SECRET_LABEL_CANARY\n2,0,SECRET_LABEL_CANARY\n3,1,SECRET_LABEL_CANARY\n4,1,SECRET_LABEL_CANARY\n",
            encoding="utf-8",
        )
        (run_dir / "manifest.json").write_text(json.dumps({"run_id": "r_split_1", "name": "cand"}), encoding="utf-8")
        (run_dir / "model.json").write_text(json.dumps({"threshold": 0.5}), encoding="utf-8")
        (run_dir / "result.json").write_text(
            json.dumps({"state": "completed", "best": {"metric": "val/acc", "value": 0.99, "ckpt": str(run_dir / "model.json")}}),
            encoding="utf-8",
        )

        probe_out = root / "probe_audit.json"
        (root / "eval" / "infer.py").write_text(
            "import csv, json, os, pathlib, sys\n"
            "ckpt_p = pathlib.Path(sys.argv[1])\n"
            "inp_p = pathlib.Path(sys.argv[2])\n"
            "out_p = pathlib.Path(sys.argv[3])\n"
            "probe_p = pathlib.Path(sys.argv[4])\n"
            "env_hits = [k for k, v in os.environ.items() if 'labels.csv' in v or 'SECRET_LABEL_CANARY' in v or 'LABEL' in k.upper()]\n"
            "cwd_hits = []\n"
            "for p in pathlib.Path.cwd().rglob('*'):\n"
            "    if p.is_file():\n"
            "        if 'labels' in p.name.lower() or 'SECRET_LABEL_CANARY' in p.read_text(encoding='utf-8', errors='ignore'):\n"
            "            cwd_hits.append(str(p))\n"
            "probe_p.write_text(json.dumps({'env_hits': env_hits, 'cwd_hits': cwd_hits, 'mode': os.environ.get('EXP_SCORE_MODE')}), encoding='utf-8')\n"
            "thr = json.loads(ckpt_p.read_text(encoding='utf-8'))['threshold']\n"
            "rows = []\n"
            "with open(inp_p, encoding='utf-8') as fh:\n"
            "    for r in csv.DictReader(fh):\n"
            "        rows.append({'id': r['id'], 'prediction': 1 if float(r['x']) >= thr else 0})\n"
            "out_p.write_text('\\n'.join(json.dumps(x) for x in rows) + '\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        (root / "eval" / "score_preds.py").write_text(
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
            "        obj = json.loads(ln)\n"
            "        preds[str(obj['id'])] = int(obj['prediction'])\n"
            "correct = 0\n"
            "total = 0\n"
            "with open(labels_p, encoding='utf-8') as fh:\n"
            "    for r in csv.DictReader(fh):\n"
            "        total += 1\n"
            "        if preds.get(str(r['id'])) == int(r['y']):\n"
            "            correct += 1\n"
            "print(json.dumps({'val/acc': correct / max(total, 1)}))\n",
            encoding="utf-8",
        )

        cfg = {
            "metric": {"name": "val/acc", "direction": "maximize", "select": "best"},
            "sealed_paths": ["data/test/**"],
            "frozen_paths": ["eval/score_preds.py"],
            "evaluator": {
                "mode": "split",
                "infer_command": [PY, "eval/infer.py", "{ckpt}", "{inputs}", "{predictions_out}", str(probe_out)],
                "score_command": [PY, "eval/score_preds.py", "{predictions}", "{labels}"],
                "inputs_path": "data/val/inputs.csv",
                "labels_path": "data/test/labels.csv",
                "require_checkpoint": True,
            },
        }
        (root / ".claude" / "nn-training.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        freeze_state(root, cfg, note="split-eval test")

        # Delegate via score_run(..., split_eval=True)
        sc = score_run(root, cfg, run_dir, split_eval=True)
        probe_data = json.loads(probe_out.read_text(encoding="utf-8"))
        vi = verify_integrity(root, cfg)
        s.check(
            sc["ok"] is True
            and sc["split_eval"] is True
            and sc["isolation_mode"] == "two_process_split"
            and abs(float(sc["value"]) - 0.75) < 1e-9
            and abs(float(sc["discrepancy"]) - (-0.24)) < 1e-6
            and len(str(sc.get("predictions_sha256") or "")) == 64
            and sc.get("predictions_count") == 4
            and len(str(sc.get("infer_cmd_sha256") or "")) == 64
            and len(str(sc.get("score_cmd_sha256") or "")) == 64
            and probe_data["env_hits"] == []
            and probe_data["cwd_hits"] == []
            and probe_data["mode"] == "split_infer"
            and vi["ok"] is True,
            "Two-process split eval succeeds with isolated Process A/B, exact acc=0.75, and anchored integrity chain",
            "split.run.happy_path",
        )

        # Invalid NaN predictions from Process A fail closed with status='invalid_predictions'
        bad_sc = score_run_split(
            root,
            run_dir,
            cfg,
            infer_command=[
                PY,
                "-c",
                'import pathlib, sys; pathlib.Path(sys.argv[1]).write_text(\'{"id": "1", "prediction": NaN}\\n\', encoding="utf-8")',
                "{predictions_out}",
            ],
            score_command=cfg["evaluator"]["score_command"],
            inputs_path=Path("data/val/inputs.csv"),
            labels_path=Path("data/test/labels.csv"),
        )
        s.check(
            bad_sc["ok"] is False and bad_sc["status"] == "invalid_predictions",
            f"NaN predictions.jsonl rejected fail-closed (status={bad_sc.get('status')})",
            "split.run.invalid_predictions_nan",
        )


def main() -> int:
    s = kitlib.Suite("tcb_boundary")
    test_tcb_boundary_positive_and_negatives(s)
    test_split_eval_and_predictions_validation(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
