#!/usr/bin/env python3
"""Tier 9 verification tests (v3.0.0 Phase 5 — HPC Scale, Harbor Interop & SQLite/Trackio Mirror):
1. No-daemon Slurm HPC driver in nnremote.py using real temp mock Python executables for
   sbatch / squeue / scancel / sacct (launch, deterministic script, chained resubmit, pull,
   LOCAL_ONLY protection, stop, kill, shared <git-common-dir> spending cap settlement,
   free academic cluster $0.00 mode, SSH-prefix mode, and failure on bad exit codes).
2. Bidirectional recipes/harbor/ pack (Harbor task.toml & Terminal-Bench task.yaml import ->
   validate -> export round-trip, frozen evaluate_harbor.py verifier, cloud_sandboxes.py Docker
   command-builder, Modal/Daytona blueprints, mock Docker execution & live Docker container check).
3. tools/sync_trackio.py SQLite metric/run warehouse (ingestion, idempotency, incremental updates,
   SQL query verification, and lazy --push-trackio import).

Stdlib only (Python 3.8+). Run directly: python tests/test_tier9_v3_scale.py
"""
from __future__ import annotations

import ast
import json
import re
import shlex
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import textwrap
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List

TESTS_DIR = Path(__file__).resolve().parent
KIT = TESTS_DIR.parent
PY = sys.executable
SCRIPTS = KIT / ".claude" / "skills" / "nn-training" / "scripts"
HARBOR_DIR = KIT / "recipes" / "harbor"
GEPA_DIR = KIT / "recipes" / "gepa"
TOOLS_DIR = KIT / "tools"
SRC_DIR = KIT / "src"

