#!/usr/bin/env python3
"""Regression tests for the issues found in the independent review (seeds, robustness, stop signalling,
snapshots, guard coverage, read-only subagents, selftest). Linux/macOS, CPU only, ~1 minute."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_kit as tk  # noqa: E402

PY = sys.executable
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


WORKER_TRAIN = r'''
import os, subprocess, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools"))
from runlog import RunLog
# a stand-in for a DataLoader worker: a child process in the same process group that dies on SIGTERM
worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
with RunLog(metric="val/acc", direction="maximize", total_steps=10000, heartbeat_every=0.2) as rl:
    for step in range(10000):
        time.sleep(0.02)
        if worker.poll() is not None:
            raise RuntimeError("DataLoader worker (pid %d) exited unexpectedly" % worker.pid)
        rl.log(step, **{"train/loss": 1.0 / (step + 1)})
        if rl.should_stop():
            p = rl.path("ckpt", "last.pt"); p.write_text(str(step)); rl.checkpoint(p, step=step)
            break
worker.terminate()
'''

STUDY = r'''
import os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools"))
from runlog import RunLog
class Study: study_name = "sweep-v1"
class Trial:
    def __init__(self, n): self.number, self.study, self.attrs = n, Study(), {}
    def set_user_attr(self, k, v): self.attrs[k] = v
for n in range(2):
    with RunLog.for_trial(Trial(n), metric="val/acc", direction="maximize", heartbeat_every=0.2) as rl:
        for step in range(25):
            time.sleep(0.2)
            rl.log(step, **{"val/acc": step / 25})
'''

RESUME = r'''
import os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools"))
from runlog import RunLog
d = sys.argv[1]; n = int(sys.argv[2])
with RunLog(run_dir=d, metric="val/acc", direction="maximize", heartbeat_every=0.2) as rl:
    for step in range(n):
        time.sleep(0.1)
        rl.log(step, **{"val/acc": 0.5})
'''


def guard(proj, tool, ti, cwd=None, mode=None):
    payload = {"tool_name": tool, "tool_input": ti, "cwd": str(cwd or proj), "session_id": "t"}
    if mode:
        payload["permission_mode"] = mode
    r = tk.guard_sh([PY, str(proj / ".claude/hooks/nn_guard.py")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)},
                    inp=json.dumps(payload))
    if not r.stdout.strip():
        return None
    return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"]


def readonly(proj, cmd):
    r = tk.sh([PY, str(proj / ".claude/hooks/nn_readonly.py")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)},
              inp=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(proj)}))
    return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout.strip() else None


def main():
    # resolved, as expctl resolves the project folder: a temporary folder may be named in a short form (Windows) or
    # through a link (macOS), and the checks below compare paths that expctl hands to a run
    tmp = Path(tempfile.mkdtemp(prefix="nnfix-")).resolve()
    proj = tk.setup(tmp)
    (proj / "worker_train.py").write_text(WORKER_TRAIN)
    (proj / "study.py").write_text(STUDY)
    (proj / "resume.py").write_text(RESUME)
    (proj / "envprobe.py").write_text("import os, sys; print('SEED', os.environ.get('EXP_SEED')); "
                                      "print('ROOT', os.environ.get('EXP_PROJECT_ROOT')); "
                                      "print('PP', os.environ.get('PYTHONPATH', '').split(os.pathsep)[0]); "
                                      "print('FOO', os.environ.get('NNFIX_FOO'))\n")
    print("project:", proj)

    # 1. seed export + mismatch alert
    a = tk.jout(tk.expctl(proj, "launch", "--name", "seed-ok", "--seed", "5", "--", PY, "train.py", "--steps", "10", "--seed", "5"))
    b = tk.jout(tk.expctl(proj, "launch", "--name", "seed-bad", "--seed", "7", "--", PY, "train.py", "--steps", "10"))
    probe = tk.jout(tk.expctl(proj, "launch", "--name", "envprobe", "--seed", "3", "--", PY, "envprobe.py",
                              env={"NNFIX_FOO": "bar"}))
    tk.wait_for(lambda: all(tk.state_of(proj, x["run_id"])[0] == "completed" for x in (a, b, probe)), 30)
    st = tk.jout(tk.expctl(proj, "status", "--no-gpu"))
    check(any("seed recorded by the run" in al and b["run_id"] in al for al in st["alerts"]), "seed mismatch is alerted")
    check(not any("seed recorded by the run" in al and a["run_id"] in al for al in st["alerts"]), "matching seed is not alerted")
    log = (proj / probe["run_dir"] / "stdout.log").read_text()
    check("SEED 3" in log and f"ROOT {proj}" in log, "EXP_SEED and EXP_PROJECT_ROOT exported")
    check(f"PP {proj / probe['run_dir'] / 'src'}" in log, "snapshot copy is first on PYTHONPATH")

    # 2. tmux carries the full environment (if tmux exists)
    if shutil.which("tmux"):
        t = tk.jout(tk.expctl(proj, "launch", "--name", "tmux.env", "--via", "tmux", "--", PY, "envprobe.py",
                              env={"NNFIX_FOO": "bar"}))
        tk.wait_for(lambda: tk.state_of(proj, t["run_id"])[0] == "completed", 30)
        tlog = (proj / t["run_dir"] / "stdout.log").read_text()
        man = json.loads((proj / t["run_dir"] / "manifest.json").read_text())
        check("FOO bar" in tlog and not (proj / t["run_dir"] / ".launch-env.json").exists(),
              "tmux run sees the launch environment; env file removed")
        check("." not in man.get("tmux_session", ".") , "tmux session name sanitised")
    else:
        print("SKIP tmux not installed")

    # 3. corrupt run directory does not break status, guard or session hook
    bad = proj / "runs" / "zz-corrupt"
    bad.mkdir(parents=True)
    (bad / "manifest.json").write_text("[1, 2, 3]")
    (bad / "heartbeat.json").write_text(json.dumps({"ts": time.time(), "best": [1, 2], "latest": "x"}))
    r = tk.expctl(proj, "status", "--no-gpu")
    check(r.returncode == 0 and any("zz-corrupt" in al for al in json.loads(r.stdout)["alerts"]),
          "status survives a corrupt run directory and reports it")

    # 4. study runner stays alive through its trials' heartbeats (stale threshold is 3 s in tests)
    s = tk.jout(tk.expctl(proj, "launch", "--name", "study", "--", PY, "study.py"))
    time.sleep(6)
    stt, _ = tk.state_of(proj, s["run_id"])
    check(stt == "running", f"study runner reported running while trials log elsewhere (got {stt})")
    tk.wait_for(lambda: tk.state_of(proj, s["run_id"])[0] == "completed", 30)

    # 5. resume in place: the old result is archived, the live run is not "completed"
    rdir = proj / "runs" / "zz-resume"
    tk.sh([PY, "resume.py", str(rdir), "3"], cwd=proj)
    check(json.loads((rdir / "result.json").read_text())["state"] == "completed", "first segment completed")
    p2 = subprocess.Popen([PY, "resume.py", str(rdir), "40"], cwd=proj)
    time.sleep(1.5)
    stt, _ = tk.state_of(proj, "zz-resume")
    check(stt == "running" and list(rdir.glob("result.prev-*.json")), f"resumed run is live and old result archived ({stt})")
    p2.wait(timeout=30)

    # 6. graceful stop reaches the trainer only, not its worker processes
    w = tk.jout(tk.expctl(proj, "launch", "--name", "workers", "--", PY, "worker_train.py"))
    tk.wait_for(lambda: tk.state_of(proj, w["run_id"])[0] == "running", 20)
    time.sleep(1)
    stp = tk.jout(tk.expctl(proj, "stop", w["run_id"], "--wait", "30s", timeout=60))
    res = json.loads((proj / w["run_dir"] / "result.json").read_text())
    check(stp.get("final_state") == "interrupted" and res["state"] == "interrupted" and res.get("last_ckpt"),
          f"graceful stop with live worker processes -> interrupted with checkpoint ({stp.get('final_state')}, {res['state']})")

    # 7. sealed data never enters a snapshot
    snap = proj / a["run_dir"] / "src"
    check((snap / "data" / "train.csv").exists() and not (snap / "data" / "test").exists(),
          "snapshot contains training data but not the sealed test split")

    # 8. launch reports a command that cannot start
    bad_launch = tk.expctl(proj, "launch", "--name", "nostart", "--", "/nonexistent/binary")
    out = json.loads(bad_launch.stdout)
    check(bad_launch.returncode != 0 and not out["ok"] and "could not start" in out.get("error", ""),
          "launch reports a command that cannot start")

    # 9. guard coverage and false positives
    E = ".claude/skills/nn-training/scripts/expctl.py"
    cases = [
        ("kill with no harness runs live", "Bash", {"command": "kill 4242"}, None, None, "ask"),
        ("scancel always asks", "Bash", {"command": "scancel 1234"}, None, None, "ask"),
        ("cwd-relative sealed read", "Bash", {"command": "cat test/labels.csv"}, proj / "data", None, "deny"),
        ("cwd-relative sweep", "Bash", {"command": "find . -name '*.csv'"}, proj / "data", None, "ask"),
        ("git -C push --force", "Bash", {"command": "git -C . push --force origin main"}, None, None, "ask"),
        ("any git push asks", "Bash", {"command": "git push origin main"}, None, None, "ask"),
        ("git checkout rev -- path", "Bash", {"command": "git checkout HEAD -- train.py"}, None, None, "ask"),
        ("a change of branch writes no file that the guard keeps", "Bash",
         {"command": "git checkout main; git checkout -b eval-fix; git restore --staged train.py"}, None, None, None),
        # were None: the checkout of every file with an option in front or by another spelling of "all of them",
        # git by its other names, and restore where --staged does not stand alone
        *[(f"git puts files back: {c}", "Bash", {"command": c}, None, None, "ask") for c in (
            "git checkout -q .", "git checkout -q HEAD -- .", "git checkout ./", "git checkout HEAD '*.py'",
            "git checkout HEAD :/", "git checkout --force", "GIT checkout .", "git.exe reset --hard",
            "git restore -SW eval/metrics.py")],
        # the last three were None: a forced clean was read with its -f in the first group of letters only
        *[(f"git deletes what it does not track: {c}", "Bash", {"command": c}, None, None, "ask") for c in (
            "git clean -fd", "git clean -d -f", "git clean --force", "git clean -x -d --force src")],
        ("a clean that only lists", "Bash", {"command": "git clean -n -d; git clean --dry-run"}, None, None, None),
        ("a branch in brackets and behind an option, a branch that follows another", "Bash",
         {"command": "(git checkout main); git checkout -q main; git checkout -t origin/feature"}, None, None, None),
        ("the index alone", "Bash", {"command": "git restore --staged eval/metrics.py"}, None, None, None),
        # round 9 asks about a patch that is applied, not about git am's two forms that apply none
        ("git am shows the patch it is at, and its help", "Bash",
         {"command": "git am --show-current-patch; git am -h; git am --show-current-patch=diff"}, None, None, None),
        ("git am applies a patch", "Bash", {"command": "git am --show-current-patch; git am fix.mbox"}, None, None, "ask"),
        # From the second reading of 20 November 2026: git's --help-all is its help too (was "ask" for a day, when an
        # option's name got its end). An option that only starts like one of these is another one, a check that the
        # same line takes back applies the patch (were None), and patch.exe in capitals is patch
        ("git's --help-all applies nothing", "Bash", {"command": "git am --help-all; git apply --help-all"}, None, None, None),
        *[(f"a patch is applied: {c}", "Bash", {"command": c}, None, None, "ask") for c in (
            "git am --help-me fix.mbox", "git apply --check-only fix.patch", "git apply --check --no-check fix.patch",
            "git apply --stat --no-stat fix.patch", "Patch.Exe -p1 -i fix.patch")],
        ("chained command is not the final eval", "Bash",
         {"command": "NN_UNSEAL_TEST=1 python eval/final.py && cat data/test/labels.csv"}, None, None, "deny"),
        ("quoted note with -> is not a write", "Bash",
         {"command": f"python3 {E} launch --name a --note 'lr 3e-4 -> 1e-3' -- python train.py"}, None, None, None),
        ("worktree copy of sealed data", "Read",
         {"file_path": str(proj / ".claude/worktrees/w1/data/test/labels.csv")}, None, None, "deny"),
        ("bypassPermissions turns ask into deny", "Bash", {"command": "kill 4242"}, None, "bypassPermissions", "deny"),
        ("tmux send-keys C-c", "Bash", {"command": "tmux send-keys -t exp C-c"}, None, None, "ask"),
    ]
    for label, tool, ti, cwd, mode, want in cases:
        got = guard(proj, tool, ti, cwd=cwd, mode=mode)
        check(got == want, f"guard: {label} -> {got} (want {want})")
    live = tk.jout(tk.expctl(proj, "launch", "--name", "live", "--", PY, "train.py", "--steps", "3000", "--sleep", "0.02", "--seed", "9"))
    tk.wait_for(lambda: tk.state_of(proj, live["run_id"])[0] == "running", 20)
    for label, cmd, want in [
        ("uv run without --frozen while live", "uv run python x.py", "ask"),
        ("uv run --frozen while live", "uv run --frozen python x.py", None),
        ("shell write into a live run dir", f"echo x > {live['run_dir']}/notes.txt", "ask"),
        # was None: the file an output option names is written, whatever the program is called
        ("output option into a live run dir", f"python score.py --out {live['run_dir']}/score.json", "ask"),
        ("output option beside a live run dir", f"python score.py --ckpt {live['run_dir']}/last.pt --out score.json", None),
    ]:
        got = guard(proj, "Bash", {"command": cmd})
        check(got == want, f"guard: {label} -> {got} (want {want})")
    tk.expctl(proj, "stop", live["run_id"], "--wait", "30s", timeout=60)
    # unreadable config -> ask on writes, reads still allowed
    cfgp = proj / ".claude/nn-training.json"
    good = cfgp.read_text()
    cfgp.write_text("{ not json")
    check(guard(proj, "Bash", {"command": "ls"}) == "ask", "unreadable config: shell commands ask")
    check(guard(proj, "Read", {"file_path": str(cfgp)}) is None, "unreadable config: reads still allowed")
    cfgp.write_text(good)

    # 10. read-only subagent hook
    for cmd, want in [(f"python3 {E} status --brief", None), (f"python3 {E} launch --name x -- python t.py", "deny"),
                      (f"python3 {E} final-eval -- --ckpt runs/x/best.pt", "deny"),
                      ("tail -n 50 runs/x/stdout.log", None), ("echo hi > notes.md", "deny"),
                      ("python3 -c \"open('x.txt','w').write('1')\"", "deny"), ("git commit -m x", "deny"),
                      # were None: programs that write the file they name, and pathlib's one-argument forms
                      ("touch notes.md", "deny"), ("patch train.py fix.diff", "deny"),
                      ("python3 -c \"from pathlib import Path; Path('a').replace('b')\"", "deny"),
                      ("ls *(e:'rm x.txt':)", "deny"),
                      # were None (found by tests/test_guard_live.py): a redirection behind a descriptor, sed's long
                      # option, find's -delete, a formatter, the text of a trap
                      ("ls 2> err.txt", "deny"), ("sed --in-place s/a/b/ train.py", "deny"),
                      ("find . -name '*.pyc' -delete", "deny"), ("black .", "deny"), ("trap 'rm x.txt' EXIT", "deny"),
                      ("ls 2>/dev/null; python3 x.py 2>&1 | tail -n 3", None),
                      ("grep -n \"\\.replace(\" train.py", None), ("black --check .", None),
                      ("pip list | grep -o install", None),
                      # were None (the review of round 7): a program's name in capitals, perl's -i apart from its
                      # letters, a formatter behind a runner, the code flag in a group, a command that program text
                      # hands to a shell, git's checkout with an option in front
                      ("RM x.txt", "deny"), ("perl -p -i -e 's/a/b/' train.py", "deny"), ("uvx ruff format .", "deny"),
                      ("python3 -m black .", "deny"), ("bash -ce 'rm x.txt'", "deny"),
                      ("python3 -c \"import os; os.system('rm x.txt')\"", "deny"), ("git checkout -q .", "deny"),
                      ("black --version; isort -c .; python3 -O x.py; ls -lo train.py", None),
                      ("git diff --no-index a b; perl -ne 'print if /acc/' train.py", None),
                      # were None (round 9): an archive unpacked, a write from inside a program of awk or of a
                      # language that the guard keeps no list of, sponge, a command behind env -C <folder>
                      ("tar -xf bundle.tar -C sub", "deny"), ("unzip -o bundle.zip -d sub", "deny"),
                      ("awk '{print > \"out.txt\"}' train.py", "deny"),
                      ("node -e \"require('fs').writeFileSync('out.txt', 'x')\"", "deny"),
                      ("python3 x.py | sponge out.txt", "deny"), ("env -C sub touch notes.md", "deny"),
                      ("python3 -c \"import shutil; shutil.unpack_archive('b.zip', 'sub')\"", "deny"),
                      ("tar -tf bundle.tar; unzip -l bundle.zip; awk '{print $1}' train.py", None),
                      ("node -e \"console.log(require('fs').readFileSync('train.py','utf8'))\"", None),
                      ("python3 -c \"import sqlite3; print(sqlite3.connect('runs/s.db').execute('select 1').fetchall())\"",
                       None),
                      # were "deny" for a day (a fresh reader's reading of round 9): a file printed out of an archive,
                      # a write to the screen, a folder or a file with the name of a language or of a .NET stream, a >
                      # in the text that the shell's printf is given
                      ("tar -xOf runs/a.tar.gz config.json; 7z e -so runs/a.7z config.json", None),
                      ("tar -xf runs/a.tar.gz --to-stdout config.json | head -n 20", None),
                      ("node -e \"process.stdout.write(require('fs').readFileSync('train.py', 'utf8'))\"", None),
                      ("grep -rn \"writeFile(\" node/; cat src/io/filestream.py; grep -c StreamWriter train.py", None),
                      ("printf 'epoch -> loss\\n' | awk '{print $1}'", None),
                      ("ruby -e '$stderr.write \"x\"; STDOUT.write(File.read(\"train.py\"))'", None),
                      ("unzip -lv bundle.zip; cpio -itv < bundle.cpio; tar -O -xf bundle.tar a.txt", None),
                      ("tar -xof bundle.tar", "deny"), ("tar -xOf bundle.tar config.json; tar -xf bundle.tar", "deny"),
                      ("nodejs -e \"require('fs').writeFileSync('out.txt', 'x')\"", "deny"),
                      ("[IO.StreamWriter]::new('out.txt')", "deny"),
                      # the letters of a folder's name are no letters that list or print
                      ("tar -xf bundle.tar -COUT", "deny"), ("unzip -o bundle.zip -dout", "deny"),
                      ("cpio -i -Dout < bundle.cpio", "deny"),
                      # were "deny" for a day (a second fresh reader's reading of round 9): a file's ending that is a
                      # language's name, a call that makes no file, awk's write to the screen
                      ("grep -n \"copy(\" web/index.php; grep -rn \"unlink(\" --include=*.php src", None),
                      ("node -e \"console.log(require('crypto').createHash('md5').update('x').digest('hex'))\"", None),
                      ("awk '$3 > 5 {print \"high: \" $0 > \"/dev/stderr\"}' runs/x/stdout.log", None),
                      ("php -r \"copy('web/index.php', 'out.php');\"", "deny"),
                      ("awk '{print > \"/dev/stderr\"; print > \"out.txt\"}' train.py", "deny"),
                      ("7z X bundle.7z -osub", "deny"),
                      # were None until 19 November (a comparison of round 8's guard with this one): a word ends at
                      # the sign that ends its command as well as at a blank. And were "deny": a file printed out of
                      # an archive in front of such a sign, the shell's printf in front of a pipe into awk
                      ("cat bundle.tar | tar x; echo done", "deny"), ("(cat fix.patch | patch)", "deny"),
                      ("tar x<bundle.tar", "deny"), ("patch<fix.patch", "deny"), ("cat fix.patch | patch|tail -3", "deny"),
                      ("awk '{ print $1 |& \"sort\" }' train.py", "deny"),
                      ("tar -xf bundle.tar -O; echo done; 7z e bundle.7z -so|head -3", None),
                      ("printf 'x\\n' | awk '{print $1}' train.py 2>&1 | tail -5", None),
                      ("printf 'x\\n' | sort | awk '{print $1}' train.py 2>/dev/null", None),
                      # were None until 20 November (the reading of that day): a program's name with .exe, as a
                      # shell on Windows may write it, is that program
                      ("touch.exe notes.md", "deny"), ("patch.exe -p1 -i fix.patch", "deny"), ("black.exe .", "deny"),
                      ("install.exe -m 644 x.py sub/y.py; ruff.exe format .", "deny"),
                      ("ruff.exe format .", "deny"), ("isort.exe .", "deny"),  # each alone (the second reading)
                      ("black.exe --check .; ruff.exe format --diff .; ls touch.exe", None),
                      # were None until 21 November (the repair of that day): a program's name in quotes, put
                      # together from quoted pieces or behind a path with backslashes is that program for these
                      # rules too, wherever a command may start and whatever sign ends its word
                      ("'touch' notes.md", "deny"), ("\"rm\" notes.md", "deny"), ("t'ou'ch notes.md", "deny"),
                      ("C:\\msys64\\usr\\bin\\touch.exe notes.md", "deny"),
                      ("C:\\msys64\\usr\\bin\\patch.exe -p1 -i fix.patch", "deny"),
                      ("C:\\msys64\\usr\\bin\\tar.exe -xf bundle.tar", "deny"),
                      ("\"C:/Program Files/Git/usr/bin/touch.exe\" notes.md", "deny"),
                      ("'touch.exe' notes.md", "deny"), ("\"TOUCH.EXE\" notes.md", "deny"),
                      ("'TOUCH' notes.md", "deny"), ("C:\\msys64\\usr\\bin\\TOUCH.EXE notes.md", "deny"),
                      ("'install' -m 644 x.py sub/y.py", "deny"),
                      ("C:\\msys64\\usr\\bin\\install.exe -m 644 x.py sub/y.py", "deny"),
                      ("'black' .", "deny"), ("C:\\Python311\\Scripts\\black.exe .", "deny"),
                      ("'tar' -xf bundle.tar", "deny"), ("'git' commit -m x", "deny"), ("'kill' 123", "deny"),
                      ("ls; 'touch' notes.md", "deny"), ("ls | 'touch' notes.md", "deny"),
                      ("ls && \"rm\" notes.md", "deny"), ("X=1;'touch' notes.md", "deny"),
                      ("echo $('touch' notes.md)", "deny"), ("echo \"$('touch' notes.md)\"", "deny"),
                      ("echo notes.md | xargs \"rm\"", "deny"),
                      ("cmd /c C:\\msys64\\usr\\bin\\touch.exe notes.md", "deny"),
                      ("bash -c \"'touch' notes.md\"", "deny"),
                      ("bash -c 'C:\\msys64\\usr\\bin\\touch.exe notes.md'", "deny"),
                      ("powershell -c \"& 'touch' notes.md\"", "deny"), ("uv run 'touch' notes.md", "deny"),
                      ("& 'touch' notes.md", "deny"), ("& \"C:\\msys64\\usr\\bin\\touch.exe\" notes.md", "deny"),
                      ("'patch'; ls", "deny"), ("('patch')", "deny"), ("'patch'<fix.patch", "deny"),
                      ("'patch'|cat", "deny"), ("'patch'", "deny"),
                      ("C:\\msys64\\usr\\bin\\patch.exe; ls", "deny"), ("(C:\\msys64\\usr\\bin\\patch.exe)", "deny"),
                      ("C:\\msys64\\usr\\bin\\patch.exe<fix.patch", "deny"),
                      ("C:\\msys64\\usr\\bin\\patch.exe|cat", "deny"),
                      # and a quoted word in a program's text, in a list that a variable is set to, in a variable's
                      # value or behind another program's /c is no command: these passed before, and the reading
                      # that sees the names above lets them pass (the plain form would refuse the first three)
                      ("python -c \"print(\\\"a > b\\\")\"", None),
                      ("python -c 'd = {}; print(d.get(\"patch\"))'", None),
                      ("python -c \"import json; print(json.load(open('runs/x/meta.json')).get('install'))\"", None),
                      ("python -c \"import json; d = json.load(open('runs/x/meta.json')); "
                       "'install' in d and print(d['install'])\"", None),
                      ("bash -c \"python -c \\\"d = {}; print(d.get('patch'))\\\"\"", None),
                      ("steps=(train \"install\"); echo \"${steps[@]}\"", None),
                      ("ls runs/x; out=\"runs/x/install\"", None),
                      ("$s = Get-Content runs\\x\\log.txt -Raw; $s.Contains('rm')", None),
                      ("find /c \"install\" runs\\x\\log.txt", None),
                      ("& \"C:\\Program Files\\Git\\usr\\bin\\head.exe\" -n 5 runs\\x\\log.txt; "
                       ".\\.venv\\Scripts\\python.exe -c \"print('touch')\"", None),
                      # From a fresh reader's reading of that repair, the same day. Were "deny" in its first form: a
                      # command line in quotes behind cmd's /c or /k, and an argument of the command whose output a
                      # variable gets (each was named after the last part of its last path)
                      ("cmd.exe /c \"type runs\\x\\patch\"", None), ("cmd /k \"dir C:\\tools\\kill\"", None),
                      ("cmd /c \"type C:/Program Files/app/install\"", None),
                      ("n=$(echo \"rm\"); echo $n", None), ("b=$(basename \"runs/x/install\"); echo \"$b\"", None),
                      # (had no row: a list's first item, a text with a blank where a command may start, which is
                      # no name, and a bracket behind a name in program text that stands in no quotes)
                      ("files=( \"install\" train ); echo \"${files[@]}\"", None),
                      ("\"install finished\" | Out-Host", None),
                      ("python - <<'EOF'\nd = {}\nprint(d.get(\"install\"))\nEOF", None),
                      # and behind cmd's /c a program's path in quotes with a blank is still that program
                      ("cmd /c \"C:\\Program Files\\Git\\usr\\bin\\touch.exe\" notes.md", "deny"),
                      # places where a command starts that had no row: behind {, in backticks, behind a lone &, in
                      # the text of eval, of trap and of iex, behind a word that sets a variable, behind a
                      # wrapper's option with a value, behind cmd's /k
                      ("{ 'touch' notes.md; }", "deny"), ("echo `'touch' notes.md`", "deny"),
                      ("ls & 'touch' notes.md", "deny"), ("eval \"'touch' notes.md\"", "deny"),
                      ("trap \"'touch' notes.md\" EXIT", "deny"), ("iex \"& 'touch' notes.md\"", "deny"),
                      ("X=1 'touch' notes.md", "deny"), ("sudo -u me 'touch' notes.md", "deny"),
                      ("cmd /k C:\\msys64\\usr\\bin\\touch.exe notes.md", "deny"),
                      # were None in that form too, as before that day: the command behind a list that is closed,
                      # and in a list's bracket behind a word that leads to a command (PowerShell runs that
                      # bracket). And a bracket in a default or behind a backslash is a part of the value: the
                      # command behind it stays refused
                      ("a=(x) 'touch' notes.md", "deny"), ("steps=(wsl 'touch' notes.md)", "deny"),
                      ("X=${v:-(} 'touch' notes.md", "deny"), ("X=a\\(b 'touch' notes.md", "deny"),
                      # from the reading of that repair (21 November): behind cmd's /c a quoted text with a blank
                      # that ends the command is a line of commands (were "deny" in the repair's first form, as the
                      # programs install, touch and patch), and /C is /c to cmd (was None)
                      ("cmd /c \"type notes\\install\"", None), ("cmd /c \"type C:\\x\\touch.exe\"", None),
                      ("cmd /c \"python train.py --out runs\\touch\"", None),
                      ("cmd /c \"type docs\\patch\" | findstr x", None),
                      ("cmd /C \"C:\\Program Files\\Git\\usr\\bin\\touch.exe\" notes.md", "deny"),
                      ("cmd /C tar -xf bundle.tar", "deny"), ("cmd /K tar -tf bundle.tar", None),
                      # (what that costs, a reader's finding of 24 November: the capital letter starts a command
                      # behind any program, as the small one did before, because a line may name cmd in ways that
                      # no rule knows. So a bare word behind another program's /C is read as a command: these two
                      # count lines and list a folder, and are refused as writes. Were None until 21 November;
                      # with the word in quotes, as in the row with find /c above, they pass)
                      ("find /C install log.txt", "deny"), ("dir /C install", "deny"),
                      # from the reading of the two repairs joined (21 November; had no row: with either test
                      # taken out of the guard, every row passed): behind cmd's /c a quoted text with a blank is
                      # read as the program where an argument follows it, though no separator stands before its
                      # blank, and where its first blank stands inside a path, though nothing follows it
                      ("cmd /c \"my tools\\touch.exe\" notes.md", "deny"),
                      ("cmd /c \"C:\\Program Files\\Git\\usr\\bin\\patch.exe\"", "deny"),
                      # (and the smaller parts of the first of the two tests, which had no row either: a < behind
                      # the text makes it the program, and a bracket that closes or a ; ends its command, as & and |
                      # do; and the test before the two, which had none: a text without a blank is no line of
                      # commands, so a path with backslashes that nothing follows is the program there as well)
                      ("cmd /c \"my tools\\touch.exe\" < notes.md", "deny"),
                      ("v=$(cmd /c \"type runs\\x\\patch\")", None),
                      ("cmd /c \"type docs\\patch\"; echo done", None),
                      ("cmd /c C:\\tools\\touch.exe", "deny"),
                      # (were None until 29 November: an argument behind a redirection of what the program writes
                      # is an argument still, and the look behind the text had ended at the redirection)
                      ("cmd /c \"my tools\\touch.exe\" 2>nul notes.md", "deny"),
                      ("cmd /k \"my tools\\touch.exe\" 2> nul notes.md", "deny"),
                      ("cmd /c \"my tools\\touch.exe\" 2>&1 notes.md", "deny"),
                      # (and with nothing but a redirection behind it the text stays a line of commands: the
                      # redirection is passed over with its target, which is no argument)
                      ("cmd /c \"type docs\\patch\" 2>nul", None),
                      ("v=$(cmd /c \"type runs\\x\\patch\" 2>nul)", None),
                      # were None until 29 November (two points that the readings of 21 November left open): a
                      # text that the line hands to a shell is a line of its own as it stands, so the rule for
                      # signals sees kill right behind the quote, and a write one shell further in is read
                      ("bash -c 'kill 123'", "deny"), ("sh -c \"kill 123\"", "deny"), ("eval 'kill 123'", "deny"),
                      ("trap 'kill 123' EXIT", "deny"), ("cmd /c \"kill 123\"", "deny"),
                      ("powershell -Command \"kill 123\"", "deny"), ("bash -c 'pkill python'", "deny"),
                      ("bash -lc 'killall python'", "deny"), ("bash -c -- 'kill 123'", "deny"),
                      ("bash -c \"bash -c 'kill 123'\"", "deny"),
                      ("bash -c \"bash -c 'touch notes.md'\"", "deny"),
                      # three levels deep, which is as deep as the main session's rules read, and no deeper: with
                      # every level a line, 3,000 brackets inside one another took these rules past the guard's
                      # limit of time, to the timer's question (0.4 seconds with that end, 0.3 before the repair)
                      ("bash -c \"bash -c \\\"bash -c 'kill 123'\\\"\"", "deny"),
                      ("echo " + "$(echo " * 3000 + "x" + ")" * 3000, None),
                      # and a word that a line searches for or prints is no line: these passed before, and pass
                      # (a quote that started a command for that rule would refuse all four, and a look at the
                      # start of every text behind an option that may hold code the third)
                      ("grep \"kill\" runs/x/log.txt", None), ("echo \"kill switch\"", None),
                      ("grep -n -E \"kill|oom\" runs/x/train.py", None),
                      ("bash -c 'grep \"kill\" runs/x/log.txt'", None),
                      # a handed text is a line as it stands only where the line names its shell for certain: by
                      # the shell's whole word, with a path at most before it, or by an eval, trap or iex where a
                      # command starts, and with the text's own word on that word's line. So these are refused,
                      # as the rows above are ...
                      ("find scripts -name \"*.sh\" -exec sh -c 'kill 1' \\;", "deny"),
                      ("timeout 5 bash -c 'kill 1'", "deny"), ("x=1; eval 'kill 1'", "deny"),
                      ("\"C:\\Program Files\\Git\\bin\\bash.exe\" -c 'kill 1'", "deny"),
                      ("C:\\msys64\\usr\\bin\\bash.exe -c 'kill 1'", "deny"),
                      # ... and these pass, as they did before: a word that only ends like a shell's name, eval as
                      # an argument or as a pattern, and a search on the line behind a shell's or an eval's. With
                      # every text behind a word that ends like a shell's name a line, on whatever line its flag
                      # stands, all seven are refused
                      ("grep -rn --include=\"*.sh\" -e \"kill\" scripts/", None),
                      ("find scripts -name \"*.sh\" -exec grep -c \"kill\" {} +", None),
                      ("grep -w -e eval -e \"kill\" runs/x/log.txt", None),
                      ("python train.py --mode eval\ngrep -c \"kill\" runs/x/log.txt", None),
                      ("python train.py --mode eval  # val split\ngrep -c \"kill\" runs/x/log.txt", None),
                      ("bash -c 'echo a'\ngrep -c \"kill\" runs/x/log.txt", None),
                      ("eval echo a\ngrep -c \"kill\" runs/x/log.txt", None),
                      # (a text counts by the line of its own word, not of its flag, and each eval, trap or iex
                      # by where it stands itself. These three were "deny" in the first form of this rule, of the
                      # same day: the words behind a flag run on into the next line, where kill is the third
                      # that is no option, and one eval or trap where a command starts counted for every such
                      # word of the text, also for one that a search names)
                      ("bash -e -c 'python train.py'\ngrep \"kill\" runs/x/log.txt", None),
                      ("trap 'echo interrupted' INT\ngrep -n -e eval -e \"kill\" train.log", None),
                      ("eval \"$(conda shell.bash hook)\"\ngrep -n -e eval -e \"kill\" train.log", None),
                      # (and these stay refused: a text on its shell's line with a line behind it, one on the
                      # next line behind the backslash that joins the two, and an eval or a trap where a command
                      # starts on the line behind one that an argument or a search names)
                      ("bash -e -c 'kill 1'\nls runs", "deny"),
                      ("bash -c -- \\\n'kill 1'", "deny"),
                      ("python train.py --mode eval\neval 'kill 1'", "deny"),
                      ("grep -n -e eval -e \"x\" train.log\ntrap 'kill 1' EXIT", "deny"),
                      # (what that still costs: a search for a shell's own name where a text of its line starts
                      # with kill behind a flag that the guard takes for a shell's, -e, -c, -E and their like,
                      # wherever the name stands before it. Were None)
                      ("grep -w -e bash -e \"kill\" runs/x/log.txt", "deny"),
                      ("grep -w bash -E \"kill|oom\" log.txt", "deny"),
                      ("grep -n -e cmd -e \"kill\" x.py", "deny"),
                      # were None until 29 November too: a sign that the line quotes is one of eval's words, as
                      # one behind a backslash is; a redirection among them is no word and does not end them (a
                      # number before it is read both ways); and the words behind a bracket, or behind backticks
                      # with such a sign in them, are eval's still
                      ("eval : ';' 'kill 123'", "deny"), ("eval : \"&&\" 'touch notes.md'", "deny"),
                      ("eval 2>&1 'touch notes.md'", "deny"), ("eval 2> /dev/null 'kill 123'", "deny"),
                      ("eval $(echo : | cat) 'kill 123'", "deny"), ("eval `echo : | cat` 'kill 123'", "deny"),
                      ("eval <(echo :) 'kill 123'", "deny"),
                      # (a line's end in brackets or in backticks is none of the line's own and does not end
                      # them. Were None as well, both. And where a quote of the line does not close, the words
                      # up to the first sign that lex() shows count besides all that follows eval, which cannot
                      # be read past that quote: passed before that day, and in the first form of this reading)
                      ("eval $(echo a\necho b) 'kill 123'", "deny"),
                      ("eval `echo a\necho b` 'kill 123'", "deny"),
                      ("eval ls sub bash -c 'kill 1' & echo \"it's", "deny"),
                      # and eval's words end with its command: at the line's own sign, at the bracket around it
                      # and at the line's end. The four passed until that day, when a text that is handed on was
                      # no line here. With the repair above and eval's words read as they were, the first is
                      # "deny": a quoted word of a later line is read as a command of eval's. So are the second
                      # and the third (there with a sign behind a backslash on the line, so that all that
                      # follows eval counts) where an eval that is an argument counts as a shell too: two things
                      # hold these two. The fourth is the bracket that closes around eval
                      ("eval echo a\necho 'kill switch'", None),
                      ("python train.py --mode eval --ckpt runs/x/best.pt\necho \"kill switch\"", None),
                      ("python train.py --mode eval --ckpt runs/x/best.pt | grep \"loss\\|acc\"; "
                       "echo \"kill switch\"", None),
                      ("(eval echo a); (echo 'kill switch')", None),
                      # (a ; ends them also where a redirection stands right behind it, in one sign with it)
                      ("eval echo a;>&2 echo 'kill switch'", None),
                      # (they end where a comment stands behind them, which hid the line's end, and a quote in
                      # the comment is no quote; at a sign behind two backslashes, of which the first is the
                      # second one's; and a backtick in single quotes opens no command, so the ; behind it ends
                      # them, as it does behind a line's end in quotes, which is a letter of its word)
                      ("eval echo a # it's a note\necho 'kill switch'", None),
                      ("eval echo a\\\\; echo 'kill switch'", None),
                      ("eval echo '`'; echo 'kill switch'", None),
                      ("eval echo \"a\nb\"; echo 'kill switch'", None),
                      # (and a backtick holds a sign only where a later one of the text closes its command, and
                      # one behind a backslash opens none, in double quotes too. All four were "deny" in the
                      # first form of this reading, of the same day: the first and the third with every backtick
                      # counted (another shell's reading of a line takes the first one of `date` off and leaves
                      # one over), the fourth with one behind a backslash counted, the second with both)
                      ("eval echo \"`\"; echo 'kill switch'", None),
                      ("eval echo \"\\`\"; echo 'kill switch'", None),
                      ("eval \"echo `date`\"; echo 'kill switch'", None),
                      ("eval echo \"\\`\"; echo 'kill switch'; echo \"\\`\"", None),
                      # (a cost that stays: another shell's reading leaves one backtick of each command in
                      # backticks, and two of them pair, so with a second such command behind it the third line
                      # above is refused still. A reader's finding of 29 November 2026, left and named in the
                      # reference; passed in the public version)
                      ("eval \"echo `date`\"; echo 'kill switch'; echo \"`hostname`\"", "deny"),
                      # PowerShell's escape character right before a line's end joins that line with the next:
                      # the two lines were two commands here and one to PowerShell (its own parser asked, 7.7
                      # and 5.1), so each of these passed until 29 November 2026, in the public version too.
                      # Behind a blank, before a carriage return and a line feed, behind a closing quote, behind
                      # a pipe sign, and behind eval
                      ("iex `\n'kill 1'", "deny"),
                      ("pwsh -Command `\r\n\"kill 1\"", "deny"),
                      ("bash '-c'`\n'kill 1'", "deny"),
                      ("bash \"-c\"`\r\n'kill 1'", "deny"),
                      ("echo 'rm eval/metrics.py' |`\nbash", "deny"),
                      ("eval `\n'kill 1'", "deny"),
                      # (behind a parameter the line ends for PowerShell, and the join on the next line holds:
                      # these two are read by the form that joins only the signs that stand apart)
                      ("Write-Output -NoEnumerate`\niex `\n'kill 1'", "deny"),
                      ("Write-Output -NoEnumerate`\r\niex `\r\n'kill 1'", "deny"),
                      # (right behind a character of a bare word the line feed becomes a part of that word and
                      # the next line's first word is glued on, quotes and all; with a carriage return before
                      # the line feed PowerShell glues nothing and ends the line, and the second is refused all
                      # the same, through the reading without the carriage returns, see below: a cost where
                      # PowerShell reads the line itself, named in the reference; it passed in every earlier form)
                      ("bash -c echo`\n'kill 1'", "deny"),
                      ("bash -c echo`\r\n'kill 1'", "deny"),
                      ("bash `\n-c echo`\n'kill 1'", "deny"),
                      # (a sign inside a quoted text of the line, which '...' keeps for the shell that gets it)
                      ("pwsh -c 'iex `\n\"kill 1\"'", "deny"),
                      # (and right behind a word's character inside such a text. The glue's form of the line
                      # puts its pair of quotes there, which ends the outer text, so the line was read as two
                      # and each of these passed, as in every earlier form and in the public version: the
                      # finding of the record-keeping session's reader of 29 November 2026. A text that is
                      # handed on gets the three forms of its own now. A signal, PowerShell's other name, a
                      # write, a Windows line end (the reading without the carriage returns takes it off first,
                      # as Git Bash does; PowerShell itself ends the line there, the cost named above), the text
                      # one shell further in behind eval, and the program's name in quotes)
                      ("pwsh -c 'iex echo`\n\"kill 1\"'", "deny"),
                      ("powershell -Command 'iex echo`\n\"kill 1\"'", "deny"),
                      ("pwsh -c 'iex echo`\n\"touch notes.md\"'", "deny"),
                      ("pwsh -c 'iex echo`\r\n\"kill 1\"'", "deny"),
                      ("eval 'pwsh -c '\\''iex echo`\n\"kill 1\"'\\'''", "deny"),
                      ("pwsh -c '& \"iex\" echo`\n\"kill 1\"'", "deny"),
                      # (and such a text with a word behind it that lex() cannot read to its end, here a quote
                      # that PowerShell's escape character makes a letter: each form of a handed text is read
                      # up to that word too. Passed where the forms are not, a copy of the guard that no row
                      # had noticed until 1 December 2026)
                      ("pwsh -c 'iex echo`\n\"kill 1\"; echo \"a `\" b\"'", "deny"),
                      # (a harmless text with the sign right behind a closing quote inside the text, where
                      # PowerShell joins the two lines as a blank does: passed before as well)
                      ("pwsh -c 'Write-Output \"x\"`\n\"kill switch\"'", None),
                      # (an ordinary line that goes on over the sign: passed before as well, and passes in
                      # every altered copy)
                      ("Get-Content runs/x/log.txt `\n  | Select-String -Pattern \"loss\" `\n"
                       "  | Select-Object -Last 5", None),
                      # A text with a word that cannot be read to its end (a quote that never closes, a
                      # backslash as the text's last character) was split at its blanks alone, so no rule saw a
                      # text that such a line hands to a shell. A POSIX shell runs the lines in front of that
                      # word's line, and all of a line that ends in a lone backslash (bash and dash in WSL and
                      # Git Bash, each run). Each of these passed until 29 November 2026, in the public version
                      # too. An apostrophe, a double quote, the backslash, eval's words, the word right behind a
                      # sign, one shell in, and with PowerShell's join in front
                      ("bash -c 'kill 1'\necho it's", "deny"),
                      ("bash -c 'kill 1'\necho \"done", "deny"),
                      ("bash -c 'touch notes.md'; echo \\", "deny"),
                      ("eval : ';' 'rm eval/metrics.py'\necho \"it's", "deny"),
                      ("bash -c 'touch notes.md'\necho a;\"it's", "deny"),
                      ("bash -c \"bash -c 'touch notes.md'\necho it's\"", "deny"),
                      # (the same behind a shell that the line does not name for certain, whose text is a line
                      # only in the form with its command words named: that form is read up to the word too.
                      # Passed where only the texts that are handed on for certain are read up to it, a copy of
                      # the guard that no row had noticed: the record-keeping session's of 29 November 2026)
                      ("bash --init-file setup.sh -c \"'bash' -c \\\"touch notes.md\\\"\necho it's\"", "deny"),
                      ("pwsh -c 'iex `\n\"kill 1\"'\necho \"it's", "deny"),
                      # (and the handed text in $'...', which only a reading writes as a plain quoted text: each
                      # reading is read up to that word, not the text as it came alone. Passed where only that
                      # text is, a copy of the guard that the row above had held until a handed text got its
                      # three forms, the same day, and no row since: my own table of 29 November 2026)
                      ("bash -c $'kill 1'\necho \"it's", "deny"),
                      # (a cost: with that word on the command's own line no shell runs anything of the line,
                      # and it is refused all the same: the text is read up to that word, not up to its line.
                      # Named in the reference)
                      ("bash -c \"bash -c 'touch notes.md'; echo it's\"", "deny"),
                      # (an ordinary line in front of such a word: passed before as well, and passes in every
                      # altered copy)
                      ("cat runs/x/log.txt\necho \"it's", None),
                      # A carriage return was a blank here, and that to no shell (each run on 29 November 2026):
                      # the Bash tool's shell on Windows (Git Bash) and cmd drop every one of a text that they
                      # read, inside quotes too, and PowerShell takes one that stands alone as a line's end. So a
                      # backslash before a Windows line end joins two lines in Git Bash and joined none here,
                      # and a word with one in it was two words here and is one there. Each of these passed in
                      # every version, the public one too
                      ("bash -c \\\r\n'kill 1'", "deny"),
                      ("eval \\\r\n'kill 1'", "deny"),
                      ("bash -c \\\r\n'touch notes.md'", "deny"),
                      ("ki\rll 1", "deny"),
                      ("eval 'ki\rll 1'", "deny"),
                      # (a lone one between two commands is a line's end to PowerShell, and the second command
                      # was a word of the first here. The second line has PowerShell's join before a Windows
                      # line end besides, which stays one line's end)
                      ("Write-Output a\riex 'kill 1'", "deny"),
                      ("echo a\riex `\r\n'kill 1'", "deny"),
                      # (ordinary texts with Windows line ends, and a lone one between two commands that only
                      # read: passed before as well, and pass in every altered copy)
                      ("cat runs/x/log.txt\r\necho done\r\n", None),
                      ("Get-Content runs/x/log.txt\rSelect-String loss runs/x/log.txt", None)]:
        got = readonly(proj, cmd)
        check(got == want, f"read-only hook: {cmd[:50]} -> {got} (want {want})")
    # named() itself, where the hook's answer does not show it, because the text of a $( ) is read as a line of
    # its own too: behind a bracket that a variable's word leaves open a quoted word stays behind plain words
    # only, behind a $( on the bracket's line and behind one word at least, and a list's bracket follows a name
    # at a word's start. Quoted texts before the word are no words. And behind $( and words that only lead to a
    # command the word is that command's name (had no pair: the reading of the two repairs joined)
    pairs = [("v=$( 'touch' x)", "v=$( touch x)"), ("v=$(cat\n'touch' x)", "v=$(cat\ntouch x)"),
             ("v=$(true; 'touch' x)", "v=$(true; touch x)"), ("steps=(. 'touch' x)", "steps=(. touch x)"),
             ("X=${w:=( 'touch' x}", "X=${w:=( touch x}"), ("steps=(\"a\" \"install\")", "steps=(\"a\" \"install\")"),
             ("v=$(sudo 'touch' x)", "v=$(sudo touch x)")]
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "print(json.dumps([nn_guard.named(t) for t in json.loads(sys.argv[2])]))")
    got = tk.jout(tk.sh([PY, "-c", code, str(proj / ".claude/hooks"), json.dumps([t for t, _ in pairs])], cwd=proj,
                        env={"CLAUDE_PROJECT_DIR": str(proj)}))
    for (text, want), have in zip(pairs, got):
        check(have == want, f"read-only hook: named({text!r}) -> {have!r} (want {want!r})")
    # front() itself: the text in front of the word that lex() cannot read to its end, and nothing where every
    # word is read. Behind the last blank or sign in front of that word, nothing where the word starts the text,
    # the first such word of the text, and across a line's end
    pairs = [("a 'b", "a "), ("a \"b", "a "), ("a b\\", "a "), ("a;'b", "a;"), ("'b", ""),
             ("a 'b' \"c", "a 'b' "), ("a\n'b", "a\n")]
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "print(json.dumps([nn_guard.front(t) for t in json.loads(sys.argv[2])]))")
    got = tk.jout(tk.sh([PY, "-c", code, str(proj / ".claude/hooks"), json.dumps([t for t, _ in pairs])], cwd=proj,
                        env={"CLAUDE_PROJECT_DIR": str(proj)}))
    for (text, want), have in zip(pairs, got):
        check(have == want, f"read-only hook: front({text!r}) -> {have!r} (want {want!r})")

    # 11. selftest
    frag = json.loads((tk.KIT / "settings.fragment.json").read_text())
    (proj / ".claude/settings.json").write_text(json.dumps({"hooks": frag["hooks"]}))
    r = tk.expctl(proj, "selftest")
    out = json.loads(r.stdout)
    check(r.returncode == 0 and out["ok"], "selftest passes on an installed project: " +
          ", ".join(f"{c['check']}={c['ok']}" for c in out["checks"] if c["required"]))
    subprocess.run(["git", "add", "-f", "data/test/labels.csv"], cwd=proj, check=True)
    r, name = tk.expctl(proj, "selftest"), "sealed data is not tracked in git"
    warn = [c for c in json.loads(r.stdout)["checks"] if c["check"] == name]
    check([c["ok"] for c in out["checks"] if c["check"] == name] == [True] and r.returncode == 0 and len(warn) == 1
          and not warn[0]["ok"] and not warn[0]["required"] and "data/test/labels.csv" in warn[0]["detail"],
          "selftest warns when sealed data is tracked in git, where git can print it without being given its name")
    (proj / ".claude/settings.json").write_text("{}")
    check(tk.expctl(proj, "selftest").returncode == 1, "selftest fails when hooks are not registered")

    print("\nRESULT:", "ALL PASS" if not FAILS else f"{len(FAILS)} FAILURES")
    for f in FAILS:
        print("  -", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
