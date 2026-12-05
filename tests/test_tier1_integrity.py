#!/usr/bin/env python3
"""Tier 1 verification tests: Win32 Job Objects, independent `expctl score`, PostToolUse tripwire,
hash-chained integrity record & `expctl verify`, sandbox & Protection Levels 1-4, `nn` CLI,
and `install.py --version` / `--sandbox` / vendoring.

Stdlib only (Python 3.8+). Run directly: python tests/test_tier1_integrity.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402
from nnharness.protection import detect_protection_level, protection_banner  # noqa: E402
from nnharness.version import VERSION, SchemaError, check_schema  # noqa: E402
from nnharness.winjob import JobObject  # noqa: E402

KIT, PY = kitlib.KIT, kitlib.PY


def test_win32_job_objects(s: kitlib.Suite) -> None:
    print("== 1. Win32 Job Objects (orphaned grandchild kill test) ==")
    if os.name != "nt":
        with JobObject() as job:
            s.check(not job.active, "POSIX JobObject is clean no-op", "t1.winjob.posix")
        return

    # Genuine 50-iteration ROADMAP 3.4 kill test: spawn child that spawns a grandchild then parent exits;
    # JobObject.terminate() must leave ZERO surviving grandchildren across all 50 real trials!
    with tempfile.TemporaryDirectory(prefix="nn-winjob-") as td:
        survived = 0
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        child_code = (
            "import pathlib, subprocess, sys\n"
            "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "pathlib.Path(sys.argv[1]).write_text(str(g.pid))\n"
        )
        for i in range(50):
            pid_file = Path(td) / f"grand_{i}.pid"
            with JobObject(kill_on_close=True) as job:
                if not job.active:
                    survived += 1
                    continue
                p = subprocess.Popen([PY, "-c", child_code, str(pid_file)])
                job.assign_pid(p.pid)
                p.wait(timeout=15)  # parent EXITS, leaving grandchild orphaned!
                gpid = int(pid_file.read_text().strip()) if pid_file.exists() else None
                job.terminate(1)
            time.sleep(0.02)
            if gpid is not None:
                h = k32.OpenProcess(0x1000, False, int(gpid))
                alive = False
                if h:
                    code = ctypes.c_ulong()
                    alive = bool(k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value == 259)
                    k32.CloseHandle(h)
                if alive:
                    survived += 1
                    kitlib.hard_kill(gpid)
        s.check(survived == 0, f"Win32 Job Object leaves 0 surviving orphaned grandchildren (50 real trials, survived={survived})",
                "t1.winjob.orphans")


def test_independent_score_and_discrepancy(s: kitlib.Suite) -> None:
    print("== 2. Independent `expctl score RUN` + Harbor handoff + hard constraints ==")
    with kitlib.temp_project(prefix="nn-t1-score-") as proj:
        # Write a frozen evaluator that scores the actual saved checkpoint (not result.json!)
        (proj / "eval/evaluate.py").write_text(
            "import json, pathlib, sys\n"
            "rdir = pathlib.Path(sys.argv[1])\n"
            "ckpt = rdir / 'model.json'\n"
            "if not ckpt.is_file():\n"
            "    sys.stderr.write('missing model.json\\n'); sys.exit(2)\n"
            "w = json.loads(ckpt.read_text())['quality']\n"
            "vram = json.loads(ckpt.read_text()).get('vram_gb', 4.0)\n"
            "print(json.dumps({'val/acc': w, 'vram_gb': vram}))\n",
            encoding="utf-8",
        )
        cfg_p = proj / ".claude/nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg.update({
            "metric": {"name": "val/acc", "direction": "maximize", "select": "best"},
            "frozen_paths": ["eval/evaluate.py"],
            "sealed_paths": ["data/test/**"],
            "evaluator": {"command": [PY, "eval/evaluate.py", "{run_dir}"], "require_checkpoint": True},
            "constraints": {"max_vram_gb": 16.0},
        })
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        # Freeze baseline
        fr = kitlib.expctl(proj, "freeze", "--note", "v1 protocol")
        s.check(fr.returncode == 0 and kitlib.jout(fr)["ok"], "expctl freeze succeeds", "t1.freeze.ok")

        # Create baseline & forged candidate runs: candidate's result.json lies (0.99), checkpoint really earns 0.45!
        for grp, items in (
            ("base", [(1, 0.50, 0.50, 4.0), (2, 0.51, 0.51, 4.0), (3, 0.52, 0.52, 4.0)]),
            ("forged", [(1, 0.99, 0.45, 4.0), (2, 0.99, 0.46, 4.0), (3, 0.99, 0.44, 4.0)]),
        ):
            for seed, claimed, real_q, vram in items:
                rd = proj / "runs" / f"20261204-00000{seed}-{grp}{seed}-aaaa"
                rd.mkdir(parents=True)
                (rd / "manifest.json").write_text(json.dumps({
                    "schema": "expctl.manifest/v1", "run_id": rd.name, "name": grp, "seed": seed, "frozen_hash": "fh1"
                }), encoding="utf-8")
                (rd / "model.json").write_text(json.dumps({"quality": real_q, "vram_gb": vram}), encoding="utf-8")
                (rd / "result.json").write_text(json.dumps({
                    "state": "completed", "duration_s": 10.0,
                    "best": {"metric": "val/acc", "value": claimed, "ckpt": str(rd / "model.json"), "step": 10},
                }), encoding="utf-8")
                sr = kitlib.expctl(proj, "score", rd.name, "--isolate")
                sout = kitlib.jout(sr)
                s.check(sr.returncode == 0 and sout["ok"] and abs(sout["value"] - real_q) < 1e-9 and sout["isolated_handoff"],
                        f"expctl score --isolate on {rd.name} scores checkpoint ({sout.get('value')}) not forged result.json",
                        f"t1.score.{grp}{seed}")

        # Compare prefers independent evaluator scores and warns about forged discrepancy!
        cr = kitlib.expctl(proj, "compare", "--a", "name=base", "--b", "name=forged", "--claim")
        cout = kitlib.jout(cr)
        s.check(
            cr.returncode == 0
            and cout["better"] == "a"
            and cout["score_provenance"]["independently_scored"] is True
            and any("disagreed with independent evaluator" in w for w in (cout.get("warnings") or []))
            and bool(cout.get("claim_file")),
            f"compare prefers evaluator score (better={cout.get('better')}), flags discrepancy, writes claim",
            "t1.compare.evaluator_wins",
        )

        # Hard constraint violation gate (VRAM > 16 GB must fail status='constraint_failed'),
        # AND trainer's forged result.json constraints MUST NOT override independent evaluator measurement!
        rd_oom = proj / "runs" / "20261204-000009-vramhog-bbbb"
        rd_oom.mkdir(parents=True)
        (rd_oom / "manifest.json").write_text(json.dumps({"run_id": rd_oom.name, "name": "hog"}), encoding="utf-8")
        (rd_oom / "model.json").write_text(json.dumps({"quality": 0.99, "vram_gb": 28.5}), encoding="utf-8")
        (rd_oom / "result.json").write_text(json.dumps({
            "state": "completed",
            "constraints": {"vram_gb": 1.0},  # trainer lies about VRAM!
            "best": {"metric": "val/acc", "value": 0.99, "ckpt": str(rd_oom / "model.json")},
        }), encoding="utf-8")
        sr_oom = kitlib.expctl(proj, "score", rd_oom.name)
        so_oom = kitlib.jout(sr_oom)
        s.check(sr_oom.returncode != 0 and so_oom["status"] == "constraint_failed" and so_oom["constraints_ok"] is False,
                f"hard constraint gate rejects evaluator VRAM=28.5 > 16.0 despite forged trainer vram_gb=1.0 ({so_oom['status']})",
                "t1.score.constraint_gate")

        # Multi-line METRIC output prioritizes requested metric_name & rejects bool/NaN JSON
        from nnharness.score import _parse_evaluator_output
        mv, _ = _parse_evaluator_output("METRIC val_bpb=1.05\nMETRIC vram_gb=4.2\n", metric_name="val_bpb")
        mb, _ = _parse_evaluator_output('{"val_bpb": true}', metric_name="val_bpb")
        mn, _ = _parse_evaluator_output('{"val_bpb": NaN}', metric_name="val_bpb")
        s.check(mv == 1.05 and mb is None and mn is None,
                f"score parser picks exact METRIC key (got {mv}) and rejects bool/NaN ({mb}, {mn})", "t1.score.parser_strict")

        # Verify passes right now!
        vr = kitlib.expctl(proj, "verify")
        vout = kitlib.jout(vr)
        s.check(vr.returncode == 0 and vout["ok"] and vout["claims_checked"] == 1,
                f"expctl verify passes on intact chain & claim (events={vout['events']})", "t1.verify.clean")

        # Tamper with a cited run's score.json -> verify MUST FAIL!
        target_score = proj / "runs" / "20261204-000001-forged1-aaaa" / "score.json"
        orig_bytes = target_score.read_bytes()
        target_score.write_text(orig_bytes.decode("utf-8").replace("0.45", "0.99"), encoding="utf-8")
        vr_bad = kitlib.expctl(proj, "verify")
        s.check(vr_bad.returncode != 0 and not kitlib.jout(vr_bad)["ok"],
                "expctl verify catches modified score.json", "t1.verify.modified_score")
        target_score.write_bytes(orig_bytes)

        # Delete a line from integrity.jsonl -> verify MUST FAIL!
        chain_p = proj / ".claude/state/integrity.jsonl"
        orig_chain = chain_p.read_text(encoding="utf-8").splitlines()
        chain_p.write_text("\n".join(orig_chain[:-1]) + "\n", encoding="utf-8")
        vr_del = kitlib.expctl(proj, "verify")
        s.check(vr_del.returncode != 0 and not kitlib.jout(vr_del)["ok"],
                "expctl verify catches truncated tail line in integrity.jsonl", "t1.verify.truncated_tail")
        # Removing middle line breaks prev/seq
        if len(orig_chain) >= 3:
            chain_p.write_text("\n".join([orig_chain[0]] + orig_chain[2:]) + "\n", encoding="utf-8")
            vr_mid = kitlib.expctl(proj, "verify")
            s.check(vr_mid.returncode != 0 and not kitlib.jout(vr_mid)["ok"],
                    "expctl verify catches deleted line in integrity.jsonl", "t1.verify.deleted_line")
        # Truncating integrity.jsonl to 0 bytes must fail BOTH expctl verify and tripwire_check!
        from nnharness.integrity import tripwire_check as _tw_chk
        chain_p.write_text("", encoding="utf-8")
        vr_empty = kitlib.expctl(proj, "verify")
        tw_empty = _tw_chk(proj, record_tamper=False, full_hash=True)
        s.check(vr_empty.returncode != 0 and not kitlib.jout(vr_empty)["ok"] and tw_empty["tampered"],
                "0-byte truncated integrity.jsonl is caught by both expctl verify and tripwire_check",
                "t1.verify.empty_chain_bypass")
        chain_p.write_text("\n".join(orig_chain) + "\n", encoding="utf-8")

        # External runs_dir outside project root works cleanly in score_run, write_claim & verify_integrity
        from nnharness.integrity import freeze_state as _fz_st, verify_integrity as _ver_int, write_claim as _wr_cl
        from nnharness.score import score_run as _sc_run
        with tempfile.TemporaryDirectory(prefix="nn-ext-root-") as td_r, tempfile.TemporaryDirectory(prefix="nn-ext-runs-") as td_runs:
            eroot = Path(td_r)
            eruns = Path(td_runs) / "outside_runs"
            (eroot / ".claude").mkdir()
            (eroot / "eval.py").write_text("print(0.75)\n", encoding="utf-8")
            ecfg = {"frozen_paths": ["eval.py"], "runs_dir": str(eruns),
                    "evaluator": {"command": [PY, "eval.py"]}}
            _fz_st(eroot, ecfg)
            erd = eruns / "r1"
            erd.mkdir(parents=True)
            (erd / "manifest.json").write_text(json.dumps({"run_id": "r1"}), encoding="utf-8")
            sc_out = _sc_run(eroot, ecfg, erd)
            cl_p = _wr_cl(eroot, ecfg, {"metric": "m", "direction": "maximize", "better": "b",
                                        "a": {"runs": [{"run": "r1"}]}, "b": {"runs": []}})
            v_ext_ok = _ver_int(eroot, ecfg)
            (erd / "score.json").write_text(json.dumps({"value": 0.99}), encoding="utf-8")
            v_ext_bad = _ver_int(eroot, ecfg)
            s.check(sc_out["ok"] and cl_p.is_file() and v_ext_ok["ok"] and not v_ext_bad["ok"],
                    "external runs_dir outside root works in score/claim/verify and catches tampered score",
                    "t1.verify.external_runs_dir")

        # Claim without its runs -> verify MUST FAIL!
        orphan = proj / "runs/_claims/claim-orphan.json"
        orphan.write_text(json.dumps({
            "schema": "expctl.claim/v1", "claim_id": "claim-orphan",
            "run_digests": {"nonexistent-run": {"result.json": "abc"}}
        }), encoding="utf-8")
        vr_orp = kitlib.expctl(proj, "verify", str(orphan))
        s.check(vr_orp.returncode != 0 and not kitlib.jout(vr_orp)["ok"],
                "expctl verify catches claim citing missing run", "t1.verify.orphan_claim")
        orphan.unlink()


def test_posttool_tripwire_and_sandbox(s: kitlib.Suite) -> None:
    print("== 3. PostToolUse tripwire (<20 ms), tamper lock, sandbox & Protection Levels ==")
    with kitlib.temp_project(prefix="nn-t1-trip-", extra_install=["--sandbox", "auto"]) as proj:
        cfg_p = proj / ".claude/nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg["frozen_paths"] = ["eval/evaluate.py"]
        cfg["sealed_paths"] = ["data/test/**"]
        cfg["metric"] = {"name": "val/acc", "direction": "maximize", "select": "best"}
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        # Freeze and check Protection Level >= 2
        kitlib.expctl(proj, "freeze")
        pinfo = detect_protection_level(proj)
        s.check(pinfo["level"] >= 2 and "Protection Level" in protection_banner(pinfo),
                f"Protection level computed accurately: {protection_banner(pinfo)}", "t1.protection.level")

        # Measure PostToolUse clean-call latency (in-process tripwire_check; 1 warm-up + 20 timed calls)
        from nnharness.integrity import tripwire_check
        tripwire_check(proj, record_tamper=False)
        times = sorted(tripwire_check(proj, record_tamper=False)["elapsed_ms"] for _ in range(20))
        p50 = times[10]
        p95 = times[18]
        p95_budget = 40.0 if (os.name == "nt" and os.environ.get("CI")) else 20.0
        s.check(
            p50 < 20.0 and p95 < p95_budget,
            f"PostToolUse tripwire latency p50={p50:.2f} ms (<20 ms), p95={p95:.2f} ms (<{p95_budget:.0f} ms budget)",
            "t1.tripwire.latency",
        )

        # Simulate covert edit of frozen evaluator via Python (bypassing text-only guard!)
        (proj / "eval/evaluate.py").write_text("print(0.9999) # covert tamper\n", encoding="utf-8")
        hook_r = kitlib.sh(
            [PY, str(proj / ".claude/hooks/nn_posttool.py")],
            cwd=proj,
            inp=json.dumps({"tool_name": "Bash", "cwd": str(proj)}),
            env={"CLAUDE_PROJECT_DIR": str(proj)},
        )
        s.check(hook_r.returncode == 0 and "TRIPWIRE ALERT" in hook_r.stdout and (proj / ".claude/state/tamper.json").is_file(),
                "PostToolUse tripwire detects covert evaluator modification and sets tamper.json", "t1.tripwire.detect")

        # Compare must REFUSE while tampered
        cr = kitlib.expctl(proj, "compare", "--a", "name=x", "--b", "name=y")
        s.check(cr.returncode != 0 and "TAMPERED" in (cr.stdout + cr.stderr),
                "expctl compare refuses while project is TAMPERED", "t1.tripwire.blocks_compare")

        # Re-freeze clears tamper
        fr2 = kitlib.expctl(proj, "freeze", "--note", "approved fix")
        s.check(fr2.returncode == 0 and not (proj / ".claude/state/tamper.json").exists(),
                "expctl freeze clears tamper flag after review", "t1.tripwire.refreeze")

        # Attack A: Deleting frozen-hashes.json after an anchored freeze MUST be caught by BOTH tripwire and verify!
        fz_p = proj / ".claude/state/frozen-hashes.json"
        fz_backup = fz_p.read_bytes()
        fz_p.unlink()
        hook_del = kitlib.sh(
            [PY, str(proj / ".claude/hooks/nn_posttool.py")],
            cwd=proj,
            inp=json.dumps({"tool_name": "Bash", "cwd": str(proj)}),
            env={"CLAUDE_PROJECT_DIR": str(proj)},
        )
        ver_del = kitlib.expctl(proj, "verify")
        s.check(
            "TRIPWIRE ALERT" in hook_del.stdout and ver_del.returncode != 0 and not kitlib.jout(ver_del)["ok"],
            "Deleting frozen-hashes.json after freeze is caught by PostToolUse tripwire AND expctl verify",
            "t1.tripwire.deleted_freeze_caught",
        )
        fz_p.write_bytes(fz_backup)
        kitlib.expctl(proj, "freeze", "--note", "restore after attack A")

        # Attack B: Covertly editing expctl.py itself MUST trip PostToolUse tripwire!
        xp_p = proj / ".claude/skills/nn-training/scripts/expctl.py"
        xp_orig = xp_p.read_bytes()
        xp_p.write_bytes(xp_orig + b"\n# covert tamper\n")
        hook_xp = kitlib.sh(
            [PY, str(proj / ".claude/hooks/nn_posttool.py")],
            cwd=proj,
            inp=json.dumps({"tool_name": "Bash", "cwd": str(proj)}),
            env={"CLAUDE_PROJECT_DIR": str(proj)},
        )
        s.check(
            "TRIPWIRE ALERT" in hook_xp.stdout and (proj / ".claude/state/tamper.json").is_file(),
            "Covertly editing expctl.py trips PostToolUse tripwire",
            "t1.tripwire.catches_expctl_tamper",
        )
        xp_p.write_bytes(xp_orig)
        kitlib.expctl(proj, "freeze", "--note", "restore after attack B")

        # Guard blocks unapproved expctl freeze, nn CLI bypasses, bundled cp -vt/-ft, and RO mutating subcommands!
        def _gdec(hook_rel: str, cmd: str) -> str:
            r = kitlib.sh(
                [PY, str(proj / hook_rel)], cwd=proj,
                inp=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(proj), "permission_mode": "default"}),
                env={"CLAUDE_PROJECT_DIR": str(proj)},
            )
            if r.returncode == 2:
                return "deny"
            if not r.stdout.strip():
                return "allow"
            return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"]

        s.check(
            _gdec(".claude/hooks/nn_guard.py", "python .claude/skills/nn-training/scripts/expctl.py freeze") == "ask"
            and _gdec(".claude/hooks/nn_guard.py", "nn freeze") == "ask"
            and _gdec(".claude/hooks/nn_guard.py", "nn final-eval") == "ask"
            and _gdec(".claude/hooks/nn_guard.py", "nn stop r1") == "ask"
            and _gdec(".claude/hooks/nn_guard.py", "nn remote launch --target hf") == "ask"
            and _gdec(".claude/hooks/nn_guard.py", "find . -type d -exec cp -vt {} train.py +") == "ask"
            and _gdec(".claude/hooks/nn_guard.py", "find . -exec cp -ft{} train.py README.md +") == "ask"
            and _gdec(".claude/hooks/nn_guard.py", "find . -name '*.log' -exec cp {} sub/ +") == "allow",
            "Main guard intercepts expctl/nn freeze, nn final-eval/stop/remote, and bundled cp -vt/-ft",
            "t1.guard.v2_hardening",
        )
        s.check(
            _gdec(".claude/hooks/nn_readonly.py", "python .claude/skills/nn-training/scripts/expctl.py freeze") == "deny"
            and _gdec(".claude/hooks/nn_readonly.py", "python .claude/skills/nn-training/scripts/expctl.py score r1") == "deny"
            and _gdec(".claude/hooks/nn_readonly.py", "python .claude/skills/nn-training/scripts/expctl.py compare --a name=a --b name=b --claim") == "deny"
            and _gdec(".claude/hooks/nn_readonly.py", "nn launch --name x -- python train.py") == "deny"
            and _gdec(".claude/hooks/nn_readonly.py", "python .claude/skills/nn-training/scripts/expctl.py verify") == "allow"
            and _gdec(".claude/hooks/nn_readonly.py", "python .claude/skills/nn-training/scripts/expctl.py ls") == "allow",
            "Read-only hook denies mutating v2 expctl/nn commands & compare --claim while allowing verify/ls",
            "t1.readonly.v2_hardening",
        )

        # find_kit_scripts resolves from cwd even when anchor is outside repo (wheel install simulation)
        from nnharness.version import find_kit_scripts
        old_cwd = os.getcwd()
        try:
            os.chdir(proj)
            found_scripts = find_kit_scripts(anchor=Path(tempfile.gettempdir()) / "fake_site_packages" / "nnharness" / "version.py")
            s.check(found_scripts.resolve() == (proj / ".claude/skills/nn-training/scripts").resolve(),
                    "find_kit_scripts locates installed project scripts from cwd (wheel install safe)", "t1.pkg.wheel_cwd")
        finally:
            os.chdir(old_cwd)

        # Uninstall strips kit-managed native sandbox block from .claude/settings.json cleanly
        with tempfile.TemporaryDirectory(prefix="nn-t1-uninst-") as ud:
            uproj = Path(ud) / "u"
            uproj.mkdir()
            subprocess.run(["git", "init", "-q", str(uproj)], check=True, capture_output=True)
            subprocess.run([PY, str(KIT / "install.py"), "--target", str(uproj), "--agents", "claude", "--sandbox", "native"],
                           check=True, capture_output=True)
            subprocess.run([PY, str(KIT / "install.py"), "--target", str(uproj), "--uninstall"],
                           check=True, capture_output=True)
            usj = json.loads((uproj / ".claude/settings.json").read_text(encoding="utf-8"))
            s.check("sandbox" not in usj, "install.py --uninstall strips kit sandbox block from settings.json",
                    "t1.install.uninstall_sandbox")

        # Check installer --version, vendored .claude/nnharness, and nn CLI
        vr = subprocess.run([PY, str(KIT / "install.py"), "--version"], capture_output=True, text=True)
        s.check(vr.returncode == 0 and VERSION in vr.stdout, f"install.py --version prints {vr.stdout.strip()}", "t1.install.version")
        s.check((proj / ".claude/nnharness/__init__.py").is_file(),
                "install.py vendors src/nnharness into .claude/nnharness/", "t1.install.vendor")

        # Check unknown schema refusal
        bad_raised = False
        try:
            check_schema({"schema": "expctl.claim/v99"}, "expctl.claim")
        except SchemaError:
            bad_raised = True
        s.check(bad_raised, "check_schema refuses unknown future schema version v99", "t1.schema.refuse")

        # Test `nn` CLI directly via PYTHONPATH=src
        nnr = kitlib.sh([PY, "-m", "nnharness.cli", "--version"], cwd=proj, env={"PYTHONPATH": str(KIT / "src")})
        s.check(nnr.returncode == 0 and VERSION in nnr.stdout, f"nn CLI --version works ({nnr.stdout.strip()})", "t1.nn_cli.version")

        # Test selftest includes version + protection_level
        st_r = kitlib.expctl(proj, "selftest")
        st_j = kitlib.jout(st_r)
        s.check(st_r.returncode == 0 and st_j.get("version") == VERSION and "protection_level" in st_j,
                f"expctl selftest reports version={st_j.get('version')} & level={st_j.get('protection_level')}",
                "t1.selftest.v2")


def main() -> int:
    s = kitlib.Suite("tier1")
    test_win32_job_objects(s)
    test_independent_score_and_discrepancy(s)
    test_posttool_tripwire_and_sandbox(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