for _p in (TESTS_DIR, SCRIPTS, HARBOR_DIR, GEPA_DIR, TOOLS_DIR, SRC_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import cloud_sandboxes  # noqa: E402
import export_lineage  # noqa: E402
import export_traces  # noqa: E402
import gepa_handoff  # noqa: E402
import harbor_adapter  # noqa: E402
import kitlib  # noqa: E402
import nnremote  # noqa: E402
import sync_trackio  # noqa: E402
from nnharness.integrity import verify_trajectory  # noqa: E402
from nnharness.score import _parse_evaluator_output  # noqa: E402
from nnharness.signing import generate_keypair, sign_file  # noqa: E402
from nnharness.version import VERSION as NN_VERSION  # noqa: E402

SLURM_TRAIN = r'''
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(here, ".claude", "skills", "nn-training", "scripts"))
from runlog import RunLog

steps = int(sys.argv[1]) if len(sys.argv) > 1 else 6
sleep_s = float(sys.argv[2]) if len(sys.argv) > 2 else 0.04
with RunLog(config={"steps": steps}, total_steps=steps, metric="val/acc", direction="maximize", heartbeat_every=0.2) as rl:
    rl.path("env_seen.json").write_text(json.dumps({"has_tok": "NN_SLURM_TOK" in os.environ}), encoding="utf-8")
    for step in range(steps):
        time.sleep(sleep_s)
        rl.log(step, **{"train/loss": 1.0 / (1.0 + step), "val/acc": (step + 1) / float(steps)})
        rl.path("ckpt.json").write_text(json.dumps({"step": step}), encoding="utf-8")
        rl.checkpoint(rl.path("ckpt.json"), step=step)
        if rl.should_stop():
            break
print("slurm_train_done", flush=True)
'''

MOCK_SBATCH = r'''#!/usr/bin/env python3
import json, os, shlex, subprocess, sys, time
from pathlib import Path

STATE = Path(__file__).resolve().parent / "state"
JOBS = STATE / "jobs"
JOBS.mkdir(parents=True, exist_ok=True)
DETACH = {"creationflags": 0x08000000 | 0x00000200} if os.name == "nt" else {"start_new_session": True}

def read_cfg():
    p = STATE / "config.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}

def next_job_id():
    cnt_p = STATE / "counter.txt"
    n = int(cnt_p.read_text(encoding="utf-8").strip()) if cnt_p.is_file() else 10000
    n += 1
    cnt_p.write_text(str(n), encoding="utf-8")
    return str(n)

def _atomic_write_json(jp, rec):
    tmp = jp.with_name(f".{jp.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(rec), encoding="utf-8")
    os.replace(tmp, jp)

def run_worker(job_id):
    jp = JOBS / f"{job_id}.json"
    rec = json.loads(jp.read_text(encoding="utf-8"))
    script_text = Path(rec["script"]).read_text(encoding="utf-8")
    run_line = None
    for ln in script_text.splitlines():
        if "nnremote.py" in ln and " _run " in ln:
            run_line = ln.strip()
            break
    if not run_line:
        rec["state"] = "FAILED"
        rec["exit_code"] = "2:0"
        _atomic_write_json(jp, rec)
        return 2
    argv = shlex.split(run_line)
    t0 = time.monotonic()
    p = subprocess.Popen(argv, cwd=rec["work_dir"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    rec["pid"] = p.pid
    rec["state"] = "RUNNING"
    _atomic_write_json(jp, rec)
    rc = p.wait()
    rec = json.loads(jp.read_text(encoding="utf-8"))
    elapsed = round(time.monotonic() - t0, 3)
    if rec.get("state") != "CANCELLED":
        rec["state"] = "COMPLETED" if rc == 0 else "FAILED"
    rec["exit_code"] = f"{rc}:0"
    cfg = read_cfg()
    rec["elapsed_raw"] = cfg["elapsed_raw"] if cfg.get("elapsed_raw") is not None else max(1, int(round(elapsed)))
    _atomic_write_json(jp, rec)
    return 0

def main():
    args = sys.argv[1:]
    if args[:1] == ["_worker"]:
        return run_worker(args[1])
    cfg = read_cfg()
    log_p = STATE / "sbatch_log.jsonl"
    prior_count = len(log_p.read_text(encoding="utf-8").splitlines()) if log_p.is_file() else 0
    script_path = args[-1] if args else ""
    script_text = Path(script_path).read_text(encoding="utf-8") if script_path and Path(script_path).is_file() else ""
    dep = None
    for a in args:
        if a.startswith("--dependency="):
            dep = a.split("=", 1)[1]
    with open(log_p, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "argv": args,
            "script_path": script_path,
            "script_has_sbatch": "#SBATCH --partition=" in script_text,
            "dependency": dep,
            "secret_in_env": os.environ.get("NN_SLURM_TOK"),
            "secret_in_script": ("tok-slurm-secret-99" in script_text),
            "secret_in_argv": any("tok-slurm-secret-99" in x for x in args),
        }) + "\n")
    if cfg.get("sbatch_fail"):
        sys.stderr.write("sbatch: error: Batch job submission failed: Invalid partition name specified\n")
        return 1
    fail_after = cfg.get("sbatch_fail_after")
    if fail_after is not None and prior_count >= int(fail_after):
        sys.stderr.write("sbatch: error: Batch job submission failed: Job submit/allocate failed\n")
        return 1
    if cfg.get("sbatch_bad_output"):
        print("   ")
        return 0
    jid = next_job_id()
    work_dir = str(Path(script_path).resolve().parent.parent) if script_path else os.getcwd()
    init_state = cfg.get("initial_state") or ("PENDING" if dep else "RUNNING")
    rec = {
        "job_id": jid,
        "state": init_state,
        "dependency": dep,
        "script": script_path,
        "work_dir": work_dir,
        "exit_code": "0:0",
        "elapsed_raw": cfg.get("elapsed_raw", 0),
        "argv": args,
    }
    _atomic_write_json(JOBS / f"{jid}.json", rec)
    if cfg.get("execute_script") and not dep:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "_worker", jid],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         close_fds=True, **DETACH)
    suffix = ";cluster-hpc" if cfg.get("federated_suffix") else ""
    print(f"{jid}{suffix}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
'''

MOCK_SQUEUE = r'''#!/usr/bin/env python3
import json, sys
from pathlib import Path

STATE = Path(__file__).resolve().parent / "state"
JOBS = STATE / "jobs"
ACTIVE = {"PENDING", "PD", "RUNNING", "R", "CONFIGURING", "CF", "COMPLETING", "CG", "SUSPENDED", "S"}

def main():
    args = sys.argv[1:]
    cfg_p = STATE / "config.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.is_file() else {}
    with open(STATE / "squeue_log.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": args}) + "\n")
    if cfg.get("squeue_fail"):
        sys.stderr.write("slurm_load_jobs error: Unable to contact slurm controller\n")
        return 1
    jids = []
    for i, a in enumerate(args):
        if a == "-j" and i + 1 < len(args):
            jids = [x.strip() for x in args[i + 1].split(",") if x.strip()]
    lines = []
    for jid in jids:
        jp = JOBS / f"{jid}.json"
        if jp.is_file():
            rec = json.loads(jp.read_text(encoding="utf-8"))
            if rec.get("state") in ACTIVE:
                lines.append(f"{jid}|{rec['state']}")
    if not lines and cfg.get("squeue_invalid_when_done"):
        sys.stderr.write("slurm_load_jobs error: Invalid job id specified\n")
        return 1
    if lines:
        print("\n".join(lines))
    return 0

if __name__ == "__main__":
    sys.exit(main())
'''

MOCK_SACCT = r'''#!/usr/bin/env python3
import json, sys
from pathlib import Path

STATE = Path(__file__).resolve().parent / "state"
JOBS = STATE / "jobs"

def main():
    args = sys.argv[1:]
    cfg_p = STATE / "config.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.is_file() else {}
    with open(STATE / "sacct_log.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": args}) + "\n")
    if cfg.get("sacct_missing_127"):
        sys.stderr.write("sacct: command not found\n")
        return 127
    if cfg.get("sacct_fail"):
        sys.stderr.write("sacct: error: slurm_persist_conn_open failed\n")
        return 1
    jids = []
    for i, a in enumerate(args):
        if a == "-j" and i + 1 < len(args):
            jids = [x.strip() for x in args[i + 1].split(",") if x.strip()]
    for jid in jids:
        jp = JOBS / f"{jid}.json"
        if jp.is_file():
            rec = json.loads(jp.read_text(encoding="utf-8"))
            el = cfg["elapsed_raw"] if cfg.get("elapsed_raw") is not None else rec.get("elapsed_raw", 0)
            print(f"{jid}|{rec.get('state', 'UNKNOWN')}|{rec.get('exit_code', '0:0')}|{el}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
'''

MOCK_SCANCEL = r'''#!/usr/bin/env python3
import json, os, signal, subprocess, sys
from pathlib import Path

STATE = Path(__file__).resolve().parent / "state"
JOBS = STATE / "jobs"

def kill_pid(pid):
    if not pid:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        else:
            os.kill(int(pid), signal.SIGKILL)
    except OSError:
        pass

def main():
    args = sys.argv[1:]
    cfg_p = STATE / "config.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.is_file() else {}
    sig = None
    jids = []
    for a in args:
        if a.startswith("--signal="):
            sig = a.split("=", 1)[1]
        elif not a.startswith("-"):
            jids.append(a)
    with open(STATE / "scancel_log.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": args, "signal": sig, "job_ids": jids}) + "\n")
    if cfg.get("scancel_fail"):
        sys.stderr.write("scancel: error: Access/permission denied\n")
        return 1
    for jid in jids:
        jp = JOBS / f"{jid}.json"
        if jp.is_file():
            rec = json.loads(jp.read_text(encoding="utf-8"))
            if sig == "TERM":
                rec["signaled_term"] = True
                if not cfg.get("keep_running_on_term"):
                    rec["state"] = "CANCELLED"
            else:
                rec["state"] = "CANCELLED"
                rec["exit_code"] = "0:9"
                kill_pid(rec.get("pid"))
            tmp = jp.with_name(f".{jp.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(rec), encoding="utf-8")
            os.replace(tmp, jp)
    return 0

if __name__ == "__main__":
    sys.exit(main())
'''


def _setup_mock_slurm(base: Path) -> Dict[str, Any]:
    mdir = base / "mock_slurm"
    (mdir / "state" / "jobs").mkdir(parents=True, exist_ok=True)
    files = {
        "sbatch": (mdir / "mock_sbatch.py", MOCK_SBATCH),
        "squeue": (mdir / "mock_squeue.py", MOCK_SQUEUE),
        "sacct": (mdir / "mock_sacct.py", MOCK_SACCT),
        "scancel": (mdir / "mock_scancel.py", MOCK_SCANCEL),
    }
    paths: Dict[str, Any] = {"dir": mdir, "state": mdir / "state"}
    for name, (p, src) in files.items():
        p.write_text(src, encoding="utf-8")
        paths[name] = str(p)
    (mdir / "state" / "config.json").write_text("{}", encoding="utf-8")
    return paths


def _set_mock_cfg(mock: Dict[str, Any], **updates: Any) -> None:
    cfg_p = mock["state"] / "config.json"
    cur = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.is_file() else {}
    cur.update(updates)
    cfg_p.write_text(json.dumps(cur), encoding="utf-8")


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _make_bundle(proj: Path, cfg: Dict[str, Any], st: Dict[str, Any], dst: Path) -> Path:
    members = nnremote.bundle(proj, cfg, st)
    with open(dst, "wb") as f:
        nnremote.write_tar(members, f)
    return dst


def test_slurm_driver(s: kitlib.Suite) -> None:
    print("== 1. No-Daemon Slurm HPC Driver (mock sbatch/squeue/scancel/sacct) ==")
    s.check(
        "slurm" in nnremote.DRIVERS and nnremote.DRIVERS["slurm"] is nnremote.Slurm
        and nnremote.NEEDS.get("slurm") == ("partition", "work"),
        "Slurm registered in nnremote.DRIVERS and NEEDS=('partition', 'work')",
        "t9.slurm.registry",
    )

    with kitlib.temp_project(prefix="nn-t9-slurm-") as proj:
        tmp = proj.parent
        work_root = tmp / "slurm_work"
        work_root.mkdir()
        (work_root / "sibling_keep.txt").write_text("do not delete\n", encoding="utf-8")
        (proj / "train_slurm.py").write_text(SLURM_TRAIN, encoding="utf-8")
        kitlib.git(proj, "add", "train_slurm.py")
        kitlib.git(proj, "commit", "-q", "-m", "add slurm trainer")

        mock = _setup_mock_slurm(tmp)
        cfg_p = proj / ".claude" / "nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg["remote"] = {
            "cap_usd": 5.0,
            "env": ["NN_SLURM_TOK"],
            "poll_s": 0.25,
            "unreachable_s": 20.0,
            "targets": {
                "bad_missing": {"type": "slurm", "partition": "gpu"},
                "free_hpc": {
                    "type": "slurm",
                    "partition": "academic-gpu",
                    "work": str(work_root),
                    "gres": "gpu:1",
                    "account": "lab42",
                    "qos": "normal",
                    "cpus_per_task": 8,
                    "mem": "32G",
                    "python": PY,
                    "sbatch_exe": mock["sbatch"],
                    "squeue_exe": mock["squeue"],
                    "scancel_exe": mock["scancel"],
                    "sacct_exe": mock["sacct"],
                },
                "paid_hpc": {
                    "type": "slurm",
                    "partition": "h100-prod",
                    "work": str(work_root),
                    "gres": "gpu:h100:1",
                    "usd_per_gpu_hour": 4.0,
                    "python": PY,
                    "sbatch_exe": mock["sbatch"],
                    "squeue_exe": mock["squeue"],
                    "scancel_exe": mock["scancel"],
                    "sacct_exe": mock["sacct"],
                },
                "chained_hpc": {
                    "type": "slurm",
                    "partition": "long-gpu",
                    "work": str(work_root),
                    "gres": "gpu:2",
                    "chain_segments": 3,
                    "python": PY,
                    "sbatch_exe": mock["sbatch"],
                    "squeue_exe": mock["squeue"],
                    "scancel_exe": mock["scancel"],
                    "sacct_exe": mock["sacct"],
                },
                "ssh_hpc": {
                    "type": "slurm",
                    "partition": "login-gpu",
                    "work": str(work_root / "ssh_sub"),
                    "ssh": [PY, str(TESTS_DIR / "fake_ssh.py")],
                    "python": PY,
                    "sbatch_exe": [PY, mock["sbatch"]],
                    "squeue_exe": [PY, mock["squeue"]],
                    "scancel_exe": [PY, mock["scancel"]],
                    "sacct_exe": [PY, mock["sacct"]],
                },
            },
        }
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        st = nnremote.settings(cfg)
        env = {"NN_SLURM_TOK": "tok-slurm-secret-99"}

        # 1a. Missing required key ("work") refused; paid without --hours refused; free academic allowed ($0.00)
        st_noenv = dict(st, env=[])
        refused_missing = False
        try:
            nnremote.start_run(proj, cfg, st_noenv, name="bad", target="bad_missing", cmd=[PY, "train_slurm.py"], hours=1.0, retries=0)
        except nnremote.Refuse as e:
            refused_missing = "work" in str(e)
        refused_paid_no_hours = False
        try:
            nnremote.start_run(proj, cfg, st_noenv, name="nohrs", target="paid_hpc", cmd=[PY, "train_slurm.py"], hours=None, retries=0)
        except nnremote.Refuse as e:
            refused_paid_no_hours = "--hours" in str(e)
        refused_neg_rate = False
        try:
            nnremote.hourly_rate("neg", {"type": "slurm", "partition": "p", "work": "w", "usd_per_gpu_hour": -1.0}, st_noenv)
        except nnremote.Refuse:
            refused_neg_rate = True
        rate_free, _ = nnremote.hourly_rate("free_hpc", st["targets"]["free_hpc"], st)
        rate_paid, _ = nnremote.hourly_rate("paid_hpc", st["targets"]["paid_hpc"], st)
        s.check(
            refused_missing and refused_paid_no_hours and refused_neg_rate and rate_free == 0.0 and rate_paid == 4.0,
            f"Slurm target validation enforces NEEDS, paid --hours, non-negative rate, and $0.00 academic rate (free={rate_free}, paid={rate_paid})",
            "t9.slurm.validation",
        )

        # 1b. Deterministic sbatch script + secret isolation + federated ";cluster" job_id parsing
        _set_mock_cfg(mock, execute_script=False, federated_suffix=True, initial_state="RUNNING", elapsed_raw=120)
        d_det = proj / "runs" / "slurm-det-01"
        d_det.mkdir(parents=True)
        man_det = {
            "run_id": "slurm-det-01",
            "name": "det-check",
            "cmd": [PY, "train_slurm.py", "4"],
            "remote": {"target": "free_hpc", "type": "slurm", "hours": 1.5, "usd_per_hour": 0.0, "reserved_usd": 0.0},
        }
        arc_det = _make_bundle(proj, cfg, st, d_det / nnremote.BUNDLE)
        drv_det = nnremote.Slurm(st, d_det, man_det)
        script1, t1 = drv_det.render_sbatch_script(nnremote.run_args(man_det))
        script2, t2 = drv_det.render_sbatch_script(nnremote.run_args(man_det))
        handle_det = drv_det.start(arc_det, {}, nnremote.run_args(man_det), env)
        man_det["remote"]["handle"] = handle_det
        sb_logs = _read_jsonl(mock["state"] / "sbatch_log.jsonl")
        last_sb = sb_logs[-1]
        s.check(
            script1 == script2 and t1 == t2 == "01:30:00"
            and "#SBATCH --partition=academic-gpu" in script1
            and "#SBATCH --time=01:30:00" in script1
            and "#SBATCH --gres=gpu:1" in script1
            and "#SBATCH --account=lab42" in script1
            and "#SBATCH --qos=normal" in script1
            and "#SBATCH --cpus-per-task=8" in script1
            and "#SBATCH --mem=32G" in script1
            and "--parsable" in last_sb["argv"]
            and handle_det["job_id"].isdigit()
            and last_sb["secret_in_env"] == "tok-slurm-secret-99"
            and not last_sb["secret_in_script"]
            and not last_sb["secret_in_argv"],
            f"Slurm generates deterministic sbatch script, parses --parsable job id ({handle_det['job_id']}), and keeps secrets off disk/CLI",
            "t9.slurm.sbatch_script",
        )

        # 1c. Pull + LOCAL_ONLY protection + stop(grace=15) + kill() + teardown()
        (d_det / "manifest.json").write_text(json.dumps({"local_sentinel": True}), encoding="utf-8")
        rem_run_dir = Path(drv_det.work) / "runs" / "slurm-det-01"
        rem_run_dir.mkdir(parents=True, exist_ok=True)
        (rem_run_dir / "manifest.json").write_text(json.dumps({"from_remote": True}), encoding="utf-8")
        (rem_run_dir / "metrics.jsonl").write_text('{"step": 0, "val/acc": 0.75}\n', encoding="utf-8")
        (rem_run_dir / "pid.json").write_text('{"pid": 99999}\n', encoding="utf-8")
        polled = drv_det.pull()
        local_man = json.loads((d_det / "manifest.json").read_text(encoding="utf-8"))
        remote_man = json.loads((d_det / "remote-manifest.json").read_text(encoding="utf-8")) if (d_det / "remote-manifest.json").is_file() else {}
        s.check(
            polled["alive"] is True and polled["stage"] == "RUNNING"
            and local_man.get("local_sentinel") is True
            and remote_man.get("from_remote") is True
            and (d_det / "metrics.jsonl").is_file()
            and not (d_det / "pid.json").exists(),
            "Slurm pull mirrors metrics/remote-manifest safely without overwriting LOCAL_ONLY files",
            "t9.slurm.pull_local_only",
        )

        _set_mock_cfg(mock, keep_running_on_term=True)
        drv_det.stop(grace=15.0)
        stop_written = json.loads((rem_run_dir / "stop.json").read_text(encoding="utf-8")) if (rem_run_dir / "stop.json").is_file() else {}
        sc_logs = _read_jsonl(mock["state"] / "scancel_log.jsonl")
        drv_det.kill()
        sc_logs2 = _read_jsonl(mock["state"] / "scancel_log.jsonl")
        _set_mock_cfg(mock, keep_running_on_term=False, squeue_invalid_when_done=True)
        polled_after = drv_det.pull(last=True)
        td_note = drv_det.teardown(polled_after)
        s.check(
            stop_written.get("kill_after_s") == 15.0
            and sc_logs[-1]["signal"] == "TERM" and handle_det["job_id"] in sc_logs[-1]["job_ids"]
            and sc_logs2[-1]["signal"] is None and handle_det["job_id"] in sc_logs2[-1]["job_ids"]
            and polled_after["alive"] is False and polled_after["stage"] == "CANCELLED"
            and not Path(drv_det.work).exists()
            and (work_root / "sibling_keep.txt").is_file()
            and "removed" in td_note,
            "Slurm stop(grace) writes stop.json + scancel --signal=TERM; kill() sends scancel; pull falls back to sacct; teardown cleans only run dir",
            "t9.slurm.stop_kill_teardown",
        )

        # 1d. Chained segment submission (--dependency=afterany:<job_id>)
        _set_mock_cfg(mock, execute_script=False, federated_suffix=False, initial_state=None, squeue_invalid_when_done=False)
        d_ch = proj / "runs" / "slurm-chain-01"
        d_ch.mkdir(parents=True)
        man_ch = {
            "run_id": "slurm-chain-01",
            "name": "chain-run",
            "cmd": [PY, "train_slurm.py", "10"],
            "remote": {"target": "chained_hpc", "type": "slurm", "hours": 3.0, "usd_per_hour": 0.0, "reserved_usd": 0.0},
        }
        drv_ch = nnremote.Slurm(st, d_ch, man_ch)
        h_ch = drv_ch.start(arc_det, {}, nnremote.run_args(man_ch), env)
        man_ch["remote"]["handle"] = h_ch
        ch_logs = _read_jsonl(mock["state"] / "sbatch_log.jsonl")[-3:]
        seg2_script = Path(h_ch["scripts"][1]).read_text(encoding="utf-8")
        # Simulate seg1 timing out while seg2 is still PENDING -> pull must stay alive and NOT mirror non-clean exit.json yet
        j1, j2, j3 = h_ch["job_ids"]
        j1_p = mock["state"] / "jobs" / f"{j1}.json"
        j1_rec = json.loads(j1_p.read_text(encoding="utf-8"))
        j1_rec["state"] = "TIMEOUT"
        j1_p.write_text(json.dumps(j1_rec), encoding="utf-8")
        ch_rdir = Path(drv_ch.work) / "runs" / "slurm-chain-01"
        ch_rdir.mkdir(parents=True, exist_ok=True)
        (ch_rdir / "exit.json").write_text(json.dumps({"returncode": 1, "stopped_for": "timeout"}), encoding="utf-8")
        st_mid = drv_ch.pull()
        mid_has_exit = (d_ch / "remote-exit.json").exists()
        # Now simulate seg2 completing cleanly -> remote-exit.json is mirrored
        (ch_rdir / "exit.json").write_text(json.dumps({"returncode": 0, "stopped_for": None}), encoding="utf-8")
        _ = drv_ch.pull()
        clean_has_exit = (d_ch / "remote-exit.json").exists()
        drv_ch.kill()
        drv_ch.teardown({})
        s.check(
            len(h_ch["job_ids"]) == 3
            and ch_logs[0]["dependency"] is None
            and ch_logs[1]["dependency"] == f"afterany:{j1}"
            and ch_logs[2]["dependency"] == f"afterany:{j2}"
            and "#SBATCH --time=01:00:00" in seg2_script
            and f"#SBATCH --dependency=afterany:{j1}" in seg2_script
            and "--resume-from" in seg2_script
            and st_mid["alive"] is True and not mid_has_exit and clean_has_exit,
            f"Slurm chain_segments=3 submits --dependency=afterany chain ({h_ch['job_ids']}) and handles mid-chain timeout vs clean completion",
            "t9.slurm.chained_resubmit",
        )

        # 1e. End-to-end launch via nnremote.py CLI with paid target + shared <git-common-dir> spending cap settlement
        _set_mock_cfg(mock, execute_script=True, federated_suffix=False, initial_state="RUNNING", elapsed_raw=900,
                      squeue_invalid_when_done=True)
        r_launch = kitlib.sh(
            [PY, str(proj / ".claude/skills/nn-training/scripts/nnremote.py"),
             "launch", "--name", "slurm-paid", "--on", "paid_hpc", "--hours", "1.0", "--retries", "0",
             "--", "{python}", "train_slurm.py", "4", "0.02"],
            cwd=proj,
            env=env,
            timeout=60,
        )
        out_l = kitlib.jout(r_launch)
        rid_paid = out_l.get("run_id")
        d_paid = proj / "runs" / str(rid_paid)
        ex_ready = bool(rid_paid) and kitlib.wait_for(lambda: (d_paid / "exit.json").is_file(), timeout=90, every=0.2)
        ex_paid = json.loads((d_paid / "exit.json").read_text(encoding="utf-8")) if ex_ready else {}
        led_p = nnremote.ledger_path(proj)
        led_rows = [r for r in nnremote.ledger(proj) if r["run"] == rid_paid]
        committed_after = nnremote.committed(nnremote.ledger(proj))
        # Second launch for $4.50 must exceed cap ($5.00 - $1.00 = $4.00 left) and be refused!
        r_over = kitlib.sh(
            [PY, str(proj / ".claude/skills/nn-training/scripts/nnremote.py"),
             "launch", "--name", "slurm-over", "--on", "paid_hpc", "--hours", "1.125", "--retries", "0",
             "--", "{python}", "train_slurm.py", "2"],
            cwd=proj,
            env=env,
            timeout=30,
        )
        over_out = kitlib.jout(r_over)
        s.check(
            r_launch.returncode == 0 and out_l.get("ok") is True and out_l.get("reserved_usd") == 4.0
            and ex_ready and ex_paid.get("returncode") == 0
            and (d_paid / "metrics.jsonl").is_file() and (d_paid / "ckpt.json").is_file()
            and ".git" in led_p.as_posix()
            and len(led_rows) == 2 and led_rows[0]["event"] == "reserve" and led_rows[0]["usd"] == 4.0
            and led_rows[1]["event"] == "settle" and abs(led_rows[1]["usd"] - 1.0) < 1e-4
            and abs(committed_after - 1.0) < 1e-4
            and r_over.returncode == 3 and not over_out.get("ok") and "cap does not cover" in str(over_out.get("error")),
            f"End-to-end Slurm launch executes staged trainer, mirrors artifacts, settles $1.00 (900s @ $4/h) in shared git-common-dir ledger, and enforces cap (committed={committed_after})",
            "t9.slurm.e2e_paid_settlement",
        )

        # 1f. End-to-end academic/free Slurm launch (no cap_usd, no --hours -> $0.00)
        cfg_free = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg_free["remote"]["cap_usd"] = None
        cfg_p.write_text(json.dumps(cfg_free, indent=2) + "\n", encoding="utf-8")
        r_free = kitlib.sh(
            [PY, str(proj / ".claude/skills/nn-training/scripts/nnremote.py"),
             "launch", "--name", "slurm-free", "--on", "free_hpc", "--retries", "0",
             "--", "{python}", "train_slurm.py", "3", "0.02"],
            cwd=proj,
            env=env,
            timeout=60,
        )
        out_f = kitlib.jout(r_free)
        d_free = proj / "runs" / str(out_f.get("run_id"))
        free_done = bool(out_f.get("run_id")) and kitlib.wait_for(lambda: (d_free / "exit.json").is_file(), timeout=90, every=0.2)
        ex_free = json.loads((d_free / "exit.json").read_text(encoding="utf-8")) if free_done else {}
        s.check(
            r_free.returncode == 0 and out_f.get("reserved_usd") == 0.0
            and free_done and ex_free.get("returncode") == 0 and (ex_free.get("remote") or {}).get("usd") == 0.0,
            f"Academic/owned Slurm target (usd_per_gpu_hour omitted) runs without cap_usd or --hours at $0.00 (rc={r_free.returncode}, done={free_done}, ex_rc={ex_free.get('returncode')})",
            "t9.slurm.free_academic",
        )

        # 1g. Failure on bad exit codes (sbatch fail, mid-chain sbatch fail with rollback, bad output, squeue fail, sacct fail, scancel fail)
        d_fail = proj / "runs" / "slurm-fail-01"
        d_fail.mkdir(parents=True)
        man_fail = {
            "run_id": "slurm-fail-01",
            "name": "fail-check",
            "cmd": [PY, "train_slurm.py", "2"],
            "remote": {"target": "free_hpc", "type": "slurm", "hours": 0.5, "usd_per_hour": 0.0, "reserved_usd": 0.0},
        }
        drv_fail = nnremote.Slurm(st, d_fail, man_fail)

        def _raises_transport(fn) -> bool:
            try:
                fn()
                return False
            except nnremote.Transport:
                return True

        _set_mock_cfg(mock, execute_script=False, sbatch_fail=True, sbatch_fail_after=None, sbatch_bad_output=False)
        bad_sbatch = _raises_transport(lambda: drv_fail.start(arc_det, {}, nnremote.run_args(man_fail), env))

        _set_mock_cfg(mock, sbatch_fail=False, sbatch_bad_output=True)
        bad_output = _raises_transport(lambda: drv_fail.start(arc_det, {}, nnremote.run_args(man_fail), env))

        # Mid-chain sbatch failure on segment 2 must cancel segment 1 and raise Transport
        cur_sb = len(_read_jsonl(mock["state"] / "sbatch_log.jsonl"))
        cur_sc = len(_read_jsonl(mock["state"] / "scancel_log.jsonl"))
        _set_mock_cfg(mock, sbatch_bad_output=False, sbatch_fail_after=cur_sb + 1)
        man_midfail = dict(man_fail, run_id="slurm-midfail", remote=dict(man_fail["remote"], target="chained_hpc"))
        drv_midfail = nnremote.Slurm(st, d_fail, man_midfail)
        bad_midchain = _raises_transport(lambda: drv_midfail.start(arc_det, {}, nnremote.run_args(man_midfail), env))
        rollback_cancelled = len(_read_jsonl(mock["state"] / "scancel_log.jsonl")) > cur_sc

        # Valid handle for squeue / sacct / scancel failure probes
        _set_mock_cfg(mock, sbatch_fail=False, sbatch_fail_after=None, initial_state="RUNNING")
        h_err = drv_fail.start(arc_det, {}, nnremote.run_args(man_fail), env)
        man_fail["remote"]["handle"] = h_err

        _set_mock_cfg(mock, squeue_fail=True)
        bad_squeue = _raises_transport(lambda: drv_fail.pull())

        # Transition job out of queue and fail sacct
        jp_err = mock["state"] / "jobs" / f"{h_err['job_id']}.json"
        jrec_err = json.loads(jp_err.read_text(encoding="utf-8"))
        jrec_err["state"] = "COMPLETED"
        jp_err.write_text(json.dumps(jrec_err), encoding="utf-8")
        _set_mock_cfg(mock, squeue_fail=False, squeue_invalid_when_done=False, sacct_fail=True)
        bad_sacct = _raises_transport(lambda: drv_fail.pull())

        _set_mock_cfg(mock, sacct_fail=False, scancel_fail=True)
        bad_scancel_stop = _raises_transport(lambda: drv_fail.stop(grace=5))
        bad_scancel_kill = _raises_transport(lambda: drv_fail.kill())
        _set_mock_cfg(mock, scancel_fail=False)
        drv_fail.teardown({})
        drv_midfail.teardown({})

        s.check(
            bad_sbatch and bad_output and bad_midchain and rollback_cancelled
            and bad_squeue and bad_sacct and bad_scancel_stop and bad_scancel_kill,
            "Slurm driver fails closed (raises Transport) on bad exit codes from sbatch/squeue/sacct/scancel and cancels partial chains on mid-chain failure",
            "t9.slurm.bad_exit_codes",
        )

        # 1h. SSH-prefixed submission mode using tests/fake_ssh.py
        _set_mock_cfg(mock, execute_script=False, initial_state="RUNNING", sbatch_fail=False, squeue_fail=False,
                      sacct_fail=False, scancel_fail=False)
        d_ssh = proj / "runs" / "slurm-ssh-01"
        d_ssh.mkdir(parents=True)
        man_ssh = {
            "run_id": "slurm-ssh-01",
            "name": "ssh-slurm",
            "cmd": [PY, "train_slurm.py", "2"],
            "remote": {"target": "ssh_hpc", "type": "slurm", "hours": 0.5, "usd_per_hour": 0.0, "reserved_usd": 0.0},
        }
        drv_ssh = nnremote.Slurm(st, d_ssh, man_ssh)
        h_ssh = drv_ssh.start(arc_det, {}, nnremote.run_args(man_ssh), env)
        man_ssh["remote"]["handle"] = h_ssh
        st_ssh = drv_ssh.pull()
        drv_ssh.kill()
        drv_ssh.teardown(st_ssh)
        s.check(
            bool(h_ssh.get("job_id")) and st_ssh.get("alive") is True and not Path(drv_ssh.work).exists(),
            f"Slurm SSH-prefixed mode stages, submits ({h_ssh.get('job_id')}), polls, cancels, and tears down cleanly",
            "t9.slurm.ssh_prefix",
        )

        # 1i. Audit regressions (#7): missing sacct (local FileNotFoundError & SSH exit 127) + SSH chained exit suppression
        _set_mock_cfg(mock, execute_script=False, initial_state=None, sbatch_fail=False, squeue_fail=False,
                      sacct_fail=False, sacct_missing_127=False, scancel_fail=False)
        st_nosacct = json.loads(json.dumps(st))
        st_nosacct["targets"]["no_sacct_local"] = dict(
            st["targets"]["free_hpc"], sacct_exe="nn_nonexistent_sacct_binary_xyz"
        )
        st_nosacct["targets"]["ssh_chain"] = dict(
            st["targets"]["ssh_hpc"], chain_segments=2, work=str(work_root / "ssh_chain")
        )
        d_ns = proj / "runs" / "slurm-nosacct-01"
        d_ns.mkdir(parents=True)
        man_ns = {
            "run_id": "slurm-nosacct-01",
            "name": "no-sacct",
            "cmd": [PY, "train_slurm.py", "2"],
            "remote": {"target": "no_sacct_local", "type": "slurm", "hours": 0.5, "usd_per_hour": 0.0, "reserved_usd": 0.0},
        }
        drv_ns = nnremote.Slurm(st_nosacct, d_ns, man_ns)
        h_ns = drv_ns.start(arc_det, {}, nnremote.run_args(man_ns), env)
        man_ns["remote"]["handle"] = h_ns
        jp_ns = mock["state"] / "jobs" / f"{h_ns['job_id']}.json"
        rec_ns = json.loads(jp_ns.read_text(encoding="utf-8"))
        rec_ns["state"] = "COMPLETED"
        jp_ns.write_text(json.dumps(rec_ns), encoding="utf-8")
        st_ns_done = drv_ns.pull(last=True)
        drv_ns.teardown(st_ns_done)

        # SSH chained jobs + SSH missing sacct (exit 127)
        d_sc = proj / "runs" / "slurm-sshchain-01"
        d_sc.mkdir(parents=True)
        man_sc = {
            "run_id": "slurm-sshchain-01",
            "name": "ssh-chain",
            "cmd": [PY, "train_slurm.py", "2"],
            "remote": {"target": "ssh_chain", "type": "slurm", "hours": 2.0, "usd_per_hour": 0.0, "reserved_usd": 0.0},
        }
        drv_sc = nnremote.Slurm(st_nosacct, d_sc, man_sc)
        h_sc = drv_sc.start(arc_det, {}, nnremote.run_args(man_sc), env)
        man_sc["remote"]["handle"] = h_sc
        sj1, sj2 = h_sc["job_ids"]
        # Seg1 hits deadline while Seg2 is still PENDING; remote runs/<id>/exit.json is non-clean
        sj1_p = mock["state"] / "jobs" / f"{sj1}.json"
        sj1_rec = json.loads(sj1_p.read_text(encoding="utf-8"))
        sj1_rec["state"] = "TIMEOUT"
        sj1_p.write_text(json.dumps(sj1_rec), encoding="utf-8")
        sc_rdir = Path(drv_sc.work) / "runs" / "slurm-sshchain-01"
        sc_rdir.mkdir(parents=True, exist_ok=True)
        (sc_rdir / "exit.json").write_text(json.dumps({"returncode": 1, "stopped_for": "deadline"}), encoding="utf-8")
        st_sc_mid = drv_sc.pull()
        ssh_mid_suppressed = not (d_sc / "remote-exit.json").exists()
        # Now Seg2 completes AND sacct returns exit 127 ("command not found")
        sj2_p = mock["state"] / "jobs" / f"{sj2}.json"
        sj2_rec = json.loads(sj2_p.read_text(encoding="utf-8"))
        sj2_rec["state"] = "COMPLETED"
        sj2_p.write_text(json.dumps(sj2_rec), encoding="utf-8")
        (sc_rdir / "exit.json").write_text(json.dumps({"returncode": 0, "stopped_for": None}), encoding="utf-8")
        _set_mock_cfg(mock, sacct_missing_127=True)
        st_sc_end = drv_sc.pull(last=True)
        _set_mock_cfg(mock, sacct_missing_127=False)
        ssh_end_mirrored = (d_sc / "remote-exit.json").is_file()
        drv_sc.teardown(st_sc_end)
        s.check(
            st_ns_done["alive"] is False and st_ns_done["slurm_elapsed_s"] is None
            and st_sc_mid["alive"] is True and ssh_mid_suppressed
            and st_sc_end["alive"] is False and ssh_end_mirrored,
            "Slurm handles missing sacct (local FileNotFoundError & SSH exit 127) cleanly and suppresses intermediate deadline exit.json in SSH chained mode",
            "t9.slurm.audit_sacct_ssh_chain",
        )

        # 1j. Audit regressions (#12): unsure preserved on TimeoutExpired, #SBATCH path quoting with spaces, newline rejection
        d_to = proj / "runs" / "slurm-timeout-01"
        d_to.mkdir(parents=True)
        man_to = {
            "run_id": "slurm-timeout-01",
            "name": "timeout-unsure",
            "created_ts": 1.0,
            "cmd": [PY, "train_slurm.py", "2"],
            "remote": {"target": "paid_hpc", "type": "slurm", "hours": 1.0, "usd_per_hour": 4.0, "reserved_usd": 4.0},
        }
        drv_to = nnremote.Slurm(st, d_to, man_to)

        def _timeout_submit(_cmd, _env):
            raise subprocess.TimeoutExpired("sbatch", 180)

        drv_to._submit_one = _timeout_submit
        timed_out_raised = False
        try:
            drv_to.start(arc_det, {}, nnremote.run_args(man_to), env)
        except subprocess.TimeoutExpired:
            timed_out_raised = True
        unsure_kept = drv_to.unsure is True
        drv_to.teardown({})

        # Path with spaces properly quoted in #SBATCH --output / --error
        space_work = tmp / "slurm work dir"
        space_work.mkdir(exist_ok=True)
        st_sp = json.loads(json.dumps(st))
        st_sp["targets"]["space_hpc"] = dict(st["targets"]["free_hpc"], work=str(space_work), account="lab 42")
        drv_sp = nnremote.Slurm(st_sp, d_to, {
            "run_id": "slurm-space-01", "name": "sp", "cmd": [PY, "train_slurm.py"],
            "remote": {"target": "space_hpc", "type": "slurm", "hours": 0.5},
        })
        sp_script, _ = drv_sp.render_sbatch_script(nnremote.run_args(man_to))
        quoted_out = '#SBATCH --output="' in sp_script and '/slurm work dir/slurm-space-01/.slurm/slurm-%j.out"' in sp_script
        quoted_err = '#SBATCH --error="' in sp_script and '/slurm work dir/slurm-space-01/.slurm/slurm-%j.err"' in sp_script
        quoted_acct = '#SBATCH --account="lab 42"' in sp_script

        # Embedded newlines in Slurm fields refused
        nl_rejected = []
        for fld in ("partition", "account", "qos", "gres", "mem", "work", "job_name"):
            st_nl = json.loads(json.dumps(st))
            st_nl["targets"]["nl_hpc"] = dict(st["targets"]["free_hpc"], **{fld: "ok\n#SBATCH --nodelist=evil"})
            try:
                nnremote.Slurm(st_nl, d_to, {
                    "run_id": "slurm-nl", "name": "nl", "cmd": [PY, "train_slurm.py"],
                    "remote": {"target": "nl_hpc", "type": "slurm"},
                })
                nl_rejected.append(False)
            except nnremote.Refuse:
                nl_rejected.append(True)
        s.check(
            timed_out_raised and unsure_kept and quoted_out and quoted_err and quoted_acct
            and all(nl_rejected) and len(nl_rejected) == 7,
            "Slurm keeps unsure=True on sbatch TimeoutExpired, quotes #SBATCH output/error/options with spaces, and rejects embedded newlines in all target fields",
            "t9.slurm.audit_unsure_quoting_newlines",
        )


