#!/usr/bin/env python3
"""Targeted regression tests for Tier 0 integrity, durability, provenance, worktree spending cap, and pilot identity.

Stdlib only (Python 3.8+). Run directly: python tests/test_tier0_fixes.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
SCRIPTS = KIT / ".claude" / "skills" / "nn-training" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(KIT / "benchmarks"))

import expctl  # noqa: E402
import nnloop  # noqa: E402
import nnremote  # noqa: E402
import pilot  # noqa: E402

PY = sys.executable
PASS = FAIL = 0


def check(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"PASS  {msg}")
    else:
        FAIL += 1
        print(f"FAIL  {msg}")


def git(cwd, *args):
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr}")
    return r.stdout.strip()


def init_proj(proj: Path):
    proj.mkdir(parents=True, exist_ok=True)
    shutil.copytree(KIT / ".claude", proj / ".claude",
                    ignore=shutil.ignore_patterns("worktrees", "state", "backups", "__pycache__"))
    if (KIT / "src" / "nnharness").is_dir():
        shutil.copytree(KIT / "src" / "nnharness", proj / ".claude" / "nnharness",
                        ignore=shutil.ignore_patterns("__pycache__"))
    (proj / "eval").mkdir()
    (proj / "eval/metrics.py").write_text("def acc():\n    return 1.0\n", encoding="utf-8")
    (proj / "train.py").write_text("print('base')\n", encoding="utf-8")
    (proj / "data/test").mkdir(parents=True)
    (proj / "data/test/secret.csv").write_text("y\n1\n", encoding="utf-8")
    (proj / ".env").write_text("SECRET_KEY=abc\n", encoding="utf-8")
    (proj / ".env.example").write_text("SECRET_KEY=placeholder\n", encoding="utf-8")
    (proj / ".gitignore").write_text("data/\nruns/\n.claude/state/\n__pycache__/\n.env\n", encoding="utf-8")
    cfg = json.loads((proj / ".claude/nn-training.json").read_text(encoding="utf-8"))
    cfg.update({
        "metric": {"name": "val/acc", "direction": "maximize", "select": "best"},
        "sealed_paths": ["data/test/**"],
        "frozen_paths": ["eval/metrics.py"],
        "min_free_disk_gb": 0,
        "remote": {"cap_usd": 1.0, "targets": {"paid": {"type": "ssh", "host": "x", "usd_per_hour": 1.0}}},
    })
    (proj / ".claude/nn-training.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    git(proj, "init", "-q")
    git(proj, "config", "user.name", "test")
    git(proj, "config", "user.email", "test@localhost")
    git(proj, "add", "-A")
    git(proj, "commit", "-q", "-m", "init")


def ask_hook(proj: Path, readonly: bool, tool: str, tool_input: dict, env_extra=None):
    hook = proj / ".claude" / "hooks" / ("nn_readonly.py" if readonly else "nn_guard.py")
    payload = json.dumps({"tool_name": tool, "tool_input": tool_input, "cwd": str(proj)})
    env = dict(os.environ, **(env_extra or {}))
    r = subprocess.run([PY, str(hook)], input=payload, text=True, capture_output=True, cwd=str(proj), env=env)
    if r.returncode == 0 and not r.stdout.strip():
        return "allow"
    if r.stdout.strip():
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"]
    return f"rc={r.returncode}"


def test_guard_fixes(tmp: Path):
    print("== 1. Guard & read-only integrity fixes ==")
    proj = tmp / "guard_proj"
    init_proj(proj)
    (proj / "runs/r1").mkdir(parents=True)
    (proj / "runs/r1/result.json").write_text('{"val/acc": 0.5}\n', encoding="utf-8")
    (proj / "runs/r1/manifest.json").write_text('{"run_id": "r1"}\n', encoding="utf-8")
    (proj / ".claude/state").mkdir(parents=True, exist_ok=True)
    (proj / ".claude/state/guard.log").write_text("deny\n", encoding="utf-8")
    (proj / ".claude/state/split-audits.jsonl").write_text("{}\n", encoding="utf-8")
    (proj / ".claude/nn-training.manifest.json").write_text("{}\n", encoding="utf-8")

    # Strip harness_paths to prove ALWAYS_HARNESS protects critical audit files even in older configs.
    cfg_p = proj / ".claude/nn-training.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg["harness_paths"] = [".claude/hooks/**", ".claude/nn-training.json"]
    cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    cases = [
        (False, "Write", {"file_path": str(proj / "runs/r1/result.json"), "content": "{}"}, "ask", "ended run Write result.json"),
        (False, "Edit", {"file_path": str(proj / "runs/r1/manifest.json"), "old_string": "r1", "new_string": "r2"}, "ask", "ended run Edit manifest.json"),
        (False, "Bash", {"command": "echo {} > runs/r1/result.json"}, "ask", "ended run Bash redirect"),
        (False, "Edit", {"file_path": str(proj / ".claude/state/guard.log"), "old_string": "deny", "new_string": ""}, "ask", "guard.log protected"),
        (False, "Write", {"file_path": str(proj / ".claude/state/split-audits.jsonl"), "content": ""}, "ask", "split-audits.jsonl protected"),
        (False, "Edit", {"file_path": str(proj / ".claude/nn-training.manifest.json"), "old_string": "{}", "new_string": "{}"}, "ask", "installer manifest protected"),
        (False, "Bash", {"command": "echo x > .git/nn-training-remote-ledger.jsonl"}, "ask", "shared git remote ledger protected"),
        (False, "Bash", {"command": "git stash pop"}, "ask", "git stash pop asks"),
        (False, "Bash", {"command": "git stash apply"}, "ask", "git stash apply asks"),
        (False, "Bash", {"command": "git merge other"}, "ask", "git merge asks"),
        (False, "Bash", {"command": "git cherry-pick abc"}, "ask", "git cherry-pick asks"),
        (False, "Bash", {"command": "git rebase main"}, "ask", "git rebase asks"),
        (False, "Bash", {"command": "git pull"}, "ask", "git pull asks"),
        (False, "Bash", {"command": "git revert abc"}, "ask", "git revert asks"),
        (False, "Bash", {"command": "cat .env"}, "ask", "main Bash cat .env asks"),
        (False, "Bash", {"command": "cat ~/.ssh/id_rsa"}, "ask", "main Bash cat ~/.ssh/id_rsa asks"),
        (True, "Bash", {"command": "python -m zipfile -e bad.zip ."}, "deny", "ro zipfile -e denied"),
        (True, "Bash", {"command": "python -m tarfile -e bad.tar ."}, "deny", "ro tarfile -e denied"),
        (True, "Bash", {"command": "python -m json.tool in.json eval/metrics.py"}, "deny", "ro json.tool 2-arg write denied"),
        (True, "Bash", {"command": "python -m venv eval"}, "deny", "ro python -m venv denied"),
        (True, "Bash", {"command": "python -m compileall eval"}, "deny", "ro python -m compileall denied"),
        (True, "Bash", {"command": "python -m pydoc -w train"}, "deny", "ro python -m pydoc -w denied"),
        (True, "Bash", {"command": "python -m http.server 8000"}, "deny", "ro http.server denied"),
        (True, "Bash", {"command": 'sqlite3 eval/metrics.py "create table t(x);"'}, "deny", "ro sqlite3 CLI write denied"),
        (True, "Bash", {"command": 'powershell -Command "iwr http://x -OutFile train.py"'}, "deny", "ro PS iwr -OutFile denied"),
        (True, "Bash", {"command": "python -c \"import builtins; getattr(builtins,'op'+'en')('eval/metrics.py','w').write('x')\""}, "deny", "ro getattr builtins open denied"),
        (True, "Bash", {"command": "cat .env"}, "deny", "ro Bash cat .env denied"),
        # Harmless look-alikes must remain allow
        (False, "Bash", {"command": "git stash list"}, "allow", "git stash list allowed"),
        (False, "Bash", {"command": "git stash show"}, "allow", "git stash show allowed"),
        (False, "Bash", {"command": "cat .env.example"}, "allow", "cat .env.example allowed"),
        (False, "Bash", {"command": "python train.py --output-dir runs/newrun -r 3"}, "allow", "trainer --output-dir new run allowed"),
        (True, "Bash", {"command": "python -m json.tool in.json"}, "allow", "ro json.tool stdout allowed"),
        (True, "Bash", {"command": "python -m zipfile -l a.zip"}, "allow", "ro zipfile -l allowed"),
        (True, "Bash", {"command": 'sqlite3 -readonly runs/s.db "select 1;"'}, "allow", "ro sqlite3 -readonly allowed"),
    ]
    for ro, tool, inp, want, label in cases:
        got = ask_hook(proj, ro, tool, inp)
        check(got == want, f"{label} (want={want}, got={got})")


def test_fail_closed_locking_and_chained(tmp: Path):
    print("== 2. Fail-closed expctl.locked() & fsynced/torn-mending chained() ==")
    lockf = tmp / "held.lock"
    lockf.write_bytes(b"")
    holder_code = (
        "import sys, time, pathlib; sys.path.insert(0, sys.argv[1]); import expctl\n"
        "with expctl.locked(pathlib.Path(sys.argv[2]), fail_closed=True):\n"
        "    print('LOCKED', flush=True)\n"
        "    time.sleep(2.5)\n"
    )
    p = subprocess.Popen([PY, "-c", holder_code, str(SCRIPTS), str(lockf)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        line = p.stdout.readline().strip()
        check(line == "LOCKED", f"lock holder acquired lock ({line!r})")
        raised = False
        try:
            with expctl.locked(lockf, wait=0.25, fail_closed=True):
                pass
        except TimeoutError:
            raised = True
        check(raised, "expctl.locked(..., fail_closed=True) raises TimeoutError instead of proceeding unlocked")
    finally:
        p.terminate()
        p.wait(timeout=5)

    chain_file = tmp / "receipt.jsonl"
    first_row = b'{"event": "start", "prev": ""}'  # missing trailing newline (simulated crash)
    chain_file.write_bytes(first_row)
    synced = []
    orig_fsync = os.fsync
    try:
        def spy_fsync(fd):
            synced.append(fd)
            return orig_fsync(fd)
        os.fsync = spy_fsync
        expctl.chained(chain_file, {"event": "end"})
    finally:
        os.fsync = orig_fsync
    rows, ok = expctl.ledger_rows(chain_file)
    check(len(rows) == 2 and ok and bool(synced),
          f"chained() mends missing newline, preserves hash chain, and fsyncs (rows={len(rows)}, ok={ok}, fsyncs={len(synced)})")


def test_shared_worktree_cap_and_idempotent_settle(tmp: Path):
    print("== 3. Shared worktree spending cap & idempotent settlement ==")
    main_repo = tmp / "cap_main"
    wt_repo = tmp / "cap_wt"
    init_proj(main_repo)
    git(main_repo, "worktree", "add", "-q", "-b", "wt-branch", str(wt_repo))
    try:
        p_main = nnremote.ledger_path(main_repo)
        p_wt = nnremote.ledger_path(wt_repo)
        check(p_main == p_wt and p_main.name == nnremote.REMOTE_SHARED,
              f"linked worktree shares spending ledger in git common dir ({p_main.name})")

        st = nnremote.settings(expctl.load_config(main_repo))
        usd1 = nnremote.reserve(main_repo, st, "run-1", "paid", 1.0, 0.75)
        check(usd1 == 0.75, f"main checkout reserved $0.75 under $1.00 cap ({usd1})")

        refused = False
        try:
            nnremote.reserve(wt_repo, st, "run-2", "paid", 1.0, 0.75)
        except nnremote.Refuse as e:
            refused = "cap does not cover" in str(e)
        check(refused, "linked worktree second $0.75 reservation refused against shared $1.00 cap")

        rows = nnremote.ledger(main_repo)
        check(bool(rows[0].get("reservation_id")), "reserve row carries unique reservation_id")

        first_settle = nnremote.settle_run(main_repo, "run-1", 0.25)
        replay_settle = nnremote.settle_run(wt_repo, "run-1", 0.99)
        bal = nnremote.committed(nnremote.ledger(main_repo))
        check(first_settle is True and replay_settle is False and abs(bal - 0.25) < 1e-9,
              f"idempotent settle charges once even across worktrees (first={first_settle}, replay={replay_settle}, bal={bal})")

        # Legacy migration check
        mig_repo = tmp / "cap_legacy"
        init_proj(mig_repo)
        leg = nnremote.legacy_ledger_path(mig_repo)
        leg.parent.mkdir(parents=True, exist_ok=True)
        leg.write_text('{"event": "reserve", "run": "old-1", "usd": 0.6}\n', encoding="utf-8")
        st_m = nnremote.settings(expctl.load_config(mig_repo))
        mig_refused = False
        try:
            nnremote.reserve(mig_repo, st_m, "new-1", "paid", 1.0, 0.5)
        except nnremote.Refuse as e:
            mig_refused = "cap does not cover" in str(e)
        check(mig_refused, "legacy .claude/state/remote-ledger.jsonl rows migrate before cap check")
    finally:
        subprocess.run(["git", "-C", str(main_repo), "worktree", "remove", "--force", str(wt_repo)],
                       capture_output=True)


def test_provenance_compare_d12_d14_pilot(tmp: Path):
    print("== 4. D11 provenance, compare checkpoints, D12 PID key, D14 installer, pilot identity ==")
    proj = tmp / "prov_proj"
    wt = tmp / "prov_wt"
    init_proj(proj)
    main_head = git(proj, "rev-parse", "HEAD")
    git(proj, "worktree", "add", "-q", "-b", "cand", str(wt))
    try:
        (wt / "train.py").write_text("print('candidate worktree change')\n", encoding="utf-8")
        git(wt, "commit", "-q", "-am", "candidate commit")
        wt_head = git(wt, "rev-parse", "HEAD")
        r = subprocess.run(
            [PY, str(SCRIPTS / "expctl.py"), "--root", str(proj), "launch",
             "--name", "wt-test", "--snapshot", "none", "--source-dir", str(wt),
             "--", PY, "-c", "print('ok')"],
            cwd=str(wt), capture_output=True, text=True
        )
        out = json.loads(r.stdout)
        check(out.get("ok"), f"expctl launch --source-dir <wt> succeeded ({out.get('error')})")
        if out.get("ok"):
            man = json.loads((proj / "runs" / out["run_id"] / "manifest.json").read_text(encoding="utf-8"))
            rec_commit = (man.get("snapshot") or {}).get("git", {}).get("commit")
            check(rec_commit == wt_head and rec_commit != main_head,
                  f"D11: manifest records worktree commit ({str(rec_commit)[:8]}) instead of main ({main_head[:8]})")
            # Wait briefly so supervisor exits cleanly before temp cleanup
            t0 = time.monotonic()
            while not (proj / "runs" / out["run_id"] / "exit.json").exists() and time.monotonic() - t0 < 10:
                time.sleep(0.1)

        # D11 copy snapshot hashes executed snapshot copy (matches expctl hash when unchanged)
        h_before = json.loads(subprocess.run(
            [PY, str(SCRIPTS / "expctl.py"), "--root", str(proj), "hash"], capture_output=True, text=True
        ).stdout)["source_hash"]
        rcopy = subprocess.run(
            [PY, str(SCRIPTS / "expctl.py"), "--root", str(proj), "launch",
             "--name", "copy-prov", "--snapshot", "copy", "--", PY, "-c", "print('ok')"],
            cwd=str(proj), capture_output=True, text=True
        )
        ocopy = json.loads(rcopy.stdout)
        check(ocopy.get("ok"), f"expctl launch --snapshot copy succeeded ({ocopy.get('error')})")
        if ocopy.get("ok"):
            mcopy = json.loads((proj / "runs" / ocopy["run_id"] / "manifest.json").read_text(encoding="utf-8"))
            check((mcopy.get("snapshot") or {}).get("source_hash") == h_before,
                  "D11: copy snapshot re-hash matches clean source hash exactly")
            t0 = time.monotonic()
            while not (proj / "runs" / ocopy["run_id"] / "exit.json").exists() and time.monotonic() - t0 < 10:
                time.sleep(0.1)

        # expctl compare missing-checkpoint warning & score provenance
        for grp, vals in (("a", (0.50, 0.51, 0.52)), ("b", (0.98, 0.99, 0.99))):
            for idx, v in enumerate(vals, 1):
                rd = proj / "runs" / f"20261204-00000{idx}-{grp}{idx}-aaaa"
                rd.mkdir(parents=True)
                (rd / "manifest.json").write_text(json.dumps({
                    "schema": 1, "run_id": rd.name, "name": grp, "seed": idx, "frozen_hash": "abc"
                }), encoding="utf-8")
                (rd / "result.json").write_text(json.dumps({
                    "state": "completed", "best": {"metric": "val/acc", "value": v, "ckpt": "nonexistent/ckpt.pt", "step": 10},
                    "duration_s": 10.0
                }), encoding="utf-8")
        cr = subprocess.run([PY, str(SCRIPTS / "expctl.py"), "--root", str(proj), "compare",
                             "--a", "name=a", "--b", "name=b"], capture_output=True, text=True)
        cout = json.loads(cr.stdout)
        check(any("checkpoint is missing on disk" in w for w in (cout.get("warnings") or []))
              and cout.get("score_provenance", {}).get("independently_scored") is False,
              f"expctl compare flags missing checkpoint and non-evaluator provenance ({cout.get('score_provenance')})")

        # D12 campaign PID reuse protection
        fake_st = {"status": "running", "pid": os.getpid(), "pid_start": 1.0, "pid_key": "stale-reused-key"}
        check(nnloop.campaign_alive(fake_st) is False, "D12: campaign_alive rejects reused PID with mismatched start/key")
        live_st = {"status": "running", "pid": os.getpid(),
                   "pid_start": expctl.proc_start_time(os.getpid()), "pid_key": expctl.proc_key(os.getpid())}
        check(nnloop.campaign_alive(live_st) is True, "D12: campaign_alive accepts live process with matching start/key")

        # bwrap cache vars present in nnloop.py
        nl_src = (SCRIPTS / "nnloop.py").read_text(encoding="utf-8")
        check(all(v in nl_src for v in ("CUDA_CACHE_PATH", "TORCHINDUCTOR_CACHE_DIR", "XDG_CACHE_HOME", "TRITON_HOME")),
              "nnloop bwrap environment sets CUDA_CACHE_PATH, TORCHINDUCTOR_CACHE_DIR, XDG_CACHE_HOME, TRITON_HOME")

        # D14 install.py prints full kit path to KICKOFF_PROMPT.md
        inst_target = tmp / "inst_target"
        inst_target.mkdir()
        ir = subprocess.run([PY, str(KIT / "install.py"), "--target", str(inst_target), "--python-cmd", PY],
                            capture_output=True, text=True)
        expected_kickoff = (KIT / "KICKOFF_PROMPT.md").as_posix()
        check(ir.returncode == 0 and expected_kickoff in ir.stdout and "stays in the kit folder" in ir.stdout,
              f"D14: install.py prints full KICKOFF_PROMPT.md kit path (rc={ir.returncode})")

        # Codex Rank 3: pilot identity mismatch refusal + incomplete seed panel handling
        pwork = tmp / "pilot_work"
        pwork.mkdir()
        (pwork / "pilot.json").write_text(json.dumps({
            "identity": {"task": "charlm", "runs": 6, "model": "sonnet"},
            "task": "charlm", "runs": 6, "model": "sonnet", "arm_runs": {}
        }), encoding="utf-8")
        pr = subprocess.run([PY, str(KIT / "benchmarks/pilot.py"), str(pwork), "--arms", "none", "--runs", "12"],
                            capture_output=True, text=True)
        check(pr.returncode != 0 and "does not match the current benchmark identity" in (pr.stderr + pr.stdout),
              f"Codex Rank 3: pilot.py refuses stale pilot.json on changed budget (rc={pr.returncode})")

        summary = pilot.summarize_arms({
            "score_seeds": [101, 102, 103],
            "arm_runs": {
                "new-1": {"test_scores": [1.70], "errors": ["seed 102 fail", "seed 103 fail"],
                          "scored_seeds": 1, "expected_seeds": 3, "complete": False,
                          "test_mean": None, "partial_mean": 1.70},
                "new-2": {"test_scores": [1.72, 1.73, 1.74], "errors": [],
                          "scored_seeds": 3, "expected_seeds": 3, "complete": True,
                          "test_mean": 1.73, "partial_mean": None},
            }
        }, ["new"])[0]
        check(summary["complete"] == 1 and summary["total"] == 2 and len(summary["incomplete"]) == 1
              and abs(summary["mean"] - 1.73) < 1e-9,
              f"Codex Rank 3: pilot summary isolates 1/3 partial seed panel as INCOMPLETE ({summary})")
    finally:
        subprocess.run(["git", "-C", str(proj), "worktree", "remove", "--force", str(wt)],
                       capture_output=True)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="nn-tier0-"))
    try:
        test_guard_fixes(tmp)
        test_fail_closed_locking_and_chained(tmp)
        test_shared_worktree_cap_and_idempotent_settle(tmp)
        test_provenance_compare_d12_d14_pilot(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nTier 0 regression summary: {PASS} PASS, {FAIL} FAIL")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