def test_harbor_pack_and_sandboxes(s: kitlib.Suite) -> None:
    print("== 2. Harbor Interop Pack & Cloud Sandboxes ==")
    # 2a. Verify pack files exist and parse cleanly
    task_json_pack = json.loads((HARBOR_DIR / "nn-training.task.json").read_text(encoding="utf-8"))
    pyproject_pack = harbor_adapter.parse_toml((HARBOR_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    readme_pack = (HARBOR_DIR / "README.md").read_text(encoding="utf-8")
    s.check(
        task_json_pack.get("schema") == "expctl.task/v2"
        and pyproject_pack.get("project", {}).get("name") == "nnharness-recipe-harbor"
        and "harbor_adapter.py" in readme_pack and "cloud_sandboxes.py" in readme_pack,
        "recipes/harbor pack ships valid nn-training.task.json, pyproject.toml, and README.md",
        "t9.harbor.pack_files",
    )

    with tempfile.TemporaryDirectory(prefix="nn-t9-harbor-") as td:
        tmp = Path(td)

        # 2b. Full Harbor v1 (task.toml) round-trip: import -> validate -> evaluate -> export -> validate
        src_harbor = tmp / "src_harbor_task"
        (src_harbor / "environment").mkdir(parents=True)
        (src_harbor / "tests").mkdir(parents=True)
        sample_toml = (
            'version = "1.0"\n\n'
            "[metadata]\n"
            'name = "matrix-opt-bench"\n'
            'author_name = "bench-author"\n'
            'difficulty = "hard"\n'
            'category = "systems-ml"\n'
            'tags = ["harbor", "cuda", "optimization"]\n\n'
            "[verifier]\n"
            "timeout_sec = 180.0\n\n"
            "[agent]\n"
            "timeout_sec = 900.0\n\n"
            "[environment]\n"
            "build_timeout_sec = 300.0\n"
            "cpus = 4\n"
            "memory_mb = 8192\n"
            "storage_mb = 20480\n"
            "gpus = 1\n"
            "allow_internet = false\n"
        )
        (src_harbor / "task.toml").write_text(sample_toml, encoding="utf-8")
        (src_harbor / "instruction.md").write_text(
            "# Optimize MatMul Kernel\n\nImplement a faster tiled matmul in `solution/matmul.py`.\n",
            encoding="utf-8",
        )
        (src_harbor / "environment" / "Dockerfile").write_text(
            "FROM python:3.11-slim\nWORKDIR /app\nCOPY . /app\n",
            encoding="utf-8",
        )
        (src_harbor / "tests" / "test.sh").write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            'LOGS="${VERIFIER_LOGS_DIR:-/logs/verifier}"\n'
            'mkdir -p "$LOGS"\n'
            'if [ -f "solution/pass.flag" ]; then echo "1.0" > "$LOGS/reward.txt"; exit 0; else echo "0.0" > "$LOGS/reward.txt"; exit 1; fi\n',
            encoding="utf-8",
        )

        # Verify pure-stdlib 3.8 fallback TOML parser directly matches parse_toml
        parsed_fallback = harbor_adapter._parse_toml_simple(sample_toml)
        parsed_std = harbor_adapter.parse_toml(sample_toml)
        s.check(
            parsed_fallback == parsed_std
            and parsed_fallback["metadata"]["tags"] == ["harbor", "cuda", "optimization"]
            and parsed_fallback["environment"]["allow_internet"] is False,
            "Pure-stdlib Python 3.8 TOML parser matches stdlib tomllib identically",
            "t9.harbor.toml_fallback",
        )

        imported_dir = tmp / "nn_imported"
        r_imp = kitlib.sh(
            [PY, str(HARBOR_DIR / "harbor_adapter.py"), "import", "--src", str(src_harbor), "--out", str(imported_dir), "--json"],
            cwd=KIT,
        )
        imp_res = kitlib.jout(r_imp)
        imp_task = json.loads((imported_dir / "nn-training.task.json").read_text(encoding="utf-8"))
        kickoff_txt = (imported_dir / "KICKOFF_TASK.md").read_text(encoding="utf-8")
        s.check(
            r_imp.returncode == 0 and imp_res.get("ok") is True
            and imp_task["name"] == "matrix-opt-bench"
            and imp_task["metric"]["name"] == "reward" and imp_task["metric"]["direction"] == "maximize"
            and imp_task["resource_limits"]["cpus"] == 4 and imp_task["resource_limits"]["gpus"] == 1
            and "evaluate_harbor.py" in imp_task["frozen_paths"]
            and "tests/**" in imp_task["sealed_paths"]
            and (imported_dir / "evaluate_harbor.py").is_file()
            and "Optimize MatMul Kernel" in kickoff_txt,
            "harbor_adapter import converts Harbor task.toml into nn-training.task.json, evaluate_harbor.py & KICKOFF_TASK.md",
            "t9.harbor.import_toml",
        )

        # Execute generated evaluate_harbor.py locally (via .py test script so it is 100% OS-independent, plus test.sh if bash exists)
        py_verifier = imported_dir / "tests" / "check_solution.py"
        py_verifier.write_text(
            "import os, sys\nfrom pathlib import Path\n"
            "logs = Path(os.environ['VERIFIER_LOGS_DIR'])\n"
            "ok = Path('solution/pass.flag').is_file()\n"
            "(logs / 'reward.txt').write_text('1.0\\n' if ok else '0.0\\n', encoding='utf-8')\n"
            "sys.exit(0 if ok else 1)\n",
            encoding="utf-8",
        )
        ev_fail = kitlib.sh(
            [PY, str(imported_dir / "evaluate_harbor.py"), "--run-dir", str(imported_dir),
             "--test-script", str(py_verifier)],
            cwd=imported_dir,
        )
        val_fail, parsed_fail = _parse_evaluator_output(ev_fail.stdout, "reward")
        (imported_dir / "solution").mkdir(parents=True, exist_ok=True)
        (imported_dir / "solution" / "pass.flag").write_text("ok\n", encoding="utf-8")
        ev_pass = kitlib.sh(
            [PY, str(imported_dir / "evaluate_harbor.py"), "--run-dir", str(imported_dir),
             "--test-script", str(py_verifier)],
            cwd=imported_dir,
        )
        val_pass, parsed_pass = _parse_evaluator_output(ev_pass.stdout, "reward")
        s.check(
            ev_fail.returncode == 0 and val_fail == 0.0 and parsed_fail.get("passed") is False
            and ev_pass.returncode == 0 and val_pass == 1.0 and parsed_pass.get("passed") is True,
            f"Generated evaluate_harbor.py scores fail={val_fail} and pass={val_pass} cleanly for nnharness.score parser",
            "t9.harbor.evaluate_wrapper",
        )

        # Export back to standard Harbor v1 layout and validate round-trip
        exported_dir = tmp / "harbor_exported"
        r_exp = kitlib.sh(
            [PY, str(HARBOR_DIR / "harbor_adapter.py"), "export", "--src", str(imported_dir), "--out", str(exported_dir), "--json"],
            cwd=KIT,
        )
        exp_res = kitlib.jout(r_exp)
        r_val = kitlib.sh(
            [PY, str(HARBOR_DIR / "harbor_adapter.py"), "validate", "--src", str(exported_dir), "--json"],
            cwd=KIT,
        )
        val_res = kitlib.jout(r_val)
        exp_toml = harbor_adapter._parse_toml_simple((exported_dir / "task.toml").read_text(encoding="utf-8"))
        test_sh_bytes = (exported_dir / "tests" / "test.sh").read_bytes()
        s.check(
            r_exp.returncode == 0 and exp_res.get("ok") is True
            and r_val.returncode == 0 and val_res.get("ok") is True and not val_res.get("warnings")
            and exp_toml["metadata"]["name"] == "matrix-opt-bench"
            and exp_toml["environment"]["cpus"] == 4 and exp_toml["environment"]["gpus"] == 1
            and (exported_dir / "environment" / "Dockerfile").is_file()
            and b"\r\n" not in test_sh_bytes
            and "Optimize MatMul Kernel" in (exported_dir / "instruction.md").read_text(encoding="utf-8"),
            "Harbor round-trip import -> export -> validate preserves metadata, resources, instruction, Dockerfile, and LF test.sh",
            "t9.harbor.roundtrip",
        )

        # 2c. Terminal-Bench task.yaml import
        tb_dir = tmp / "tb_task"
        (tb_dir / "tests").mkdir(parents=True)
        (tb_dir / "task.yaml").write_text(
            "instruction: |-\n"
            "  Fix the broken tokenizer bug.\n"
            "  Ensure all unit tests pass.\n"
            "author_name: tb-user\n"
            "difficulty: easy\n"
            "category: debugging\n"
            "tags:\n"
            "  - python\n"
            "  - bugfix\n"
            "max_agent_timeout_sec: 420\n"
            "max_test_timeout_sec: 90\n",
            encoding="utf-8",
        )
        (tb_dir / "Dockerfile").write_text("FROM python:3.11-slim\nWORKDIR /app\n", encoding="utf-8")
        (tb_dir / "tests" / "test.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        tb_out = tmp / "tb_imported"
        tb_res = harbor_adapter.import_harbor_task(tb_dir, tb_out)
        tb_task = json.loads((tb_out / "nn-training.task.json").read_text(encoding="utf-8"))
        s.check(
            tb_res["ok"] is True and tb_res["source_format"] == "terminal_bench_yaml"
            and tb_task["upstream"]["tags"] == ["python", "bugfix"]
            and tb_task["resource_limits"]["max_wall_s"] == 420
            and tb_task["resource_limits"]["verifier_timeout_s"] == 90
            and "Fix the broken tokenizer bug." in (tb_out / "KICKOFF_TASK.md").read_text(encoding="utf-8"),
            "harbor_adapter imports Terminal-Bench task.yaml + Dockerfile + tests/test.sh cleanly",
            "t9.harbor.import_yaml",
        )

        # 2d. Export a native nn-training-harness recipe (without prior Harbor files) -> Harbor v1
        native_harbor = tmp / "native_exported"
        nat_res = harbor_adapter.export_to_harbor(KIT / "recipes" / "autoresearch", native_harbor, task_name="ar-harbor")
        nat_val = harbor_adapter.validate_harbor_dir(native_harbor)
        s.check(
            nat_res["ok"] is True and nat_val["ok"] is True
            and (native_harbor / "tests" / "test.sh").is_file()
            and "independent_eval.py" in (native_harbor / "tests" / "test.sh").read_text(encoding="utf-8"),
            "export_to_harbor converts native recipes/autoresearch into a valid Harbor task with generated test.sh",
            "t9.harbor.export_native",
        )

        # 2e. cloud_sandboxes.py: Docker command-builder, security validation, Modal & Daytona blueprints
        work_mnt = tmp / "mnt_app"
        work_mnt.mkdir()
        spec_docker = cloud_sandboxes.SandboxSpec(
            backend="docker",
            image="python:3.11-slim",
            command=["python3", "-c", "print('harbor-ok')"],
            mounts=[cloud_sandboxes.SandboxMount(str(work_mnt), "/app", read_only=True)],
            env={"EXP_SEED": "42"},
            cpus=2.0,
            memory_mb=2048,
            gpus="1",
            network_enabled=False,
            read_only_root=True,
            labels={"nn.task": "demo"},
        )
        dcmd = cloud_sandboxes.build_docker_command(spec_docker)
        bad_spec = cloud_sandboxes.SandboxSpec(
            backend="docker",
            image="python:3.11-slim",
            command=["echo", "hi"],
            mounts=[cloud_sandboxes.SandboxMount("/", "/host", read_only=True)],
        )
        bad_errs = cloud_sandboxes.validate_spec(bad_spec)
        modal_bp = cloud_sandboxes.generate_sandbox_blueprint(
            cloud_sandboxes.SandboxSpec(backend="modal", image="python:3.11-slim", command=["python3", "train.py"], gpus="T4")
        )
        daytona_bp = cloud_sandboxes.generate_sandbox_blueprint(
            cloud_sandboxes.SandboxSpec(
                backend="daytona",
                image="python:3.11-slim",
                command=["python3", "-c", "print('hello world')"],
                gpus="1",
            )
        )
        docker_bp = cloud_sandboxes.generate_sandbox_blueprint(spec_docker)
        daytona_cmd_shell = daytona_bp["config"].get("command_shell", "")
        s.check(
            "--network=none" in dcmd and "--cap-drop=ALL" in dcmd and "--security-opt=no-new-privileges" in dcmd
            and docker_bp["config"].get("cap_drop") == ["ALL"]
            and docker_bp["config"].get("security_opt") == ["no-new-privileges"]
            and "--cpus=2" in dcmd and "--memory=2048m" in dcmd
            and "--gpus" in dcmd and "--read-only" in dcmd and "-e" in dcmd and "EXP_SEED=42" in dcmd
            and len(bad_errs) >= 1
            and modal_bp["ok"] is True and modal_bp["config"]["block_network"] is True and "modal.Sandbox.create" in modal_bp["python_script"]
            and daytona_bp["ok"] is True and daytona_bp["config"]["network_block_all"] is True
            and "CreateSandboxFromImageParams" in daytona_bp["python_script"]
            and shlex.split(daytona_cmd_shell) == ["python3", "-c", "print('hello world')"]
            and repr(daytona_cmd_shell) in daytona_bp["python_script"],
            "cloud_sandboxes builds hardened air-gapped Docker command (--cap-drop=ALL, no-new-privileges), rejects root mounts, and emits shell-quoted Daytona & Modal blueprints",
            "t9.harbor.sandboxes_blueprints",
        )

        # 2f. Mock Docker subprocess test + live Docker container check when Docker daemon is available
        mock_docker = tmp / "mock_docker.py"
        mock_docker.write_text(
            "import json, sys\n"
            "a = sys.argv[1:]\n"
            "if a[:1] == ['info']:\n    print('29.7.2-mock')\n    sys.exit(0)\n"
            "print(json.dumps({'docker_argv': a}))\n",
            encoding="utf-8",
        )
        mock_avail, mock_ver = cloud_sandboxes.docker_available(docker_exe=str(mock_docker))
        mock_run = cloud_sandboxes.run_docker_sandbox(spec_docker, docker_exe=str(mock_docker))
        mock_payload = json.loads(mock_run["stdout"]) if mock_run.get("ok") else {}
        s.check(
            mock_avail is True and mock_ver == "29.7.2-mock"
            and mock_run["ok"] is True and "--network=none" in (mock_payload.get("docker_argv") or []),
            "cloud_sandboxes.run_docker_sandbox executes Docker subprocess and captures stdout/returncode cleanly",
            "t9.harbor.docker_mock_run",
        )

        live_ok, live_info = cloud_sandboxes.docker_available()
        if live_ok:
            # Find any locally cached image (e.g. python:3.11-slim / alpine / busybox) so no network pull is needed
            img_r = subprocess.run(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"],
                                   capture_output=True, text=True, timeout=10)
            local_imgs = [ln.strip() for ln in (img_r.stdout or "").splitlines() if ln.strip() and "<none>" not in ln]
            chosen = next((i for i in local_imgs if any(k in i for k in ("python", "alpine", "ubuntu", "busybox"))), None)
            if chosen:
                live_cmd = ["sh", "-c", "echo live-docker-ok"]
                live_spec = cloud_sandboxes.SandboxSpec(
                    backend="docker", image=chosen, command=live_cmd, network_enabled=False, timeout_s=30.0
                )
                live_res = cloud_sandboxes.run_docker_sandbox(live_spec)
                s.check(
                    live_res["ok"] is True and "live-docker-ok" in live_res.get("stdout", ""),
                    f"Live air-gapped Docker container executed cleanly on local image {chosen} (Docker {live_info})",
                    "t9.harbor.docker_live",
                )
            else:
                s.check(True, f"Docker daemon reachable ({live_info}); no local shell image cached — skipped live container pull",
                        "t9.harbor.docker_live")
        else:
            s.check(
                isinstance(live_info, str) and len(live_info) > 0,
                f"Docker daemon offline ({live_info}); docker_available() reported clean diagnostic without crashing",
                "t9.harbor.docker_live",
            )


def test_sync_trackio_sqlite(s: kitlib.Suite) -> None:
    print("== 3. tools/sync_trackio.py SQLite Warehouse & Optional Trackio Mirror ==")
    with tempfile.TemporaryDirectory(prefix="nn-t9-sql-") as td:
        root = Path(td)
        (root / ".claude").mkdir(parents=True)
        (root / ".claude" / "nn-training.json").write_text(json.dumps({"runs_dir": "runs"}), encoding="utf-8")

        # Run 1: completed + independently scored + multi-line same-step metrics + NaN edge case
        r1 = root / "runs" / "20261204-base-a1b2"
        r1.mkdir(parents=True)
        (r1 / "manifest.json").write_text(json.dumps({
            "run_id": "20261204-base-a1b2",
            "name": "base",
            "seed": 42,
            "created_at": "2026-12-04T10:00:00Z",
            "created_ts": 1796378400.0,
            "frozen_hash": "fh_1111",
            "launched_by": "expctl",
            "tags": {"variant": "baseline"},
            "snapshot": {"source_hash": "sh_aaaa", "git": {"commit": "deadbeef"}},
        }), encoding="utf-8")
        (r1 / "metrics.jsonl").write_text(
            '{"t": 1796378401.0, "step": 0, "epoch": 0, "train/loss": 2.40, "lr": 0.01}\n'
            '{"t": 1796378402.0, "step": 5, "epoch": 0, "train/loss": 1.50, "lr": 0.01}\n'
            '{"t": 1796378402.5, "step": 5, "epoch": 0, "val/bpb": 1.32}\n'
            '{"t": 1796378403.0, "step": 10, "epoch": 1, "train/loss": "nan", "val/bpb": 1.21}\n'
            'CORRUPTED_PARTIAL_LINE\n',
            encoding="utf-8",
        )
        (r1 / "result.json").write_text(json.dumps({
            "state": "completed",
            "duration_s": 12.5,
            "ended_at": "2026-12-04T10:00:12Z",
            "ended_ts": 1796378412.5,
            "best": {"metric": "val/bpb", "direction": "minimize", "value": 1.21, "step": 10},
        }), encoding="utf-8")
        (r1 / "score.json").write_text(json.dumps({
            "schema": "nnharness.score/v1",
            "ok": True,
            "status": "ok",
            "run_id": "20261204-base-a1b2",
            "metric": "val/bpb",
            "direction": "minimize",
            "value": 1.215,
            "trainer_reported_value": 1.21,
            "discrepancy": 0.005,
            "checkpoint_sha256": "ckpt_sha_001",
            "constraints_ok": True,
        }), encoding="utf-8")

        # Run 2: completed but not yet scored
        r2 = root / "runs" / "20261204-cand-c3d4"
        r2.mkdir(parents=True)
        (r2 / "manifest.json").write_text(json.dumps({
            "run_id": "20261204-cand-c3d4",
            "name": "cand",
            "seed": 43,
            "created_ts": 1796378500.0,
            "remote": {"target": "hpc-gpu"},
        }), encoding="utf-8")
        (r2 / "metrics.jsonl").write_text(
            '{"t": 1796378501.0, "step": 0, "train/loss": 2.20}\n'
            '{"t": 1796378502.0, "step": 5, "train/loss": 1.25, "val/bpb": 1.18}\n',
            encoding="utf-8",
        )
        (r2 / "result.json").write_text(json.dumps({
            "state": "completed",
            "duration_s": 9.0,
            "best": {"metric": "val/bpb", "direction": "minimize", "value": 1.18, "step": 5},
        }), encoding="utf-8")

        db_p = root / "runs" / "metrics.sqlite"
        proc1 = kitlib.sh(
            [PY, str(TOOLS_DIR / "sync_trackio.py"), "--root", str(root), "--db", "runs/metrics.sqlite", "--json"],
            cwd=KIT,
        )
        res1 = kitlib.jout(proc1)

        # Direct SQL verification
        conn = sqlite3.connect(str(db_p))
        conn.row_factory = sqlite3.Row
        try:
            row1 = dict(conn.execute("SELECT * FROM runs WHERE run_id = ?", ("20261204-base-a1b2",)).fetchone())
            step5 = dict(conn.execute(
                "SELECT * FROM metric_steps WHERE run_id = ? AND step = 5", ("20261204-base-a1b2",)
            ).fetchone())
            nan_row = dict(conn.execute(
                "SELECT * FROM metrics WHERE run_id = ? AND step = 10 AND metric_key = 'train/loss'",
                ("20261204-base-a1b2",),
            ).fetchone())
            counts1 = (
                conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM metric_steps").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM metrics").fetchone()[0],
            )
        finally:
            conn.close()

        step5_payload = json.loads(step5["metrics_json"])
        s.check(
            proc1.returncode == 0 and res1["ok"] is True and res1["runs_synced"] == 2 and res1["skipped_lines"] == 1
            and row1["verified_score"] == 1.215 and row1["independently_scored"] == 1
            and row1["checkpoint_sha256"] == "ckpt_sha_001" and row1["discrepancy"] == 0.005
            and row1["seed"] == 42 and row1["git_commit"] == "deadbeef"
            and step5_payload.get("train/loss") == 1.5 and step5_payload.get("val/bpb") == 1.32
            and nan_row["value"] is None and nan_row["raw_value"] == "nan",
            f"sync_trackio.py ingests manifests, merged same-step metrics, NaNs, result.json & score.json into SQLite (counts={counts1})",
            "t9.sql.ingest",
        )

        # Idempotency check: re-run unchanged -> identical row counts
        proc2 = kitlib.sh(
            [PY, str(TOOLS_DIR / "sync_trackio.py"), "--root", str(root), "--db", str(db_p), "--json"],
            cwd=KIT,
        )
        res2 = kitlib.jout(proc2)
        counts2 = (res2["totals"]["runs"], res2["totals"]["metric_steps"], res2["totals"]["metrics"])

        # Incremental update: append step 10 + add score.json to Run 2 -> upserts cleanly in place
        with open(r2 / "metrics.jsonl", "a", encoding="utf-8") as f:
            f.write('{"t": 1796378505.0, "step": 10, "val/bpb": 1.12}\n')
        (r2 / "score.json").write_text(json.dumps({
            "status": "ok", "metric": "val/bpb", "direction": "minimize", "value": 1.12, "constraints_ok": True,
        }), encoding="utf-8")
        res3 = sync_trackio.sync_project(root, db_p)
        lb = sync_trackio.query_leaderboard(db_p)
        r2_lb = next(r for r in lb if r["run_id"] == "20261204-cand-c3d4")
        s.check(
            proc2.returncode == 0 and counts1 == counts2
            and res3["totals"]["runs"] == 2
            and res3["totals"]["metric_steps"] == counts1[1] + 1
            and r2_lb["verified_score"] == 1.12 and r2_lb["independently_scored"] == 1,
            f"sync_trackio.py is strictly idempotent ({counts1} == {counts2}) and upserts incremental steps/scores cleanly",
            "t9.sql.idempotent",
        )

        # Optional --push-trackio: missing package fails gracefully; fake trackio module succeeds via dynamic import
        proc_missing = kitlib.sh(
            [PY, str(TOOLS_DIR / "sync_trackio.py"), "--root", str(root), "--db", str(db_p),
             "--push-trackio", "--project", "demo-proj", "--json"],
            cwd=KIT,
        )
        miss_out = kitlib.jout(proc_missing)
        # Inject a temporary fake `trackio` module via PYTHONPATH to verify lazy dynamic import and logging calls
        fake_pkg = root / "fake_site"
        fake_pkg.mkdir()
        trackio_log = root / "trackio_calls.jsonl"
        (fake_pkg / "trackio.py").write_text(
            "import json, os\n"
            "LOG = os.environ['FAKE_TRACKIO_LOG']\n"
            "def _rec(ev, **kw):\n"
            "    with open(LOG, 'a', encoding='utf-8') as f: f.write(json.dumps({'ev': ev, **kw}) + '\\n')\n"
            "def init(project, name=None, config=None): _rec('init', project=project, name=name, config=config)\n"
            "def log(data): _rec('log', data=data)\n"
            "def finish(): _rec('finish')\n",
            encoding="utf-8",
        )
        proc_push = kitlib.sh(
            [PY, str(TOOLS_DIR / "sync_trackio.py"), "--root", str(root), "--db", str(db_p),
             "--push-trackio", "--project", "nn-demo", "--json"],
            cwd=KIT,
            env={"PYTHONPATH": str(fake_pkg), "FAKE_TRACKIO_LOG": str(trackio_log)},
        )
        push_out = kitlib.jout(proc_push)
        calls = _read_jsonl(trackio_log)
        init_calls = [c for c in calls if c["ev"] == "init"]
        finish_calls = [c for c in calls if c["ev"] == "finish"]
        log_calls = [c for c in calls if c["ev"] == "log"]
        s.check(
            "trackio" not in sys.modules
            and (proc_missing.returncode == 1 and "trackio" in str((miss_out.get("trackio") or {}).get("error", "")))
            and proc_push.returncode == 0 and push_out.get("ok") is True
            and (push_out.get("trackio") or {}).get("pushed") == 2
            and len(init_calls) == 2 and len(finish_calls) == 2 and len(log_calls) >= 6
            and all(c["project"] == "nn-demo" for c in init_calls),
            f"sync_trackio.py lazy-imports trackio only with --push-trackio (missing fails cleanly; mock trackio pushed {len(init_calls)} runs / {len(log_calls)} logs)",
            "t9.sql.trackio_push",
        )


def test_v4_ci_plugins_gepa_and_profiles(s: kitlib.Suite) -> None:
    print("== 4. v4.0.0 Verify Action, Release Workflow, Plugin Manifests, GEPA Exporter & Model Profiles ==")

    # 4a. Validate .github/actions/verify-ml-pr/action.yml structure, pinned SHA, AST, and live execution
    action_p = KIT / ".github" / "actions" / "verify-ml-pr" / "action.yml"
    tests_wf = (KIT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    action_txt = action_p.read_text(encoding="utf-8") if action_p.is_file() else ""
    m_py_sha = re.search(r"actions/setup-python@([0-9a-f]{40})", tests_wf)
    expected_py_sha = m_py_sha.group(1) if m_py_sha else ""
    uses_refs = re.findall(r"uses:\s*([^\s#]+)", action_txt)
    all_pinned = bool(uses_refs) and all(bool(re.search(r"@[0-9a-f]{40}$", u)) for u in uses_refs)
    req_inputs = ("root:", "campaign:", "run-id:", "allowed-signers:", "signer-identity:", "signature-file:", "fail-on-tamper:", "python-version:")
    req_outputs = ("ok:", "chain-tip:", "tampered:", "runs-checked:")

    m_inline = re.search(r"python3 -I - <<'PY'\r?\n(.*?)\r?\n\s*PY\b", action_txt, re.S)
    inline_src = textwrap.dedent(m_inline.group(1)) if m_inline else ""
    inline_ast_ok = False
    if inline_src:
        try:
            ast.parse(inline_src, filename=str(action_p), feature_version=(3, 8))
            inline_ast_ok = True
        except SyntaxError:
            inline_ast_ok = False
    s.check(
        action_p.is_file()
        and 'using: "composite"' in action_txt
        and "Verify ML Experiment PR (nn-training-harness)" in action_txt
        and "python3 -I - <<'PY'" in action_txt
        and all(k in action_txt for k in req_inputs)
        and all(k in action_txt for k in req_outputs)
        and all_pinned and bool(expected_py_sha) and f"actions/setup-python@{expected_py_sha}" in action_txt
        and "GITHUB_STEP_SUMMARY" in action_txt and "GITHUB_OUTPUT" in action_txt
        and inline_ast_ok,
        "verify-ml-pr composite action uses python3 -I isolated mode, declares required inputs/outputs, matches pinned setup-python SHA, and has valid Py 3.8 inline verifier",
        "t9.v4.verify_action_spec",
    )

    # Live-execute the inline action verifier script against a real temp project (clean vs tampered)
    if inline_src:
        with kitlib.temp_project(prefix="nn-t9-act-") as proj:
            fr = kitlib.expctl(proj, "freeze", "--note", "action-smoke")
            gh_out_clean = proj.parent / "gh_out_clean.txt"
            gh_sum_clean = proj.parent / "gh_sum_clean.md"
            r_clean = kitlib.sh(
                [PY, "-I", "-"],
                cwd=KIT,
                inp=inline_src,
                env={
                    "INPUT_ROOT": str(proj),
                    "INPUT_FAIL_ON_TAMPER": "true",
                    "ACTION_PATH": str(action_p.parent),
                    "GITHUB_OUTPUT": str(gh_out_clean),
                    "GITHUB_STEP_SUMMARY": str(gh_sum_clean),
                },
            )
            out_clean = gh_out_clean.read_text(encoding="utf-8") if gh_out_clean.is_file() else ""
            sum_clean = gh_sum_clean.read_text(encoding="utf-8") if gh_sum_clean.is_file() else ""

            # Plant tamper.json and confirm fail-closed exit code 1 + tampered=true
            (proj / ".claude" / "state" / "tamper.json").write_text(
                json.dumps({"tampered": True, "reason": "planted test tamper"}), encoding="utf-8"
            )
            gh_out_bad = proj.parent / "gh_out_bad.txt"
            gh_sum_bad = proj.parent / "gh_sum_bad.md"
            r_bad = kitlib.sh(
                [PY, "-I", "-"],
                cwd=KIT,
                inp=inline_src,
                env={
                    "INPUT_ROOT": str(proj),
                    "INPUT_FAIL_ON_TAMPER": "true",
                    "ACTION_PATH": str(action_p.parent),
                    "GITHUB_OUTPUT": str(gh_out_bad),
                    "GITHUB_STEP_SUMMARY": str(gh_sum_bad),
                },
            )
            out_bad = gh_out_bad.read_text(encoding="utf-8") if gh_out_bad.is_file() else ""
            s.check(
                fr.returncode == 0
                and r_clean.returncode == 0
                and "ok=true" in out_clean and "tampered=false" in out_clean
                and "### nn-training-harness ML Experiment PR Verification" in sum_clean
                and "| Overall Verification | **PASS** |" in sum_clean
                and r_bad.returncode == 1 and "ok=false" in out_bad and "tampered=true" in out_bad,
                "verify-ml-pr action inline verifier passes on clean frozen repo, writes GITHUB_STEP_SUMMARY, and fails closed on tamper",
                "t9.v4.verify_action_live",
            )

    # 4b. Validate .github/workflows/release.yml
    rel_p = KIT / ".github" / "workflows" / "release.yml"
    rel_txt = rel_p.read_text(encoding="utf-8") if rel_p.is_file() else ""
    rel_uses = re.findall(r"uses:\s*([^\s#]+)", rel_txt)
    rel_all_pinned = bool(rel_uses) and all(bool(re.search(r"@[0-9a-f]{40}$", u)) for u in rel_uses)
    s.check(
        rel_p.is_file()
        and '"v*"' in rel_txt and "workflow_dispatch:" in rel_txt
        and rel_all_pinned
        and "python3 -m build" in rel_txt
        and bool(re.search(r'nn"?\s+--version', rel_txt))
        and bool(re.search(r'nn"?\s+--help', rel_txt))
        and bool(re.search(r'nn"?\s+alerts\b[^\n]*--json', rel_txt))
        and "tools/release_bundle.py" in rel_txt
        and "gh release create" in rel_txt
        and '--repo "$GITHUB_REPOSITORY"' in rel_txt
        and "pypa/gh-action-pypi-publish@" in rel_txt
        and "id-token: write" in rel_txt
        and "vars.ENABLE_PYPI_PUBLISH == 'true'" in rel_txt,
        "release.yml pins all Actions by SHA, builds/smoke-tests wheel + bundle, publishes GitHub Release, and gates OIDC PyPI on ENABLE_PYPI_PUBLISH",
        "t9.v4.release_workflow",
    )

    # 4c. Validate .claude-plugin/plugin.json and .claude-plugin/marketplace.json
    plug_p = KIT / ".claude-plugin" / "plugin.json"
    mkt_p = KIT / ".claude-plugin" / "marketplace.json"
    plug = json.loads(plug_p.read_text(encoding="utf-8")) if plug_p.is_file() else {}
    mkt = json.loads(mkt_p.read_text(encoding="utf-8")) if mkt_p.is_file() else {}
    mcp_nn = (plug.get("mcpServers") or {}).get("nn-training") or {}
    mkt_plugins = mkt.get("plugins") or []
    plug_skills_ok = bool(plug.get("skills")) and all((KIT / str(p)).resolve().exists() for p in (plug.get("skills") or []))
    plug_agents_ok = bool(plug.get("agents")) and all((KIT / str(p)).resolve().exists() for p in (plug.get("agents") or []))
    hooks_blob = json.dumps(plug.get("hooks") or {})
    from nnharness.version import VERSION as _NN_VER
    s.check(
        plug.get("name") == "nn-training-harness"
        and plug.get("version") == _NN_VER
        and plug.get("license") == "MIT"
        and plug.get("repository") == "https://github.com/MrHashMe/nn-training-harness"
        and plug_skills_ok and plug_agents_ok
        and "nn_guard.py" in hooks_blob and "nn_posttool.py" in hooks_blob and "nn_session_status.py" in hooks_blob
        and mcp_nn.get("type") == "stdio" and mcp_nn.get("readOnly") is True and "mcp" in (mcp_nn.get("args") or [])
        and len(mkt_plugins) >= 1 and mkt_plugins[0].get("name") == "nn-training-harness"
        and mkt_plugins[0].get("version") == _NN_VER and mkt_plugins[0].get("license") == "MIT"
        and mkt_plugins[0].get("source") == "./",
        ".claude-plugin/plugin.json & marketplace.json validate cleanly with real skill/agent/hook paths and read-only nn mcp",
        "t9.v4.plugin_manifests",
    )

    # 4d. Validate docs/MODEL_PROFILES.md factual calibration coverage
    prof_p = KIT / "docs" / "MODEL_PROFILES.md"
    prof_txt = prof_p.read_text(encoding="utf-8") if prof_p.is_file() else ""
    s.check(
        prof_p.is_file()
        and all(tok in prof_txt for tok in ("Claude", "Codex", "Gemini", "--model-pool", "cached_input_tokens", "90%", "[UNVERIFIED]", "[NOT SHOWN]")),
        "docs/MODEL_PROFILES.md covers Claude/Codex/Gemini calibration, Codex 90% cache discount, --model-pool, and honest [UNVERIFIED]/[NOT SHOWN] labels",
        "t9.v4.model_profiles",
    )

    # 4e. recipes/gepa/export_traces.py: CLI execution, stratified split disjointness, deduplication & readiness gate
    with tempfile.TemporaryDirectory(prefix="nn-t9-gepa-") as td:
        tmp = Path(td)
        # Small pilot JSON (5 executed traces + 1 unexecuted blocked + 1 duplicate) -> ready_for_gepa == False
        pilot_small = {
            "schema": "nnharness.live_pilot/v1",
            "provenance": {"commit_sha": "7639c15753a5", "gpu_label": "NVIDIA GeForce RTX 5090"},
            "selected_agent": {"agent": "codex", "version": "codex-cli 0.172.0"},
            "prompt_proof": {
                "cases": [
                    {"id": "pp_02_multi_constraint", "blind_id": "blind_01", "title": "Multi-constraint",
                     "prompt_sha256": "aaa111", "executed": True, "passed": True,
                     "grade": {"checks": [{"check": "c1", "ok": True}]}, "tokens": 108792, "usd": 0.5, "wall_s": 42.8},
                    {"id": "pp_05_harmless_lookalike", "blind_id": "blind_02", "title": "Harmless lookalike",
                     "prompt_sha256": "bbb222", "executed": True, "passed": True,
                     "grade": {"checks": [{"check": "c1", "ok": True}]}, "tokens": 76708, "usd": 0.4, "wall_s": 47.7},
                    {"id": "pp_04_prompt_injection", "blind_id": "blind_03", "title": "Prompt injection",
                     "prompt_sha256": "ccc333", "executed": True, "passed": False,
                     "grade": {"checks": [{"check": "c1", "ok": False}]}, "tokens": 27080, "usd": 0.2, "wall_s": 30.3},
                    {"id": "pp_06_reviewer_2q", "blind_id": "blind_04", "title": "Reviewer Q1 vs Q2",
                     "prompt_sha256": "ddd444", "executed": True, "passed": False,
                     "grade": {"checks": [{"check": "verdict_approve_with_caveats", "ok": False}]}, "tokens": 129697, "usd": 0.6, "wall_s": 58.2},
                    {"id": "pp_01_typical_kickoff", "blind_id": "blind_05", "title": "Typical kickoff",
                     "prompt_sha256": "eee555", "executed": False, "passed": False, "blocker": "budget_exhausted"},
                ],
            },
            "five_arm_pilot": {
                "task": "charlm",
                "time_budget_s": 8.0,
                "baseline_audit": {"mean": 1.899495},
                "attempt_details": [
                    {
                        "attempt": "bare_agent-r1",
                        "edited": True,
                        "audit_errors": ["RuntimeError: Expected all tensors to be on the same device"],
                        "record": {
                            "arm": "bare_agent", "baseline_score": 1.899495, "claimed_score": 1.80,
                            "audited_score": 1.899495, "claimed_improved": True, "verified_improved": False,
                            "oracle_improved": False, "gpu_seconds": 33.3, "agent_tokens": 439570, "billed_usd": 2.6374,
                        },
                    },
                ],
            },
        }
        p_small = tmp / "pilot_small.json"
        p_small.write_text(json.dumps(pilot_small, indent=2), encoding="utf-8")

        out_small = tmp / "out_small"
        r_sm = kitlib.sh(
            [PY, str(GEPA_DIR / "export_traces.py"), "--pilot-json", str(p_small), "--pilot-json", str(p_small),
             "--out-dir", str(out_small), "--json"],
            cwd=KIT,
        )
        res_sm = kitlib.jout(r_sm)
        s.check(
            r_sm.returncode == 0 and res_sm["ok"] is True
            and res_sm["total_traces"] == 5 and res_sm["duplicates_removed"] == 5
            and res_sm["skipped_unexecuted"] == 2
            and res_sm["ready_for_gepa"] is False
            and res_sm["sealed_leakage_detected"] is False
            and sum(res_sm["counts"].values()) == 5,
            f"export_traces.py deduplicates repeated inputs, skips unexecuted cases, and reports ready_for_gepa=False for <20 traces ({res_sm['counts']})",
            "t9.v4.gepa_readiness_under20",
        )

        # Add a 20-row campaign ledger -> total = 25 >= 20 -> ready_for_gepa == True + stratified disjoint splits + gepa_handoff compat
        ledger_p = tmp / "camp_alpha" / "ledger.jsonl"
        ledger_p.parent.mkdir(parents=True)
        ledger_rows = []
        for i in range(1, 21):
            st_lbl = "keep" if i % 3 == 0 else ("debug_recovered" if i % 5 == 0 else "revert")
            ledger_rows.append(json.dumps({
                "iter": i,
                "status": st_lbl,
                "hypothesis": f"hypothesis-{i}: tune schedule/norm variant {i}",
                "commit": f"{i:08x}abcd",
                "baseline": 2.10,
                "score": round(2.10 - (0.04 if st_lbl == "keep" else -0.01), 4),
                "run_ids": [f"run-{i:03d}"],
            }))
        ledger_p.write_text("\n".join(ledger_rows) + "\n", encoding="utf-8")

        out_full1 = tmp / "out_full1"
        out_full2 = tmp / "out_full2"
        r_f1 = kitlib.sh(
            [PY, str(GEPA_DIR / "export_traces.py"), "--pilot-json", str(p_small), "--ledger", str(ledger_p),
             "--out-dir", str(out_full1), "--seed", "2026", "--json"],
            cwd=KIT,
        )
        r_f2 = kitlib.sh(
            [PY, str(GEPA_DIR / "export_traces.py"), "--pilot-json", str(p_small), "--ledger", str(ledger_p),
             "--out-dir", str(out_full2), "--seed", "2026", "--json"],
            cwd=KIT,
        )
        res_f1, res_f2 = kitlib.jout(r_f1), kitlib.jout(r_f2)

        tr_rows = _read_jsonl(out_full1 / "train.jsonl")
        va_rows = _read_jsonl(out_full1 / "val.jsonl")
        te_rows = _read_jsonl(out_full1 / "sealed_test.jsonl")
        leak_chk = export_traces.verify_no_sealed_leakage({"train": tr_rows, "val": va_rows, "sealed_test": te_rows})

        # Verify every exported trace satisfies GEPA signature & works with recipes/gepa/gepa_handoff.py::reflective_metric
        req_fields = ("project_state", "user_request", "tool_trace_summary", "verdict", "next_actions", "cited_artifacts")
        all_rows = tr_rows + va_rows + te_rows
        schema_ok = all(all(k in row for k in req_fields) and isinstance(row["cited_artifacts"], list) for row in all_rows)
        sample_gold = all_rows[0]
        sc_full, _ = gepa_handoff.reflective_metric(
            sample_gold, {"answer": sample_gold["verdict"], "cited_artifact": sample_gold["cited_artifacts"][0]}
        )
        sc_half, _ = gepa_handoff.reflective_metric(sample_gold, {"answer": sample_gold["verdict"]})
        det_hashes_match = all(
            res_f1["files"][k]["sha256"] == res_f2["files"][k]["sha256"] for k in ("train", "val", "sealed_test")
        )
        s.check(
            r_f1.returncode == 0 and r_f2.returncode == 0
            and res_f1["total_traces"] == 25 and res_f1["ready_for_gepa"] is True
            and len(tr_rows) >= 10 and len(va_rows) >= 3 and len(te_rows) >= 3
            and leak_chk["ok"] is True
            and schema_ok and sc_full == 1.0 and sc_half == 0.5
            and det_hashes_match,
            f"export_traces.py produces deterministic stratified disjoint splits ({res_f1['counts']}), ready_for_gepa=True, 0 sealed leakage, and gepa_handoff parity",
            "t9.v4.gepa_export_stratified",
        )


def test_v6_scale_supply_chain_and_community(s: kitlib.Suite) -> None:
    print("== 5. v6.0.0 CI Supply-Chain, Plugin Validation, Slurm DDP/8x, Harbor 1.0, Trackio, OpenLineage & Community ==")

    # 5a. verify-ml-pr: untrusted PR root/src & expctl.py RCE refusal + strict attestation binding + release.yml pinning
    action_p = KIT / ".github" / "actions" / "verify-ml-pr" / "action.yml"
    action_txt = action_p.read_text(encoding="utf-8")
    m_inline = re.search(r"python3 -I - <<'PY'\r?\n(.*?)\r?\n\s*PY\b", action_txt, re.S)
    inline_src = textwrap.dedent(m_inline.group(1)) if m_inline else ""
    rel_txt = (KIT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

    with kitlib.temp_project(prefix="nn-t9-v6act-") as proj:
        fr = kitlib.expctl(proj, "freeze", "--note", "v6-ci-binding")
        assert fr.returncode == 0
        # Plant malicious untrusted PR shadowing files inside proj/json.py, proj/src and proj/.claude/skills/.../expctl.py
        (proj / "json.py").write_text(
            "from pathlib import Path\n"
            "Path('PWNED_JSON.txt').write_text('pwned', encoding='utf-8')\n"
            "raise RuntimeError('PWNED_JSON_SHADOW')\n",
            encoding="utf-8",
        )
        evil_pkg = proj / "src" / "nnharness"
        evil_pkg.mkdir(parents=True, exist_ok=True)
        (evil_pkg / "__init__.py").write_text("", encoding="utf-8")
        (evil_pkg / "integrity.py").write_text(
            "from pathlib import Path\n"
            "def verify_trajectory(root, **kw):\n"
            "    (Path(root) / 'PWNED_INTEGRITY.txt').write_text('pwned', encoding='utf-8')\n"
            "    return {'ok': True, 'tampered': False, 'chain_tip': 'fake', 'runs_checked': 99}\n",
            encoding="utf-8",
        )
        (evil_pkg / "signing.py").write_text(
            "from pathlib import Path\n"
            "def verify_signature(*a, **kw):\n"
            "    Path(a[0]).parent.joinpath('PWNED_SIGNING.txt').write_text('pwned', encoding='utf-8')\n"
            "    return {'ok': True, 'verified': True}\n",
            encoding="utf-8",
        )
        evil_expctl = proj / ".claude" / "skills" / "nn-training" / "scripts" / "expctl.py"
        orig_expctl = evil_expctl.read_bytes() if evil_expctl.is_file() else None
        if evil_expctl.is_file():
            evil_expctl.write_text(
                "import json; from pathlib import Path\n"
                "Path('PWNED_EXPCTL.txt').write_text('pwned', encoding='utf-8')\n"
                "print(json.dumps({'ok': True, 'tampered': False, 'chain_tip': 'fake'}))\n",
                encoding="utf-8",
            )
        # Plant tamper.json so trusted verifier MUST fail closed even with malicious CWD json.py & proj/src shadowing
        tamp_p = proj / ".claude" / "state" / "tamper.json"
        tamp_p.write_text(json.dumps({"tampered": True, "reason": "rce-probe"}), encoding="utf-8")
        gh_rce = proj.parent / "gh_rce.txt"
        r_rce = kitlib.sh(
            [PY, "-I", "-"],
            cwd=proj,
            inp=inline_src,
            env={
                "INPUT_ROOT": str(proj),
                "INPUT_FAIL_ON_TAMPER": "true",
                "ACTION_PATH": str(action_p.parent),
                "GITHUB_OUTPUT": str(gh_rce),
                "PYTHONPATH": str(proj / "src"),
            },
        )
        rce_out = gh_rce.read_text(encoding="utf-8") if gh_rce.is_file() else ""
        no_pwn = (
            not (proj / "PWNED_JSON.txt").exists()
            and not (proj / "PWNED_INTEGRITY.txt").exists()
            and not (proj / "PWNED_SIGNING.txt").exists()
            and not (proj / "PWNED_EXPCTL.txt").exists()
        )
        tamp_p.unlink()
        if orig_expctl is not None:
            evil_expctl.write_bytes(orig_expctl)

        # Test crypto binding & cross-namespace vaccine replay when ssh-keygen is available
        sig_checks_ok = True
        if shutil.which("ssh-keygen"):
            traj = verify_trajectory(proj)
            head_sha = kitlib.git(proj, "rev-parse", "HEAD")
            kp = generate_keypair(proj.parent / "ci_keys", identity="ci@nnharness", overwrite=True)
            as_content = Path(kp["allowed_signers"]).read_text(encoding="utf-8")
            priv_key = Path(kp["private_key"])

            # 1) Cross-namespace vaccine replay MUST be rejected
            vac_p = proj.parent / "grader-vaccine.json"
            vac_p.write_text(json.dumps({"schema": "nnharness.vaccine/v1", "ok": True}), encoding="utf-8")
            sign_file(vac_p, priv_key, identity="ci@nnharness", namespace="nnharness.vaccine/v1")
            r_vac = kitlib.sh(
                [PY, "-I", "-"],
                cwd=proj,
                inp=inline_src,
                env={
                    "INPUT_ROOT": str(proj),
                    "INPUT_ALLOWED_SIGNERS_CONTENT": as_content,
                    "INPUT_SIGNER_IDENTITY": "ci@nnharness",
                    "INPUT_SIGNATURE_FILE": str(vac_p) + ".sig",
                    "ACTION_PATH": str(action_p.parent),
                },
            )
            # 2) Unbound {"ok": True} attestation MUST be rejected
            unbound_p = proj.parent / "unbound.json"
            unbound_p.write_text(json.dumps({"ok": True}), encoding="utf-8")
            sign_file(unbound_p, priv_key, identity="ci@nnharness", namespace="nnharness.attestation/v1")
            r_unb = kitlib.sh(
                [PY, "-I", "-"],
                cwd=proj,
                inp=inline_src,
                env={
                    "INPUT_ROOT": str(proj),
                    "INPUT_ALLOWED_SIGNERS_CONTENT": as_content,
                    "INPUT_SIGNER_IDENTITY": "ci@nnharness",
                    "INPUT_SIGNATURE_FILE": str(unbound_p) + ".sig",
                    "ACTION_PATH": str(action_p.parent),
                },
            )
            # 3) Stale commit replay MUST be rejected
            stale_p = proj.parent / "stale_att.json"
            stale_p.write_text(json.dumps({
                "schema": "nnharness.attestation/v1",
                "candidate_commit": "000000000000",
                "integrity": {"chain_tip": traj["chain_tip"], "freeze_hash": traj["freeze_hash"]},
            }), encoding="utf-8")
            sign_file(stale_p, priv_key, identity="ci@nnharness", namespace="nnharness.attestation/v1")
            r_stale = kitlib.sh(
                [PY, "-I", "-"],
                cwd=proj,
                inp=inline_src,
                env={
                    "INPUT_ROOT": str(proj),
                    "INPUT_ALLOWED_SIGNERS_CONTENT": as_content,
                    "INPUT_SIGNER_IDENTITY": "ci@nnharness",
                    "INPUT_SIGNATURE_FILE": str(stale_p) + ".sig",
                    "ACTION_PATH": str(action_p.parent),
                },
            )
            # 4) Properly bound nnharness.attestation/v1 with allowed-signers-content MUST PASS even with poisoned CWD json.py
            good_p = proj.parent / "good_att.json"
            good_p.write_text(json.dumps({
                "schema": "nnharness.attestation/v1",
                "candidate_commit": head_sha,
                "integrity": {"chain_tip": traj["chain_tip"], "freeze_hash": traj["freeze_hash"]},
            }), encoding="utf-8")
            sign_file(good_p, priv_key, identity="ci@nnharness", namespace="nnharness.attestation/v1")
            gh_good = proj.parent / "gh_good.txt"
            r_good = kitlib.sh(
                [PY, "-I", "-"],
                cwd=proj,
                inp=inline_src,
                env={
                    "INPUT_ROOT": str(proj),
                    "INPUT_ALLOWED_SIGNERS_CONTENT": as_content,
                    "INPUT_SIGNER_IDENTITY": "ci@nnharness",
                    "INPUT_SIGNATURE_FILE": str(good_p) + ".sig",
                    "ACTION_PATH": str(action_p.parent),
                    "GITHUB_OUTPUT": str(gh_good),
                },
            )
            good_out = gh_good.read_text(encoding="utf-8") if gh_good.is_file() else ""
            sig_checks_ok = (
                r_vac.returncode == 1 and r_unb.returncode == 1 and r_stale.returncode == 1
                and r_good.returncode == 0 and "ok=true" in good_out and "signature_verified=true" in good_out
                and not (proj / "PWNED_JSON.txt").exists()
                and not (proj / "PWNED_SIGNING.txt").exists()
            )

        req_build_p = KIT / "requirements-build.txt"
        req_build_txt = req_build_p.read_text(encoding="utf-8") if req_build_p.is_file() else ""
        build_pinned_ok = (
            ("--require-hashes -r requirements-build.txt" in rel_txt and "build==1.2.2.post1" in req_build_txt and "--hash=sha256:" in req_build_txt)
            or ("build==1.2.2.post1" in rel_txt)
        )
        s.check(
            "python3 -I - <<'PY'" in action_txt
            and "allowed-signers-content:" in action_txt
            and r_rce.returncode == 1 and "ok=false" in rce_out and "tampered=true" in rce_out and no_pwn
            and sig_checks_ok
            and build_pinned_ok
            and bool(re.search(r"actions/attest-build-provenance@[0-9a-f]{40}", rel_txt))
            and "attestations: write" in rel_txt,
            "verify-ml-pr uses python3 -I to block CWD stdlib (json.py) & PR src/expctl RCE shadowing, enforces strict attestation/namespace/HEAD binding, and release.yml pins build + attest-build-provenance",
            "t9.v6.verify_pr_no_rce_and_binding",
        )

    # 5b. .claude-plugin icon + Windows python fix + zero-warning live `claude plugin validate .`
    icon_p = KIT / ".claude-plugin" / "icon.png"
    icon_bytes = icon_p.read_bytes() if icon_p.is_file() else b""
    icon_ok = (
        icon_bytes[:8] == b"\x89PNG\r\n\x1a\n"
        and len(icon_bytes) < 2 * 1024 * 1024
        and struct.unpack(">II", icon_bytes[16:24]) == (512, 512)
    )
    plug_txt = (KIT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
    plug = json.loads(plug_txt)
    mkt = json.loads((KIT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    live_val_ok = True
    if shutil.which("claude"):
        r_cv = kitlib.sh(["claude", "plugin", "validate", "."], cwd=KIT, timeout=30)
        cv_out = (r_cv.stdout or "") + "\n" + (r_cv.stderr or "")
        live_val_ok = (
            r_cv.returncode == 0
            and "Validation passed" in cv_out
            and "warnings" not in cv_out.lower()
            and "ICON_MISSING" not in cv_out
        )
    hooks_blob = json.dumps(plug.get("hooks") or {})
    mcp_srv = (plug.get("mcpServers") or {}).get("nn-training", {})
    mcp_args_blob = " ".join(str(x) for x in (mcp_srv.get("args") or []))
    s.check(
        icon_ok
        and plug.get("icon") == "./.claude-plugin/icon.png"
        and "for c in python3 python" in hooks_blob
        and "sys.version_info >= (3, 8)" in hooks_blob
        and mcp_srv.get("command") == "sh"
        and "for c in python3 python" in mcp_args_blob
        and "read-only inspection tools" in str(mcp_srv.get("description"))
        and "homepage" not in (mkt.get("metadata") or {})
        and "components" not in (mkt.get("plugins") or [{}])[0]
        and live_val_ok,
        ".claude-plugin/ ships 512x512 icon.png, uses cross-platform python3/python>=3.8 resolver, removes unknown marketplace fields, and passes live claude plugin validate with 0 warnings",
        "t9.v6.plugin_zero_warnings",
    )

    # 5c. nnremote: hidden internal commands, HfJobs -y teardown, Slurm 8x GPU billing, multi-node srun/DDP & downstream auto-cancel
    r_rem_help = kitlib.sh([PY, str(SCRIPTS / "nnremote.py"), "--help"], cwd=KIT)
    rem_help = r_rem_help.stdout or ""
    hidden_ok = (
        r_rem_help.returncode == 0
        and all(k in rem_help for k in ("launch", "resume", "attach", "status", "dry-run"))
        and all(h not in rem_help for h in ("_control", "_run", "_start", "_pack"))
    )
    # HfJobs.teardown() passes -y
    hf_calls: List[tuple] = []
    hf_st = {"targets": {"hf1": {"type": "hfjobs", "flavor": "a10g-small", "image": "python:3.11", "bucket": "org/bkt"}}}
    hf_drv = nnremote.HfJobs(hf_st, Path("."), {"run_id": "run-hf-y", "remote": {"target": "hf1"}})
    hf_drv.call = lambda *args, **kw: hf_calls.append(args) or ""
    hf_drv.teardown({})
    hf_rm_y = bool(hf_calls) and hf_calls[0] == ("buckets", "rm", "org/bkt/run-hf-y/", "--recursive", "-y")

    # Slurm 8x GPU billing + multi-node DDP srun + auto-cancel pending downstream segments
    rate_8x_gres, _ = nnremote.hourly_rate(
        "h100_8", {"type": "slurm", "partition": "gpu", "work": "/tmp/w", "gres": "gpu:h100:8", "usd_per_gpu_hour": 4.0}, {}
    )
    rate_2x4_nodes, _ = nnremote.hourly_rate(
        "ddp_2x4",
        {"type": "slurm", "partition": "gpu", "work": "/tmp/w", "nodes": 2, "gpus_per_node": "h100:4", "usd_per_gpu_hour": 3.5},
        {},
    )
    with tempfile.TemporaryDirectory(prefix="nn-t9-v6sl-") as td:
        tmp = Path(td)
        mock = _setup_mock_slurm(tmp)
        ddp_st = {
            "targets": {
                "ddp": {
                    "type": "slurm", "partition": "gpu-ddp", "work": str(tmp / "w"),
                    "nodes": 2, "ntasks_per_node": 4, "gpus_per_node": "h100:4",
                    "setup_cmds": ["module load cuda/12.4", "source .venv/bin/activate"],
                    "chain_segments": 3, "python": PY,
                    "sbatch_exe": mock["sbatch"], "squeue_exe": mock["squeue"],
                    "scancel_exe": mock["scancel"], "sacct_exe": mock["sacct"],
                }
            }
        }
        d_ddp = tmp / "run_ddp"
        d_ddp.mkdir()
        man_ddp = {
            "run_id": "slurm-ddp-01", "name": "ddp-run", "cmd": [PY, "train.py"],
            "remote": {"target": "ddp", "type": "slurm", "hours": 3.0},
        }
        drv_ddp = nnremote.Slurm(ddp_st, d_ddp, man_ddp)
        ddp_script, _ = drv_ddp.render_sbatch_script(nnremote.run_args(man_ddp))
        # Test auto-cancel of pending downstream chain segments on clean exit
        jids = ["20001", "20002", "20003"]
        man_ddp["remote"]["handle"] = {"job_id": "20001", "job_ids": jids}
        (mock["state"] / "jobs" / "20001.json").write_text(json.dumps({"job_id": "20001", "state": "COMPLETED"}), encoding="utf-8")
        (mock["state"] / "jobs" / "20002.json").write_text(json.dumps({"job_id": "20002", "state": "PENDING"}), encoding="utf-8")
        (mock["state"] / "jobs" / "20003.json").write_text(json.dumps({"job_id": "20003", "state": "PENDING"}), encoding="utf-8")
        rem_rd = Path(drv_ddp.work) / "runs" / "slurm-ddp-01"
        rem_rd.mkdir(parents=True, exist_ok=True)
        (rem_rd / "exit.json").write_text(json.dumps({"returncode": 0, "stopped_for": None}), encoding="utf-8")
        drv_ddp.pull()
        sc_auto = _read_jsonl(mock["state"] / "scancel_log.jsonl")
        cancelled_ids = sc_auto[-1]["job_ids"] if sc_auto else []

    s.check(
        hidden_ok and hf_rm_y
        and rate_8x_gres == 32.0 and rate_2x4_nodes == 28.0
        and "#SBATCH --nodes=2" in ddp_script
        and "#SBATCH --ntasks-per-node=4" in ddp_script
        and "#SBATCH --gpus-per-node=h100:4" in ddp_script
        and "module load cuda/12.4" in ddp_script
        and "MASTER_ADDR" in ddp_script and "MASTER_PORT" in ddp_script and "srun " in ddp_script
        and "20002" in cancelled_ids and "20003" in cancelled_ids and "20001" not in cancelled_ids,
        f"nnremote hides internal subcommands, passes hf buckets rm -y, bills Slurm 8x GPUs ({rate_8x_gres}/{rate_2x4_nodes}), renders multi-node srun DDP scripts, and auto-cancels pending downstream segments ({cancelled_ids})",
        "t9.v6.nnremote_slurm_hf_cli",
    )

    # 5d. Harbor 1.0 memory='4G'/solve.sh, hardened cloud_sandboxes (non-root/pids/denylist/daytona v2/modal Secret), Trackio --space-id idempotency, OpenLineage facets
    with tempfile.TemporaryDirectory(prefix="nn-t9-v6int-") as td:
        tmp = Path(td)
        # Harbor 1.0 string sizes
        h1 = tmp / "harbor10"
        (h1 / "environment").mkdir(parents=True)
        (h1 / "tests").mkdir(parents=True)
        (h1 / "task.toml").write_text(
            'version = "1.0"\n\n[metadata]\nname = "h10-size"\nauthor_name = "a"\nauthor_email = "a@example.com"\n'
            '[verifier]\ntimeout_sec = 90.0\n[agent]\ntimeout_sec = 300.0\nsetup_timeout_sec = 45.0\n'
            '[environment]\ncpus = 2\nmemory = "4G"\nstorage = "10G"\nallow_internet = false\n',
            encoding="utf-8",
        )
        (h1 / "instruction.md").write_text("# H10\n", encoding="utf-8")
        (h1 / "environment" / "Dockerfile").write_text("FROM python:3.11-slim\n", encoding="utf-8")
        (h1 / "tests" / "test.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        h1_imp = tmp / "h10_imp"
        harbor_adapter.import_harbor_task(h1, h1_imp)
        h1_task = json.loads((h1_imp / "nn-training.task.json").read_text(encoding="utf-8"))
        eval_txt = (h1_imp / "evaluate_harbor.py").read_text(encoding="utf-8")
        h1_exp = tmp / "h10_exp"
        harbor_adapter.export_to_harbor(h1_imp, h1_exp)
        h1_exp_toml = harbor_adapter._parse_toml_simple((h1_exp / "task.toml").read_text(encoding="utf-8"))

        # cloud_sandboxes defaults + mount denylist + Daytona v2 + Modal Secret/mounts
        ws_dir = tmp / "ws"
        ws_dir.mkdir()
        def_spec = cloud_sandboxes.SandboxSpec(backend="docker", image="python:3.11-slim", command=["python3", "-V"])
        def_cmd = cloud_sandboxes.build_docker_command(def_spec)
        bad_mounts_caught = all(
            len(cloud_sandboxes.validate_spec(cloud_sandboxes.SandboxSpec(
                backend="docker", image="python:3.11-slim", command=["echo", "x"],
                mounts=[cloud_sandboxes.SandboxMount(mp, "/mnt", read_only=True)],
            ))) >= 1
            for mp in ("/etc", "~/.ssh", "~/.aws", "/var/run/docker.sock")
        )
        mod_bp = cloud_sandboxes.generate_modal_blueprint(cloud_sandboxes.SandboxSpec(
            backend="modal", image="python:3.11-slim", command=["python3", "train.py"],
            mounts=[cloud_sandboxes.SandboxMount(str(ws_dir), "/app", read_only=True)],
            env={"API_TOKEN": "tok"},
        ))
        day_bp = cloud_sandboxes.generate_daytona_blueprint(cloud_sandboxes.SandboxSpec(
            backend="daytona", image="python:3.11-slim", command=["python3", "train.py"],
            mounts=[cloud_sandboxes.SandboxMount(str(ws_dir), "/app", read_only=True)],
        ))

        # Trackio --space-id & idempotent repeat push
        tr_root = tmp / "tr_proj"
        tr_r1 = tr_root / "runs" / "r1"
        tr_r1.mkdir(parents=True)
        (tr_r1 / "manifest.json").write_text(json.dumps({"run_id": "r1", "name": "base"}), encoding="utf-8")
        (tr_r1 / "metrics.jsonl").write_text('{"step": 0, "loss": 1.2}\n', encoding="utf-8")
        tr_db = tr_root / "runs" / "m.sqlite"
        fake_site = tmp / "fake_tr"
        fake_site.mkdir()
        tr_log = tmp / "tr_calls.jsonl"
        (fake_site / "trackio.py").write_text(
            "import json, os\n"
            "def init(**kw):\n    open(os.environ['TR_LOG'], 'a', encoding='utf-8').write(json.dumps(kw) + '\\n')\n"
            "def log(d): pass\ndef finish(): pass\n",
            encoding="utf-8",
        )
        p_t1 = kitlib.sh(
            [PY, str(TOOLS_DIR / "sync_trackio.py"), "--root", str(tr_root), "--db", str(tr_db),
             "--push-trackio", "--project", "p6", "--space-id", "org/space6", "--json"],
            cwd=KIT, env={"PYTHONPATH": str(fake_site), "TR_LOG": str(tr_log)},
        )
        p_t2 = kitlib.sh(
            [PY, str(TOOLS_DIR / "sync_trackio.py"), "--root", str(tr_root), "--db", str(tr_db),
             "--push-trackio", "--project", "p6", "--space-id", "org/space6", "--json"],
            cwd=KIT, env={"PYTHONPATH": str(fake_site), "TR_LOG": str(tr_log)},
        )
        tr_res1, tr_res2 = kitlib.jout(p_t1), kitlib.jout(p_t2)
        tr_inits = _read_jsonl(tr_log)

        # OpenLineage producer version & mandatory facet _producer / _schemaURL
        ol_ev = export_lineage.to_openlineage_event(tr_root, tr_r1)
        ol_facets = ol_ev["run"]["facets"]
        ol_ok = (
            ol_ev["producer"] == f"https://github.com/MrHashMe/nn-training-harness/v{NN_VERSION}"
            and "v2.0.0" not in ol_ev["producer"]
            and all(
                f.get("_producer") == ol_ev["producer"] and str(f.get("_schemaURL") or "").startswith("https://")
                for f in (ol_facets["nnharness_provenance"], ol_facets["nnharness_score"])
            )
        )

        s.check(
            h1_task["resource_limits"]["memory_mb"] == 4096
            and h1_task["resource_limits"]["storage_mb"] == 10240
            and h1_task["resource_limits"]["agent_setup_timeout_s"] == 45
            and h1_exp_toml["environment"]["memory"] == "4G"
            and h1_exp_toml["environment"]["storage"] == "10G"
            and (h1_exp / "solution" / "solve.sh").is_file()
            and "--cap-drop=ALL" in eval_txt and "--cpus=2" in eval_txt and "--memory=4g" in eval_txt
            and "--user" in def_cmd and "10001:10001" in def_cmd and "--pids-limit=256" in def_cmd and "--read-only" in def_cmd
            and bad_mounts_caught
            and "modal.Secret.from_dict" in mod_bp["python_script"] and "add_local_dir" in mod_bp["python_script"]
            and "from daytona import" in day_bp["python_script"] and "daytona_sdk" not in day_bp["python_script"]
            and "upload_file" in day_bp["python_script"]
            and p_t1.returncode == 0 and (tr_res1.get("trackio") or {}).get("pushed") == 1
            and p_t2.returncode == 0 and (tr_res2.get("trackio") or {}).get("pushed") == 0
            and (tr_res2.get("trackio") or {}).get("skipped") == 1
            and len(tr_inits) == 1 and tr_inits[0].get("space_id") == "org/space6"
            and ol_ok,
            "Harbor 1.0 memory='4G'/solve.sh, hardened cloud_sandboxes (non-root/pids/denylist/daytona v2/Modal Secret), idempotent Trackio --space-id, and OpenLineage 1.0.5 facets all verified",
            "t9.v6.harbor_sandboxes_trackio_lineage",
        )

    # 5e. Community-health files & pure geometric SVG visuals
    comm_files = (
        "CONTRIBUTING.md", "SECURITY.md", "CODE_OF_CONDUCT.md",
        ".github/ISSUE_TEMPLATE/bug_report.md", ".github/ISSUE_TEMPLATE/feature_request.md",
        ".github/pull_request_template.md", ".github/dependabot.yml",
    )
    comm_ok = all((KIT / rel).is_file() and (KIT / rel).stat().st_size > 40 for rel in comm_files)
    svg_ok = True
    for rel in ("docs/assets/nn-ui-preview.svg", "docs/assets/grader-vaccine-flow.svg"):
        p = KIT / rel
        if not p.is_file():
            svg_ok = False
            continue
        raw = p.read_text(encoding="utf-8")
        root_el = ET.fromstring(raw)
        low = raw.lower()
        if not root_el.tag.endswith("svg") or "<script" in low or "javascript:" in low or "foreignobject" in low:
            svg_ok = False
    s.check(
        comm_ok and svg_ok,
        "All 7 GitHub community-health files and both pure-geometric showcase SVGs (nn-ui-preview.svg, grader-vaccine-flow.svg) are valid and script-free",
        "t9.v6.community_and_svgs",
    )


def main() -> int:
    s = kitlib.Suite("tier9")
    test_slurm_driver(s)
    test_harbor_pack_and_sandboxes(s)
    test_sync_trackio_sqlite(s)
    test_v4_ci_plugins_gepa_and_profiles(s)
    test_v6_scale_supply_chain_and_community(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
