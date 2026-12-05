#!/usr/bin/env python3
"""End-to-end tests for the nn-training harness kit (expctl, runlog, guard, session hook, statusline).

Run from anywhere:  python tests/test_kit.py   (Linux, macOS, native Windows; 5 to 9 minutes on GitHub's runners;
uses a temporary git repo and short CPU-only fake training runs; Optuna is stubbed so it is not required).
"""
import base64
import hashlib
import itertools
import json
import math
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
PY = sys.executable
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def sh(cmd, cwd, env=None, inp=None, timeout=60):
    e = os.environ.copy()
    e.pop("CLAUDE_PROJECT_DIR", None)
    if env:
        e.update(env)
    r = subprocess.run(cmd, cwd=cwd, env=e, input=inp, capture_output=True, text=True, timeout=timeout)
    return r


def guard_sh(cmd, note=print, **kw):
    """sh() for one row of the guard's. Where the answer is the guard's own question after its 12 seconds, the row
    is asked once more, and a line that begins with NOTE says so. One row of a job's 1,400 got that question on a
    hosted Windows machine on 2 December 2026 and failed the job; the row takes the guard 0.2 s, of which 0.1 s
    lie in the timer's seconds. A guard that is slow on a row fails as before: both answers are the timer's then."""
    r = sh(cmd, **kw)
    if "could not finish checking this call" in r.stdout:
        note("NOTE the guard's timer answered this row, which is asked once more: " + (kw.get("inp") or "")[:160])
        r = sh(cmd, **kw)
    return r


def expctl(proj, *args, env=None, timeout=60):
    return sh([PY, str(proj / ".claude/skills/nn-training/scripts/expctl.py"), *args], cwd=proj, env=env, timeout=timeout)


def jout(r):
    try:
        return json.loads(r.stdout)
    except ValueError:
        print("STDOUT:", r.stdout[-2000:], "\nSTDERR:", r.stderr[-2000:])
        raise


def hard_kill(pid, tree=False):
    """SIGKILL for one process or its group; on Windows, where neither exists, taskkill /F (with /T for the tree)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/F"] + (["/T"] if tree else []), capture_output=True)
    elif tree:
        os.killpg(pid, signal.SIGKILL)
    else:
        os.kill(pid, signal.SIGKILL)


def consoles(pids, cwd):
    """On Windows, of each process: [True, whether its console has a window that is shown], or [False, the error's
    number] where it has no console. AttachConsole fails with error 6 for a process that has none. A window is one
    that Windows reports as visible. (Was, for one commit: any window of the console's. The console had none where
    this was run, on Windows 11; whether another Windows gives such a console a window that is not shown was not
    tried.) Asked by a process of its own, which leaves its console for each one's."""
    code = ("import ctypes, json, sys\nfrom ctypes import wintypes\n"
            "k, u, out = ctypes.WinDLL('kernel32', use_last_error=True), ctypes.WinDLL('user32'), []\n"
            "k.GetConsoleWindow.restype, u.IsWindowVisible.argtypes = wintypes.HWND, [wintypes.HWND]\n"
            "for pid in map(int, sys.argv[1:]):\n"
            "    k.FreeConsole()\n"
            "    ok = k.AttachConsole(pid)\n"
            "    err, h = ctypes.get_last_error(), k.GetConsoleWindow() if ok else None\n"
            "    out.append([True, bool(h and u.IsWindowVisible(h))] if ok else [False, err])\n"
            "k.FreeConsole()\nprint(json.dumps(out))\n")
    return json.loads(sh([PY, "-c", code] + [str(p) for p in pids], cwd=cwd).stdout.strip() or "null")


TRAIN = r'''
import argparse, os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools"))
from runlog import RunLog
p = argparse.ArgumentParser()
p.add_argument("--steps", type=int, default=40)
p.add_argument("--sleep", type=float, default=0.05)
p.add_argument("--mode", default="ok")
p.add_argument("--seed", type=int, default=0)
p.add_argument("--lr", type=float, default=0.1)
a = p.parse_args()
best = -1.0
with RunLog(config=vars(a), seed=a.seed, total_steps=a.steps, metric="val/acc", direction="maximize", heartbeat_every=0.2) as rl:
    for step in range(a.steps):
        time.sleep(a.sleep)
        loss = 1.0 / (1 + step * a.lr)
        if a.mode == "nan" and step >= 10:
            loss = float("nan")
        rl.log(step, epoch=step // 10, **{"train/loss": loss, "lr": a.lr})
        if a.mode == "crash" and step == 10:
            raise RuntimeError("CUDA out of memory (simulated)")
        if a.mode == "hang" and step == 5:
            while True:
                time.sleep(0.5)
        if a.mode == "vanish" and step == 5:
            os._exit(0)  # exit code 0 without RunLog's exit hooks, like a process terminated from outside
        if step % 5 == 4:
            acc = 1 - loss / 2 + 0.001 * a.seed
            rl.log(step, **{"val/acc": acc})
            last = rl.path("ckpt", "last.pt"); last.write_text(str(step)); rl.checkpoint(last, step=step)
            if acc > best:
                best = acc
                b = rl.path("ckpt", "best.pt"); b.write_text(str(step))
                rl.checkpoint(b, step=step, value=acc, is_best=True)
        if rl.should_stop():
            last = rl.path("ckpt", "last.pt"); last.write_text(str(step)); rl.checkpoint(last, step=step)
            break
print("done", flush=True)
'''

FINAL = r'''
import json, os, sys
print(json.dumps({"argv": sys.argv[1:], "unseal": os.environ.get("NN_UNSEAL_TEST"), "cwd": os.getcwd()}))
sys.exit(3 if "--fail" in sys.argv else 0)
'''


def setup(tmp: Path):
    proj = tmp / "proj"
    proj.mkdir()
    # not what a session leaves in a working checkout: its worktrees are whole copies of the kit, and copied into
    # every test project they slow each test down and put files there that the tests do not expect
    shutil.copytree(KIT / ".claude", proj / ".claude", ignore=shutil.ignore_patterns("worktrees", "state"))
    if (KIT / "src" / "nnharness").is_dir():
        shutil.copytree(KIT / "src" / "nnharness", proj / ".claude" / "nnharness",
                        ignore=shutil.ignore_patterns("__pycache__"))
    (proj / "tools").mkdir()
    shutil.copy(KIT / ".claude/skills/nn-training/scripts/runlog.py", proj / "tools/runlog.py")
    (proj / "train.py").write_text(TRAIN)
    (proj / "eval").mkdir()
    (proj / "eval/metrics.py").write_text("def acc(p, y):\n    return (p == y).mean()\n")
    (proj / "sub").mkdir()
    (proj / "sub/hello.py").write_text("import os; print('cwd', os.getcwd()); print(open('../data/train.csv').read())\n")
    (proj / "big.bin").write_bytes(os.urandom(5000))
    (proj / "data/test").mkdir(parents=True)
    (proj / "data/train.csv").write_text("x,y\n1,2\n")
    (proj / "data/test/labels.csv").write_text("y\n1\n")
    (proj / ".gitignore").write_text("data/\nruns/\n.claude/state/\n__pycache__/\n")
    cfg = json.loads((proj / ".claude/nn-training.json").read_text()) if (proj / ".claude/nn-training.json").exists() else {}
    cfg.update({"metric": {"name": "val/acc", "direction": "maximize", "select": "best"},
                "heartbeat_stale_seconds": 3, "kill_after_s": 3, "min_free_disk_gb": 0,
                "snapshot": {"mode": "copy", "max_file_mb": 0.004},
                "sealed_paths": ["data/test/**"], "sealed_tokens": ["NN_UNSEAL_TEST"],
                "frozen_paths": ["eval/metrics.py"],
                "final_eval_commands": ["NN_UNSEAL_TEST=1 python eval/final.py"]})
    (proj / ".claude/nn-training.json").write_text(json.dumps(cfg, indent=1))
    for c in (["git", "init", "-q"], ["git", "add", "-A"], ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"]):
        subprocess.run(c, cwd=proj, check=True)
    (proj / "untracked_new.py").write_text("print('new')\n")
    (proj / "eval/metrics.py").write_text("def acc(p, y):\n    return float((p == y).mean())\n")  # dirty
    return proj


def wait_for(fn, timeout=20, every=0.2):
    t = time.monotonic()  # not time.time(): where the system's clock is set forward, such a wait ends early
    while time.monotonic() - t < timeout:
        v = fn()
        if v:
            return v
        time.sleep(every)
    return None


def must_wait(fn, timeout=20, label="wait_for condition", every=0.2):
    """D13: never silently drop a wait_for() timeout."""
    v = wait_for(fn, timeout=timeout, every=every)
    if not v:
        check(False, f"wait_for timed out after {timeout}s: {label}")
    return v


def state_of(proj, rid):
    st = jout(expctl(proj, "status", "--no-gpu"))
    for group in ("active",):
        for r in st[group]:
            if r["run_id"] == rid:
                return r["state"], st
    for r in st["recent"]:
        if r["run_id"] == rid:
            return r["state"], st
    d = jout(expctl(proj, "status", "--run", rid))
    return d["state"], st


def compare_tests(tmp, proj):
    """expctl compare, and what expctl curve reads from a whole curve, on run folders written by hand in a project
    of their own: the numbers are chosen, so each verdict is known beforehand."""
    print("== compare, and the findings of curve ==")
    root, lcg = tmp / "cmp", [7]
    (root / ".claude").mkdir(parents=True)

    def metric(direction):
        (root / ".claude/nn-training.json").write_text(json.dumps(
            {"metric": {"name": "val/acc", "direction": direction}, "runs_dir": "runs"}))

    def run(rid, value, seed=None, variant=None, state="completed", frozen="aaaa", dur=60, rows=None):
        d = root / "runs" / rid
        d.mkdir(parents=True)
        (d / "manifest.json").write_text(json.dumps({"run_id": rid, "name": rid, "seed": seed, "frozen_hash": frozen,
                                                     "tags": {"variant": variant} if variant else {}, "created_ts": 1.0}))
        (d / "result.json").write_text(json.dumps({"state": state, "duration_s": dur,
                                                   "best": {"metric": "val/acc", "value": value, "step": 100}}))
        if rows:
            (d / "metrics.jsonl").write_text("".join(json.dumps(m) + "\n" for m in rows))

    def cmp(a, b, *more):
        o = json.loads(expctl(proj, "--root", str(root), "compare", "--a", a, "--b", b, *more).stdout or "{}")
        return o, o.get("verdict") or "", o.get("test") or {}

    metric("maximize")
    base = [0.800, 0.810, 0.790, 0.802, 0.806]
    for i, v in enumerate(base):
        run(f"a{i}", v, i, "base")
        run(f"b{i}", v + 0.03 + 0.001 * (i - 2), i, "wide")            # clearly better, on the same seeds
        run(f"c{i}", v + 0.004 * (-1) ** i, i, "same")                 # run-to-run noise only
        run(f"d{i}", v + 0.02 + 0.004 * (-1) ** i, 100 + i, "other")   # better, on other seeds
    run("x0", 0.5, 7, "wide", state="failed")
    run("f0", 0.9, 0, "frozen", frozen="bbbb")
    for i in range(2):
        run(f"long{i}", 0.83 + 0.01 * i, i, "long", dur=600)
    for i, v in enumerate(base + [0.795, 0.812]):
        run(f"g{i}", v, i, "base7")
        run(f"h{i}", v + 0.03, i, "shift7")                            # every seed moved by exactly as much
        run(f"k{i}", v, i, "copy7")                                    # the change changed nothing
    for i in range(17):
        run(f"p{i}", 0.7 + 0.001 * i, i, "base17")
        run(f"q{i}", 0.73 + 0.001 * i, i, "shift17")
    for i in range(4):
        run(f"m{i}", 0.8, i, "flat_a")                                 # the seed changes nothing
        run(f"n{i}", 0.83, i, "flat_b")
    for i, v in enumerate([0.810, 0.806, 0.800, 0.802, 0.790]):        # the baseline's scores on other seeds, and 0.0122
        run(f"u{i}", v + 0.0122, i, "loose")                           # more: the seed ties the two sides together in nothing
    for i, v in enumerate(base[:4]):
        run(f"v{i}", v, i, "tie_a")
        run(f"w{i}", v + (0.01 if i in (1, 2) else 0), i, "tie_b")     # two seeds moved alike, two not at all

    def brute(tot, seen):  # an exact test by counting: the share of all arrangements as far out as what was seen, and
        return [sum(x >= lim * (1 - 1e-9) for x in tot) / len(tot) for lim in (seen, max(tot))]  # as far out as any

    def flips(o):  # every way to give the differences by seed a sign
        b = {y["seed"]: y["value"] for y in o["b"]["runs"]}
        d = [b[x["seed"]] - x["value"] for x in o["a"]["runs"]]
        return brute([abs(sum(s * x for s, x in zip(signs, d))) for signs in itertools.product((1, -1), repeat=len(d))],
                     abs(sum(d)))

    def deals(o):  # every way to deal the runs of both groups to two groups of these sizes
        xs, na = [x["value"] for x in o["a"]["runs"] + o["b"]["runs"]], o["a"]["n"]
        gap = [abs(statistics.fmean(xs[i] for i in range(len(xs)) if i not in c) - statistics.fmean(xs[i] for i in c))
               for c in itertools.combinations(range(len(xs)), na)]
        return brute(gap, gap[0])  # the first deal is the one that happened

    o, v, t = cmp("variant=base", "variant=wide")
    check(o.get("better") == "b" and t.get("how") == "paired by seed" and t.get("df") == 4 and near(t.get("diff"), 0.03)
          and t["p"] < 1e-4 and near((t["interval"][1] - t["interval"][0]) / 2 / t["se"], 2.7764, 2e-3)
          and t["by_seed"]["b_better"] == 5 and "b did better on 5 of the 5 seeds" in v and t["seed_correlation"] > 0.9
          and t["exact_p_floor"] == 0.0625 and "cannot go below p = 0.062" in v
          and [x["run"] for x in o["left_out"]] == ["x0"] and "state failed" in o["left_out"][0]["why"]
          and "1 of the 6 runs of b are left out" in " ".join(o["warnings"]),
          "compare: the same seeds on both sides are compared seed by seed, with the t interval of 4 degrees of freedom; "
          f"a failed run is left out and named, and so is how far an exact test could go with 5 seeds ({v[:60]}, {t})")
    o, v, t = cmp("variant=base", "variant=same")
    check(o.get("better") is None and v.startswith("no difference shown") and t["p"] > 0.5 and t["seeds_needed"] > 50
          and "would take about" in v,
          f"compare: a difference within the run-to-run noise is not a difference, and it says how many seeds one of that "
          f"size would take ({v[:80]}, {t})")
    o, v, t = cmp("variant=base", "variant=other")
    more = [cmp("variant=base", "variant=other", "--tried", k)[0] for k in ("4", "100")]
    check(o.get("better") == "b" and t["how"].startswith("independent groups (Welch's test)") and 0.001 < t["p"] < 0.004
          and near(t["level"], 0.95) and [m.get("better") for m in more] == ["b", None]
          and near(more[0]["test"]["level"], 0.9875) and more[0]["test"]["interval"][0] < t["interval"][0],
          "compare: groups on other seeds get Welch's test; a variant that was picked among several is held to a "
          f"stricter level, the error rate divided by their number ({v[:60]}, p {t.get('p')}, {[m.get('better') for m in more]})")
    o, v, t = cmp("variant=base", "variant=loose")
    u, rep = cmp("variant=base", "variant=loose", "--unpaired"), cmp("a0,a1,g0", "variant=wide")[0]
    check(t["how"] == "paired by seed" and o.get("better") is None and abs(t["seed_correlation"]) < 0.1
          and (t["by_seed"]["b_better"], t["by_seed"]["a_better"]) == (4, 1) and near(t["by_seed"]["sd"], 0.0108628, 1e-6)
          and near(t["by_seed"]["differences"]["4"], -0.0038, 1e-6)
          and any("hardly move together by seed" in w and "--unpaired" in w for w in o["warnings"])
          and u[0].get("better") == "b" and u[2]["how"] == "independent groups (Welch's test), as --unpaired asks"
          and u[2]["df"] == 8 and u[2]["by_seed"] is None and u[2]["seed_correlation"] == t["seed_correlation"]
          and not u[0].get("warnings")
          and [w for w in rep["warnings"] if "a seed occurs more than once in" in w][0].startswith("a seed occurs more than "
                                                                                                 "once in a:")
          and sum("a seed occurs more than once in" in w for w in rep["warnings"]) == 1,
          "compare: seed by seed is the rule, and where the two sides' scores do not move together by seed it says so, "
          "with the differences by seed and who did better on how many; --unpaired compares the same runs as independent "
          "groups with 8 degrees of freedom for 4; and a seed that occurs twice in a group is named "
          f"({v[:50]}, r {t.get('seed_correlation')}, {t.get('by_seed')}, unpaired: {u[1][:40]}, {rep.get('warnings')})")
    tie, oth = cmp("variant=tie_a", "variant=tie_b"), cmp("variant=base", "variant=other")
    exact = [[x[2]["exact_p"], x[2]["exact_p_floor"]] for x in ((o, v, t), tie, oth)]
    check(exact[0] == flips(o) == [0.125, 0.0625] and exact[1] == flips(tie[0]) == [0.5, 0.5]
          and (tie[2]["by_seed"]["b_better"], tie[2]["by_seed"]["a_better"]) == (2, 0) and tie[0].get("better") is None
          and all(near(x, y, 1e-6) for x, y in zip(exact[2], deals(oth[0]))) and near(exact[2][0], 2 / 252, 1e-6),
          "compare: the exact p and the lowest p that these runs can give are those of counting every arrangement anew "
          "in this test, seed by seed and for independent groups; with two of four seeds that did not move, the lowest "
          f"is a half (was: given as 0.125, as if no difference were 0) ({exact}, {flips(tie[0])}, {deals(oth[0])})")
    one, grp, frz, non = (cmp(*x)[1] for x in (("name=a0", "name=b0"), ("variant=base", "d0"), ("variant=base", "f0"),
                                               ("variant=base", "variant=none")))
    check(one.startswith("undecided: one run on each side") and grp.startswith("no difference shown")
          and frz.startswith("not comparable: the frozen evaluation files differ") and non.startswith("nothing to compare"),
          "compare: one run a side is undecided, one run against a group is held against that group's spread, runs "
          f"under other frozen files are not comparable, and a group without runs is nothing to compare ({one[:30]} | "
          f"{grp[:30]} | {frz[:30]} | {non[:30]})")
    o, v, t = cmp("a0,a1", "variant=long")
    twice = cmp("a0,a1", "a1,b1")[0]
    check(v.startswith("undecided: each of the 2 seeds moved by the same +0.03") and "Run 6 seeds or more a side" in v
          and any("did not train equally long" in w for w in o["warnings"])
          and twice.get("ok") is False and "in both groups: a1" in twice.get("error", ""),
          "compare: two seeds that moved alike are too few to tell from chance, groups that trained unequally long are "
          f"named, and a run in both groups is refused ({v[:70]}, {o.get('warnings')}, {twice})")
    seven, copy, many = (cmp(*x) for x in (("variant=base7", "variant=shift7"), ("variant=base7", "variant=copy7"),
                                           ("variant=base17", "variant=shift17")))
    check(seven[0].get("better") == "b" and "exact p = 0.016" in seven[1] and copy[0].get("better") is None
          and copy[1].startswith("no difference: b scored exactly what a did on each of the 7 seeds")
          and many[0].get("better") == "b" and "each of the 17 seeds moved by the same +0.03" in many[1]
          and "exact p = 1.5e-05" in many[1],
          "compare: where every seed moved by exactly as much there is no spread for a t test, and the count of seeds "
          f"decides: 7 and 17 are enough, and a score that did not move at all is no difference ({seven[1][:50]} | "
          f"{copy[1][:40]} | {many[1][:60]})")
    tiny = cmp("variant=base17", "variant=shift17", "--unpaired")
    tail = sh([PY, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import expctl; print(expctl.t_tail(40, 30))",
               str(proj / ".claude/skills/nn-training/scripts")], cwd=proj).stdout.strip()
    check(list(many[2]["by_seed"]["differences"]) == [str(i) for i in range(17)]
          and tiny[0].get("better") == "b" and tiny[2]["p"] == 1e-15 and "p = 1e-15" in tiny[1]
          and tail and 0 <= float(tail) < 1e-12,
          "compare: the differences by seed are listed in the order of the seeds as numbers (was: 10 before 2), and a "
          "p below what the arithmetic can tell from 0 is given as 1e-15 (was: p = -2.2e-16 could be printed) "
          f"({list(many[2]['by_seed']['differences'])[:4]}, p {tiny[2].get('p')}, t_tail(40, 30) = {tail})")
    flat, alike, lone = (cmp(*x) for x in (("variant=flat_a", "variant=flat_b"), ("m0,m1", "m2,m3"), ("variant=flat_a", "n0")))
    check(all(x[0].get("better") is None and x[1].startswith("undecided: every run of a side scored the same")
              and "Check that the training code reads its seed" in x[1] for x in (flat, alike, lone))
          and "both sides scored the same" in alike[1] and "both sides scored the same" not in flat[1],
          "compare: runs that all scored the same show no run-to-run spread, which is no proof of no noise: undecided, "
          f"with the seed to check (was in the draft: better, p = 0) ({flat[1][:60]})")
    o, v, t = cmp("variant=base", "variant=same", "--effect", "0.01")
    metric("minimize")
    low = cmp("variant=wide", "variant=base")[0]
    metric("maximize")
    bad = [cmp("variant=base", "variant=wide", *x)[0] for x in (
        ("--alpha", "0"), ("--tried", "0"), ("--tried", "1000000000000000000"), ("--effect", "0"), ("--effect", "nan"))]
    check(t.get("for_difference") == 0.01 and 2 <= t["seeds_needed"] <= 8 and low.get("better") == "b"
          and all(x.get("ok") is False for x in bad),
          "compare: --effect gives the seeds that a difference of that size would take, a metric to minimize makes the "
          "lower side the better one, and an error rate of 0, a count of 0, a count that no level can hold (was: a "
          "traceback) and a smallest difference of 0 or of no number (was: taken for none given) are refused "
          f"({t}, {low.get('better')}, {bad})")

    def g(s):  # scatter of about s, the same on every Python: not random.gauss, whose stream a version may change
        tot = 0.0
        for _ in range(4):
            lcg[0] = (lcg[0] * 1103515245 + 12345) % 2 ** 31
            tot += lcg[0] / 2 ** 31
        return (tot - 2) * s * 1.7320508

    def curve(rid, loss, acc, n=400, every=20, dt=lambda i: 1.0):
        rows, t = [], 1000.0
        for i in range(n):
            t += dt(i)
            x = loss(i)
            if x is not None:
                rows.append({"t": round(t, 3), "step": i, "train/loss": x})
            if i % every == every - 1:
                rows.append({"t": round(t, 3), "step": i, "val/acc": acc(i)})
        run(rid, 0.5, rows=rows)
        return jout(expctl(proj, "--root", str(root), "curve", rid, "--points", "5")).get("findings") or []

    e, nan = math.exp, float("nan")
    fall, rise = (lambda i: 2.3 * e(-i / 150) + 0.2 + g(.02)), (lambda i: 0.9 - 0.8 * e(-i / 150) + g(.003))
    for rid, loss, acc, kw, want, never in (
            ("healthy", fall, rise, {}, ["val/acc was still improving when the run ended"], ["train/loss", "peaked", "slowed"]),
            ("overfit", lambda i: 2.3 * e(-i / 80) + 0.05 + g(.01),
             lambda i: 0.85 - 0.6 * e(-i / 30) - max(0, i - 150) * 0.0006 + g(.003), {},
             ["val/acc peaked at step", "while train/loss still fell", "overfitting"], ["never moved", "rose"]),
            ("diverged", lambda i: (2.3 * e(-i / 60) + 0.3 if i < 250 else 0.33 * e((i - 250) / 40)) + g(.01),
             lambda i: 0.8 - 0.7 * e(-i / 60) - max(0, i - 250) * 0.004 + g(.003), {},
             ["train/loss rose again: lowest around step", "rather than at overfitting"], ["never moved", ": overfitting"]),
            ("blowup", lambda i: 2.0 * e(-i / 60) + 0.3 + g(.01) if i < 200 else 0.4 * 1.5 ** (i - 200) if i < 215 else nan,
             lambda i: 0.8 - 0.7 * e(-i / 60) + g(.003) if i < 200 else 0.1, {},
             ["train/loss is not finite from step 215 on, after it had risen", "the training diverged"], ["one step went wrong"]),
            ("sudden", lambda i: 2.0 * e(-i / 60) + 0.3 + g(.01) if i < 200 else nan,
             lambda i: 0.8 - 0.7 * e(-i / 60) + g(.003) if i < 200 else nan, {},
             ["train/loss is not finite from step 200 on", "one step went wrong",
              "val/acc is not finite from step 219 on: train/loss was not finite by then"],
             ["the training diverged", "the fault lies in the evaluation"]),
            ("regrow", lambda i: (2.3 * e(-i / 40) + 0.3 if i < 200 else 0.3 + (i - 200) * 0.0055) + g(.01) if i < 400 else nan,
             lambda i: 0.1 + g(.004), {"n": 440},       # no blow-up, yet it climbed until it broke (was: both said)
             ["train/loss is not finite from step 400 on, after it had risen from 0.3", "the training diverged",
              "train/loss rose again"], ["one step went wrong", "jumped"]),
            ("one_nan", lambda i: fall(i) if i != 200 else nan, rise, {},
             ["train/loss is not finite from step 200, and finite again later; the values before it were ordinary",
              "one step went wrong"], ["from step 200 on", "diverged", "train/loss rose", "jumped"]),
            # A loss that went on after one bad value. Where its shape shows a rise, the values before are not called
            # ordinary, and a climb of 300 values is no blow-up (were: "one step went wrong" beside "rose again", and
            # "the training diverged" with a shape that read the climb's start alone)
            ("nan_in_rise", lambda i: nan if i == 300 else (2.3 * e(-i / 40) + 0.3 if i < 200 else 0.3 + (i - 200) * 0.01) + g(.01),
             lambda i: 0.1 + g(.004), {},
             ["train/loss is not finite from step 300, and finite again later | train/loss rose again"],
             ["ordinary", "one step went wrong", "diverged"]),
            ("nan_in_climb", lambda i: nan if i == 300 else 1 + 0.01 * i, lambda i: 0.1 + g(.004), {},
             ["train/loss is not finite from step 300, and finite again later, after it had risen from 1 to 3.99 | "
              "train/loss rose from the start (1.19 to 4.795)"], ["diverged", "one step went wrong"]),
            ("climb_then_nan", lambda i: 1 + 0.01 * i if i < 300 else nan, lambda i: 0.1 + g(.004), {},  # was: 1.02 to 1.475
             ["train/loss is not finite from step 300 on, after it had risen from 1 to 3.99: the training diverged",
              "train/loss rose from the start (1.145 to 3.845)"], ["one step went wrong"]),
            # From the second reading of 20 November 2026. A loss that gained nothing, climbed for more than a tenth of
            # its values and came back: "never moved" names that rise as its exception (was: "about 1 throughout"
            # beside "had risen from 1 to 5"). A blow-up is a tenth of the values at most, and three of them in a short
            # run: neither half of that limit had a row. And a metric that is the same at every evaluation gets no
            # sentence (was, for 0.1: "peaked at step 19 (0.1) and ended at 0.1: it got worse")
            ("flat_climb_back", lambda i: nan if i == 300 else 5.0 if 269 <= i < 300 else 1.0, lambda i: 0.5, {},
             ["train/loss is not finite from step 300, and finite again later, after it had risen from 1 to 5 | "
              "train/loss never moved (about 1 apart from that rise)"], ["throughout", "diverged", "one step went wrong"]),
            ("tenth_blowup", lambda i: (2.0 * e(-i / 60) + 0.3 if i < 280 else 0.4 * 1.5 ** (i - 280) if i < 300 else
                                        nan if i == 300 else 0.3), lambda i: 0.5, {},
             ["train/loss is not finite from step 300, and finite again later, after it had risen from 0.3191 to 886.7: "
              "the training diverged"], ["one step went wrong"]),
            ("short_blowup", lambda i: [1.0, 0.9, 0.8, 0.7, 0.6, 0.5, 50.0, 900.0, nan, 0.5, 0.5, 0.5][i], lambda i: 0.5,
             {"n": 12, "every": 4},
             ["train/loss is not finite from step 8, and finite again later, after it had risen from 0.5 to 900: "
              "the training diverged"], ["one step went wrong"]),
            ("flat_metric", lambda i: 2.0 * e(-i / 60) + 0.3, lambda i: 0.1, {}, [], ["val/acc"]),
            # (from the reading of 21 November 2026: nor does one whose values differ by rounding alone. Was, for 0.3
            # and 0.1 + 0.2 by turns: "scatters by about 6.72e-17 from one evaluation to the next, 121 % of all it gained")
            ("rounding_metric", lambda i: 2.0 * e(-i / 60) + 0.3, lambda i: 0.1 + 0.2 if i // 20 % 2 else 0.3, {}, [],
             ["val/acc"]),
            ("eval_nan", fall, lambda i: rise(i) if i < 200 else nan, {},
             ["val/acc is not finite from step 219 on; the values before it were ordinary", "the fault lies in the evaluation"],
             ["was not finite by then", "one step went wrong", "train/loss"]),
            ("stuck", lambda i: 2.303 + g(.01), lambda i: 0.1 + g(.004), {},
             ["train/loss never moved (about 2.3"], ["rose"]),
            ("stuck_noisy", lambda i: 2.303 + g(.08), lambda i: 0.1 + g(.004), {},
             ["train/loss never moved (about 2."], ["rose"]),
            ("rising", lambda i: 2.3 + i * 0.01 + g(.01), lambda i: 0.1 + g(.004), {},
             ["train/loss rose from the start"], ["never moved"]),
            ("slow_fall_noisy", lambda i: 2.3 - i * 0.0005 + g(.08), lambda i: 0.1 + i * 0.0015 + g(.004), {},
             ["val/acc was still improving"], ["never moved", "rose"]),
            ("early_flat", lambda i: 2.3 * e(-i / 20) + 0.2 + g(.02), lambda i: 0.9 - 0.8 * e(-i / 20) + g(.003), {},
             ["val/acc reached its final level at step"], ["still improving", "peaked"]),
            ("noisy_eval", fall, lambda i: 0.5 + 0.05 * (1 - e(-i / 150)) + g(.03), {},
             ["val/acc scatters by about"], []),
            ("slow", fall, rise, {"dt": lambda i: 1.0 if i < 200 else 2.5},
             ["the run slowed down: 1 steps/s in its first third, 0.4 in its last"], []),
            ("paused", fall, rise, {"dt": lambda i: 3600.0 if i == 300 else 1.0}, [], ["slowed"]),
            ("spike", lambda i: fall(i) + (3.0 if i in (120, 300) else 0), rise, {},
             ["train/loss jumped 2 time(s), first at step 120"], ["rose again"]),
            ("short", lambda i: 2.3 - i * 0.1, lambda i: 0.5, {"n": 12, "every": 4}, [], [" "]),
            ("exploded", lambda i: 2.3 * 1.6 ** i if i < 30 else nan, lambda i: 0.1 + g(.004), {},
             ["train/loss is not finite from step 30 on, after it had risen from 2.3 to", "the training diverged"],
             ["one step went wrong", "jumped", "never moved"]),
            ("flat_then_up", lambda i: 0.0 if i < 200 else 1.0, lambda i: 0.1 + g(.004), {},
             ["train/loss rose from the start (0 to 1)"], ["jumped"]),  # was in the draft: a division by a gain of 0
            # 60,001 values are read thinned: the first bad one exactly, and the last one, which is finite again
            ("long", lambda i: 2.303 + g(.01) if i <= 50000 or i == 60000 else nan, lambda i: 0.1 + g(.004), {"n": 60001},
             ["train/loss is not finite from step 50001, and finite again later", "one step went wrong",
              "train/loss never moved (about 2.3"], ["diverged", "from step 50001 on"]),
            # the two steps of this blow-up lie between the values that thinning keeps: the 64 before the bad one are kept
            ("long_blowup", lambda i: 2.303 + g(.01) if i < 49998 else 2.303 * 30 ** (i - 49997) if i < 50000 else nan,
             lambda i: 0.1 + g(.004), {"n": 60000},
             ["train/loss is not finite from step 50000 on, after it had risen from 2.2", "the training diverged",
              "train/loss never moved (about 2.3"], ["one step went wrong", "rose from the start"]),
            ("no_loss", lambda i: None, lambda i: 0.85 - 0.6 * e(-i / 30) - max(0, i - 150) * 0.0006 + g(.003), {},
             ["val/acc peaked at step", "the checkpoint of that evaluation is the one to keep"], ["overfitting", "learning rate"])):
        got = " | ".join(curve(rid, loss, acc, **kw))
        check(all(w in got for w in want) and not any(w in got for w in never),
              f"curve findings, {rid}: " + ("says " + "; ".join(want) if want else "no finding")
              + (f" (and nothing of: {', '.join(never)})" if never and never != [" "] else "") + f" (got: {got[:300] or 'none'})")


def status_tests(tmp, proj):
    """What status says first, and the run folders beyond those that a scan reads, on run folders written by hand in
    a project of their own: each folder's time is set, so which ones are the newest is known beforehand."""
    print("== status: what comes first, and the run folders that a scan does not read ==")
    root, t0 = tmp / "many", time.time()
    (root / ".claude").mkdir(parents=True)
    (root / ".claude/nn-training.json").write_text(json.dumps(
        {"metric": {"name": "val/acc", "direction": "maximize"}, "runs_dir": "runs", "min_free_disk_gb": 1e12}))
    gone = subprocess.Popen([PY, "-c", "pass"])
    gone.wait()

    def run(rid, **files):  # a run folder with these files, a second newer than the one made before it
        d = root / "runs" / rid
        d.mkdir(parents=True)
        for name, obj in files.items():
            (d / f"{name}.json").write_text(json.dumps(obj))
        at = t0 - 1000 + len(list((root / "runs").iterdir()))
        os.utime(d, (at, at))

    for i in range(14):  # ended long ago, and status has something to say of each
        run(f"old{i:02d}", manifest={"run_id": f"old{i:02d}", "name": "old", "seed": i % 2, "created_ts": 1.0 + i},
            result={"state": "completed", "nonfinite": ["train/loss"], "duration_s": 60,
                    "best": {"metric": "val/acc", "value": 0.8 + 0.01 * i, "step": 100}})
    run("lost0", pid={"pid": gone.pid, "proc_start": 1.0})
    run("live0", manifest={"run_id": "live0", "gpus": ["0"]}, heartbeat={"ts": t0, "nonfinite": ["val/acc"]})
    run("live1", manifest={"run_id": "live1", "gpus": ["0"], "deadline": 1.0}, heartbeat={"ts": t0})
    run("odd0", manifest=[1])
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import expctl\n"
            "expctl.RUNS_READ = int(sys.argv[2])\n"
            "sys.exit(expctl.main(['--root', sys.argv[3], *sys.argv[4:]]))\n")

    def ex(read, *a):  # expctl in that project, with a scan that reads so many run folders
        return sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(read), str(root), *a], cwd=root)

    def said(r):
        try:
            return json.loads(r.stdout)
        except ValueError:
            return {}

    st = said(ex(2000, "status", "--no-gpu"))
    al, first = st.get("alerts") or [], [
        "live1: still running", "live0 (running): non-finite values in val/acc", "odd0: unreadable run files",
        "lost0: process gone without result/exit record", "GPU 0 shared by 2 active runs: live0, live1", "low disk:"]
    brief = [x for x in ex(2000, "status", "--no-gpu", "--brief").stdout.splitlines() if x.startswith("  ALERT: ")]
    check(sorted(next((i for i, w in enumerate(first) if w in a), -1) for a in al[:6]) == list(range(6))
          and al[0].startswith(first[0]) and [a[:5] for a in al[6:12]] == [f"old{i:02d}" for i in range(13, 7, -1)]
          and al[12:] == ["(+8 more alerts)"] and len(brief) == 6 and not any(re.search(r"\bold\d\d", x) for x in brief[:5])
          and brief[5] == "  ALERT: (+15 more alerts: `status` without --brief shows them, up to limits.alerts)",
          "status says first what needs a look now, and after it what it says of runs that have ended: a run past its "
          "deadline, a live run's non-finite values, a run whose files cannot be read, a lost run, a GPU that two runs "
          "share and a disk that is nearly full stand before the non-finite values of fourteen ended runs, which the "
          "cap then cuts, and the brief form says how many alerts it left out (was: in the order of the code, where a "
          "dozen old runs pushed the lost run, the shared GPU and the disk off the list, and the brief form left out "
          f"all after its fifth without a word) ({[a[:28] for a in al]}, {brief[5:]})")
    cut, one, part = said(ex(3, "status", "--no-gpu")), said(ex(3, "status", "--run", "old00")), ex(3, "status", "--run", "old0")
    seen = [said(subprocess.CompletedProcess([], 0, x)) for x in
            ex(3, "watch", "old00", "--interval", "1s", "--max-time", "20s").stdout.splitlines()]
    cmp = said(ex(3, "compare", "--a", "old00,old01", "--b", "old02,old03"))
    check(st.get("total_runs") == 18 and st.get("notes") == [] and cut.get("total_runs") == 3
          and (cut.get("notes") or [""])[0].startswith("15 older run folders under runs/ were not read")
          and "  note: 15 older run folders" in ex(3, "status", "--no-gpu", "--brief").stdout
          and (one.get("run_id"), one.get("state")) == ("old00", "completed")
          and part.returncode == 1 and "ambiguous run 'old0': old09, old08, " in part.stderr
          and any((e.get("event"), e.get("run"), e.get("state")) == ("watching", "old00", "completed") for e in seen)
          and ((cmp.get("a") or {}).get("n"), (cmp.get("b") or {}).get("n")) == (2, 2)
          and any(w.startswith("15 older run folders") for w in cmp.get("warnings") or []),
          "a run that is named is found among all run folders, by status, watch and compare, where a scan reads the "
          "newest only (here three of eighteen), and status and compare say how many folders were not read (was: 'no "
          "run matches' for a run older than the newest 2,000, and no word that the counts and the ranking were not "
          f"those of all runs) ({cut.get('total_runs')}, {(cut.get('notes') or [''])[0][:40]}, {one.get('run_id')}, "
          f"{part.stderr.strip()[:60]}, {seen[:1]}, {cmp.get('a')}, {(cmp.get('warnings') or [''])[0][:30]})")
    # A run that is named beyond the scan is not put among the scan's runs: a selection by name takes the same runs
    # whichever group comes first. (With six folders read, name=old is old13 and old12. Was, for the hours in which
    # a named run was read at all: put among them, so the group behind it took it by its name too, "in both groups")
    order = [said(ex(6, "compare", "--a", a, "--b", b)) for a, b in (("old00,old01", "name=old"), ("name=old", "old00,old01"))]
    order = [sorted(x["run"] for x in (c.get(g) or {}).get("runs") or []) for c in order for g in "ab"]
    check(order == [["old00", "old01"], ["old12", "old13"], ["old12", "old13"], ["old00", "old01"]],
          f"compare: runs named beyond the scan and a selection by name give the same groups in either order ({order})")


def env_tests(tmp):
    """In a virtual environment, a program that a command names without a folder is the environment's, at each place
    where the kit starts a caller's command: a launched run, the final evaluation, `env --python`, the loop's
    evaluator and a remote target's on_finish. (Was, on Windows: the base interpreter's, which Windows finds first
    beside the running program, so training ran without the environment's packages.) The last two are functions of
    nnloop and nnremote, tried here because this file makes the environment. And on Windows a program named with
    a folder is the file at that path, however its slashes point; and before `final-eval` records a use it asks
    for the program as the start will look for it."""
    print("== a program named without a folder, in a virtual environment ==")
    (tmp / "bare").mkdir()
    proj, venv = setup(tmp / "bare"), tmp / "bare/venv"
    try:
        made = subprocess.run([PY, "-m", "venv", "--without-pip", str(venv)], capture_output=True, timeout=300).returncode == 0
    except subprocess.TimeoutExpired:  # a venv that takes too long made none: the check below fails, the file goes on
        made = False
    if not made:
        if os.name == "nt":  # the fault was Windows': a skip there would hide the checks that guard its repair
            check(False, "python -m venv makes the virtual environment that the checks below need")
        print("SKIP virtual environment tests (python -m venv made none)")
        return
    vbin = venv / ("Scripts" if os.name == "nt" else "bin")
    vpy, scripts = str(vbin / ("python.exe" if os.name == "nt" else "python")), proj / ".claude/skills/nn-training/scripts"
    # Windows: no folder of the PATH holds a `python`, as in a shell where the environment is not activated, so the
    # name can only come from beside the interpreter. Elsewhere the PATH decides, and an activated environment leads it
    path = os.environ.get("PATH", "")
    env = {"PATH": os.pathsep.join(p for p in path.split(os.pathsep) if p and not shutil.which("python", path=p))
           if os.name == "nt" else str(vbin) + os.pathsep + path}
    say = "import sys; print('prefix=' + sys.prefix)"

    def inside(text, where=venv):  # the interpreter that printed its prefix is the environment's
        got = [x[len("prefix="):].strip() for x in (text or "").splitlines() if x.startswith("prefix=")]
        return bool(got) and os.path.isdir(got[-1]) and os.path.samefile(got[-1], where)

    def kit(*args, timeout=60, env=env):  # expctl, run by the environment's interpreter
        return sh([vpy, str(scripts / "expctl.py"), *args], cwd=proj, env=env, timeout=timeout)

    for i, name in enumerate(("python", "python.exe", "PYTHON") if os.name == "nt" else ("python",)):
        run = jout(kit("launch", "--name", f"bare{i}", "--snapshot", "none", "--", name, "-c", say))
        must_wait(lambda: (proj / run["run_dir"] / "exit.json").exists(), 30, f"bare{i} exit.json")
        check(inside((proj / run["run_dir"] / "stdout.log").read_text(encoding="utf-8", errors="replace"))
              and json.loads((proj / run["run_dir"] / "manifest.json").read_text(encoding="utf-8"))["cmd"] == [name, "-c", say],
              f"a launched `{name} ...` runs in the environment's interpreter, and its record keeps the command as written")
    (proj / "eval/final.py").write_text(say + "\n")  # the config names it: NN_UNSEAL_TEST=1 python eval/final.py
    out = jout(kit("final-eval"))
    check(out.get("ok") and inside(out.get("output_tail")), "final-eval: `python` in the configured command is the environment's")
    exe = (jout(kit("env", "--python", "python")).get("interpreter") or {}).get("executable") or ""
    check(os.path.isfile(exe) and os.path.samefile(os.path.dirname(exe), vbin),
          f"env --python python probes the environment's interpreter ({Path(exe).parent.name or 'none'})")
    # the names that stay the system's to find: with another ending than .exe, with no .exe beside the interpreter or
    # at the path that the name gives. The first four have one, the last of them by a relative path with forward
    # slashes and no ending, and only Windows is given it. Where Windows' full path does not keep the end of a name,
    # the file at that path is not the one the name says: a dot there means the file without an ending, a slash,
    # `/.` or `/x/..` a folder, and a space there is dropped too. Those stay Windows' to find (the last five; were:
    # handed over as the .exe)
    rel = f"../venv/{vbin.name}/python"
    names = ["python", "PYTHON.EXE", vpy, rel, "python.bat", "python3.11", "cmd", "nosuchprogram", os.path.join(".", "python"),
             "C:python", rel + ".bat", rel + "3.11", rel + ".", rel + "/", rel + "/.", rel + " ", rel + "/x/.."]
    if os.name == "nt":  # files of the two other endings lie beside the interpreter, and still are not started from there
        for n in ("python.bat", "python3.11"):
            (vbin / n).write_text("")
    r = sh([vpy, "-c", "import json, sys; sys.path.insert(0, sys.argv[1]); import expctl\n"
            "print(json.dumps([expctl.in_env(x) for x in sys.argv[2:]]))", str(scripts), *names], cwd=proj, env=env)
    got = json.loads(r.stdout) if r.returncode == 0 else [r.stderr[-200:]]
    mine = 4 if os.name == "nt" else 0
    check(len(got) == len(names) and all(os.path.isfile(g or "") and os.path.samefile(g, vpy) for g in got[:mine])
          and not any(got[mine:]),
          "only an .exe beside the interpreter, or at the path that a name with a folder gives, is handed to the start "
          f"({[Path(g).name if g else g for g in got]})")
    for what, code in (
            ("the loop's evaluator, with {python} from a config that says python",
             "import argparse, nnloop\n"
             "cfg = dict(nnloop.expctl.load_config(root), python='python', loop={'eval_command': ['{python}', '-c', say]})\n"
             "C = nnloop.Campaign(root, cfg, 'bare', argparse.Namespace())\n"
             "C.box_eval = []  # the environment lies outside the project, which is all that the evaluator's box shows\n"
             "print(C.evaluate(root).stdout)\n"),
            ("a remote target's on_finish command",
             "import nnremote\n"
             "print(nnremote.after_run(root, nnremote.expctl.load_config(root), ['python', '-c', say], root / 'runs/none', 'box'))\n")):
        r = sh([vpy, "-c", "import sys; sys.path.insert(0, sys.argv[1])\nfrom pathlib import Path\n"
                "root, say = Path(sys.argv[2]), sys.argv[3]\n" + code, str(scripts), str(proj), say], cwd=proj, env=env)
        ok, said = inside(r.stdout), " ".join((r.stderr or r.stdout).split())[-200:]
        check(ok, f"{what}: `python` is the environment's" + ("" if ok else f" ({said})"))
    # A relative path to a program is read from the same folder on every system. After `env --python` that is the
    # folder the command is typed in. The loop's evaluator is a setting of the project: the project root, wherever the
    # loop is called. From the project's folder `eval`, `rel` leads to no file and `../` + rel to the interpreter
    got = [jout(sh([vpy, str(scripts / "expctl.py"), "env", "--python", name], cwd=proj / "eval", env=env)).get("interpreter")
           or {} for name in ("../" + rel, rel)]
    exe = got[0].get("executable") or ""
    check(os.path.isfile(exe) and os.path.samefile(os.path.dirname(exe), vbin) and "error" in got[1],
          "env --python, typed in a subfolder: a relative path is read from that folder (was, outside Windows: from the "
          "project root)")
    r = sh([vpy, "-c", "import sys; sys.path.insert(0, sys.argv[1])\nfrom pathlib import Path\nimport argparse, json, nnloop\n"
            "root, say, out = Path(sys.argv[2]), sys.argv[3], []\n"
            "C = nnloop.Campaign(root, dict(nnloop.expctl.load_config(root), loop={}), 'bare', argparse.Namespace())\n"
            "C.box_eval = []\n"
            "for name in sys.argv[4:]:\n"
            "    C.L['eval_command'] = [name, '-c', say]\n"
            "    try:\n"
            "        out.append(C.evaluate(root).stdout)\n"
            "    except OSError:\n"
            "        out.append(None)\n"
            "print(json.dumps(out))\n", str(scripts), str(proj), say, rel, "../" + rel], cwd=proj / "eval", env=env)
    got = json.loads(r.stdout) if r.returncode == 0 else [r.stderr[-200:], ""]
    check(inside(got[0]) and got[1] is None,
          "the loop's evaluator, called in a subfolder: a relative path is read from the project root (was, on Windows: "
          f"from that subfolder) ({'started' if inside(got[0]) else got[0]}, {'not started' if got[1] is None else 'started'})")
    if os.name == "nt":
        # Called in the project root, the path goes to Windows as written: cmd.exe, which runs a batch file, splits a
        # full path without a space at a comma, so made a full one this evaluator's path was not started
        root2, name = tmp / "bare/a,b", "scripts\\eval.cmd"
        (root2 / "scripts").mkdir(parents=True)
        (root2 / name).write_text("@echo as %0\n")
        r = sh([vpy, "-c", "import sys; sys.path.insert(0, sys.argv[1])\nfrom pathlib import Path\nimport argparse, nnloop\n"
                "root = Path(sys.argv[2])\n"
                "C = nnloop.Campaign(root, dict(nnloop.expctl.load_config(root), loop={}), 'bare', argparse.Namespace())\n"
                "C.box_eval, C.L['eval_command'] = [], [sys.argv[3]]\nr = C.evaluate(root)\n"
                "print(r.stdout + r.stderr)\n", str(scripts), str(root2), name], cwd=root2, env=env)
        ok, said = f"as {name}" in r.stdout, " ".join((r.stderr or r.stdout).split())[-200:]
        check(ok, "the loop's evaluator, called in the project root: a batch file by a relative path starts as "
              "written, also where the project's path holds a comma" + ("" if ok else f" ({said})"))
    # The check before a use asks as the start will. On Windows with the variable that takes the current folder out
    # of the search, as an agent's shells have it and a user's terminal has not, and with one more folder on the PATH
    receipt, cfgp, onpath = proj / ".claude/state/final-eval/receipt.jsonl", proj / ".claude/nn-training.json", tmp / "bare/onpath"
    cfg, env2 = json.loads(cfgp.read_text()), env
    onpath.mkdir()
    if os.name == "nt":
        env2 = dict(env, PATH=str(onpath) + os.pathsep + env["PATH"], NoDefaultCurrentDirectoryInExePath="1")

    def final(program, *more):  # a further use with this program in the configured command: what it said, the rows it wrote
        cfgp.write_text(json.dumps(dict(cfg, final_eval_commands=[f"NN_UNSEAL_TEST=1 {program} eval/final.py"]), indent=1))
        n = len(receipt.read_bytes().splitlines())
        out = jout(kit("final-eval", "--again", "another program", *more, env=env2))
        return out, len(receipt.read_bytes().splitlines()) - n

    if os.name != "nt":
        (onpath / "onlyhere").write_text("#!/bin/sh\necho ran $1\n")
        (onpath / "onlyhere").chmod(0o755)
        out, n = final(f'PATH="{onpath}" onlyhere')
        check(out.get("ok") and n == 2 and "ran eval/final.py" in (out.get("output_tail") or ""),
              "final-eval: a program that only the PATH in front of the command holds is found (was: refused, by the kit's own PATH)")
        out, n = final("PATH=/nonexistent python")
        check("not found" in (out.get("error") or "") and n == 0, "final-eval: a program that the PATH in front of the "
              "command does not hold is refused before a use is recorded (was: recorded, and then not started)")
        return
    # a copy of the environment inside the project: only a path without `./` or `../` in front is one that Windows,
    # with that variable, does not find by forward slashes
    shutil.copytree(venv, proj / "env2")
    rel2 = f"env2/{vbin.name}/python"
    out, n = final(rel2)
    check(out.get("ok") and n == 2 and inside(out.get("output_tail"), proj / "env2"), "final-eval: a program named by a "
          "relative path with forward slashes and no ending is the file at that path (was: refused, or recorded and not started)")
    for i, name in enumerate((rel2, rel2 + ".exe")):
        run = jout(kit("launch", "--name", f"rel{i}", "--snapshot", "none", "--", name, "-c", say, env=env2))
        must_wait(lambda: (proj / run["run_dir"] / "exit.json").exists(), 30, f"rel{i} exit.json")
        check(inside((proj / run["run_dir"] / "stdout.log").read_text(encoding="utf-8", errors="replace"), proj / "env2")
              and json.loads((proj / run["run_dir"] / "manifest.json").read_text(encoding="utf-8"))["cmd"] == [name, "-c", say],
              f"a launched `{name} ...` is the file at that path too (was: not started), and its record keeps the command as written")
    # what a shell takes each of these names for: a batch file on the PATH, an .exe behind a dot in the name, a script
    # on the PATH, a file of the project root, a batch file by forward slashes. Without a shell Windows starts none
    (onpath / "onlycmd.cmd").write_text("@exit /b 0\n")
    for name in ("tool3.11.exe", "tool.py"):
        (onpath / name).write_text("")
    (proj / "onlyroot.exe").write_text("")
    for folder in ("tools", "sp ace"):
        (proj / folder).mkdir(exist_ok=True)
        (proj / folder / "final.cmd").write_text("@echo ran [%1] [%2]\n")
    got = [final(p) for p in ("onlycmd", "tool3.11", "tool.py", "onlyroot", "tools/final.cmd")]
    errs = [(o.get("error") or "").lower() for o, n in got]
    check(all("not found" in e for e in errs) and not any(n for o, n in got) and "onlycmd.cmd" in errs[0] and "tool3.11.exe" in errs[1],
          "final-eval: a name that the start will not find is refused before a use is recorded, and the refusal names "
          f"the file a shell would have taken (was: recorded, and then not started; new rows {[n for o, n in got]})")
    out, n = final('"sp ace\\final.cmd"', "--", "a b")
    check(out.get("ok") and n == 2 and 'ran [eval/final.py] ["a b"]' in (out.get("output_tail") or ""),
          "final-eval: a batch file stays Windows' to start, which takes its quoted path with a space (handed over: not)")
    # cmd.exe ends a batch file's path that is not in quotes at a comma or a bracket (most other such signs the check
    # for a shell refuses first): refused before a use is recorded. In quotes the same file starts
    for folder in ("to,ols", "to(1)"):
        (proj / folder).mkdir()
        (proj / folder / "final.cmd").write_text("@echo ran [%1] [%2]\n")
    got = [final(p) for p in ("to,ols\\final.cmd", "to(1)\\final.cmd")]
    errs = [o.get("error") or "" for o, n in got]
    check("acts on ','" in errs[0] and "acts on '('" in errs[1] and not any(n for o, n in got),
          "final-eval: a batch file whose path cmd.exe would cut is refused before a use is recorded, and the refusal "
          f"names the sign (was: recorded, and then not started; new rows {[n for o, n in got]})")
    out, n = final('"to,ols\\final.cmd"')
    check(out.get("ok") and n == 2 and "ran [eval/final.py] []" in (out.get("output_tail") or ""),
          "final-eval: the same path in double quotes starts")


def near(a, b, tol=1e-9):
    return isinstance(a, (int, float)) and abs(a - b) <= tol * max(1.0, abs(b))


def main():
    tmp = Path(tempfile.mkdtemp(prefix="nnkit-"))
    try:
        return _main_body(tmp)
    except BaseException as e:
        FAILS.append(f"uncaught {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
        print("\nRESULT:", f"{len(FAILS)} FAILURES")
        for f in FAILS:
            print("  -", f)
        return 1
    finally:
        try:
            proj_dir = tmp / "proj"
            if (proj_dir / ".claude/skills/nn-training/scripts/expctl.py").is_file():
                st = jout(expctl(proj_dir, "status", "--no-gpu"))
                for a in st.get("active") or []:
                    expctl(proj_dir, "stop", a["run_id"], "--kill-after", "0s", "--wait", "10s", timeout=20)
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


def _main_body(tmp: Path):
    proj = setup(tmp)
    print("project:", proj)

    # 1. empty status
    st = jout(expctl(proj, "status", "--no-gpu"))
    check(st["total_runs"] == 0 and st["counts"] == {}, "empty status has zero runs")
    check(any("no runs" in n for n in st["notes"]), "empty status explains no runs")

    # 2. hash + env
    h = jout(expctl(proj, "hash"))
    check(len(h["source_hash"]) == 64 and h["git"]["dirty"], "hash reports source hash and dirty tree")
    check(h["files_size_only"] >= 1, "large tracked file hashed by size only")
    check(len(h.get("frozen_hash") or "") == 64 and (h.get("frozen_files"), h.get("frozen_size_only")) == (1, 0),
          f"hash reports one hash over the frozen files, read in full ({h.get('frozen_hash')}, {h.get('frozen_files')})")
    fzf = proj / "eval/metrics.py"  # the same evaluator as git checks it out elsewhere: with the other line ends
    as_is = fzf.read_bytes()
    ends = []
    for eol in (b"\n", b"\r\n"):
        fzf.write_bytes(as_is.replace(b"\r\n", b"\n").replace(b"\n", eol))
        ends.append(jout(expctl(proj, "hash"))["frozen_hash"])
    fzf.write_bytes(as_is)
    check(ends == [h["frozen_hash"]] * 2, f"the frozen files' hash is the same with LF and with CRLF line ends ({ends})")  # was: two
    # frozen files beyond the bytes that every call reads: read in full too, once and again after a change. (Was:
    # counted by their size alone, so that a change inside one left the hash as it was.) The count of those bytes is
    # lowered here; the folder is the snippet's own
    code = ("import sys, json, os; sys.path.insert(0, sys.argv[1]); import expctl\nfrom pathlib import Path\n"
            "root, cfg, out = Path(sys.argv[2]), {'frozen_paths': ['eval/**'], 'runs_dir': 'runs'}, {}\n"
            "expctl.FROZEN_READ = 1 << 16\n"
            "big, kept = root / 'eval/val.bin', root / expctl.FROZEN_KEPT\n"
            "def fz(how='kept'): return expctl.frozen_state(root, cfg, how)['frozen_hash']\n"
            "def names(): return sorted(json.loads(kept.read_text())) if kept.exists() else None\n"
            "def poke(byte, long_ago):\n"
            "    with open(big, 'r+b') as f:\n        f.seek(100000)\n        f.write(byte)\n"
            "    if long_ago: os.utime(big, (1e9, 1e9))\n"
            "(root / 'eval').mkdir(parents=True)\n(root / 'eval/metrics.py').write_text('x = 1\\n')\n"
            "big.write_bytes(bytes(200000))\nos.utime(big, (1e9, 1e9))\n"
            "out['size'], out['first'], out['kept'] = fz('size'), fz(), names()\n"
            "poke(b'x', False)\n"
            "out['size2'], out['changed'], out['kept2'] = fz('size'), fz(), names()\n"
            "poke(b'\\0', True)\n"
            "out['back'] = fz()\n"
            "k = json.loads(kept.read_text()); k['eval/val.bin'][1] = '0' * 64; kept.write_text(json.dumps(k))\n"
            "out['planted'], out['launch'], out['after'] = fz(), expctl.frozen_state(root, cfg)['frozen_hash'], fz()\n"
            "st = big.stat(); key = [st.st_size, st.st_mtime_ns, st.st_ctime_ns]\n"
            "bad = {'a lone surrogate': [key, '\\ud800'], 'any text': [key, 'not a digest'], 'no text': [key, ''],\n"
            "       '64 capitals': [key, 'A' * 64], 'a number': [key, 5]}\n"
            "bad = {k: json.dumps({'eval/val.bin': v}) for k, v in bad.items()}\n"
            "bad.update({'a list': '[1, 2]', 'no JSON': '{', 'nested too deep': '[' * 100000 + ']' * 100000})\n"
            "out['bad'] = {}\n"
            "for name, text in bad.items():\n"
            "    kept.write_text(text)\n"
            "    try:\n        out['bad'][name] = fz() == out['first']\n"
            "    except Exception as e:\n        out['bad'][name] = type(e).__name__\n"
            "print(json.dumps(out))\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(tmp / "frozen-big")], cwd=proj)
    fb = json.loads(r.stdout) if r.returncode == 0 else {}
    check(fb and fb["first"] not in (fb["size"], fb["changed"]) and fb["size2"] == fb["size"] and fb["back"] == fb["first"],
          f"a change inside a frozen file beyond the bytes that every call reads changes the hash, and the file as it "
          f"was gives the first hash again (was: the hash by size, which such a change leaves as it is) ({fb}, {r.stderr[-300:]})")
    # changed on 15 November 2026: this check said that a launch uses a planted hash; a launch reads every file now
    check(fb and fb["kept"] == ["eval/val.bin"] and fb["kept2"] == [] and fb["planted"] != fb["first"]
          and fb["launch"] == fb["after"] == fb["first"],
          f"such a file's hash is kept while its size and times stand, and not for a file written this moment; a "
          f"hash planted there is used by `status` alone (was: by a launch too), never by a launch, `expctl hash` or "
          f"the final evaluation, whose read also puts it right ({fb})")
    check(fb and len(fb["bad"]) == 8 and all(v is True for v in fb["bad"].values()),
          "kept hashes that are no hashes are not used, and the file is read: a text that cannot be encoded made the "
          "call fail, any other text gave another hash until `expctl hash` was run, and a file nested too deep made "
          f"it fail with a RecursionError ({fb.get('bad')})")
    # The same from end to end, in a project of its own: the hash that a launch records does not depend on a file in
    # the project. (Was: a large frozen file changed with its times set back and its old hash written under its new
    # size and times gave the next run's record the hash of the files as they had been.)
    side = tmp / "frozen-launch"
    (side / ".claude").mkdir(parents=True)
    (side / "eval").mkdir()
    (side / ".claude/nn-training.json").write_text(json.dumps({"frozen_paths": ["eval/**"], "min_free_disk_gb": 0}))
    big, keptf = side / "eval/val.bin", side / ".claude/state/frozen-size-cache.json"
    with open(big, "wb") as f:
        f.seek((65 << 20) - 1)  # beyond the 64 MiB that every call reads
        f.write(b"\0")
    os.utime(big, (1e9, 1e9))
    xp = [PY, str(proj / ".claude/skills/nn-training/scripts/expctl.py"), "--root", str(side)]

    def launched(name):  # the frozen files' hash in a new run's record, and the one `expctl hash` prints right after
        d = side / jout(sh(xp + ["launch", "--name", name, "--snapshot", "none", "--allow-duplicate", "--", PY, "-c", "pass"],
                           cwd=side))["run_dir"]
        must_wait(lambda: (d / "exit.json").exists(), 30, f"frozen launch {d.name} exit.json")
        return json.loads((d / "manifest.json").read_text()).get("frozen_hash"), jout(sh(xp + ["hash"], cwd=side))["frozen_hash"]

    h1, said1 = launched("a")
    old = ((json.loads(keptf.read_text()) if keptf.exists() else {}).get("eval/val.bin") or [0, ""])[1]
    with open(big, "r+b") as f:
        f.seek(30 << 20)
        f.write(b"x")
    os.utime(big, (1e9, 1e9))
    st = big.stat()
    keptf.write_text(json.dumps({"eval/val.bin": [[st.st_size, st.st_mtime_ns, st.st_ctime_ns], old]}))
    h2, said2 = launched("b")
    check(len(old) == 64 and h1 and h1 == said1 and h2 == said2 and h2 != h1,
          "a launch records the hash of the frozen files as they are: a frozen file of 65 MiB changed in its middle, "
          "its times set back and its old hash written under its new size and times gives the next run another hash, "
          f"the one `expctl hash` prints (was: the first run's) (kept hash of {len(old)} characters, first {str(h1)[:12]} "
          f"and {str(said1)[:12]}, then {str(h2)[:12]} and {str(said2)[:12]})")
    made = [proj / n for n in ("AGENTS.md", ".mcp.json", ".codex/hooks.json", ".cursor/cli.json",
                               ".agents/skills/x/SKILL.md", "experiments/JOURNAL.md")]
    for p in made:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x\n")
    h2 = jout(expctl(proj, "hash"))
    check(h2["source_hash"] == h["source_hash"] and h2["git"]["dirty_examples"] == h["git"]["dirty_examples"],
          "the files of the agent ports and the journal are not experiment source: they change neither the source hash "
          f"nor the list of uncommitted changes ({h2['git']['dirty_examples']})")
    for p in made[:2]:
        p.unlink()
    for n in (".codex", ".cursor", ".agents", "experiments"):
        shutil.rmtree(proj / n)
    e = jout(expctl(proj, "env", "--python", PY))
    check("interpreter" in e and "packages" in e["interpreter"], "env probes interpreter packages")
    if sys.platform == "darwin":  # no /proc/meminfo and no nvidia-smi there
        check(isinstance(e.get("ram_gb"), float) and e["ram_gb"] > 1 and e.get("chip"),
              f"env reports a Mac's memory and chip ({e.get('ram_gb')} {e.get('chip')})")
    # --probe tries what training relies on for speed, each in a process of its own. Here a stand-in torch in the
    # project folder answers, so the check needs neither torch nor a GPU
    pp = tmp / "probe-proj"
    pp.mkdir()
    (pp / "torch.py").write_text("raise ImportError('stand-in')\n")
    e = jout(sh([PY, str(proj / ".claude/skills/nn-training/scripts/expctl.py"), "--root", str(pp), "env", "--python", PY,
                 "--probe"], cwd=pp))
    fp = (e.get("interpreter") or {}).get("fast_paths") or {}
    check(list(fp) == ["cuda", "bf16_autocast", "flash_attention", "fused_adamw", "compile"]
          and all(v == "failed: ImportError: stand-in" for v in fp.values()),
          f"env --probe reports each fast path from a process of its own, run in the project folder ({fp})")
    code = ("import json, os, sys\nsys.path.insert(0, sys.argv[1])\nimport expctl\n"
            "die = 'import os; os._exit(-1073741819)' if os.name == 'nt' else 'import os; os.kill(os.getpid(), 9)'\n"
            "expctl.FAST_PATHS = [('fine', False, 30, 'print(1); print(\"cpu, 2 s\")'), ('broken', False, 30, 'raise RuntimeError(\"no kernel\")'),\n"
            "                     ('dies', False, 30, die), ('slow', False, 1, 'import time; time.sleep(30)'), ('gpu', True, 30, 'print(1)')]\n"
            "adv = [len(expctl.advisories({'datasets': v, 'torch': t})) for v, t in\n"
            "       (('5.1.0', '2.15.0'), ('5.2.0', '2.9.1+cu130'), ('5.2', None), (None, '2.14.1+cu130'), ('4.0.0', '2.13.0'))]\n"
            "print(json.dumps([expctl.fast_paths(sys.executable, '.', False), adv, expctl.advisories({'datasets': '5.1.0'})]))\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts")], cwd=proj)
    fp, adv, text = json.loads(r.stdout) if r.returncode == 0 else ({}, [], [])
    check(fp.get("fine") == "ok (cpu, 2 s)" and fp.get("broken") == "failed: RuntimeError: no kernel"
          and str(fp.get("dies")).startswith("crashed: exit code ") and fp.get("slow") == "timeout after 1 s"
          and str(fp.get("gpu")).startswith("skipped"),
          f"a fast path that fails, ends the interpreter or hangs is reported and the others still run ({fp} {r.stderr[-300:]})")
    check(adv == [1, 0, 0, 1, 2] and "CVE-2026-57845" in "".join(text) and "5.2.0" in "".join(text),
          f"env warns about an installed version that a dated advisory names, and not about a fixed one ({adv} {text})")
    # audit-splits: how many records the configured splits share. Counts only, never a row.
    sp = tmp / "split-proj"
    (sp / ".claude").mkdir(parents=True)
    (sp / "data/test").mkdir(parents=True)
    scfg = {"splits": {"train": "data/train.jsonl", "val": "data/val.csv", "test": "data/test"}}
    (sp / ".claude/nn-training.json").write_text(json.dumps(scfg))
    train = ['{"text": "The  cat sat", "label": 1}', '{"label": 1, "text": "the cat sat"}', '{"text": "a dog", "label": 0}', "",
             '{"text": "ﬁne Über", "label": 2}']
    (sp / "data/train.jsonl").write_text("\n".join(train) + "\n", encoding="utf-8")
    (sp / "data/val.csv").write_text('text,label\n"THE CAT   SAT",1\n"a bird",0\n', encoding="utf-8")
    (sp / "data/test/a.jsonl").write_text('{"label": 0, "text": "A dog"}\n{"text": "a fish", "label": 1}\n', encoding="utf-8")
    (sp / "data/test/.gitkeep").write_text("")

    def audit(*args):
        r = sh([PY, str(proj / ".claude/skills/nn-training/scripts/expctl.py"), "--root", str(sp), "audit-splits", *args], cwd=sp)
        return r, (json.loads(r.stdout) if r.stdout.strip().startswith("{") else {})

    r, a = audit()
    s, shared = a.get("splits") or {}, {tuple(x["splits"]): x["shared"] for x in a.get("shared") or []}
    check(r.returncode == 1 and a.get("ok") is False
          and [(s[n]["records"], s[n]["unique"]) for n in ("train", "val", "test")] == [(4, 3), (2, 2), (2, 2)]
          and shared == {("train", "val"): 0, ("train", "test"): 1, ("val", "test"): 0}
          and s["test"]["counted"] == {"rows": 2} and not any(w in r.stdout.lower() for w in ("cat", "dog", "fish", "bird")),
          f"audit-splits counts records, distinct records and the records two splits share, and prints no row ({r.stdout[-600:]} {r.stderr[-300:]})")
    r, k = audit("--key", "text")
    ks, kshared = k.get("splits") or {}, {tuple(x["splits"]): x["shared"] for x in k.get("shared") or []}
    check(r.returncode == 1 and kshared == {("train", "val"): 1, ("train", "test"): 1, ("val", "test"): 0}
          and (ks["train"]["records"], ks["train"]["unique"]) == (4, 3) and k.get("key") == "text",
          f"audit-splits --key compares one field, across .jsonl and .csv files and whatever the case or spacing ({kshared})")
    (sp / "data/train.jsonl").write_text("\n".join(reversed(train)) + "\n", encoding="utf-8")
    again = audit()[1]
    (sp / "data/train.jsonl").write_text("\n".join(train[2:]) + "\n", encoding="utf-8")
    r, less = audit()
    rec = sp / ".claude/state/final-eval/split-audits.jsonl"
    lines = rec.read_bytes().splitlines() if rec.is_file() else []
    check(again["splits"]["train"]["fingerprint"] == s["train"]["fingerprint"] != less["splits"]["train"]["fingerprint"]
          and less["splits"]["test"]["fingerprint"] == s["test"]["fingerprint"] and len(s["train"]["fingerprint"]) == 64
          and len(lines) == 4 and json.loads(lines[1])["prev"] == hashlib.sha256(lines[0]).hexdigest()
          and json.loads(lines[1])["key"] == "text" and b"dog" not in rec.read_bytes().lower(),
          "audit-splits gives each split a fingerprint that the order of its records does not change and a changed "
          "record does, and appends every audit to a chained record")
    (sp / "data/test/b.parquet").write_bytes(b"PAR1")
    packed = audit()[0]
    (sp / "data/test/b.parquet").unlink()
    nokey = audit("--key", "nope")[0]
    (sp / ".claude/nn-training.json").write_text("{}")
    unset = audit()[0]
    check(packed.returncode == 2 and "project's own loader" in packed.stdout and nokey.returncode == 2
          and "no records with the field 'nope'" in nokey.stdout and unset.returncode == 2 and "names no splits" in unset.stdout
          and len(rec.read_bytes().splitlines()) == 4,
          f"audit-splits refuses a file it cannot read record by record, a field no row has and a config without splits "
          f"({packed.stdout[-200:]} {nokey.stdout[-200:]} {unset.stdout[-200:]})")

    def audit_guard():
        r = sh([PY, str(proj / ".claude/hooks/nn_guard.py")], cwd=sp, env={"CLAUDE_PROJECT_DIR": str(sp)},
               inp=json.dumps({"tool_name": "Bash", "session_id": "t", "cwd": str(sp),
                               "tool_input": {"command": "python expctl.py --root . audit-splits --key text"}}))
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout.strip() else r.returncode

    (sp / ".claude/nn-training.json").write_text(json.dumps(scfg))
    free = audit_guard()
    (sp / ".claude/nn-training.json").write_text(json.dumps(dict(scfg, sealed_paths=["data/test/**"])))
    asked = audit_guard()
    check(free == 0 and asked == "ask",
          f"the guard asks before an audit of splits where the config seals a path, and not where nothing is sealed ({free}, {asked})")

    # 3. launch OK run (snapshot copy)
    # 200 steps (10 s): the run must still be alive when the status line and the watch below look at it, and every
    # expctl call costs a few tenths of a second on Windows
    (proj / ".env").write_text("API_KEY=not-a-real-key\n")  # git has not been told to ignore it: it counts as source
    r = expctl(proj, "launch", "--name", "ok-run", "--seed", "1", "--note", "baseline", "--", PY, "train.py", "--steps", "200", "--seed", "1")
    lo = jout(r)
    check(lo["ok"] and lo["pid"], "launch ok-run returns pid")
    rid_ok = lo["run_id"]
    rd = proj / lo["run_dir"]
    check((rd / "src/train.py").exists() and (rd / "src/untracked_new.py").exists(), "snapshot copied tracked+untracked files")
    man_ok = json.loads((rd / "manifest.json").read_text())
    check(man_ok.get("frozen_hash") == h["frozen_hash"] and man_ok.get("frozen_files") == 1,
          f"a launched run records the hash of the frozen files it was made under ({man_ok.get('frozen_hash')})")
    # samefile() is true for a symlink and for its Windows stand-ins (junction, hard link), false for a copy
    check(os.path.samefile(rd / "src/data/train.csv", proj / "data/train.csv") and not (rd / "src/data/test").exists()
          and not os.path.samefile(rd / "src/data", proj / "data"),
          "snapshot links ignored data but leaves the sealed test split out")
    check(os.path.samefile(rd / "src/big.bin", proj / "big.bin"), "snapshot links large tracked file")
    check(os.path.samefile(rd / "src/.env", proj / ".env"),
          "snapshot links a file named like a credential: the runs folder gets no copy of it (was: copied)")
    check("return float" in (rd / "src/eval/metrics.py").read_text(), "snapshot contains uncommitted changes")
    check((rd / "src.patch").exists(), "uncommitted patch saved")
    # mid-run status
    ok_running = wait_for(lambda: state_of(proj, rid_ok)[0] == "running", 15)
    check(bool(ok_running), "ok-run observed running")
    must_wait(lambda: any(a.get("step") for a in jout(expctl(proj, "status", "--no-gpu"))["active"] if a["run_id"] == rid_ok), 10, "ok-run step reported")
    st = jout(expctl(proj, "status", "--no-gpu"))
    act = [a for a in st["active"] if a["run_id"] == rid_ok]
    check(bool(act) and "progress" in act[0], "active entry has progress")
    # duplicate refused
    dup = expctl(proj, "launch", "--name", "ok-run", "--seed", "1", "--", PY, "train.py", "--steps", "200", "--seed", "1")
    check(dup.returncode == 4, "duplicate launch refused")
    # statusline
    sl = sh([PY, str(proj / ".claude/hooks/nn_statusline.py")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)},
            inp=json.dumps({"model": {"display_name": "Opus"}}))
    check("train: 1 running" in sl.stdout, f"statusline prints: {sl.stdout.strip()}")
    # its liveness probe once was os.kill(pid, 0), which terminates the process on Windows
    check(state_of(proj, rid_ok)[0] == "running", "statusline leaves the run alive")

    # 3b. watch (Monitor-style event stream) on the running ok-run
    wproc = subprocess.Popen([PY, str(proj / ".claude/skills/nn-training/scripts/expctl.py"), "watch", rid_ok,
                              "--interval", "1s", "--max-time", "90s", "--heartbeat", "20s"],
                             cwd=proj, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    # 3c. tmux-detached launch (skipped when tmux is not installed)
    tm = None
    if shutil.which("tmux"):
        tm = jout(expctl(proj, "launch", "--via", "tmux", "--name", "tmuxrun", "--", PY, "train.py", "--steps", "30", "--seed", "5"))
        check(tm.get("ok") and tm.get("pid") and tm.get("via") == "tmux", f"tmux launch reports pid ({tm.get('pid')}, {tm.get('via')})")
        try:
            tm_sup = json.loads((proj / tm["run_dir"] / "pid.json").read_text()).get("supervisor_pid")
        except (KeyError, OSError, ValueError):
            tm_sup = None
        check(tm_sup is not None and tm.get("supervisor_pid") == tm_sup,
              "a launch through tmux, which holds no process of the supervisor's, names the supervisor that the run's "
              f"record names ({tm.get('supervisor_pid')}, the record: {tm_sup})")
        sess = json.loads((proj / tm["run_dir"] / "manifest.json").read_text()).get("tmux_session")
        check(bool(sess) and subprocess.run(["tmux", "has-session", "-t", sess]).returncode == 0, "tmux session exists while running")
    else:
        print("SKIP tmux tests (tmux not installed)")

    # 4. crash, nan, nopoll-hang, no-runlog, deadline, subdir
    crash = jout(expctl(proj, "launch", "--name", "crash", "--", PY, "train.py", "--mode", "crash"))
    nan = jout(expctl(proj, "launch", "--name", "nan", "--", PY, "train.py", "--mode", "nan", "--steps", "20"))
    hang = jout(expctl(proj, "launch", "--name", "hang", "--", PY, "train.py", "--mode", "hang"))
    plain = jout(expctl(proj, "launch", "--name", "plain", "--snapshot", "none", "--", PY, "-c",
                        "import sys; print('plain ok ' + sys.argv[1])", "{run_dir}"))
    vanish = jout(expctl(proj, "launch", "--name", "vanish", "--", PY, "train.py", "--mode", "vanish"))
    dl = jout(expctl(proj, "launch", "--name", "deadline", "--deadline", "2s", "--", PY, "train.py", "--steps", "2000"))
    subr = expctl(proj, "launch", "--name", "subdir", "--", PY, "hello.py", env=None, timeout=60)
    # launch from subdir: emulate by running expctl with cwd=sub
    subr = sh([PY, str(proj / ".claude/skills/nn-training/scripts/expctl.py"), "--root", str(proj), "launch", "--name", "subdir", "--", PY, "hello.py"], cwd=proj / "sub")
    sub = jout(subr)

    def terminal(rid):
        s, _ = state_of(proj, rid)
        return s if s not in ("starting", "running", "stalled") else None

    check(wait_for(lambda: terminal(crash["run_id"]) == "failed", 20) is not None, "crash run -> failed")
    det = jout(expctl(proj, "status", "--run", crash["run_id"]))
    check("CUDA out of memory" in (det.get("reason") or ""), f"crash reason captured: {det.get('reason')}")
    check(wait_for(lambda: terminal(nan["run_id"]), 20) is not None, "nan run terminates")
    stn = jout(expctl(proj, "status", "--no-gpu"))
    check(any("non-finite" in a and nan["run_id"] in a for a in stn["alerts"]), "non-finite alert raised")
    cvn = jout(expctl(proj, "curve", nan["run_id"]))
    check(cvn.get("loss_series") == "train/loss" and any(
        "train/loss is not finite from step 10 on" in f and "one step went wrong" in f for f in cvn["findings"]),
        "curve says from which step a loss that RunLog wrote is not finite, and that the values before it were ordinary "
        f"({cvn.get('findings')})")
    check(wait_for(lambda: terminal(plain["run_id"]) == "completed", 15) is not None, "plain (no runlog) -> completed (inferred)")
    detp = jout(expctl(proj, "status", "--run", plain["run_id"]))
    check("inferred" in detp, "plain run flagged as inferred")
    said = (proj / plain["run_dir"] / "stdout.log").read_text(encoding="utf-8", errors="replace").strip()[len("plain ok "):]
    kept = json.loads((proj / plain["run_dir"] / "manifest.json").read_text(encoding="utf-8"))["cmd"][-1]
    check(os.path.isdir(said) and os.path.samefile(said, proj / plain["run_dir"]) and kept == "{run_dir}",
          "{run_dir} in a launched command is the run's own folder, and the manifest keeps the placeholder for a resume "
          f"(said {Path(said).name!r}, kept {kept!r})")
    check(wait_for(lambda: terminal(vanish["run_id"]) == "incomplete", 15) is not None,
          "exit code 0 without RunLog's result.json -> incomplete, not completed")
    check(wait_for(lambda: terminal(dl["run_id"]) == "timeout", 25) is not None, "deadline run -> timeout")
    check(wait_for(lambda: terminal(sub["run_id"]) == "completed", 15) is not None, "subdir launch completes")
    subdet = jout(expctl(proj, "status", "--run", sub["run_id"]))
    check(any("x,y" in ln for ln in subdet["log_tail"]) and any("/src/sub" in ln.replace("\\", "/") for ln in subdet["log_tail"]),
          "subdir run executed in snapshot/sub with data link")

    # stalled detection. The alert is read from the status call that showed the state: status takes a heartbeat's age
    # from the system's clock, and where that clock steps by seconds the next call can find the heartbeat fresh again
    stalled = wait_for(lambda: [st for state, st in [state_of(proj, hang["run_id"])] if state == "stalled"], 20)
    check(bool(stalled), "hanging run -> stalled")
    check(bool(stalled) and any("heartbeat" in a and hang["run_id"] in a for a in stalled[0]["alerts"]),
          "stalled alert raised")
    # stop (escalates to SIGKILL because the loop does not poll)
    stp = jout(expctl(proj, "stop", hang["run_id"], "--wait", "20s", timeout=40))
    check(stp["ok"] and stp.get("final_state") == "interrupted", f"stop of hanging run -> interrupted ({stp})")
    ex = json.loads((proj / hang["run_dir"] / "exit.json").read_text())
    check(ex.get("escalated_to_sigkill") is True, "supervisor escalated to SIGKILL after kill_after_s")

    # graceful stop of a polling run
    long = jout(expctl(proj, "launch", "--name", "long", "--", PY, "train.py", "--steps", "5000", "--sleep", "0.02"))
    must_wait(lambda: state_of(proj, long["run_id"])[0] == "running", 15, "long run running")
    mac = sys.platform == "darwin"  # there a live run holds off idle sleep with the system's caffeinate

    def no_process(pid):  # used on macOS only: signal 0 asks whether the process exists
        try:
            os.kill(pid, 0)
        except OSError:
            return True
        return False

    ka = json.loads((proj / long["run_dir"] / "pid.json").read_text()).get("keep_awake_pid")
    if mac:
        what = sh(["ps", "-o", "command=", "-p", str(ka)], cwd=proj).stdout.strip() if ka else ""
        check("caffeinate" in what and f"-w {long['pid']}" in what, f"a live run keeps a Mac from idle sleep ({ka}: {what})")
    else:
        check(ka is None, "no sleep guard is started on a system other than macOS")
    stp2 = jout(expctl(proj, "stop", long["run_id"], "--wait", "20s", timeout=40))
    res2 = json.loads((proj / long["run_dir"] / "result.json").read_text())
    check(stp2.get("final_state") == "interrupted" and res2["state"] == "interrupted" and res2["last_ckpt"],
          "graceful stop -> RunLog interrupted with last checkpoint")
    # stop signals the supervisor only while that pid is still the process the launch recorded. Here another
    # program has the pid, as after a restart: it must be left alone, and the run is stopped by its own process.
    # In these two checks the run's supervisor lives on, with a record that no longer names it. On Linux the stop
    # finds it among the parents of the run's process, by its command line, and signals it alone (since 29 November
    # 2026; was: the signal to the run's process, beside the one that this supervisor sends on the request file).
    # Elsewhere a stop reads no command line, and the run is stopped by its own process, as before
    way = "supervisor" if sys.platform.startswith("linux") else "process"
    reuse = jout(expctl(proj, "launch", "--name", "reuse", "--", PY, "train.py", "--steps", "5000", "--sleep", "0.02"))
    must_wait(lambda: state_of(proj, reuse["run_id"])[0] == "running", 15, "reuse run running")
    by = subprocess.Popen([PY, "-c", "import time; time.sleep(120)"])
    pjp = proj / reuse["run_dir"] / "pid.json"
    pj = json.loads(pjp.read_text())
    known = isinstance(pj.get("supervisor_start"), (int, float))
    pjp.write_text(json.dumps(dict(pj, supervisor_pid=by.pid, supervisor_key="another-boot:1",
                                   supervisor_start=(pj.get("supervisor_start") or 0) - 600)))
    stp3 = jout(expctl(proj, "stop", reuse["run_id"], "--wait", "40s", timeout=80))
    time.sleep(0.5)
    check(known and stp3.get("ok") and stp3.get("via") == way and by.poll() is None,  # was: the signal went to it
          f"stop leaves a program alone that only has the recorded supervisor's pid ({stp3}, bystander {by.poll()})")
    # the record of an older launch has no start time of the supervisor: the launch's own time stands for it
    old = jout(expctl(proj, "launch", "--name", "oldrec", "--", PY, "train.py", "--steps", "5000", "--sleep", "0.02", "--seed", "7"))
    must_wait(lambda: state_of(proj, old["run_id"])[0] == "running", 15, "oldrec run running")
    pjp = proj / old["run_dir"] / "pid.json"
    pj = {k: v for k, v in json.loads(pjp.read_text()).items() if k not in ("supervisor_start", "supervisor_key")}
    pjp.write_text(json.dumps(dict(pj, supervisor_pid=by.pid, started_at=pj["started_at"] - 600)))
    stp4 = jout(expctl(proj, "stop", old["run_id"], "--wait", "40s", timeout=80))
    time.sleep(0.5)
    check(stp4.get("ok") and stp4.get("via") == way and by.poll() is None,  # was: the signal went to it
          f"stop leaves it alone too where the record has no start time of the supervisor ({stp4}, bystander {by.poll()})")
    by.kill()

    def hangs(d):  # the toy script obeys a request up to its step 4 and hangs from step 5 on
        return wait_for(lambda: (d / "metrics.jsonl").exists() and '"step": 5' in (d / "metrics.jsonl").read_text(), 15)

    if sys.platform.startswith("linux"):  # the proof asks /proc
        # A run can write its own records. Here they name another program, which reads the run's metrics, as the run's
        # process and as its supervisor: the stop signals nothing, and the supervisor ends the run by the request file
        forged = jout(expctl(proj, "launch", "--name", "forged", "--", PY, "train.py", "--mode", "hang", "--seed", "9"))
        fdir = proj / forged["run_dir"]
        hangs(fdir)
        viewer = subprocess.Popen([PY, "-c", "import sys, time; f = open(sys.argv[1]); print('open', flush=True); time.sleep(120)",
                                   str(fdir / "metrics.jsonl")], stdout=subprocess.PIPE, text=True)
        viewer.stdout.readline()
        (fdir / "pid.json").write_text(json.dumps({"pid": viewer.pid, "pgid": viewer.pid, "supervisor_pid": viewer.pid}))
        stp5 = jout(expctl(proj, "stop", forged["run_id"], "--wait", "20s", timeout=60))
        time.sleep(0.5)
        ex5 = json.loads((fdir / "exit.json").read_text()) if (fdir / "exit.json").exists() else {}
        check(not stp5.get("ok") and stp5.get("via") == "file" and "provably" in str(stp5.get("error"))
              and viewer.poll() is None and ex5.get("stopped_for") == "stop requested",  # was: SIGTERM to the named program
              "stop signals no program that only the run's own records name, and the supervisor ends the run by the "
              f"request file ({stp5}, bystander {viewer.poll()}, stopped for {ex5.get('stopped_for')})")
        viewer.kill()
        # a script that was run directly has no supervisor and nothing of expctl in its environment: it is known as the
        # run's process by the metrics file it writes
        direct = subprocess.Popen([PY, "train.py", "--steps", "5000", "--sleep", "0.02", "--seed", "8"], cwd=proj,
                                  env={k: v for k, v in os.environ.items() if not k.startswith(("EXP_", "CLAUDE_PROJECT_DIR"))},
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def its_dir():
            for m in fdir.parent.glob("*/manifest.json"):
                try:
                    if json.loads(m.read_text()).get("pid") == direct.pid:
                        return m.parent
                except ValueError:
                    pass

        ddir = wait_for(its_dir, 15)
        must_wait(lambda: ddir and state_of(proj, ddir.name)[0] == "running", 15, "direct run running")
        stp6 = jout(expctl(proj, "stop", ddir.name, "--wait", "20s", timeout=60)) if ddir else {}
        try:
            ended = direct.wait(20)
        except subprocess.TimeoutExpired:
            ended = None
            direct.kill()
        check(stp6.get("ok") and stp6.get("via") == "process" and stp6.get("final_state") == "interrupted" and ended == 0,
              f"stop still signals a script that was run directly, which holds its run's metrics file open ({stp6}, exit {ended})")
    # Whose process a stop ends where no /proc says which process is the run's. On Windows the tree is killed after a
    # wait, and by its end the number may be another program's: `reused` is a process that changes its start time
    # during the wait. Elsewhere (macOS: proc_words is None there) the signal goes at once, and since 29 November 2026
    # the kill after the same wait, both only to the process that status took for the run's: `other` is a run whose
    # recorded process status did not take for it, and `reused` is signalled and not killed. (The key by which Linux
    # tells a process is a stand-in here, and none for `reused`, so that the start time decides as on macOS. Since
    # 29 November 2026 the start time is a stand-in as well, read once: the true one moves on Linux when the clock is
    # set, and on macOS it is asked of `ps`. And the wait is marked as begun by a sleep of the stop's own wait, through
    # a time module that only expctl sees. Was: by any sleep of any module, and Python's own wait for `ps` sleeps too.)
    code = ("import json, os, sys, time\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\nimport expctl\n"
            "root, me, calls, gone, out = Path(sys.argv[2]), os.getpid(), [], [], []\n"
            "(root / '.claude').mkdir(parents=True)\n"
            "(root / '.claude/nn-training.json').write_text(json.dumps({'runs_dir': 'runs', 'kill_after_s': 1,\n"
            "    'metric': {'name': 'val/acc', 'direction': 'maximize'}}))\n"
            "born, run = expctl.proc_start_time(me), expctl.load_run_safe\n"
            "class Clock:  # the time module as expctl sees it: the sleeps of a stop's wait are short and mark it as begun\n"
            "    def __getattr__(self, name):\n        return getattr(time, name)\n"
            "    def sleep(self, s):\n        if s >= 0.5:\n            gone.append(1)\n        time.sleep(0.05)\n"
            "expctl.time = Clock()\n"
            "expctl.signal_group = expctl.signal_leader = lambda pid, sig: calls.append(pid) or True\n"
            "expctl.proc_words = lambda pid, what: None\n"
            "expctl.proc_key = lambda pid: None if name == 'reused' else 'boot:1'\n"
            "expctl.proc_start_time = lambda pid: born + (60 if gone and name == 'reused' else 0)\n"
            "for name in ('own', 'reused', 'other'):\n"
            "    d = root / 'runs' / name\n"
            "    d.mkdir(parents=True)\n"
            "    (d / 'pid.json').write_text(json.dumps({'pid': me, 'proc_start': born}))\n"
            "    (d / 'heartbeat.json').write_text(json.dumps({'ts': time.time(), 'pid': me}))\n"
            "    del gone[:]\n"
            "    if name == 'other':\n"
            "        expctl.load_run_safe = lambda *a: dict(run(*a), alive=False)\n"
            "    expctl.main(['--root', str(root), 'stop', name])\n"
            "    out.append(len(calls))\n"
            "print(json.dumps(out))\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(tmp / "stopown")], cwd=proj)
    got = r.stdout.strip().splitlines()[-1:] or [r.stderr[-300:]]
    check(got == ["[1, 1, 1]" if os.name == "nt" else "[2, 3, 3]"],
          "stop ends the run's own process and no other: not a process that took the number while stop waited, and not "
          "a recorded process that status did not take for the run's where no /proc proves it (was: both; and until "
          "29 November 2026 no kill after the wait but on Windows) "
          f"({got}, the calls so far after each of [own, reused, other]: `own` is killed after the wait, on Windows by "
          "the one call and elsewhere after a signal; `reused` is not killed, and elsewhere it is signalled at once)")
    # A run can write the request file too. The time that file gives a run to end does not move the end that the run's
    # deadline sets (was: the kill after the deadline waited that long as well, here for ever)
    late = jout(expctl(proj, "launch", "--name", "late", "--deadline", "2s", "--grace", "1s", "--",
                       PY, "train.py", "--mode", "hang", "--seed", "10"))
    exp = proj / late["run_dir"] / "exit.json"
    hangs(exp.parent)
    (exp.parent / "stop.json").write_text(json.dumps({"requested_ts": time.time() + 60, "kill_after_s": 1e9}))
    ex7 = wait_for(lambda: exp.exists() and json.loads(exp.read_text()), 30) or {}
    check(ex7.get("escalated_to_sigkill") is True,  # which of the two stopped it first depends on the machine's pace
          "a run past its deadline is killed after kill_after_s, whatever time a request file in its folder names "
          f"(stopped for {ex7.get('stopped_for')}, after {ex7.get('duration_s')} s)")
    # A deadline given as a duration counts from the run's start, by the system's clock or by the one that is never
    # set, whichever is more. This manifest names a time an hour ahead, as a clock that was set back after the launch
    # leaves it: the run ends by its 1 s and the grace of 1 s all the same (was: it had the hour)
    rd = tmp / "setback"
    rd.mkdir()
    (rd / "manifest.json").write_text(json.dumps({
        "cmd": [PY, "-c", "import time; time.sleep(120)"], "cwd": str(tmp), "deadline": time.time() + 3600,
        "deadline_s": 1, "grace_s": 1, "kill_after_s": 5}))
    expctl(proj, "_supervise", str(rd), timeout=100)
    ex8 = json.loads((rd / "exit.json").read_text()) if (rd / "exit.json").exists() else {}
    check(ex8.get("stopped_for") == "deadline + grace exceeded" and (ex8.get("duration_s") or 99) < 60,
          "a run whose deadline was given as a duration ends by it where the system's clock was set back after the "
          f"launch (stopped for {ex8.get('stopped_for')}, after {ex8.get('duration_s')} s)")
    # The row above passes on the system's clock alone. Here that clock stands still, which only a stand-in can do, so
    # the run ends by the clock that is never set or not at all; and its grace of 0 is none (was: read as the 600 s of
    # a manifest that names no grace). A run that is not ended sleeps its 120 s out, and the row fails
    rd = tmp / "stands"
    rd.mkdir()
    (rd / "manifest.json").write_text(json.dumps({
        "cmd": [PY, "-c", "import time; time.sleep(120)"], "cwd": str(tmp), "deadline_s": 1, "grace_s": 0, "kill_after_s": 5}))
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import expctl\n"
            "t = expctl.now(); expctl.now = lambda: t\n"
            "expctl.main(['_supervise', sys.argv[2]])\n")
    began = time.monotonic()
    sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(rd)], cwd=proj, timeout=200)
    took = time.monotonic() - began
    ex9 = json.loads((rd / "exit.json").read_text()) if (rd / "exit.json").exists() else {}
    check(ex9.get("stopped_for") == "deadline + grace exceeded" and took < 60,
          "a run whose deadline was given as a duration ends by it where the system's clock does not move, and at "
          f"once with a grace of 0 (stopped for {ex9.get('stopped_for')}, after {took:.0f} s)")
    # A launch's folder is its own, so the supervisor does not compare a request's time with the launch's: where the
    # clock was set back between the two, a true request looked older than the run and was never taken
    back = jout(expctl(proj, "launch", "--name", "back", "--", PY, "train.py", "--mode", "hang", "--seed", "11"))
    exp = proj / back["run_dir"] / "exit.json"
    hangs(exp.parent)
    (exp.parent / "stop.json").write_text(json.dumps({"requested_ts": time.time() - 3600}))
    ex8 = wait_for(lambda: exp.exists() and json.loads(exp.read_text()), 30) or {}
    check(ex8.get("stopped_for") == "stop requested",
          "the supervisor takes a stop request whose time lies before the launch, as after a clock that was set back "
          f"(stopped for {ex8.get('stopped_for')})")
    # the record of the final evaluation keeps its chain when several writers append at the same moment
    code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import expctl\nfrom pathlib import Path\n"
            "while time.time() < float(sys.argv[4]): pass\n"
            "for i in range(40): expctl.chained(Path(sys.argv[2]), {'w': sys.argv[3], 'i': i})\n")
    go = str(time.time() + 3)
    ps = [subprocess.Popen([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(tmp / "chain.jsonl"),
                            str(w), go]) for w in range(6)]
    ends = [p.wait(120) for p in ps]
    r = sh([PY, "-c", "import sys, json; sys.path.insert(0, sys.argv[1]); import expctl\nfrom pathlib import Path\n"
                      "rows, ok = expctl.ledger_rows(Path(sys.argv[2])); print(json.dumps([len(rows), ok]))",
            str(proj / ".claude/skills/nn-training/scripts"), str(tmp / "chain.jsonl")], cwd=proj)
    check(ends == [0] * 6 and r.stdout.strip() == "[240, true]",  # was: rows that name the same line before them
          f"a chained record that six processes append to at the same moment keeps its chain ({ends}, {r.stdout.strip()})")
    if mac:
        check(bool(ka and wait_for(lambda: no_process(ka), 15)), "the sleep guard ends when the run is stopped")

    # lost run: SIGKILL supervisor + child
    lost = jout(expctl(proj, "launch", "--name", "lost", "--", PY, "train.py", "--steps", "5000", "--sleep", "0.02"))
    must_wait(lambda: state_of(proj, lost["run_id"])[0] == "running", 15, "lost run running")
    pj = json.loads((proj / lost["run_dir"] / "pid.json").read_text())
    hard_kill(pj["supervisor_pid"])
    hard_kill(pj["pid"], tree=True)
    check(wait_for(lambda: state_of(proj, lost["run_id"])[0] == "lost", 10) is not None, "killed run -> lost")
    if mac:
        ka = pj.get("keep_awake_pid")
        check(bool(ka and wait_for(lambda: no_process(ka), 15)), "the sleep guard of a run whose supervisor was killed ends with the run")
        # the loop and the controller of a remote run hold the guard on themselves: it has to end when they do
        code = ("import os, sys, time\nsys.path.insert(0, sys.argv[1])\nimport expctl\n"
                "p = expctl.keep_awake(os.getpid())\nprint(p.pid if p else 0, flush=True)\ntime.sleep(1)\n")
        ka = int(sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts")], cwd=proj).stdout.strip() or 0)
        check(bool(ka and wait_for(lambda: no_process(ka), 15)), f"a sleep guard held on its own parent ends with that process ({ka})")

    # ok run completes; top list + curve
    check(wait_for(lambda: terminal(rid_ok) == "completed", 30) is not None, "ok-run completes")
    wout, werr = wproc.communicate(timeout=120)
    evs = [json.loads(l) for l in wout.splitlines() if l.strip()]
    kinds = [e["event"] for e in evs]
    check(kinds and kinds[0] == "watching" and "metric" in kinds and kinds[-1] == "done"
          and any(e["event"] == "state" and e.get("to") == "completed" for e in evs),
          f"watch emits watching/metric/state/done events ({kinds[:3]}...{kinds[-2:]}, n={len(evs)}) {werr[-200:]}")
    check(all(len(l) <= 600 for l in wout.splitlines()), "watch lines are bounded")
    if tm:
        check(wait_for(lambda: terminal(tm["run_id"]) == "completed", 30) is not None, "tmux-launched run completes")
        check(subprocess.run(["tmux", "has-session", "-t", sess], capture_output=True).returncode != 0, "tmux session closed after run")
    st = jout(expctl(proj, "status", "--no-gpu"))
    check(st["top"] and st["top"][0]["run_id"] == rid_ok and st["top"][0]["ckpt"], "top lists ok-run with checkpoint")
    check(st["counts"].get("failed", 0) >= 1 and st["counts"].get("lost", 0) == 1, f"counts by state: {st['counts']}")
    # the frozen files: status says when a ranked run was made under others than the project holds now. The test
    # changes the file itself, as a program can that the guard reads no write from (an archive unpacked over it)
    frozen_file, other = proj / "eval/metrics.py", "other frozen files"
    as_it_was = frozen_file.read_bytes()
    check(st["top"][0].get("frozen_hash") == h["frozen_hash"][:12] and not any(other in a for a in st["alerts"]),
          f"status shows the frozen files' hash of a ranked run, and no alert while they are unchanged ({st['alerts']})")
    frozen_file.write_bytes(as_it_was + b"# changed\n")
    hc, stc = jout(expctl(proj, "hash")), jout(expctl(proj, "status", "--no-gpu"))
    frozen_file.write_bytes(as_it_was)
    check(hc["frozen_hash"] != h["frozen_hash"] and other in stc["alerts"][0] and rid_ok in stc["alerts"][0]
          and not any(other in a for a in jout(expctl(proj, "status", "--no-gpu"))["alerts"]),
          "a changed frozen file changes the hash, and status says first that the ranked run was made under other "
          f"frozen files, until the file is as it was ({stc['alerts'][:1]})")
    # a run made before 15 November 2026 holds the hash that counted a frozen file beyond the bytes read at every
    # call by its size alone. status takes that hash for the same frozen files, as it did then. The count of those
    # bytes is lowered in the first of the two calls, so that the evaluator is such a file there and not in the second
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import expctl\nfrom pathlib import Path\n"
            "root = Path(sys.argv[2]); expctl.FROZEN_READ = 8\n"
            "if sys.argv[3] == 'size': print(expctl.frozen_state(root, expctl.load_config(root), 'size')['frozen_hash'])\n"
            "else: sys.exit(expctl.main(['--root', str(root), 'status', '--no-gpu']))\n")
    scripts, man_path = str(proj / ".claude/skills/nn-training/scripts"), proj / st["top"][0]["dir"] / "manifest.json"
    man_was = man_path.read_text()
    by_size = sh([PY, "-c", code, scripts, str(proj), "size"], cwd=proj).stdout.strip()
    man_path.write_text(json.dumps(dict(json.loads(man_was), frozen_hash=by_size)))
    low, usual = (jout(r)["alerts"] for r in (sh([PY, "-c", code, scripts, str(proj), "status"], cwd=proj),
                                               expctl(proj, "status", "--no-gpu")))
    man_path.write_text(man_was)
    (proj / ".claude/state/frozen-hashes.json").unlink(missing_ok=True)
    check(len(by_size) == 64 and by_size != h["frozen_hash"] and not any(other in a for a in low)
          and any(other in a for a in usual[:1]),
          f"status takes an older run's hash, which counted a large frozen file by its size, for the same frozen "
          f"files, and only where the file is that large ({low[:1]}, {usual[:1]})")
    cv = jout(expctl(proj, "curve", rid_ok, "--points", "10"))
    check("val/acc" in cv["series"] and len(cv["series"]["val/acc"]["points"]) <= 11 and cv["series"]["train/loss"]["last20pct_trend"],
          "curve downsamples and reports trend")
    br = expctl(proj, "status", "--brief", "--no-gpu").stdout
    check("TOP:" in br and "runs:" in br, "brief status renders")
    # missing checkpoint -> ineligible + alert
    ok_dir = proj / lo["run_dir"]
    best_ckpt = json.loads((ok_dir / "result.json").read_text())["best"]["ckpt"]
    Path(best_ckpt).rename(str(best_ckpt) + ".moved")
    st = jout(expctl(proj, "status", "--no-gpu"))
    check(not any(t["run_id"] == rid_ok for t in st["top"]) and any("checkpoint missing" in a for a in st["alerts"]),
          "missing checkpoint makes run ineligible with alert")
    Path(str(best_ckpt) + ".moved").rename(best_ckpt)
    # a checkpoint recorded on another machine (the mirror of a remote run) or before the project folder moved is
    # found by the part of its path below the run's own folder; before, such a run left the list with that alert
    kept = (ok_dir / "result.json").read_text()
    res_there = json.loads(kept)
    res_there["best"]["ckpt"] = f"/elsewhere/project/runs/{ok_dir.name}/ckpt/best.pt"
    (ok_dir / "result.json").write_text(json.dumps(res_there))
    st = jout(expctl(proj, "status", "--no-gpu"))
    (ok_dir / "result.json").write_text(kept)
    check(st["top"] and st["top"][0]["run_id"] == rid_ok and os.path.samefile(st["top"][0]["ckpt"], best_ckpt)
          and not any("checkpoint missing" in a for a in st["alerts"]),
          f"a checkpoint recorded on another machine is found in this run folder ({st['top'][:1]}, {st['alerts']})")
    # a record that cannot be opened for a moment is looked at again: Windows refuses the open while the writer
    # replaces the file, and a single look made a live run read as stalled for that one status call
    code = ("import builtins, json, sys\nsys.path.insert(0, sys.argv[1])\nimport expctl\nn = {}\n"
            "def busy(p, *a, **k):\n"
            "    n[str(p)] = n.get(str(p), 0) + 1\n"
            "    if n[str(p)] <= int(sys.argv[3]):\n"
            "        raise PermissionError(13, 'busy')\n"
            "    return builtins.open(p, *a, **k)\n"
            "expctl.open = busy\nprint(json.dumps(expctl.read_json(sys.argv[2])))\n")
    looks = [sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(ok_dir / "result.json"), k], cwd=proj)
             for k in ("2", "3")]
    check('"state": "completed"' in looks[0].stdout and '"_error": "PermissionError' in looks[1].stdout,
          f"a record that is busy for a moment is read at the third look, one that stays busy is reported ({looks[0].stdout[:38].strip()} {looks[0].stderr[-200:]})")
    # a run that writes its result, or whose supervisor writes the exit record, while expctl looks at it read as lost
    # for that one look, which ended expctl watch with the wrong state. The records of the end are read after the looks
    # at the processes, and while the supervisor is still there the run has not ended
    code = ("import json, shutil, sys\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\nimport expctl\n"
            "d, out = Path(sys.argv[2]), []\n"
            "for record, sup, start in (('result.json', 0, 101), ('exit.json', 0, 101), ('', 1, 101), ('', 1, 300)):\n"
            "    d.mkdir()\n"
            "    (d / 'pid.json').write_text(json.dumps({'pid': 11, 'supervisor_pid': 12, 'started_at': 100}))\n"
            "    def alive(pid):\n"
            "        if record and pid == 11:\n"
            "            (d / record).write_text(json.dumps({'state': 'completed', 'returncode': 3}))\n"
            "        return pid == 12 and sup\n"
            "    expctl.pid_alive, expctl.proc_start_time = alive, lambda pid: start\n"
            "    out.append(expctl.load_run(d.parent, d, {}, 110)['state'])\n"
            "    shutil.rmtree(d)\n"
            "print(out)\n")
    ended = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(tmp / "ending")], cwd=proj)
    check("['completed', 'failed', 'starting', 'lost']" in ended.stdout,
          "a run that ends while expctl looks at it reads as ended, one whose supervisor has yet to write the exit record "
          f"as not ended, and one whose supervisor's pid went to another process as lost ({ended.stdout.strip()} {ended.stderr[-200:]})")
    # that look needs a start time. Without psutil Windows gave none, so a pid that had gone to another process
    # counted as the run's own, and a run whose supervisor had yet to write the exit record read as lost
    code = ("import json, os, sys, time\nsys.modules['psutil'] = None\nsys.path.insert(0, sys.argv[1])\nimport expctl, runlog\n"
            "me = os.getpid()\na = expctl.proc_start_time(me)\n"
            "print(json.dumps([a, runlog._proc_start_time(me), expctl.proc_start_time(4294967292), "
            "expctl.same_process(me, a), expctl.same_process(me, (a or 0) - 60), time.time()]))\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts")], cwd=proj)
    a, b, gone, same, other, now = json.loads(r.stdout) if r.returncode == 0 else [None] * 6
    check(a and b and abs(a - b) < 1 and gone is None and same and other is False
          and (sys.platform.startswith("linux") or abs(now - a) < 60),
          f"a process's start time is known without psutil, to expctl and to the run logger alike, and tells a reused pid ({r.stdout.strip()} {r.stderr[-200:]})")
    # and so is its parent, by which status finds the run of a process that holds a GPU. A run that a virtual
    # environment's python.exe starts on Windows trains in a child of the process the kit recorded: without psutil
    # Windows gave no parent, and status showed no run on that GPU. (macOS has no route, and no nvidia-smi to ask)
    if sys.platform != "darwin":
        code = ("import json, os, subprocess, sys\nsys.modules['psutil'] = None\nsys.path.insert(0, sys.argv[1])\nimport expctl\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])\n"
                "print(json.dumps([expctl.proc_parent(p.pid), os.getpid(), expctl.proc_parent(4294967292)]))\np.kill()\n")
        r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts")], cwd=proj)
        parent, me, gone = json.loads(r.stdout) if r.returncode == 0 else [None] * 3
        check(parent and parent == me and gone is None,
              f"a process's parent is known without psutil ({r.stdout.strip()} {r.stderr[-200:]})")
    # Windows keeps the number of a parent that has ended, and a later process can hold it: status then put the GPU
    # of a program of no run on the run that process belongs to. Such a process began after the one below it, and
    # the walk ends there (8), also past a process whose start time is not known (19); one that began at the same
    # instant is a parent still (9). The process directly below is the one that counts, not the one the walk began
    # at: 28 began before 30 and after 29, whose parent its number says it is. Elsewhere a parent's number stays its own
    code = ("import json, sys\nsys.path.insert(0, sys.argv[1])\nimport expctl\n"
            "expctl.proc_parent = {10: 9, 9: 8, 8: 7, 20: 19, 19: 18, 30: 29, 29: 28}.get\n"
            "expctl.proc_start_time = {10: 100.0, 9: 100.0, 8: 105.0, 7: 80.0, 20: 100.0, 18: 101.0, 30: 100.0, 29: 90.0, 28: 95.0}.get\n"
            "print(json.dumps([expctl.ancestors(10), expctl.ancestors(20), expctl.ancestors(30)]))\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts")], cwd=proj)
    check(r.returncode == 0 and json.loads(r.stdout) == ([[9], [19], [29]] if os.name == "nt" else [[9, 8, 7], [19, 18], [29, 28]]),
          "the walk up a process's parents ends, on Windows, at a number that a process which began later holds "
          f"({r.stdout.strip()} {r.stderr[-200:]})")
    # macOS has no /proc, so there the start time comes from ps: asked in UTC whatever zone this process is in (here
    # one nine hours off), and it agrees with the other route where both exist
    if os.name != "nt":
        code = ("import json, os, subprocess, sys, time\nsys.modules['psutil'] = None\nsys.path.insert(0, sys.argv[1])\n"
                "import expctl\nme = os.getpid()\n"
                "hours = [subprocess.run(['ps', '-o', 'lstart=', '-p', str(me)], capture_output=True, text=True,\n"
                "                        env=dict(os.environ, LC_ALL='C', TZ=z)).stdout.split()[3][:2] for z in ('UTC', 'XYZ-9')]\n"
                "print(json.dumps([expctl._ps_start(me), expctl.proc_start_time(me), time.time(), hours, expctl._ps_start(4294967292)]))\n")
        r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts")], cwd=proj, env={"TZ": "XYZ-9"})
        ps, a, now, hours, gone = json.loads(r.stdout) if r.returncode == 0 else [None] * 5
        check(ps and a and abs(ps - a) < 5 and abs(now - ps) < 60 and hours[0] != hours[1] and gone is None,
              f"ps gives a process's start time in UTC, the route for a system with no /proc ({r.stdout.strip()} {r.stderr[-200:]})")
    # on Linux that start time is the boot time plus the ticks since boot, and the boot time moves whenever the system
    # clock is set (a VM's time sync): after five seconds of it a live run read as lost. The records carry the boot's
    # id and the ticks as well, and a process they match is the same one. Without a match the time decides as before:
    # a record or a system without them, and a reader in a time namespace, which sees other ticks for the same process
    code = ("import json, os, sys, time\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\nimport expctl, runlog\n"
            "me, d = os.getpid(), Path(sys.argv[2])\na, k = expctl.proc_start_time(me), expctl.proc_key(me)\nd.mkdir()\n"
            "(d / 'pid.json').write_text(json.dumps({'pid': me, 'supervisor_pid': me, 'started_at': a - 60,\n"
            "                                        'proc_start': a - 60, 'proc_key': k, 'supervisor_key': k}))\n"
            "print(json.dumps([k, runlog._proc_key(me), expctl.proc_key(4294967292), expctl.same_process(me, a - 60, k),\n"
            "                  expctl.same_process(me, a, 'another-boot:1'), expctl.same_process(me, a - 60, 'another-boot:1'),\n"
            "                  expctl.same_process(me, a - 60), expctl.load_run(d.parent, d, {}, time.time())['state']]))\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(tmp / "clockset")], cwd=proj)
    k, k2, gone, moved, other, neither, old, state = json.loads(r.stdout) if r.returncode == 0 else [0] * 8
    check(k == k2 and gone is None and (k is not None) == sys.platform.startswith("linux") and other is True
          and neither is False and old is False and [moved, state] == ([True, "starting"] if k else [False, "lost"])
          and [bool(pj.get(x)) for x in ("proc_key", "supervisor_key")] == [bool(k)] * 2,
          "a run whose recorded start time is a minute off, as after the system clock was set, is the same process on Linux, where "
          "the launch record's boot id and start tick say so, and a reused pid elsewhere; a key that does not match leaves it to "
          f"the start time, as a record without a key does ({r.stdout.strip()} {r.stderr[-200:]})")
    # the pid in a fresh heartbeat stands for a run whose launched process is gone (a later process may own the
    # folder), but not where the run's command gave it a process namespace of its own: that pid is the namespace's
    code = ("import json, os, sys, time\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\nimport expctl\n"
            "out = []\n"
            "for cmd in (['python', 'train.py'], ['bwrap', '--unshare-pid', '--proc', '/proc', 'python', 'train.py']):\n"
            "    d = Path(sys.argv[2]) / str(len(out))\n    d.mkdir(parents=True)\n"
            "    (d / 'manifest.json').write_text(json.dumps({'cmd': cmd, 'launched_by': 'expctl'}))\n"
            "    (d / 'pid.json').write_text(json.dumps({'pid': 2147480000}))\n"
            "    (d / 'heartbeat.json').write_text(json.dumps({'ts': time.time(), 'pid': os.getpid()}))\n"
            "    out.append(expctl.load_run(d.parent, d, {}, time.time())['state'])\nprint(json.dumps(out))\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(tmp / "hbpid")], cwd=proj)
    check(r.stdout.strip() == '["running", "lost"]',
          "the pid in a fresh heartbeat keeps a run alive whose launched process is gone, but not a run in a process "
          f"namespace of its own, whose heartbeat holds the namespace's pid (was: running) ({r.stdout.strip()} {r.stderr[-200:]})")
    # ---- a run's processes where a virtual environment's python.exe starts it on Windows (20 November 2026) ----
    # Whose number that is. There the recorded number is the environment's small program's and the heartbeat's is the
    # interpreter's, and after a kill Windows gives the interpreter's number to another program within seconds: the
    # run then read as running. So a heartbeat names its writer's start time as well, and on Linux its key, and its
    # number stands for the run only while the process that holds it is that writer. `me` holds the number in each
    # case: as the writer of the heartbeat; as a process whose start time is a minute off the heartbeat's; as one that
    # was created two seconds after the heartbeat was written and three after its writer, which is within the five
    # that same_process allows; the same with no start time in the heartbeat, as an older vendored runlog.py leaves it;
    # and as the writer of a heartbeat whose time of writing is five seconds before its writer's start, which is what a
    # clock that was set back in between leaves. (The third heartbeat keeps its writer's key, so on Linux the key
    # answers for it and no start time is read; it stays, because a clock that is set moves the start times there.)
    code = ("import json, os, sys, time\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\nimport expctl, runlog\n"
            "me, base, out = os.getpid(), Path(sys.argv[2]), []\n"
            "a, k = expctl.proc_start_time(me), expctl.proc_key(me)\n"
            "rl = runlog.RunLog(str(base / 'own'), name='own', handle_signals=False)\nrl.heartbeat()\n"
            "own = json.loads((base / 'own' / 'heartbeat.json').read_text())\n"
            "for hb in (own, dict(own, proc_start=a - 60, proc_key=k and 'another-boot:1'),\n"
            "           dict(own, ts=a - 2, proc_start=a - 3), {'ts': a - 2, 'pid': me}, dict(own, ts=a - 5)):\n"
            "    d = base / str(len(out))\n    d.mkdir(parents=True)\n"
            "    (d / 'manifest.json').write_text(json.dumps({'cmd': ['python', 'train.py'], 'launched_by': 'expctl'}))\n"
            "    (d / 'pid.json').write_text(json.dumps({'pid': 2147480000}))\n"
            "    (d / 'heartbeat.json').write_text(json.dumps(hb))\n"
            "    out.append(expctl.load_run(d.parent, d, {}, time.time())['state'])\n"
            "print(json.dumps([own.get('pid') == me, own.get('proc_start'), [a, expctl.proc_start_time(me)],\n"
            "                  own.get('proc_key') == k, out]))\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(tmp / "hbwho")], cwd=proj)
    try:
        mine, wrote, a, keyed, states = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        mine, wrote, a, keyed, states = None, None, [], None, r.stderr[-300:]
    # against the start time as read before the heartbeat and after it: on Linux that time is the boot time plus
    # ticks, and the boot time moves when the clock is set, which a VM's time sync does every few seconds
    check(bool(mine and keyed and isinstance(wrote, float)
               and min((abs(wrote - x) for x in a if isinstance(x, float)), default=9.0) < 1),
          "a heartbeat names the start time of the process that wrote it, and on Linux its key, as the launch's record does "
          f"for the launched command (was: the number alone) ({wrote} against {a}, key {keyed})")
    check(states == ["running", "lost"] + (["lost", "lost"] if os.name == "nt" else ["running", "running"]) + ["running"],
          "the number in a fresh heartbeat stands for a run whose launched process is gone only while the process that "
          "holds it is the one that wrote the heartbeat: not one with another start time, and on Windows, where a number "
          "comes back within seconds, not one that was created after the heartbeat was written, whether the heartbeat "
          "names a start time or not (was: running for the first four); and a heartbeat that names its writer's own start "
          "time is that writer's, also when a clock that was set back puts its time of writing before that start (was, "
          f"for one commit: lost on Windows) ({states}, of [the writer, a minute off, created later, created later and "
          "no start time, the writer after the clock was set back]; elsewhere the third and fourth are taken as before)")
    # And `stop` ends nothing for such a run, which is not active. (Was: on Windows the tree of whatever program held
    # the heartbeat's number was killed after kill_after_s, and where no /proc proves a process the run's own, as on
    # macOS, that program was signalled at once.) `proc_words` answers as on macOS here, and the two signals are
    # stand-ins that only count: the process that holds the number is this check's own
    code = ("import json, os, sys, time\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\nimport expctl\n"
            "root, me, calls = Path(sys.argv[2]), os.getpid(), []\n"
            "d = root / 'runs' / 'gone'\nd.mkdir(parents=True)\n(root / '.claude').mkdir()\n"
            "(root / '.claude/nn-training.json').write_text(json.dumps({'runs_dir': 'runs', 'kill_after_s': 1,\n"
            "    'metric': {'name': 'val/acc', 'direction': 'maximize'}}))\n"
            "expctl.signal_group = expctl.signal_leader = lambda pid, sig: calls.append(pid) or True\n"
            "expctl.proc_words = lambda pid, what: None\n"
            "(d / 'manifest.json').write_text(json.dumps({'cmd': ['python', 'train.py'], 'launched_by': 'expctl'}))\n"
            "(d / 'pid.json').write_text(json.dumps({'pid': 2147480000}))\n"
            "(d / 'heartbeat.json').write_text(json.dumps({'ts': time.time(), 'pid': me,\n"
            "                                              'proc_start': expctl.proc_start_time(me) - 60}))\n"
            "code = expctl.main(['--root', str(root), 'stop', 'gone'])\n"
            "print(json.dumps([code, len(calls), (d / 'stop.json').exists()]))\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(tmp / "stopgone")], cwd=proj)
    got = r.stdout.strip().splitlines() or [r.stderr[-300:]]
    check(got[-1] == "[1, 0, false]" and "run is not active" in got[0] and '"lost"' in got[0],
          "stop ends no process for a killed run whose heartbeat's number another program holds: the run is lost, not "
          f"active, and no request is left in its folder (was: that program was ended) ({got})")
    # The launch looks at the supervisor it started. (Was: never. There, in 2 of 650 launches, the supervisor ended
    # before it ran any of its code; the launch said ok with no process number, and the run read as unknown for good.)
    # Launches in a project of their own, so that no later check meets their runs. A stand-in takes the place of a
    # supervisor's start, one program for each start, and ends at once: with exit code 3 (ENDS), with that code after
    # it has opened the run's log as a supervisor does before it starts the command (OPENS), or after it has written an
    # exit record (WROTE). The cases: the first start ends; the first two; the first, with the log opened; the first
    # ends and the second has opened the log; the first ends and supervisor.log takes no line of the launch's, as on
    # a full disk; the first ends and the system refuses the second start; and a stand-in whose exit record the
    # launch cannot read at its first look after the stand-in's end.
    # The second reading of 21 November 2026 added stand-ins that leave a process behind them, as the small program
    # of an environment's python.exe would that ended before its interpreter. They make the run's log and start that
    # process, which records the run's process as a supervisor does, and the run's end once the check has looked at
    # the launch's answer. No step of them waits a set time: each waits for a file in the run's folder, thirty seconds
    # at most. LIVES ends at once with exit code 1, as a supervisor that found the log there, and the record comes
    # when the launch is in its look of five seconds; RECORDS ends when the record is there; STAYS stays until the
    # check has looked at the answer. Their cases: the first ends and the second is LIVES; RECORDS, whose record the
    # launch sees only once it has seen the stand-in's end; the first ends and the second is STAYS, which is there at
    # the launch's answer. And two more where both starts end: a supervisor makes the run's log just before the
    # launch makes it, and the launch cannot make it. After the case of two that end, a supervisor is started on that
    # run as one that comes late.
    # The third reading of that day added three. The first start ends and the run's log is made before the second,
    # which is no stand-in: a supervisor as the kit starts one, which finds the log there and says so in
    # supervisor.log. And two where both starts end and the launch cannot write the exit record, as on a full disk:
    # one where it has made the run's log, and one where it cannot make that either.
    # 29 November 2026 added five. A launch through tmux: `which` names one, and in the place of tmux's new-session
    # the session's line is started, a supervisor as the kit starts one; the manifest can be written once and no
    # second time, as on a disk that filled up in between. One where both starts end after a line in
    # supervisor.log that is not the kit's own for a second start or for a log that is there: the line that a
    # supervisor leaves for a record which it could not write (SAYS), and one where that line names a full disk
    # (SAYSFULL). And two launches through tmux that can make no session: `which` names no tmux, and one whose
    # new-session fails; of these two the harness keeps the launch's own handle of supervisor.log, to see it closed
    wait = ('def wait(name):  # until that file is in the run\'s folder\n'
            '    end = time.monotonic() + 30\n'
            '    while not os.path.exists(os.path.join(d, name)) and time.monotonic() < end:\n'
            '        time.sleep(0.05)\n')
    rec = ('import json, os, sys, time\n'
           'd, me = sys.argv[1], os.getpid()\n' + wait +
           'def put(name, what):\n'
           '    with open(os.path.join(d, name + ".tmp"), "w") as f:\n'
           '        json.dump(what, f)\n'
           '    os.replace(os.path.join(d, name + ".tmp"), os.path.join(d, name))\n'
           'if sys.argv[2]:\n'
           '    wait(sys.argv[2])\n'
           'put("pid.json", {"pid": me, "pgid": me, "supervisor_pid": me, "started_at": time.time()})\n'
           'wait("seen.flag")\n'
           'put("exit.json", {"returncode": 0, "ended_ts": time.time()})\n')
    leaves = ('import os, subprocess, sys, time\n'
              'd = sys.argv[1]\n' + wait +
              'open(os.path.join(d, "stdout.log"), "ab").close()\n'
              'subprocess.Popen([sys.executable, "-c", ' + repr(rec) + ', d, "%s"], stdin=subprocess.DEVNULL,\n'
              '                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n'
              '                 **({"creationflags": 0x08000000} if os.name == "nt" else {"start_new_session": True}))\n'
              '%s')
    left = [leaves % ("lone.flag", "sys.exit(1)\n"), leaves % ("", 'wait("pid.json")\nsys.exit(3)\n'),
            leaves % ("", 'wait("pid.json")\nwait("seen.flag")\nsys.exit(1)\n')]
    sup_root = tmp / "suplaunch"
    code = ("import contextlib, io, json, os, shlex, subprocess, sys, time\nfrom pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\nimport expctl\n"
            "root, real, real_read = Path(sys.argv[2]), expctl.subprocess.Popen, expctl.read_json\n"
            "real_write, real_which, real_run = expctl.write_json_atomic, expctl.shutil.which, expctl.subprocess.run\n"
            "starts, procs, looks, manifests, logs, out = [], [], [], [], [], []\n"
            "(root / '.claude').mkdir(parents=True)\n"
            "(root / '.claude/nn-training.json').write_text(json.dumps({'runs_dir': 'runs', 'min_free_disk_gb': 0,\n"
            "    'metric': {'name': 'val/acc', 'direction': 'maximize'}}))\n"
            "class Seen:  # a stand-in's process, and whether the launch has seen it gone\n"
            "    def __init__(self, p):\n        self.p, self.gone = p, False\n"
            "    def poll(self):\n        rc = self.p.poll()\n        self.gone = self.gone or rc is not None\n        return rc\n"
            "    def __getattr__(self, name):\n        return getattr(self.p, name)\n"
            "class Full(io.FileIO):  # a supervisor.log that takes no line of the launch's\n"
            "    def write(self, b):\n"
            "        if bytes(b).startswith(b'expctl launch:'):\n            raise OSError(28, 'No space left on device')\n"
            "        return super().write(b)\n"
            "def start(cmd, **kw):\n"
            "    if isinstance(cmd, list) and '_supervise' in cmd:\n"
            "        starts.append(cmd)\n"
            "        if how == 'told' and len(starts) == 2:  # the run's log is made before the second start\n"
            "            open(os.path.join(cmd[-1], 'stdout.log'), 'ab').close()\n"
            "        prog = progs[len(starts) - 1] if len(starts) <= len(progs) else None\n"
            "        if isinstance(prog, Exception):\n            raise prog\n"
            "        if prog:\n"
            "            procs.append(Seen(real([sys.executable, '-c', prog, cmd[-1]], **kw)))\n"
            "            return procs[-1]\n"
            "    return real(cmd, **kw)\n"
            "def opener(path, mode='r', *a, **k):\n"
            "    if how == 'full' and str(path).endswith('supervisor.log'):\n        return Full(str(path), 'a')\n"
            "    if mode == 'xb' and how == 'found':  # a supervisor makes the run's log just before the launch does\n"
            "        open(path, 'ab').close()\n"
            "    if mode == 'xb' and how in ('refused', 'neither'):\n        raise OSError(13, 'Permission denied')\n"
            "    f = open(path, mode, *a, **k)\n"
            "    # the launch's own handle of supervisor.log, of the two launches that can make no session\n"
            "    if how in ('notmux', 'tmuxfails') and mode == 'ab' and str(path).endswith('supervisor.log'):\n"
            "        logs.append(f)\n"
            "    return f\n"
            "def read(path, *a, **k):\n"
            "    # the exit record: not before the launch has seen the stand-in gone, nor once after\n"
            "    if hide and Path(path).name == 'exit.json' and procs:\n"
            "        if procs[-1].gone:\n            hide.pop()\n"
            "        return None\n"
            "    # the record of the run's process: not before the launch has seen the stand-in gone\n"
            "    if how == 'nopid' and Path(path).name == 'pid.json' and procs and not procs[-1].gone:\n        return None\n"
            "    got = real_read(path, *a, **k)\n"
            "    # the record that the last stand-in's process leaves: not before the launch is in its look of five\n"
            "    # seconds, whose first look for the record is the launch's third after it has seen that stand-in gone\n"
            "    if how == 'lone' and Path(path).name == 'pid.json' and len(procs) == len(progs) and procs[-1].gone:\n"
            "        looks.append(1)\n"
            "        if len(looks) == 3:\n            (Path(path).parent / 'lone.flag').write_text('')\n"
            "    return got\n"
            "def write(path, obj):  # an exit record that the launch cannot write, as on a full disk\n"
            "    if how in ('norecord', 'neither') and Path(path).name == 'exit.json':\n"
            "        raise OSError(28, 'No space left on device')\n"
            "    if Path(path).name == 'manifest.json':  # and a manifest that it cannot write a second time\n"
            "        manifests.append(1)\n"
            "        if how == 'tmux' and len(manifests) > 1:\n            raise OSError(28, 'No space left on device')\n"
            "    return real_write(path, obj)\n"
            "def which(name, *a, **k):  # a tmux for the launches that go through one, and none for the one that finds none\n"
            "    if name == 'tmux' and 'tmux' in how:\n        return None if how == 'notmux' else 'tmux'\n"
            "    return real_which(name, *a, **k)\n"
            "def run(cmd, *a, **k):\n"
            "    if how == 'tmuxfails' and isinstance(cmd, list) and cmd[1:2] == ['new-session']:  # a tmux that makes none\n"
            "        return subprocess.CompletedProcess(cmd, 1, '', 'no session')\n"
            "    # tmux's new-session as far as a launch needs it: the session's line is started, with its output at the\n"
            "    # end of the file that the line names\n"
            "    if how == 'tmux' and isinstance(cmd, list) and cmd[1:2] == ['new-session']:\n"
            "        words = shlex.split(cmd[-1])\n"
            "        with open(words[words.index('>>') + 1], 'ab') as f:\n"
            "            start(words[:words.index('>>')], stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,\n"
            "                  cwd=cmd[cmd.index('-c') + 1],\n"
            "                  **({'creationflags': 0x08000200} if os.name == 'nt' else {'start_new_session': True}))\n"
            "        return subprocess.CompletedProcess(cmd, 0, '', '')\n"
            "    return real_run(cmd, *a, **k)\n"
            "expctl.subprocess.Popen, expctl.open, expctl.read_json = start, opener, read\n"
            "expctl.write_json_atomic, expctl.shutil.which, expctl.subprocess.run = write, which, run\n"
            "ENDS = 'import sys; sys.exit(3)'\n"
            "SAYS = ('import sys; sys.stderr.write(\"expctl supervisor: could not write pid.json (PermissionError: '\n"
            "        '[Errno 13] Permission denied); it would say {}\\\\n\"); sys.exit(3)')\n"
            "SAYSFULL = SAYS.replace('PermissionError: [Errno 13] Permission denied',\n"
            "                        'OSError: [Errno 28] No space left on device')\n"
            "OPENS ='import os, sys; open(os.path.join(sys.argv[1], \"stdout.log\"), \"ab\").close(); sys.exit(3)'\n"
            "WROTE = ('import json, os, sys, time; json.dump({\"returncode\": 0, \"ended_ts\": time.time()}, '\n"
            "         'open(os.path.join(sys.argv[1], \"exit.json\"), \"w\"))')\n"
            "LIVES, RECORDS, STAYS = " + repr(left) + "\n"
            "for name, progs, how in (\n"
            "        ('once', [ENDS], ''), ('twice', [ENDS, ENDS], 'late'), ('began', [OPENS], ''),\n"
            "        ('later', [ENDS, OPENS], ''), ('nonote', [ENDS], 'full'),\n"
            "        ('nostart', [ENDS, OSError(8, 'not enough memory')], ''), ('reread', [WROTE], 'unread'),\n"
            "        ('orphan', [ENDS, LIVES], 'lone'), ('outlived', [RECORDS], 'nopid'), ('first', [ENDS, STAYS], ''),\n"
            "        ('sealfound', [ENDS, ENDS], 'found'), ('sealfails', [ENDS, ENDS], 'refused'),\n"
            "        ('told', [ENDS], 'told'), ('exitfails', [ENDS, ENDS], 'norecord'),\n"
            "        ('bothfail', [ENDS, ENDS], 'neither'), ('tmuxname', [], 'tmux'), ('quoted', [SAYS, SAYS], ''),\n"
            "        ('tmuxnone', [], 'notmux'), ('tmuxfails', [], 'tmuxfails'), ('nospace', [SAYSFULL, SAYSFULL], '')):\n"
            "    del starts[:], procs[:], looks[:], manifests[:], logs[:]\n"
            "    buf, raised, hide = io.StringIO(), None, [1] if how == 'unread' else []\n"
            "    try:\n"
            "        with contextlib.redirect_stdout(buf):\n"
            "            rc = expctl.main(['--root', str(root), 'launch', '--name', name, '--snapshot', 'none'] +\n"
            "                             (['--via', 'tmux'] if 'tmux' in how else []) +\n"
            "                             ['--', sys.executable, '-c', 'print(%r)' % name])\n"
            "    except Exception as e:  # what a launch that did not catch it shows\n"
            "        rc, raised = None, '%s: %s' % (type(e).__name__, e)\n"
            "    try:\n        la = json.loads(buf.getvalue())\n    except ValueError:\n        la = {}\n"
            "    d = root / la['run_dir'] if la.get('run_dir') else None\n"
            "    # at the answer: whether the supervisor that it names is there, and each stand-in\n"
            "    sup = la.get('supervisor_pid')\n"
            "    there = [bool(sup and expctl.pid_alive(sup))] + [p.p.poll() is None for p in procs]\n"
            "    if d:  # for the stand-ins that wait until the check has looked\n"
            "        (d / 'seen.flag').write_text('')\n"
            "    end = time.monotonic() + 20\n"
            "    while d and la.get('ok') and time.monotonic() < end and not (d / 'exit.json').exists():\n"
            "        time.sleep(0.2)\n"
            "    run, late = expctl.load_run(root, d, {}, time.time()) if d else {}, None\n"
            "    if how == 'late' and d:  # a supervisor that comes to the run after the launch has answered\n"
            "        p = real([sys.executable, expctl.__file__, '_supervise', str(d)], stdin=subprocess.DEVNULL,\n"
            "                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n"
            "        said = p.communicate(timeout=60)[1].decode(errors='replace')\n"
            "        late = [p.returncode, 'log is there already' in said, (d / 'pid.json').exists(),\n"
            "                expctl.load_run(root, d, {}, time.time()).get('state'), (d / 'stdout.log').stat().st_size]\n"
            "    pj = real_read(d / 'pid.json') if d else None\n"
            "    out.append({'rc': rc, 'raised': raised, 'ok': la.get('ok'), 'pid': la.get('pid'), 'warning': la.get('warning'),\n"
            "                'error': la.get('error'), 'may_run': la.get('command_may_run'), 'starts': len(starts),\n"
            "                'unread': len(hide), 'exit': real_read(d / 'exit.json') if d else None,\n"
            "                'log': (d / 'supervisor.log').read_text(errors='replace').strip() if d else None,\n"
            "                'state': run.get('state'), 'reason': run.get('reason'), 'sup': sup,\n"
            "                'rec_sup': pj.get('supervisor_pid') if isinstance(pj, dict) else None,\n"
            "                'held': [p.pid for p in procs], 'there': there, 'late': late,\n"
            "                # whether the run's log is there, and what status says of the run a minute on\n"
            "                'made': (d / 'stdout.log').exists() if d else None,\n"
            "                'minute': expctl.load_run(root, d, {}, time.time() + 61).get('reason') if d else None,\n"
            "                # the run's name, how often the launch wrote the manifest, and the session that it names\n"
            "                'run_id': la.get('run_id'), 'manifests': len(manifests),\n"
            "                'session': (real_read(d / 'manifest.json') or {}).get('tmux_session') if d else None,\n"
            "                # of a launch that names no run: what is in the folders that it left in the runs folder\n"
            "                'left': None if d else [sorted(x.name for x in p.iterdir())\n"
            "                                        for p in sorted((root / 'runs').glob('*-' + name + '-*'))],\n"
            "                # and whether the launch has closed its own handle of supervisor.log\n"
            "                'shut': [f.closed for f in logs]})\n"
            "print(json.dumps(out))\n")
    # twenty launches, and 25 s for each where the launch's look at its supervisor is broken: time for the FAIL lines
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(sup_root)], cwd=proj, timeout=600)
    try:
        (once, twice, began, later, nonote, nostart, reread, orphan, outlived, first, sealfound, sealfails, told,
         exitfails, bothfail, tmuxname, quoted, tmuxnone, tmuxfails, nospace) = json.loads(
             r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        once = twice = began = later = nonote = nostart = reread = orphan = outlived = first = sealfound = sealfails = {
            "error": (r.stdout + r.stderr)[-300:]}
        told = exitfails = bothfail = tmuxname = quoted = tmuxnone = tmuxfails = nospace = once
    check(once.get("rc") == 0 and once.get("ok") is True and isinstance(once.get("pid"), int) and once.get("starts") == 2
          and "started once more (supervisor.log has the line)" in (once.get("warning") or "")
          and "exit code 3 before it started the command" in (once.get("log") or "") and once.get("state") == "completed"
          and once.get("may_run") is None,
          "a launch whose supervisor ended before it started the command starts it once more and says so, in its answer "
          "and in supervisor.log, and the run completes (was: ok with no process number, and a run that read as unknown "
          f"for good) ({once})")
    check(twice.get("rc") == 9 and twice.get("ok") is False and twice.get("starts") == 2
          and "exit code 3, then 3" in (twice.get("error") or "") and "the command was not started" in twice["error"]
          and (twice.get("exit") or {"returncode": 0}).get("returncode") is None and twice.get("state") == "failed"
          and (twice.get("reason") or "").startswith("the supervisor ended before it recorded the run's process")
          and twice.get("may_run") is None and twice.get("late") == [1, True, False, "failed", 0],
          "a launch whose supervisor ended twice before it started the command answers with an error that names both "
          "exit codes, and the run reads as failed with that reason (was: ok, and unknown with no reason); the launch "
          "has made the run's log by then, so a supervisor that comes to the run later finds it there, starts nothing "
          "and ends, and the run stays failed (was, for one commit: that one started the command of a run that read as "
          f"failed, which `stop` then refused as not active) ({twice}; the late one: its exit code, whether it named "
          "the log, a record of a process, the run's state, the log's size)")
    check(began.get("rc") == 9 and began.get("ok") is False and began.get("starts") == 1 and began.get("exit") is None
          and "the command may have started" in (began.get("error") or ""),
          "a supervisor that ended after it had opened the run's log is not started again, for the command may have run: "
          f"the launch answers with an error and leaves the run's records as they are (was: ok) ({began})")
    # What the reading of 21 November 2026 found in that launch, and the paths of it that no check had run
    check(later.get("rc") == 9 and later.get("starts") == 2 and "exit code 3, then 3" in (later.get("error") or "")
          and "the command may have started" in later["error"] and later.get("exit") is None
          and later.get("state") == "unknown" and [began.get("may_run"), later.get("may_run")] == [True, True]
          and all("before you launch again" in (x.get("error") or "") for x in (began, later)),
          "a launch that fails after a supervisor of it had opened the run's log, the first or the one it started once "
          "more, says in its answer that the command may be running (command_may_run), for a caller that waits for its "
          "runs, and what to look for before a second launch, for an agent; it writes no exit record then, so the run "
          "reads as unknown, not as failed (was, for one commit: an error with no such word, on which the loop went on "
          f"to its next run) ({later}; the first: {began.get('may_run')}, {began.get('error')})")
    check(nonote.get("rc") == 0 and nonote.get("ok") is True and nonote.get("starts") == 2
          and "started once more" in (nonote.get("warning") or "") and "supervisor.log" not in nonote["warning"]
          and nonote.get("state") == "completed",
          "a supervisor.log that takes no line of the launch's, as on a full disk, does not keep the launch from its "
          "second start: the run completes, and the answer points to no line that is not there (was, for one commit: no "
          f"second start, and an error that read as if the system had refused one) ({nonote})")
    check(nostart.get("rc") == 9 and nostart.get("raised") is None and nostart.get("starts") == 2
          and "then no second start: [Errno 8]" in (nostart.get("error") or "")
          and "the command was not started" in nostart["error"] and nostart.get("state") == "failed",
          "a second start that the system refuses is the launch's error, which says so, and the run reads as failed "
          f"({nostart})")
    check(reread.get("rc") == 0 and reread.get("ok") is True and reread.get("starts") == 1 and reread.get("unread") == 0,
          "a record of the supervisor's that the launch could not read at its first look after the supervisor's end is "
          f"read a moment later, and nothing is started a second time ({reread})")
    # What the second reading of 21 November 2026 found in that launch
    check(orphan.get("rc") == 0 and orphan.get("ok") is True and orphan.get("starts") == 2 and bool(orphan.get("pid"))
          and "exit code 3, then 1" in (orphan.get("warning") or "") and "taken for the run's supervisor" in orphan["warning"]
          and orphan.get("state") == "completed" and orphan.get("may_run") is None,
          "a launch whose supervisor's process ended after the run's log was made looks five seconds more for a record "
          "of the run's process; where one comes, from a supervisor that outlived the process the launch held or from "
          "the one whose log a second one found, the launch answers ok and says so (was, for one commit: an error at "
          "once though the run was supervised and went on, and for the loop a good run that it waited out, stopped and "
          f"scored as a crash) ({orphan})")
    names = [[x.get("ok"), x.get("sup") is not None and x.get("sup") == x.get("rec_sup"),
              x.get("sup") in (x.get("held") or [None]), x.get("there")] for x in (orphan, outlived, first)]
    check(names == [[True, True, False, [True, False, False]], [True, True, False, [True, False]],
                    [True, True, False, [True, False, True]]] and "started once more" in (first.get("warning") or ""),
          "the supervisor that a launch's answer names is the process that recorded the run, where the process that the "
          "launch held has ended or was the second of two: after a record that came late, after a process that ended "
          "once its record was there, and beside a second one that is still there at the answer (was: the process "
          "held, which was gone or about to go, so that for the loop an exit record alone ended the run) (for each: ok, "
          f"the record's supervisor is named, a process held is named, which are there at the answer: {names}; "
          f"{outlived}; {first})")
    check(sealfound.get("rc") == 9 and sealfound.get("may_run") is True and sealfound.get("exit") is None
          and sealfound.get("state") == "unknown" and "the command may have started" in (sealfound.get("error") or "")
          and sealfails.get("rc") == 9 and sealfails.get("raised") is None and sealfails.get("state") == "failed"
          and "the command was not started" in (sealfails.get("error") or "")
          and "could not make the run's log" in sealfails["error"] and "[Errno 13]" in sealfails["error"],
          "a launch says that the command was not started only when it has made the run's log itself: where a "
          "supervisor made the log a moment before, the command may be running and the answer says so; where the launch "
          "cannot make it, the answer names that too, and the launch does not end in an exception (was: a look for the "
          f"log and no more) ({sealfound}; {sealfails})")
    # What the third reading of 21 November 2026 found in that launch
    check(told.get("rc") == 9 and told.get("may_run") is True and told.get("starts") == 2
          and "exit code 3, then 1" in (told.get("error") or "") and told["error"].endswith("before you launch again")
          and "log is there already" in (told.get("log") or ""),
          "the error of a launch whose second supervisor found the run's log there ends with what to look for before a "
          "second launch: that supervisor's own line in supervisor.log is not quoted after it (was: quoted, so the "
          "error ended \"this one starts nothing and ends\", and that line was most of the 300 characters that the "
          f"loop keeps of a launch's error) ({told})")
    gave = [[x.get("rc"), x.get("raised"), x.get("ok"), x.get("exit"), x.get("state"), x.get("may_run"), x.get("made")]
            for x in (exitfails, bothfail)]
    check(gave == [[9, None, False, None, "unknown", None, True], [9, None, False, None, "unknown", None, False]]
          and all("the command was not started" in (x.get("error") or "")
                  and "could not write the run's exit record ([Errno 28]" in x["error"] for x in (exitfails, bothfail))
          and "status will say that the command may have run" in exitfails["error"]
          and "the command may have run" in (exitfails.get("minute") or "")
          and "could not make the run's log" in bothfail["error"] and "status will say" not in bothfail["error"]
          and "Nothing ran; launch it again" in (bothfail.get("minute") or ""),
          "a launch that cannot write the exit record of a run which it gives up as not started answers all the same "
          "and says so, and the run reads as unknown: where it made the run's log, the answer says what status makes "
          "of that log a minute on, and where it could not make the log either, it names both (was: a traceback and "
          f"no answer, so a caller had no run id and the loop did not count the run) ({gave}; {exitfails}; {bothfail})")
    # What 29 November 2026 added to that launch
    check(tmuxname.get("rc") == 0 and tmuxname.get("raised") is None and tmuxname.get("ok") is True
          and isinstance(tmuxname.get("pid"), int) and tmuxname.get("starts") == 1 and tmuxname.get("manifests") == 1
          and bool(tmuxname.get("run_id")) and tmuxname.get("session") == f"exp-{tmuxname.get('run_id')}"
          and tmuxname.get("state") == "completed",
          "a launch through tmux writes the run's manifest once, before it starts anything, with the session's name in "
          "it: where no second write is possible, as on a disk that filled up in between, it answers like any other and "
          "the run completes (was: a second write after the session was made, and where that failed a traceback with "
          f"the run started and no answer for the caller) ({tmuxname})")
    check(quoted.get("rc") == 9 and quoted.get("starts") == 2 and "the command was not started" in (quoted.get("error") or "")
          and quoted["error"].endswith("; supervisor.log: expctl supervisor: could not write pid.json (PermissionError: "
                                       "[Errno 13] Permission denied); it would say {}"),
          "the error of a launch whose supervisor left no record still ends with the last line of supervisor.log where "
          "that is not the launch's own or that of a supervisor which found the run's log there: here the line that a "
          f"supervisor leaves for a record which it could not write (no check ran this until 29 November 2026) ({quoted})")
    check(nospace.get("rc") == 9 and nospace.get("starts") == 2
          and "the command was not started" in (nospace.get("error") or "")
          and nospace["error"].endswith("; supervisor.log: disk full"),
          "where that line of a supervisor's names a full disk, the launch's error ends with \"supervisor.log: disk "
          "full\": the kit's label for a log with \"No space left on device\" in it stands in the place of the line "
          f"(no check ran this until 29 November 2026) ({nospace})")
    check(all(x.get("rc") == 8 and x.get("raised") is None and x.get("ok") is False and x.get("starts") == 0
              and x.get("left") == [] and x.get("shut") == [True] for x in (tmuxnone, tmuxfails))
          and "tmux is not installed" in (tmuxnone.get("error") or "")
          and "tmux new-session failed: no session" in (tmuxfails.get("error") or ""),
          "a launch through tmux that can make no session, where there is no tmux or its new-session fails, answers "
          "with exit code 8, starts nothing, closes its own handle of supervisor.log and leaves no folder of the run "
          "(was on Windows: the folder stayed, with an empty supervisor.log that the launch held open, and read as an "
          "unknown run for good; elsewhere the folder went and the handle stayed open to the launch's end, which did "
          f"no harm: the closed handle is asked for so that this check tells the two on every system) ({tmuxnone}; "
          f"{tmuxfails})")
    # One run folder and two supervisors, one after the other: the first runs the command, the second finds the run's
    # log there and ends. (Was: it ran the command again. A launch's second start is such a second supervisor where
    # the first is still there after all, which the launch cannot see on Windows under an environment's python.exe:
    # what it sees end is the small program.)
    two = tmp / "twosup"
    two.mkdir()
    (two / "manifest.json").write_text(json.dumps({"cmd": [PY, "-c", "open('ran.txt', 'a').write('ran\\n')"],
                                                   "cwd": str(two)}))
    sups = [sh([PY, str(proj / ".claude/skills/nn-training/scripts/expctl.py"), "_supervise", str(two)], cwd=proj)
            for _ in range(2)]
    try:
        ran = [(two / "ran.txt").read_text(), json.loads((two / "exit.json").read_text()).get("returncode")]
    except (OSError, ValueError) as e:
        ran = f"{type(e).__name__}: {e}"
    check([s.returncode for s in sups] == [0, 1] and ran == ["ran\n", 0] and "log is there already" in sups[1].stderr,
          "a supervisor that finds the run's log there starts nothing and ends, so a run's command is started by one "
          f"supervisor at most (was: run again by each) ({[s.returncode for s in sups]} {ran} {sups[1].stderr[-200:]})")
    # The same with four supervisors that are started together, as near as one process starts them: whichever makes
    # the log runs the command. (The second reading of 21 November 2026 found the two above run one after the other
    # and no more, so no check showed that the log is made in one step that fails where the file is there. The third
    # reading of that day asked whether this one shows it, as one process starts the four one after the other.
    # Against a supervisor that looks for the log and then opens it, the check failed in 24 of 25 rounds on Windows
    # under Python 3.11.7, in 25 of 25 under an environment's 3.8.20, and in 18 of 40 in WSL under 3.12.3: a pass is
    # no proof of the one step, and its loss shows here in most runs on Windows and in about every second one in WSL.)
    four = tmp / "foursup"
    four.mkdir()
    (four / "manifest.json").write_text(json.dumps({"cmd": [PY, "-c", "open('ran.txt', 'a').write('ran\\n')"],
                                                    "cwd": str(four)}))
    env4 = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
    sups = [subprocess.Popen([PY, str(proj / ".claude/skills/nn-training/scripts/expctl.py"), "_supervise", str(four)],
                             cwd=proj, env=env4, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True) for _ in range(4)]
    said = [s.communicate(timeout=120)[1] for s in sups]
    try:
        ran = [(four / "ran.txt").read_text(), json.loads((four / "exit.json").read_text()).get("returncode")]
    except (OSError, ValueError) as e:
        ran = f"{type(e).__name__}: {e}"
    codes = sorted(s.returncode for s in sups)
    check(codes == [0, 1, 1, 1] and ran == ["ran\n", 0] and sum("log is there already" in s for s in said) == 3,
          "of four supervisors that are started together on one run, one starts the command and three find the run's "
          f"log there and end ({codes} {ran} {[s[-120:] for s in said]})")
    # A command that the system cannot be handed at all (a null character in a word: a ValueError, and no OSError) is
    # recorded as a start that failed, like a program that is not there. (Was: the supervisor ended on the error with
    # the run's log made and no record, which a launch reads as a command that may be running.)
    nul = tmp / "nulsup"
    nul.mkdir()
    (nul / "manifest.json").write_text(json.dumps({"cmd": [PY, "-c", "pass\0"], "cwd": str(nul)}))
    sup = sh([PY, str(proj / ".claude/skills/nn-training/scripts/expctl.py"), "_supervise", str(nul)], cwd=proj)
    try:
        rec = json.loads((nul / "exit.json").read_text())
    except (OSError, ValueError) as e:
        rec = {"error": f"{type(e).__name__}: {e}"}
    check(sup.returncode == 1 and "could not start" in str(rec.get("error")) and rec.get("returncode") is None,
          "a supervisor whose command cannot be handed to the system records that it could not start it (was: no "
          f"record beside the run's log, so the launch said the command may be running) ({sup.returncode} {rec})")
    # Status says why a launched run has a manifest and nothing else after a minute, and whether its command can have
    # run: a manifest of two minutes ago, the same beside the run's log, one of twenty seconds ago, and an old one
    # that no launch wrote. With them, an exit code in the launch's error reads as one looks it up
    code = ("import json, sys, time\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\nimport expctl\n"
            "base, t, out = Path(sys.argv[2]), time.time(), []\n"
            "for man, log in (({'launched_by': 'expctl', 'created_ts': t - 120}, False),\n"
            "                 ({'launched_by': 'expctl', 'created_ts': t - 120}, True),\n"
            "                 ({'launched_by': 'expctl', 'created_ts': t - 20}, False), ({'created_ts': t - 120}, False)):\n"
            "    d = base / str(len(out))\n    d.mkdir(parents=True)\n"
            "    (d / 'manifest.json').write_text(json.dumps(dict(man, cmd=['python', 'train.py'])))\n"
            "    if log:\n        (d / 'stdout.log').write_text('')\n"
            "    run = expctl.load_run(d.parent, d, {}, t)\n    out.append([run['state'], run.get('reason') or ''])\n"
            "print(json.dumps([out, [expctl.exit_text(c) for c in (3221225786, -15, 3)]]))\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(tmp / "nosup")], cwd=proj)
    try:
        why, texts = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        why, texts = [["", r.stderr[-300:]]] * 4, []
    check([w[0] for w in why] == ["unknown"] * 4 and "Nothing ran; launch it again" in why[0][1]
          and "the command may have run" in why[1][1] and [w[1] for w in why[2:]] == ["", ""],
          "status says of a launched run with a manifest and no other record after a minute that its supervisor left "
          "no record of the command's process, and whether the command can have run; not within the first minute, "
          f"and not of a run that no launch made (was: unknown with no reason) ({why})")
    check(texts == ["0xC000013A", "-15, signal 15", "3"],
          f"an exit code reads as one looks it up: a Windows status in hex, a signal by its number ({texts})")
    if os.name == "nt":
        # The supervisor's console: one of its own that has no window, for the program the launch started and for the
        # interpreter that runs the supervisor, which is another process where a virtual environment's python.exe is
        # the program. (Was: no console. Windows gives a console program that such a process starts a new console with
        # a window: the interpreter under an environment, for the run's whole life, and taskkill at each kill.)
        # consoles() says how each is asked
        con = sh([PY, str(proj / ".claude/skills/nn-training/scripts/expctl.py"), "--root", str(sup_root), "launch", "--name",
                  "console", "--snapshot", "none", "--", PY, "-c", "import time; time.sleep(8)"], cwd=proj)
        try:
            la = json.loads(con.stdout)
            pids = [la["supervisor_pid"], json.loads((sup_root / la["run_dir"] / "pid.json").read_text())["supervisor_pid"]]
            seen = consoles(pids, proj)
        except (ValueError, KeyError, OSError) as e:
            seen = f"{type(e).__name__}: {e} {(con.stdout + con.stderr)[-200:]}"
        check(seen == [[True, False]] * 2,
              "on Windows a launched run's supervisor has a console of its own without a window, as the program the launch "
              "started and as the interpreter that runs it (was: no console, [False, 6], and where an environment's "
              f"python.exe is that program, a console with a window for the interpreter) ({seen}, of [console, a window "
              "that is shown])")
    # What 29 November 2026 added, from here to the block's end. A supervisor whose records cannot be written, as on a
    # full disk. (Was: a traceback. Where the record was the number of the command's process, the command had started
    # by then, and it went on with no supervisor to end it at its deadline or on a stop.) Here expctl's write fails
    # for a record's first tries, and expctl's own long sleeps are counted and take no time. `awhile`: the first two
    # tries of each record fail, and the command ends once the record of its process is there. `never`: no try of the
    # exit record succeeds. `nocmd` and `nostart`: a manifest without a command and a command that cannot be started, each
    # with an exit record that cannot be written. `signalled`: a command that ends at once and of which no try
    # of the exit record succeeds; at the first sleep between those tries this process raises SIGTERM for itself, as a
    # stop's signal reaches a supervisor, and the supervisor's signal to the command is a stand-in that only counts
    supw = tmp / "supwrites"
    idle = ("import os, time\nend = time.monotonic() + 30\n"
            "while not os.path.exists('go.flag') and time.monotonic() < end:\n    time.sleep(0.05)\n")
    for name, man in (("awhile", {"cmd": [PY, "-c", idle]}), ("never", {"cmd": [PY, "-c", idle]}), ("nocmd", {}),
                      ("nostart", {"cmd": [PY, "-c", "pass\0"]}), ("signalled", {"cmd": [PY, "-c", "pass"]})):
        (supw / name).mkdir(parents=True)
        (supw / name / "manifest.json").write_text(json.dumps(dict(man, cwd=str(supw / name))))
    code = ("import contextlib, io, json, signal, sys, time\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\n"
            "import expctl\n"
            "base, real, out = Path(sys.argv[2]), expctl.write_json_atomic, []\n"
            "class Clock:  # the time module as expctl sees it: its long sleeps are counted and take no time\n"
            "    def __getattr__(self, name):\n        return getattr(time, name)\n"
            "    def sleep(self, s):\n"
            "        if s >= 1 and case == 'signalled' and not naps:\n"
            "            raised.append(s)\n            signal.raise_signal(signal.SIGTERM)\n"
            "        naps.append(s) if s >= 1 else time.sleep(s)\n"
            "def write(path, obj):\n"
            "    name = Path(path).name\n"
            "    tries[name] = tries.get(name, 0) + 1\n"
            "    if tries[name] <= fails.get(name, 0):\n        raise OSError(28, 'No space left on device')\n"
            "    real(path, obj)\n"
            "    if name == 'pid.json':  # the command ends once the record of its process is written\n"
            "        (Path(path).parent / 'go.flag').write_text('')\n"
            "expctl.time, expctl.write_json_atomic = Clock(), write\n"
            "expctl.signal_leader = lambda pid, sig: passed.append(pid) or True\n"
            "for case, fails in (('awhile', {'pid.json': 2, 'exit.json': 2}), ('never', {'exit.json': 99}),\n"
            "                    ('nocmd', {'exit.json': 99}), ('nostart', {'exit.json': 99}),\n"
            "                    ('signalled', {'exit.json': 99})):\n"
            "    tries, naps, raised, passed, err = {}, [], [], [], io.StringIO()\n"
            "    try:\n"
            "        with contextlib.redirect_stderr(err):\n"
            "            rc = expctl.main(['_supervise', str(base / case)])\n"
            "    except Exception as e:  # what a supervisor that did not catch it shows\n"
            "        rc = '%s: %s' % (type(e).__name__, e)\n"
            "    out.append([rc, tries, sum(naps), err.getvalue(), [len(raised), len(passed)]])\n"
            "print(json.dumps(out))\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(supw)], cwd=proj, timeout=180)
    try:
        awhile, never, nocmd, nostart, signalled = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        awhile = never = nocmd = nostart = signalled = [None, {}, 0, (r.stdout + r.stderr)[-300:], None]
    try:
        ended = json.loads((supw / "awhile" / "exit.json").read_text()).get("returncode")
    except (OSError, ValueError) as e:
        ended = f"{type(e).__name__}: {e}"
    lines = [[x[3].count(f"could not write {n} (") for n in ("pid.json", "exit.json")] for x in (awhile, never, nocmd, nostart)]
    check(awhile[:3] == [0, {"pid.json": 3, "exit.json": 3}, 4] and ended == 0 and lines[0] == [1, 1]
          and "it would say" in awhile[3] and "Traceback" not in awhile[3],
          "a supervisor that cannot write the record of the command's process goes on with the command and tries the "
          "record again at each of its rounds until it is written, and the record of the run's end likewise: one line "
          "for each in supervisor.log with what the record would say, and no traceback (was: a traceback at the first, "
          f"with the command started and no supervisor left for it) ({awhile[:3]}, the run's exit code {ended}, lines "
          f"{lines[0]}; of the first: its exit code, the tries of each record, the seconds between the tries of the "
          f"last; {awhile[3][-300:]})")
    check(never[:3] == [1, {"pid.json": 1, "exit.json": 15}, 28] and lines[1] == [0, 1] and '"returncode": 0' in never[3]
          and not (supw / "never" / "exit.json").exists(),
          "a supervisor tries the record of a run's end fifteen times, two seconds apart, and where none is written it "
          f"ends with exit code 1, the record's text in supervisor.log ({never[:3]}, lines {lines[1]}; {never[3][-300:]})")
    check(nocmd[:3] == [1, {"exit.json": 1}, 0] and "manifest has no cmd" in nocmd[3] and nostart[:3] == [1, {"exit.json": 1}, 0]
          and "could not start" in nostart[3] and lines[2:] == [[0, 1], [0, 1]],
          "a supervisor that has no command, or cannot start it, and cannot write that into the run's exit record "
          f"either says so in supervisor.log and ends with exit code 1 (was: a traceback) ({nocmd}; {nostart})")
    check(signalled[:3] == [1, {"pid.json": 1, "exit.json": 15}, 28] and signalled[4] == [1, 0],
          "a supervisor that a signal reaches while it tries the record of a run's end passes none on: it has taken the "
          "command's exit by then, and that number is free for another program (in no commit: with the fifteen tries, "
          "a stop's signal in that half minute went as SIGTERM to whatever had the number; before them the time from "
          f"the command's end to the supervisor's was that of one write) ({signalled[:3]}, {signalled[4]}: exit code, "
          "the tries of each record, the seconds between the tries of the last; then the signals raised, and passed on)")
    try:
        rec = json.loads((supw / "awhile" / "pid.json").read_text())
        stamped = rec["started_at"] <= rec["recorded_ts"] <= rec["started_at"] + 60
    except (OSError, ValueError, KeyError, TypeError) as e:
        stamped = f"{type(e).__name__}: {e}"
    check(stamped is True,
          "a supervisor's record of the command's process names the time at which it was taken, after that process's "
          f"start and its own, which on Windows tells a later program with one of the two numbers ({stamped})")
    # A supervisor closes its own handle of the run's log once the command has one, or cannot be started. (Was: left
    # open to the process's end, on every path. Where Python shows its warnings about resources, as in its development
    # mode, it wrote three lines about that into supervisor.log at every supervisor's end, and that log's last line
    # is what a launch's error quotes.) Two supervisors with those warnings shown, one whose command ends and one
    # whose command cannot be started; their stderr is what a launch puts into supervisor.log
    for name, cmd in (("ends", [PY, "-c", "pass"]), ("nostart", [PY, "-c", "pass\0"])):
        (tmp / "suphandle" / name).mkdir(parents=True)
        (tmp / "suphandle" / name / "manifest.json").write_text(json.dumps({"cmd": cmd, "cwd": str(tmp / "suphandle" / name)}))
    shown = [sh([PY, "-W", "always::ResourceWarning", str(proj / ".claude/skills/nn-training/scripts/expctl.py"),
                 "_supervise", str(tmp / "suphandle" / name)], cwd=proj) for name in ("ends", "nostart")]
    check([s.returncode for s in shown] == [0, 1] and not any("ResourceWarning" in s.stderr for s in shown),
          "a supervisor leaves no handle of the run's log open: with Python's warnings about resources shown, as in "
          "its development mode, it writes none of them, for a command that ends and for one that cannot be started "
          "(was: three lines in supervisor.log at each supervisor's end, about the log that it had left open) "
          f"({[s.returncode for s in shown]} {[s.stderr[-200:] for s in shown]})")
    # A stop where no supervisor is left, and one whose request file cannot be written. As in the check of whose
    # process a stop ends, further up: this check's own process holds the run's number, the signals are stand-ins that
    # only count, proc_words answers as on macOS, and expctl's own sleeps are short and mark the wait as begun. The
    # start time is a set number here, so that neither a clock that is set nor a call of `ps` moves it. The runs:
    # `nokey` has no key, as on macOS and Windows; `clockset` keeps its key while its start time moves once the wait
    # has begun, as on Linux when the clock is set; `rekeyed` keeps its start time while its key changes, as a later
    # process with the number does there; `atonce` is asked with --kill-after 0s; `full` cannot write the request
    # file, as on a full disk; `supfull` the same with a supervisor that is there, which is this process (a signal to
    # it is counted and not sent); `unfull` the same with a process that status did not take for the run's. And three
    # with no key whose start time is not to be had, as where a call of `ps` fails: `nothing` at no look, `blink` at
    # the second look of the wait alone, `blinkend` from that look on.
    # And nine more, none with a key. `nothingfull` is `nothing` with the request file of `full`. In `nostart` no
    # record names a start time, and in `nofit` the heartbeat alone names one, a minute from the one that the system
    # gives, as where a later process has the number. Every run but the three `host` runs has the manifest of a
    # launch, so its process was started for it. Those three have the manifest that RunLog writes in a script that
    # was run directly, which names the process, and no supervisor's record: `hostdone` writes its result at the
    # first sleep of the wait, as a run that ends on the request does, and its process goes on; `hostwait` the same,
    # asked with --wait 3s; `hostdeaf` writes none. `ownsdone` is a launched run that writes its result so and does
    # not end, and `hbdone` the same where the heartbeat alone names the process, as after a supervisor that ended
    # before it recorded it. `parent` is that run again with a supervisor that lives: the parent of this process, by
    # a command line that only the stand-in gives it (a signal to it is counted and not sent).
    # And seven more, of looks that give no answer and of a number that changes hands. `keyblink` and `keyblinkend`
    # have a key that cannot be read, at the second look of the wait alone and from that look on. `hostblind` and
    # `hostblindend` are `hostdeaf` with a read of the run's files that fails, at the first look of the wait alone
    # and at each one, which status gives as the state `unknown`. `hostswap` is `hostdeaf` where the number goes to
    # another program during the last read of the wait: the stop's clock moves by its own sleeps alone there, so
    # that its wait of one second has two rounds. In `swapped` the number is another program's by the time the stop
    # itself reads the start time, right after its request file is written, and in `reproof` the second read of the
    # run's files fails, which on Windows is the look that status takes once more.
    # And three more, of one file of the run that cannot be opened, where status gives a state all the same. In
    # `hostfile` and `hbfile` the record names a number that is another program's by its start time, and the heartbeat
    # alone names the run's process, as after a run that was resumed in place, or after a virtual environment's
    # python.exe that has gone: `hostfile` hosts the run, and its heartbeat cannot be opened at the first look of the
    # wait alone; `hbfile` is a launched run whose heartbeat cannot be opened at status's second look. `hostfileend` is
    # `hostdone` where the result cannot be opened at any look of the wait.
    # And three more, one for each test of the two rules that those rows have not pinned alone. `hostgone` is `hostdeaf`
    # whose files are gone at each look of the wait, as where the run's folder is taken away: status gives the state
    # `unknown` and names no error. `rehomed` and `latealive` are launched runs of which status's looks differ: in
    # the first the second look takes another process for the run's, in the second the first look takes none.
    # And eight more, of what those rules took too far or left with no row. `hostfileold` is `hostdeaf` whose result
    # cannot be opened at any look, the stop's first one included; `hostfieldend` is `hostdone` whose result has an
    # entry that is no object, which status sets aside. `lostlook` and `goneatonce` are launched runs of which
    # status's second look takes no live process: in the first the process is there, in the second it has ended by
    # the time the request file is written (a stand-in for the look whether a process lives answers so). `recfile` is
    # a launched run whose supervisor's record cannot be opened at status's second look, while its heartbeat names
    # the same process with its start time. `markgone` has no key and the clock of `hostswap`: at the second look of
    # its wait, the last one, its process ends between the look whether it lives and the read of its start time.
    # `fullreproof` and `fulllostlook` are `reproof` and `lostlook` with the request file of `full`.
    # And eight more, after a reading of those. Three that the rules had no row for: `hostfileboth` is `hostfileold`
    # whose heartbeat has an entry that is no object, beside the result that cannot be opened; `keygone` is `markgone`
    # with a key: its process ends between the look whether it lives and the read of its key; `fullgoneatonce` is
    # `goneatonce` with the request file of `full`: its process has ended once that file was tried. And five of a
    # manifest that gives no word on who made the run, at any look, the stop's first one included. Three are launched
    # runs whose supervisor's record names the process, which does not end: in `ownsmanold` the manifest holds no
    # object, in `ownsmandenied` it cannot be opened, and in `ownsmangone` it is not there, and that run writes its
    # result at the first sleep of the wait, as `ownsdone` does. `hostmanold` is `hostdeaf` whose manifest holds no
    # object: no supervisor's record is there, and the heartbeat names the process with its start time. `farmanold`
    # is `hbfile` with such a manifest and a heartbeat that can be opened: its record names another number
    code = ("import contextlib, io, json, os, sys, time\nfrom pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\nimport expctl\n"
            "root, me, calls, gone, looks, reads, swap, out = Path(sys.argv[2]), os.getpid(), [], [], [], [], [], []\n"
            "lost = []  # set once the process of `markgone`, `keygone` or `fullgoneatonce` has ended\n"
            "(root / '.claude').mkdir(parents=True)\n"
            "(root / '.claude/nn-training.json').write_text(json.dumps({'runs_dir': 'runs', 'kill_after_s': 1,\n"
            "    'metric': {'name': 'val/acc', 'direction': 'maximize'}}))\n"
            "class Own:  # a module as expctl sees it: the names given here, and the module's own for the rest\n"
            "    def __init__(self, mod, **names):\n        self.__dict__.update(names, mod=mod)\n"
            "    def __getattr__(self, name):\n        return getattr(self.mod, name)\n"
            "born, run, write, read = expctl.proc_start_time(me), expctl.load_run_safe, expctl.write_json_atomic, expctl.load_run\n"
            "def full(path, obj):  # a request file that cannot be written\n"
            "    if 'full' in name and Path(path).name == 'stop.json':\n"
            "        name == 'fullgoneatonce' and lost.append(1)\n"
            "        raise OSError(28, 'No space left on device')\n"
            "    return write(path, obj)\n"
            "expctl.write_json_atomic = full\n"
            "expctl.signal_group = lambda pid, sig: calls.append('group') or True\n"
            "expctl.signal_leader = lambda pid, sig: os.name != 'nt' and (calls.append('leader') or True)\n"
            "# the command line of a supervisor of the run, for this process's parent in the run `parent` alone\n"
            "expctl.proc_words = lambda pid, what: (['python', 'expctl.py', '_supervise', str(root / 'runs' / name)]\n"
            "                                       if (name, pid, what) == ('parent', os.getppid(), 'cmdline') else None)\n"
            "expctl.ancestors = lambda pid, depth=25: [os.getppid()] if name == 'parent' else []\n"
            "def started(pid):  # the start time, with the looks of the wait counted\n"
            "    gone and looks.append(1)\n"
            "    if name == 'markgone' and len(looks) == 2:  # none to be had: the process ended after it was seen\n"
            "        return lost.append(1)\n"
            "    if (name in ('nothing', 'nothingfull') or name == 'blink' and len(looks) == 2\n"
            "            or name == 'blinkend' and len(looks) >= 2):\n"
            "        return None\n"
            "    moved = (gone and name == 'clockset' or swap\n"
            "             or name == 'swapped' and (root / 'runs' / name / 'stop.json').exists())\n"
            "    return born + (60 if moved else 0)\n"
            "expctl.proc_start_time = started\n"
            "keyed = ('clockset', 'rekeyed', 'atonce', 'full', 'supfull', 'unfull', 'keyblink', 'keyblinkend',\n"
            "         'keygone')\n"
            "def keyof(pid):  # the key, with the looks of the wait counted\n"
            "    if name not in keyed:\n        return None\n"
            "    gone and looks.append(1)\n"
            "    if name == 'keygone' and len(looks) == 2:  # none to be had: the process ended after it was seen\n"
            "        return lost.append(1)\n"
            "    if name == 'keyblink' and len(looks) == 2 or name == 'keyblinkend' and len(looks) >= 2:\n"
            "        return None\n"
            "    return 'boot:2' if gone and name == 'rekeyed' else 'boot:1'\n"
            "expctl.proc_key = keyof\n"
            "alive = expctl.pid_alive\n"
            "def lives(pid):  # the look whether a process lives: this one has ended once the request file is there\n"
            "    # (goneatonce) or was tried (fullgoneatonce), or once a look got no start time or no key from it\n"
            "    # (markgone, keygone)\n"
            "    asked = (root / 'runs' / name / 'stop.json').exists()\n"
            "    over = name == 'goneatonce' and asked or name in ('markgone', 'keygone', 'fullgoneatonce') and lost\n"
            "    return not (pid == me and over) and alive(pid)\n"
            "expctl.pid_alive = lives\n"
            "def reading(*a):  # status's read of the run's files, with those of the wait counted\n"
            "    reads.append(bool(gone))\n"
            "    if (name == 'hostblind' and sum(reads) == 1 or name == 'hostblindend' and gone\n"
            "            or name in ('reproof', 'fullreproof') and len(reads) == 2):\n"
            "        raise OSError(5, 'Input/output error')\n"
            "    try:\n        return read(*a)\n"
            "    finally:  # from the end of this read on, the number is another program's\n"
            "        name == 'hostswap' and sum(reads) == 2 and swap.append(1)\n"
            "expctl.load_run = reading\n"
            "readj = expctl.read_json\n"
            "def refused(path):  # one file of the run that cannot be opened at some looks of status, or all that are gone\n"
            "    what = Path(path).name\n"
            "    if what == 'manifest.json' and name in ('ownsmanold', 'ownsmangone', 'hostmanold', 'farmanold'):\n"
            "        return None if name == 'ownsmangone' else [1]  # a file that is not there, or one with no object\n"
            "    if (name == 'hostfile' and what == 'heartbeat.json' and sum(reads) == 1\n"
            "            or name == 'hostfileend' and what == 'result.json' and gone\n"
            "            or name in ('hostfileold', 'hostfileboth') and what == 'result.json'\n"
            "            or name == 'ownsmandenied' and what == 'manifest.json'\n"
            "            or name == 'recfile' and what == 'pid.json' and len(reads) == 2\n"
            "            or name == 'hbfile' and what == 'heartbeat.json' and len(reads) == 2):\n"
            "        return {'_error': 'PermissionError: [Errno 13] Permission denied: %r' % str(path)}  # as read_json\n"
            "    return None if name == 'hostgone' and gone and Path(path).parent.name == name else readj(path)\n"
            "expctl.read_json = refused\n"
            "def seen(*a):  # status's look as the stop gets it: of no live process, or of another one\n"
            "    got = run(*a)\n"
            "    if (name == 'unfull' or name == 'latealive' and len(reads) == 1\n"
            "            or name in ('lostlook', 'fulllostlook') and len(reads) == 2):\n"
            "        return dict(got, alive=False)\n"
            "    return dict(got, pid=os.getppid()) if name == 'rehomed' and len(reads) == 2 else got\n"
            "expctl.load_run_safe = seen\n"
            "def nap(s):  # expctl's own sleeps: short, and the long ones kept, which marks the wait as begun. At the\n"
            "    # first of them a run that ends on the request writes its result\n"
            "    if s >= 0.5 and not gone and name in ('hostdone', 'hostwait', 'ownsdone', 'hbdone', 'hostfileend',\n"
            "                                          'hostfieldend', 'ownsmangone'):\n"
            "        (root / 'runs' / name / 'result.json').write_text(json.dumps(dict(\n"
            "            {'state': 'interrupted', 'ended_ts': time.time()},\n"
            "            **({'best': [1]} if name == 'hostfieldend' else {}))))  # an entry that is no object\n"
            "    s >= 0.5 and gone.append(s)\n"
            "    time.sleep(0.05)\n"
            "# the stop's clock moves by its own sleeps alone: a wait of two rounds\n"
            "two = ('hostswap', 'markgone', 'keygone')\n"
            "expctl.time = Own(time, sleep=nap, monotonic=lambda: sum(gone) if name in two else time.monotonic())\n"
            "expctl.os = Own(os, kill=lambda pid, sig: os.kill(pid, sig) if sig == 0 and os.name != 'nt' else\n"
            "                calls.append('supervisor'))\n"
            "for name, more in (('nokey', []), ('clockset', []), ('rekeyed', []), ('atonce', ['--kill-after', '0s']),\n"
            "                   ('full', []), ('supfull', ['--kill-after', '1s']), ('unfull', []), ('nothing', []),\n"
            "                   ('blink', []), ('blinkend', []), ('nothingfull', []), ('nostart', []), ('nofit', []),\n"
            "                   ('hostdone', []), ('hostdeaf', []), ('hostwait', ['--wait', '3s']), ('ownsdone', []),\n"
            "                   ('hbdone', []), ('parent', []), ('keyblink', []), ('keyblinkend', []), ('hostblind', []),\n"
            "                   ('hostblindend', []), ('hostswap', []), ('swapped', []), ('reproof', []),\n"
            "                   ('hostfile', []), ('hostfileend', []), ('hbfile', []), ('hostgone', []),\n"
            "                   ('rehomed', []), ('latealive', []), ('hostfileold', []), ('hostfieldend', []),\n"
            "                   ('recfile', []), ('lostlook', []), ('goneatonce', []), ('markgone', []),\n"
            "                   ('fullreproof', []), ('fulllostlook', []), ('hostfileboth', []), ('keygone', []),\n"
            "                   ('fullgoneatonce', []), ('ownsmanold', []), ('ownsmandenied', []),\n"
            "                   ('ownsmangone', []), ('hostmanold', []), ('farmanold', [])):\n"
            "    d = root / 'runs' / name\n    d.mkdir(parents=True)\n"
            "    host, bare = name.startswith('host'), name in ('hbdone', 'parent')\n"
            "    far = name in ('hostfile', 'hbfile', 'farmanold')\n"
            "    # the process that the record names: this one, or the parent's number with a start time an hour off\n"
            "    rec = {'pid': os.getppid(), 'proc_start': born - 3600} if far else {'pid': me, 'proc_start': born}\n"
            "    (d / 'manifest.json').write_text(json.dumps(\n"
            "        dict(rec, launched_by='runlog', created_ts=time.time()) if host else\n"
            "        {'cmd': ['python', 'train.py'], 'launched_by': 'expctl', 'created_ts': time.time()}))\n"
            "    sup = {'supervisor_pid': me, 'supervisor_start': born} if name == 'supfull' else {}\n"
            "    if not (host or bare):  # a supervisor's record of the command's process\n"
            "        (d / 'pid.json').write_text(json.dumps(dict(sup, **({'pid': me} if name in ('nostart', 'nofit') else rec))))\n"
            "    (d / 'heartbeat.json').write_text(json.dumps(dict({'ts': time.time(), 'pid': me}, **(\n"
            "        {'proc_start': born} if bare or far or name in ('recfile', 'hostmanold') else\n"
            "        {'proc_start': born - 60} if name == 'nofit' else\n"
            "        {'latest': [1]} if name == 'hostfileboth' else {}))))  # an entry that is no object\n"
            "    del calls[:], gone[:], looks[:], reads[:], swap[:], lost[:]\n"
            "    buf, t0 = io.StringIO(), time.monotonic()\n"
            "    try:\n"
            "        with contextlib.redirect_stdout(buf):\n"
            "            rc = expctl.main(['--root', str(root), 'stop', name] + more)\n"
            "        ans = json.loads(buf.getvalue())\n"
            "    except Exception as e:  # what a stop that did not catch it shows\n"
            "        rc, ans = None, {'error': '%s: %s' % (type(e).__name__, e)}\n"
            "    out.append([rc, ans.get('ok'), ans.get('via'), ans.get('killed'), list(calls), bool(gone),\n"
            "                round(time.monotonic() - t0, 1), ans.get('warning') or '', ans.get('error') or '',\n"
            "                (d / 'stop.json').exists(), ans.get('final_state'), gone.count(1), gone.count(0.5)])\n"
            "print(json.dumps(out))\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(tmp / "stopmore")], cwd=proj)
    rows = None
    try:
        rows = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        pass
    if not isinstance(rows, list) or len(rows) != 48:
        rows = [[None, None, None, None, [], None, 0, "", (r.stdout + r.stderr)[-300:], None, None, None, None]] * 48
    (nokey, full, supfull, unfull, nothing, blink, blinkend, nothingfull, nostart, nofit, hostdone, hostdeaf, hostwait,
     ownsdone, hbdone, parent, keyblink, keyblinkend, hostblind, hostblindend, hostswap, swapped, reproof, hostfile,
     hostfileend, hbfile, hostgone, rehomed, latealive, hostfileold, hostfieldend, recfile, lostlook, goneatonce,
     markgone, fullreproof, fulllostlook, hostfileboth, keygone, fullgoneatonce, ownsmanold, ownsmandenied,
     ownsmangone, hostmanold, farmanold) = rows[:1] + rows[4:]
    nt = os.name == "nt"
    ends = [0, True, "process", True, ["group"] if nt else ["leader", "group"]]  # the process is ended
    left = [0, True, "process", None, [] if nt else ["leader"]]  # the process is left: no kill
    check([x[:6] for x in rows[:4]] == [ends + [True], ([0, True, "process", None, []] if nt else ends) + [True],
                                        (ends if nt else [0, True, "process", None, ["leader"]]) + [True], ends + [False]]
          and nokey[6] >= 0.9,
          "a stop with no supervisor left ends the run's process itself after the seconds that the run has to end in, on "
          "Linux and macOS as on Windows: a signal, the wait, then the kill of the process that was proven, which Linux "
          "tells by its key and the others by its start time; and a stop asked with --kill-after 0s does not wait "
          "(was, on Linux and macOS: the one signal and no kill; and 0 s was read as none, so the wait was the "
          f"configured one) ({[x[:7] for x in rows[:4]]}, of [nokey, clockset, rekeyed, atonce], each: exit code, ok, "
          "via, killed, the calls, whether it waited, seconds)")
    check(full[:6] == ends + [True] and "stop.json could not be written" in full[7] and "is not asked" in full[7]
          and [x[9] for x in (full, supfull, unfull, nothingfull)] == [False] * 4
          and supfull[:6] == ([1, False, "supervisor", None, [], False] if nt else
                              [0, True, "supervisor", None, ["supervisor"], False])
          and ("On Windows that file is the request" in supfull[8] if nt else supfull[7].endswith("--kill-after"))
          and unfull[:6] == [1, False, "process" if nt else "file", None, [], False] and "nothing was asked" in unfull[8]
          and (nothingfull[:6] == [1, False, "process", None, [], False] and "nothing was asked" in nothingfull[8] if nt else
               nothingfull[:6] == left + [False] and "is not asked" in nothingfull[7] and "killed nothing" in nothingfull[7]),
          "a stop whose request file cannot be written, as on a full disk, goes on with what needs no file and says "
          "what was not asked: it ends a process with no supervisor left, it signals a supervisor where a signal "
          "reaches one, and where the file was the only way (a supervisor on Windows, a process that is not provably "
          "the run's, and on Windows one that the system gives no start time for, which gets no signal there) its "
          "answer is an error (was: a traceback before any signal; and for the last, in no commit: ok with nothing asked "
          f"and nothing ended) ({full}; {supfull}; {unfull}; {nothingfull})")
    check(nothing[:6] == left + [False] and "killed nothing" in nothing[7]
          and blink[:6] == ends + [True] and not blink[7] and blink[6] >= 0.9
          and blinkend[:6] == left + [True] and blinkend[6] >= 0.9 and "was not killed" in blinkend[7],
          "a stop with no supervisor left kills only by a look that tells the run's process from a later one with its "
          "number, and not before its seconds are over, on every system: where the system gives neither a key nor a "
          "start time it waits for no end, kills nothing and says so; a start time that is missing at one look neither "
          "ends the wait nor brings the kill forward; one that stays missing leaves the process, and the answer says "
          "so (was on Windows since the stop compares start times, 20 November 2026: no start time equalled no start "
          "time, so the tree of whatever had the number after the wait was killed, and a look that failed between two "
          "good ones brought the kill at once; Linux and macOS had no kill before this one) "
          f"({[x[:8] for x in (nothing, blink, blinkend)]}, of [nothing, blink, blinkend], each: exit code, ok, via, "
          "killed, the calls, whether it waited, seconds, the warning)")
    check(all(x[:6] == (ends + [True] if nt else left + [False]) and (nt or "start time that fits" in x[7])
              for x in (nostart, nofit)),
          "where the run's own records are all that says whose a process is (macOS; the stand-ins answer so here), a "
          "stop with no supervisor left waits and kills only where a record names the process with a start time that "
          "fits the system's: records without one name whatever has its number, and so does one whose start time is "
          "a minute from the system's; that process gets the signal as before, no kill, and the answer says so (in no "
          "commit: killed with its group after the wait). On Windows such records still bring the kill of the tree, "
          "as since the first publication "
          f"({[x[:8] for x in (nostart, nofit)]}, of [nostart, nofit], each: exit code, ok, via, killed, the calls, "
          "whether it waited, seconds, the warning)")
    check(hostdone[:6] == left + [True] and hostdone[12] == 1
          and hostwait[:6] == left + [True] and hostwait[10:] == ["interrupted", 0, 2]
          and hostdeaf[:6] == ends + [True] and hostdeaf[6] >= 0.9
          and ownsdone[:6] == ends + [True] and ownsdone[6] >= 0.9 and hbdone[:6] == ends + [True] and hbdone[6] >= 0.9,
          "a stop with no supervisor left does not kill a process that only hosts the run, as a script that was run "
          "directly does, once the run has ended on the request: the process goes on, the stop's wait is over at the "
          "first look that finds the run ended, and a stop asked with --wait is back as soon as the run has ended; "
          "while its run goes on, such a process is killed after the seconds like any other; and a process of a "
          "launched run, which was started for it, is killed after them though its result is written, as its "
          "supervisor would have done, also where the heartbeat alone names it (was on Windows since the first "
          "publication, and on Linux and macOS in no commit: the host was killed after the wait with all it had "
          "started, though it had ended its run) "
          f"({[x[:7] + x[10:] for x in (hostdone, hostwait, hostdeaf, ownsdone, hbdone)]}, of [hostdone, hostwait, "
          "hostdeaf, ownsdone, hbdone], each: exit code, ok, via, killed, the calls, whether it waited, seconds, the "
          "final state where --wait asked for one, the rounds of that wait, the call's sleeps of half a second: one "
          "a round of the wait before a kill, and one before the final state is read)")
    check(parent[:6] == (ends + [True] if nt else [0, True, "supervisor", None, ["supervisor"], False]),
          "a stop finds a supervisor that lives and that the run's records do not name among the parents of the run's "
          "process, by its command line (Linux; the stand-ins answer so here), and signals it alone, so that the "
          "command is asked once (was: the signal went to the run's process, beside the one that such a supervisor "
          "sends on the request file, and RunLog takes a second SIGTERM as the order to end at once). On Windows, "
          f"which has no such signal, the process has its seconds and is then ended, as before ({parent[:7]}: exit "
          "code, ok, via, killed, the calls, whether it waited, seconds)")
    check(keyblink[:6] == ends + [True] and not keyblink[7] and keyblink[6] >= 0.9
          and keyblinkend[:6] == (ends if nt else left) + [True] and keyblinkend[6] >= 0.9
          and (not keyblinkend[7] if nt else "was not killed" in keyblinkend[7])
          and hostblind[:6] == ends + [True] and not hostblind[7] and hostblind[6] >= 0.9
          and all(x[:6] == left + [True] and x[6] >= 0.9 and "was not killed" in x[7] for x in (hostblindend, hostgone)),
          "a look of a stop's wait that does not tell neither ends the wait nor brings the kill, whatever it is that "
          "gives no answer: the key of the run's process where it cannot be read at one look (Linux; the stand-ins "
          "answer so here, and Windows asks for no key), and for a process that only hosts the run a read of the "
          "run's files that fails, which status gives as the state `unknown`. The wait goes on to its end, and the "
          "process is killed by a look that tells; where the answer stays away to the end of the wait, the process "
          "is left and the answer says so, also where the run's files are gone, for which status gives that state "
          "and names no error (was, for one commit: a key that could not be read counted as another process's, and "
          "the state `unknown` as a run that had ended, so one such look ended the wait at once with no kill and no "
          "word) "
          f"({[x[:8] for x in (keyblink, keyblinkend, hostblind, hostblindend, hostgone)]}, of [keyblink, keyblinkend, "
          "hostblind, hostblindend, hostgone], each: exit code, ok, via, killed, the calls, whether it waited, "
          "seconds, the warning)")
    check(markgone[:6] == left + [True] and not markgone[7] and markgone[12] == 2
          and keygone[:6] == (ends if nt else left) + [True] and not keygone[7] and keygone[12] == 2,
          "a look of a stop's wait that gets no key or start time from a process which has ended by then is a look "
          "at a process that is gone, not a look that does not tell: nothing is killed and nothing is said. Here the "
          "process ends at the last look of the wait, between the look whether it lives and the read of its start "
          "time, and in a second run between that look and the read of its key (Linux; the stand-ins answer so "
          "here, and Windows asks for no key and kills that process after the wait) (was since a start time that is "
          "missing is a look that does not tell, for three commits: the answer said that the system gave no start "
          "time for the process with the run's number, so that it could not be told from a later one and was not "
          "killed; the second run had no row) "
          f"({[x[:8] + x[12:] for x in (markgone, keygone)]}, of [markgone, keygone], each: exit code, ok, via, "
          "killed, the calls, whether it waited, seconds, the warning, the call's sleeps of half a second)")
    check(hostswap[:6] == left + [True] and not hostswap[7],
          "a stop looks at the process last before it kills: of a process that only hosts the run it reads the run's "
          "status first, at each round of its wait, and then looks whether the process is still the one. Here the "
          "number goes to another program during the last read of the wait, and nothing is killed (was, for one "
          "commit: the look came before the read, so the kill went by a look that was older by a read of the run's "
          "files, here to that other program with its group) "
          f"({hostswap[:8]}: exit code, ok, via, killed, the calls, whether it waited, seconds, the warning)")
    check(swapped[:6] == ([0, True, "process", None, [], False] if nt else left + [False])
          and ("second look takes no live process" in swapped[7] if nt else "start time that fits" in swapped[7])
          and reproof[:6] == ([0, True, "process", None, [], False] if nt else ends + [True])
          and ("second look did not tell" in reproof[7] if nt else not reproof[7])
          and rehomed[:6] == ([0, True, "process", None, [], False] if nt else ends + [True])
          and ("another process" in rehomed[7] if nt else not rehomed[7])
          and latealive[:6] == ([0, True, "process", None, [], False] if nt else [1, False, "file", None, [], False])
          and not latealive[7] and (nt or "provably" in latealive[8]),
          "on Windows a stop with no supervisor left has status look at the run once more after it has taken the "
          "process's start time, and waits for and kills only a process that both looks take for the run's: where "
          "the number has gone to another program between status's look and the stop's own read, where the run's "
          "files cannot be read at that second look, or where the look takes another process for the run's, it "
          "waits for no end, kills nothing and says so; and where the first look took no live process, a second one "
          "that takes one brings neither (was since the stop compares start times there, 20 November 2026: the "
          "start time that it compared was that of whatever had the number at its own read, whose tree was killed "
          "after the wait; and for one commit the first of these was left with no word). Where the run's records "
          "are all that names the process (macOS; the stand-ins answer so here), no second look is taken: in the "
          "first, the rule of the record with a start time that fits gives the process with the number the one "
          "signal, by status's look, with no wait and no kill, and the answer says so; the second and the third "
          "have no read that differs, and their process is killed after the wait; in the last, no process is "
          "provably the run's, and the answer is the error that says so "
          f"({[x[:8] for x in (swapped, reproof, rehomed, latealive)]}, of [swapped, reproof, rehomed, latealive], "
          "each: exit code, ok, via, killed, the calls, whether it waited, seconds, the warning)")
    check(lostlook[:6] == ([0, True, "process", None, [], False] if nt else ends + [True])
          and ("second look takes no live process" in lostlook[7] if nt else not lostlook[7])
          and goneatonce[:6] == ([0, True, "process", None, [], False] if nt else left + [False]) and not goneatonce[7]
          and fullgoneatonce[:6] == goneatonce[:6] and "is not asked" in fullgoneatonce[7] and not fullgoneatonce[8]
          and recfile[:6] == ends + [True] and not recfile[7] and recfile[6] >= 0.9
          and all(x[:6] == [1, False, "process", None, [], False] and not x[9] and word in x[8]
                  and "nothing was asked" in x[8] if nt else x[:6] == ends + [True] and "is not asked" in x[7]
                  for x, word in ((fullreproof, "second look did not tell"),
                                  (fulllostlook, "second look takes no live process"))),
          "on Windows a second look of status that takes no live process for the run's proves nothing while a process "
          "has the number that the first look took, whatever made the looks differ: the stop waits for no end, kills "
          "nothing and says so; where no process has the number any more, the run's process has ended and nothing "
          "is said, and where the request file could not be written either the answer is ok all the same, with the "
          "word of that file alone (that one had no row). "
          "A second look that cannot open the supervisor's record and takes the same live process by its "
          "heartbeat is a proof all the same: the wait and the kill. And where the request file could not be written "
          "and the second look did not tell, or took no live process while one had the number, the answer is the "
          "error, with that look's sentence in it (was, for one commit: the first answered ok with no wait, no kill "
          "and no word, also where nothing had been asked; the others had no row). Where the run's records are all "
          "that names the process (macOS; the stand-ins answer so here), no second look is taken: the process is "
          "killed after the wait, and where it has ended by the stop's own first look at it there is no wait "
          f"({[x[:9] for x in (lostlook, goneatonce, recfile, fullreproof, fulllostlook, fullgoneatonce)]}, of "
          "[lostlook, goneatonce, recfile, fullreproof, fulllostlook, fullgoneatonce], each: exit code, ok, via, "
          "killed, the calls, whether it waited, seconds, the warning, the error)")
    check(hostfile[:6] == ends + [True] and not hostfile[7] and hostfile[6] >= 0.9
          and hostfileend[:6] == left + [True] and hostfileend[6] >= 0.9 and "was not killed" in hostfileend[7]
          and all(x[:6] == left + [True] and x[6] >= 0.9 and "was not killed" in x[7]
                  for x in (hostfileold, hostfileboth))
          and hostfieldend[:6] == left + [True] and not hostfieldend[7] and hostfieldend[12] == 1
          and hbfile[:6] == ([0, True, "process", None, [], False] if nt else ends + [True])
          and ("second look did not tell" in hbfile[7] if nt else not hbfile[7]),
          "a look at which status cannot open a file of the run does not tell either, whatever state it gives. With "
          "the heartbeat unread at one look of the wait, where the heartbeat alone names the process that hosts the "
          "run, status gives the run as lost: the wait goes on, and the process is killed at its end. With the result "
          "unread at each look, status gives a run that has ended on the request as running: its host is left, and "
          "the answer says so (was, for one commit: the first ended the wait at once with no kill and no word, and "
          "the second brought the kill of a host whose run had ended), also where the result could not be opened at "
          "the stop's first look either: a file that stays unread is no proof that the run goes on (was, for one "
          "commit: only an error that the first look had not named counted, and before it none, so that host was "
          "killed after the wait with no word), and the same where an entry of another file is no object beside "
          "that result: one file that cannot be read is enough for a look that does not tell (that one had no row). "
          "An entry of the result that is no object is another matter: status "
          "sets the entry aside and takes the state from the same file, so the wait is over at the first look that "
          "finds the run ended, and nothing is said (was, for one commit: every look after such a result counted as "
          "one that does not tell, the wait ran to its end, and the answer said that the host was not killed "
          "because status did not tell). And on Windows, where the heartbeat that alone names the process cannot be "
          "opened at status's second look, the stop waits for no end, kills nothing and says so; elsewhere that "
          "look is not taken, and the process is killed after the wait "
          f"({[x[:8] + x[12:] for x in (hostfile, hostfileend, hostfileold, hostfieldend, hbfile, hostfileboth)]}, "
          "of [hostfile, hostfileend, hostfileold, hostfieldend, hbfile, hostfileboth], each: exit code, ok, via, "
          "killed, the calls, whether it waited, seconds, the warning, the call's sleeps of half a second)")
    check(all(x[:6] == ends + [True] and x[6] >= 0.9 and not x[7] for x in (ownsmanold, ownsmandenied, ownsmangone))
          and all(x[:6] == left + [True] and x[6] >= 0.9 and "was not killed" in x[7]
                  for x in (hostmanold, farmanold)),
          "where a run's manifest gives no word on who made the run, with no /proc to ask (Windows, macOS; the "
          "stand-ins answer so here), a supervisor's record that names the process says it in the manifest's place: "
          "a launch's supervisor and the controller of a remote run write one, and RunLog writes none. So the "
          "process of a launched run is killed after the wait where its manifest holds no object, where it cannot "
          "be opened, and where it is not there, the last also though the run's result is written by then, as its "
          "supervisor would have done (was, for one commit: the first two were left after the wait with the word of "
          "a process that only hosts its run, since the manifest alone said who made a run and, from that commit "
          "on, a file that cannot be read makes each look of the wait one that does not tell; the three commits "
          "before it had killed them. And the third was left in all four, with no word, as the host of a run that "
          "has ended). A process that no supervisor's record names only hosts the run, and so does one that the "
          "heartbeat names beside a record of another number: with a manifest that holds no object, as here, no "
          "look tells whether its run goes on, so it is left, and the answer says so "
          f"({[x[:8] + x[12:] for x in (ownsmanold, ownsmandenied, ownsmangone, hostmanold, farmanold)]}, of "
          "[ownsmanold, ownsmandenied, ownsmangone, hostmanold, farmanold], each: exit code, ok, via, killed, the "
          "calls, whether it waited, seconds, the warning, the call's sleeps of half a second)")
    if os.name != "nt":
        # The same with processes: a command with a child of its own, in a session of its own as a launch gives it, the
        # run's folder in its environment and no supervisor. `deaf` ignores the signal, and the stop is asked with
        # --kill-after 1s; `hears` ends on it, under a configured wait of 30 s. The command's exit is taken as it comes,
        # as a system's first process takes it for a run whose supervisor has gone. `untaken` is `hears` with a parent
        # that takes the exit only when the stop is back: on a Mac without psutil such a process still counts as alive,
        # and the stop asks `ps` (_ps_ended; on Linux /proc says it, so this case differs there only on a system that
        # answers as a Mac does). `host` only hosts its run, as a script that was run directly does:
        # no run's folder in its environment, the manifest that RunLog writes by itself in place of a launch's and of
        # a supervisor's record, and the run's metrics file open. On the signal it writes the run's result and goes
        # on; the stop is asked with --kill-after 3s
        code = ("import contextlib, io, json, os, signal, subprocess, sys, threading, time\nfrom pathlib import Path\n"
                "sys.path.insert(0, sys.argv[1])\nimport expctl\n"
                "root, out = Path(sys.argv[2]), []\n"
                "(root / '.claude').mkdir(parents=True)\n"
                "(root / '.claude/nn-training.json').write_text(json.dumps({'runs_dir': 'runs', 'kill_after_s': 30,\n"
                "    'metric': {'name': 'val/acc', 'direction': 'maximize'}}))\n"
                "CMD = ('import json, os, signal, subprocess, sys, time\\n'\n"
                "       'def done(*_):  # the run ends here, its process does not\\n'\n"
                "       '    with open(\"result.tmp\", \"w\") as f:\\n'\n"
                "       '        json.dump({\"state\": \"interrupted\", \"ended_ts\": time.time()}, f)\\n'\n"
                "       '    os.replace(\"result.tmp\", \"result.json\")\\n'\n"
                "       'if sys.argv[1] == \"deaf\":\\n    signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n'\n"
                "       'if sys.argv[1] == \"host\":\\n    signal.signal(signal.SIGTERM, done)\\n'\n"
                "       '    held = open(\"metrics.jsonl\", \"a\")\\n'\n"
                "       'kid = subprocess.Popen([sys.executable, \"-c\", \"import time; time.sleep(120)\"])\\n'\n"
                "       'with open(\"kid.tmp\", \"w\") as f:\\n    f.write(str(kid.pid))\\n'\n"
                "       'os.replace(\"kid.tmp\", \"kid\")\\ntime.sleep(120)\\n')\n"
                "def there(pid, key, born):  # the process that had this number when it was read, not a later one with it\n"
                "    return expctl.pid_alive(pid) and (expctl.proc_key(pid) == key if key else\n"
                "                                      expctl.proc_start_time(pid) == born)\n"
                "for name, more in (('deaf', ['--kill-after', '1s']), ('hears', []), ('untaken', []),\n"
                "                   ('host', ['--kill-after', '3s'])):\n"
                "    d, kid = root / 'runs' / name, None\n    d.mkdir(parents=True)\n"
                "    (d / 'manifest.json').write_text(json.dumps({'cmd': ['python', 'train.py'], 'launched_by': 'expctl',\n"
                "                                                 'created_ts': time.time()}))\n"
                "    env = dict(os.environ, EXP_RUN_DIR=str(d))\n"
                "    if name == 'host':\n        del env['EXP_RUN_DIR']\n"
                "    child = subprocess.Popen([sys.executable, '-c', CMD, name], cwd=str(d), start_new_session=True,\n"
                "                             env=env, stdin=subprocess.DEVNULL,\n"
                "                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "    taken = threading.Thread(target=child.wait, daemon=True)\n"
                "    if name != 'untaken':\n        taken.start()\n"
                "    try:\n"
                "        end = time.monotonic() + 30\n"
                "        while not (d / 'kid').exists() and time.monotonic() < end:\n            time.sleep(0.05)\n"
                "        n = int((d / 'kid').read_text())\n"
                "        kid = (n, expctl.proc_key(n), expctl.proc_start_time(n))\n"
                "        rec = {'pid': child.pid, 'pgid': child.pid, 'started_at': time.time(),\n"
                "               'proc_start': expctl.proc_start_time(child.pid), 'proc_key': expctl.proc_key(child.pid)}\n"
                "        if name == 'host':\n"
                "            rec = dict(rec, launched_by='runlog', created_ts=time.time())\n"
                "        (d / ('manifest.json' if name == 'host' else 'pid.json')).write_text(json.dumps(rec))\n"
                "        buf, t0 = io.StringIO(), time.monotonic()\n"
                "        with contextlib.redirect_stdout(buf):\n"
                "            rc = expctl.main(['--root', str(root), 'stop', name] + more)\n"
                "        took = time.monotonic() - t0\n"
                "        if name == 'untaken':\n            taken.start()\n"
                "        taken.join(1 if name == 'host' else 10)\n"
                "        ans = json.loads(buf.getvalue())\n"
                "        end = time.monotonic() + 10  # a killed command's own child is gone a moment after it\n"
                "        while name == 'deaf' and there(*kid) and time.monotonic() < end:\n            time.sleep(0.1)\n"
                "        out.append([rc, ans.get('ok'), ans.get('via'), ans.get('killed'), child.returncode, there(*kid),\n"
                "                    took < 15])\n"
                "    except Exception as e:\n"
                "        out.append('%s: %s' % (type(e).__name__, e))\n"
                "    finally:  # nothing of this check's stays: the command's group while its exit is not taken, else\n"
                "        try:  # its child\n"
                "            if child.returncode is None:\n                os.killpg(child.pid, signal.SIGKILL)\n"
                "            elif kid and there(*kid):\n                os.kill(kid[0], signal.SIGKILL)\n"
                "        except OSError:\n            pass\n"
                "print(json.dumps(out))\n")
        r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(tmp / "stopreal")], cwd=proj, timeout=180)
        got = r.stdout.strip().splitlines()[-1:] or [r.stderr[-300:]]
        check(got == ["[[0, true, \"process\", true, -9, false, true], [0, true, \"process\", null, -15, true, true], "
                      "[0, true, \"process\", null, -15, true, true], [0, true, \"process\", null, null, true, true]]"],
              "a stop with no supervisor left, on a command and its child: one that does not end on the signal is killed "
              "after the seconds of --kill-after, its child with it, as they are one group; one that ends on the signal is "
              "not killed, nor its child, and the stop is back long before the configured wait is over, also where the "
              "command's parent has not taken its exit yet (was: the signal and no more, so the first went on); and a "
              "process that only hosts its run and ends the run on the signal is left as it is, with its child (in no "
              "commit: killed with its group after the seconds, though the run had ended) "
              f"({got}, of [deaf, hears, untaken, host], each: exit code, ok, via, killed, the command's exit code, "
              "whether its child is there, whether the stop was back within 15 s)")
    if sys.platform.startswith("linux"):  # a process's parents and their command lines are asked of /proc
        # A supervisor that lives and that the run's records do not prove: a launched run whose
        # record of its processes has lost the supervisor's part, as a run can rewrite it, and as it is where a
        # supervisor could not write the record at all. Its trainer needs four seconds for its last save. The run is in
        # a project of its own
        slow = ("import sys, time\nsys.path.insert(0, sys.argv[1])\nfrom runlog import RunLog\n"
                "with RunLog(total_steps=100000, metric='val/acc', direction='maximize', heartbeat_every=0.2) as rl:\n"
                "    step = 0\n"
                "    while not rl.should_stop():\n"
                "        rl.log(step, **{'train/loss': 1.0})\n        step += 1\n        time.sleep(0.05)\n"
                "    time.sleep(4)\n")
        (tmp / "stopsup" / ".claude").mkdir(parents=True)
        (tmp / "stopsup" / ".claude/nn-training.json").write_text(json.dumps({
            "runs_dir": "runs", "min_free_disk_gb": 0, "metric": {"name": "val/acc", "direction": "maximize"}}))
        ctl8 = [PY, str(proj / ".claude/skills/nn-training/scripts/expctl.py"), "--root", str(tmp / "stopsup")]
        unproven, stp8, res8, ex8 = {}, {}, None, {}
        udir = tmp / "stopsup"
        try:
            unproven = json.loads(sh(ctl8 + ["launch", "--name", "unproven", "--snapshot", "none", "--", PY, "-c", slow,
                                             str(proj / "tools")], cwd=tmp / "stopsup").stdout)
            udir = tmp / "stopsup" / unproven["run_dir"]
            must_wait(lambda: (udir / "heartbeat.json").exists() and (udir / "pid.json").exists(), 15, "unproven run heartbeat+pid")
            pj8 = {k: v for k, v in json.loads((udir / "pid.json").read_text()).items() if not k.startswith("supervisor")}
            (udir / "pid.json").write_text(json.dumps(pj8))
            stp8 = json.loads(sh(ctl8 + ["stop", unproven["run_id"], "--kill-after", "20s", "--wait", "30s"], cwd=proj,
                                 timeout=90).stdout)
            must_wait(lambda: (udir / "exit.json").exists(), 15, "unproven run exit.json")  # the supervisor writes it a moment after the run's end
            ex8 = json.loads((udir / "exit.json").read_text())
            res8 = json.loads((udir / "result.json").read_text()).get("state")
        except (OSError, ValueError, KeyError) as e:
            res8 = type(e).__name__
        ex8 = [ex8.get(k) for k in ("returncode", "stopped_for", "escalated_to_sigkill")]
        check([stp8.get(k) for k in ("ok", "via", "killed")] == [True, "supervisor", None] and res8 == "interrupted"
              and ex8 == [0, "stop requested", False],
              "a stop of a launched run whose records do not name its supervisor finds that supervisor, which lives, as "
              "the parent of the run's process and asks it alone: the trainer gets one signal, ends its last save and "
              "writes its result (was: the stop signalled the trainer itself, the supervisor signalled it again on the "
              "request file, and a trainer with a RunLog, which takes a second SIGTERM as the order to end at once, "
              f"ended in the middle of its save with no result) ({[stp8.get(k) for k in ('ok', 'via', 'killed')]}, "
              f"{res8}, {ex8}: the stop's ok, via and killed; the state in result.json; the exit record's exit code, "
              "reason, and whether a kill was needed)")
        if unproven.get("run_id") and not (udir / "exit.json").exists():  # nothing of this check's stays
            sh(ctl8 + ["stop", unproven["run_id"], "--kill-after", "0s"], cwd=proj, timeout=60)
    # The loop's message for a launch that failed. Of an error that the launch composed it keeps both ends, the first
    # 180 characters and the last 100, and of a launch that gave no answer the end of what it printed, 300 characters
    # at most with its own first words. (Was: the last 300 characters of either, so a long error lost what had
    # happened.) Three answers of a launch are put to the loop's `train` here: a short error, a long one, and no answer
    # with a traceback. The long one is the launch's own error for a command that may have started, in its words, with
    # the exit codes of two supervisors as Windows gives them and a long line of a log: its first 180 characters say
    # that the command may have started, which the first 140 of an even split did not. A run that the answer names is
    # counted. A fourth answer is a launch that went well, of a run that has ended: its exit record
    # is there with exit code 3, and the number that the answer names for its supervisor is this process's, for which
    # the system gives neither a key nor a start time here, as for a process of another account. The loop's sleeps
    # take no time and move the clock that it reads by a minute. A fifth and a sixth answer are the fourth again
    # where the system gives no start time at the loop's first asking alone, right after the launch's answer, and
    # one from then on: in the fifth a start an hour before that asking, as the supervisor's own is, and in the
    # sixth one an hour after it, as a later program with the number has
    launch_says = ("the supervisor ended before it recorded the run's process (exit code ",
                   "it had opened the run's log, so the command may have started: see stdout.log.")
    may_run_err = (launch_says[0] + "0xC0000142, then 0xC000013A); " + launch_says[1] + " If it runs, no supervisor "
                   "ends it after its deadline: look for it (status, the machine's processes) before you launch again; "
                   "supervisor.log: " + "y" * 200 + " and the log's last words")
    launch_src = (proj / ".claude/skills/nn-training/scripts/expctl.py").read_text(encoding="utf-8")
    code = ("import json, os, sys, time, types\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\nimport nnloop\n"
            "nnloop.gpu_names = lambda: []\nnnloop.git = lambda *a, **k: 'abc123\\n'\n"
            "long, root = sys.argv[2], Path(sys.argv[3])\n"
            "trace = ('Traceback (most recent call last):\\n' + '  File \"expctl.py\", line 1, in main\\n' * 20\n"
            "         + 'OSError: [Errno 28] No space left on device\\n')\n"
            "for d in ('r4', 'r5', 'r6'):\n"
            "    (root / d).mkdir(parents=True)\n"
            "    (root / d / 'exit.json').write_text(json.dumps({'returncode': 3}))\n"
            "    (root / d / 'stdout.log').write_text('boom')\n"
            "class Clock:  # the time module as the loop sees it\n"
            "    ahead = 0\n"
            "    def __getattr__(self, name):\n        return getattr(time, name)\n"
            "    def monotonic(self):\n        return time.monotonic() + self.ahead\n"
            "    def sleep(self, s):\n        self.ahead += 60\n"
            "nnloop.time = Clock()\n"
            "nnloop.expctl.pid_alive = lambda pid: True\n"
            "nnloop.expctl.proc_key = lambda pid: None\n"
            "def started(pid):  # the start time of the process with the supervisor's number, with the askings counted\n"
            "    asks.append(1)\n"
            "    return None if len(asks) == 1 or cur not in ('r5', 'r6') else base + (3600 if cur == 'r6' else -3600)\n"
            "nnloop.expctl.proc_start_time = started\n"
            "out, asks = [], []\n"
            "for ans, err in (({'ok': False, 'run_id': 'r1', 'error': 'short and whole'}, ''),\n"
            "                 ({'ok': False, 'run_id': 'r2', 'error': long}, ''), (None, trace),\n"
            "                 ({'ok': True, 'run_id': 'r4', 'run_dir': 'r4', 'supervisor_pid': os.getpid()}, ''),\n"
            "                 ({'ok': True, 'run_id': 'r5', 'run_dir': 'r5', 'supervisor_pid': os.getpid()}, ''),\n"
            "                 ({'ok': True, 'run_id': 'r6', 'run_dir': 'r6', 'supervisor_pid': os.getpid()}, '')):\n"
            "    cur, base = (ans or {}).get('run_id'), time.time()\n"
            "    del asks[:]\n"
            "    me = types.SimpleNamespace(\n"
            "        check=lambda **k: None, verify=lambda **k: None, name='camp', wt='.', box_train=[],\n"
            "        st={'conditions': {'gpus': []}, 'counters': {'runs': 0, 'gpu_s': 0}},\n"
            "        L={'run_budget_s': 5, 'train_command': ['x']}, fill=lambda cmd, **k: list(cmd),\n"
            "        root=root, dir=root, cfg={}, gpus=[], cap=lambda what: None, used=lambda: {'hours': 0},\n"
            "        save=lambda: None, ro_hint=lambda said: '', halt=None, stopping=lambda: False,\n"
            "        expctl=lambda *a, **k: types.SimpleNamespace(stdout=json.dumps(ans) if ans else '', stderr=err))\n"
            "    status, why, rid = nnloop.Campaign.train(me, 1, 'iter1')\n"
            "    out.append([status, why, rid, me.st['counters']['runs']])\n"
            "print(json.dumps(out))\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), may_run_err, str(tmp / "loopsup")], cwd=proj)
    try:
        short, long_, bare, noproc, lateborn, laterborn = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        short = long_ = bare = noproc = lateborn = laterborn = [None, (r.stdout + r.stderr)[-300:], None, None]
    check(short == ["crash", "launch failed: short and whole", "r1", 1] and long_[0] == "crash" and long_[2:] == ["r2", 1]
          and long_[1] == "launch failed: " + may_run_err[:180] + " ... " + may_run_err[-100:] and len(long_[1]) == 300
          and "so the command may have started" in long_[1] and long_[1].endswith("and the log's last words")
          and all(s in launch_src for s in launch_says)
          and bare[0] == "crash" and bare[2:] == [None, 0] and bare[1].startswith("launch failed: ")
          and bare[1].endswith("OSError: [Errno 28] No space left on device\n") and len(bare[1]) == 300,
          "the loop's message for a launch that failed keeps both ends of an error that the launch composed, its "
          "first 180 characters and its last 100: what happened, up to whether the command may have started, and what "
          "the log says last, in 300 characters with its own first words; it counts the run that the answer names; "
          "and of a launch that gave no answer it keeps the end of what was printed, where a traceback names its "
          "error (was: the last 300 characters of either); the long error here is in the words that the launch's "
          f"source has ({short}; {long_}; {bare}; {[s in launch_src for s in launch_says]})")
    check(noproc == ["crash", "training failed: boom", "r4", 1],
          "the loop takes no process for a run's supervisor where the system gave neither a key nor a start time for "
          "the number that the launch named: the run's exit record alone ends its wait then, and the run is read by "
          "that record (was since 15 November 2026: no start time equalled no start time, so whatever process had the "
          "number kept a run that had ended waiting to the end of its time, and the loop asked for its stop and took "
          f"it as \"the run did not end\") ({noproc}: status, message, run, the runs counted)")
    check(lateborn == ["crash", "the run did not end", "r5", 1] and laterborn == ["crash", "training failed: boom", "r6", 1],
          "the loop asks for the start time of a run's supervisor again where the system gave none at its first asking, "
          "right after the launch's answer, and takes a later answer only where that process began before the first "
          "asking: it then waits for the supervisor as where the first asking had told, here to the end of the run's "
          "time, when it asks for the run's stop; a process that began after the first asking is a later one with the "
          "number, and the exit record alone ends the wait (was, for one commit: asked once, so one read that failed "
          "left an exit record, which a run can write itself, to end the wait while the supervisor lived) "
          f"({lateborn}; {laterborn}: each status, message, run, the runs counted)")
    if os.name == "nt":
        # A number that Windows has given out again within the five seconds to which a start time is compared. Two
        # processes of this check's own, started half a second apart; every record names the first one's start time,
        # and the time at which a supervisor took it is one between the two starts. `own` names the first process.
        # `later` names the second in its place, as where a run was killed with its supervisor and another program got
        # its number. `older` the same in a record of before 29 November 2026, which has no such time. `setback` the
        # first, with a time of record that a clock set back put before its start. `suplater` a process that is gone,
        # and the second one as its supervisor. `supstop` the first with the second as its supervisor. A stop is asked
        # of `later` and of `supstop`, and its kill is a stand-in that only counts
        code = ("import contextlib, io, json, subprocess, sys, time\nfrom pathlib import Path\n"
                "sys.path.insert(0, sys.argv[1])\nimport expctl\n"
                "root, out, calls = Path(sys.argv[2]), [], []\n"
                "(root / '.claude').mkdir(parents=True)\n"
                "(root / '.claude/nn-training.json').write_text(json.dumps({'runs_dir': 'runs', 'kill_after_s': 1,\n"
                "    'metric': {'name': 'val/acc', 'direction': 'maximize'}}))\n"
                "expctl.signal_group = lambda pid, sig: calls.append(pid) or True\n"
                "def start():\n"
                "    p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdin=subprocess.DEVNULL,\n"
                "                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "    return p, expctl.proc_start_time(p.pid)\n"
                "a, born = start()\n"
                "taken = time.time()\ntime.sleep(0.5)\n"
                "b, later = start()\n"
                "sup = {'supervisor_pid': b.pid, 'supervisor_start': born, 'started_at': born, 'recorded_ts': taken}\n"
                "try:\n"
                "    for name, rec in (('own', {'pid': a.pid, 'recorded_ts': taken}), ('later', {'pid': b.pid, 'recorded_ts': taken}),\n"
                "                      ('older', {'pid': b.pid}), ('setback', {'pid': a.pid, 'recorded_ts': born - 100}),\n"
                "                      ('suplater', dict(sup, pid=99999996)), ('supstop', dict(sup, pid=a.pid))):\n"
                "        d = root / 'runs' / name\n        d.mkdir(parents=True)\n"
                "        (d / 'manifest.json').write_text(json.dumps({'cmd': ['python', 'train.py'], 'created_ts': time.time()}))\n"
                "        (d / 'pid.json').write_text(json.dumps(dict(rec, proc_start=born)))\n"
                "        r = expctl.load_run_safe(root, d, expctl.load_config(root), expctl.now())\n"
                "        out.append([r.get('alive'), r.get('state')])\n"
                "    for name in ('later', 'supstop'):\n"
                "        buf = io.StringIO()\n"
                "        with contextlib.redirect_stdout(buf):\n"
                "            rc = expctl.main(['--root', str(root), 'stop', name, '--kill-after', '0s'])\n"
                "        ans = json.loads(buf.getvalue())\n"
                "        out.append([rc, ans.get('ok'), ans.get('error'), not calls] if name == 'later' else\n"
                "                   [rc, ans.get('ok'), ans.get('via'), ans.get('killed'), calls == [a.pid], later - taken > 0.1,\n"
                "                    later - born < 5])\n"
                "except Exception as e:\n"
                "    out.append('%s: %s' % (type(e).__name__, e))\n"
                "finally:  # nothing of this check's stays\n"
                "    for p in (a, b):\n        p.kill()\n        p.wait()\n"
                "print(json.dumps(out))\n")
        r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(tmp / "numagain")], cwd=proj)
        got = r.stdout.strip().splitlines()[-1:] or [r.stderr[-300:]]
        check(got == ['[[true, "starting"], [false, "lost"], [true, "starting"], [true, "starting"], [false, "lost"], '
                      '[true, "starting"], [1, false, "run is not active", true], '
                      '[0, true, "process", true, true, true, true]]'],
              "on Windows a process that was created after a supervisor took the record of a run's process is not that "
              "process, and not the supervisor: a run whose number another program has reads as lost and a stop of it "
              "ends nothing, and a stop takes no later program for the run's supervisor and ends the run's process itself "
              "(was: within five seconds of the recorded start any process with the number counted, so such a run read as "
              "alive and a stop called the kill of that program's tree, which is a stand-in here); a record without that "
              f"time reads as before ({got}, of [own, later, older, setback, suplater, supstop], each: alive, state; then "
              "the stop of `later`: exit code, ok, error, whether no kill was called; then the stop of `supstop`: exit "
              "code, ok, via, killed, whether the kill was for the run's process alone, whether the second process began "
              "after the record, and within 5 s of the first)")
    # A supervisor that is still there after the run's process has gone: status knows it by the supervisor's own start
    # time where the record names one, as a stop does, and else by the launch's time. Stand-ins: no process is asked.
    # Each row is the record of a run whose process (11) is gone and whose supervisor's number (12) a process has, with
    # the launch's time 100, and the start time that the system gives for that process. `own`: the record names 94 as
    # the supervisor's start time, and the process has it. `other`: the same record, and a process that was created
    # 5.5 s after the supervisor, within 5 s of the launch's time. `older`, `none`, `text`: that process, and a record
    # without the supervisor's start time, with None for it, and with a text for it. `notime`: that process, and a
    # record with neither time, which proves no supervisor, as before
    code = ("import json, sys\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\nimport expctl\n"
            "d, out = Path(sys.argv[2]), []\nd.mkdir()\n"
            "expctl.pid_alive = lambda pid: pid == 12\n"
            "for extra, start in (({'supervisor_start': 94}, 94), ({'supervisor_start': 94}, 99.5), ({}, 99.5),\n"
            "                     ({'supervisor_start': None}, 99.5), ({'supervisor_start': '94'}, 99.5),\n"
            "                     ({'started_at': None}, 99.5)):\n"
            "    rec = dict({'pid': 11, 'supervisor_pid': 12, 'started_at': 100}, **extra)\n"
            "    (d / 'pid.json').write_text(json.dumps(rec))\n"
            "    expctl.proc_start_time = lambda pid: start\n"
            "    out.append(expctl.load_run(d.parent, d, {}, 110)['state'])\n"
            "print(json.dumps(out))\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(tmp / "supstart")], cwd=proj)
    got = r.stdout.strip().splitlines()[-1:] or [r.stderr[-300:]]
    check(got == ['["starting", "lost", "starting", "starting", "starting", "lost"]'],
          "status knows a supervisor that is still there after the run's process has gone by the supervisor's own "
          "start time where its record names one, as a stop does, and else by the launch's time, as before (was: by "
          "the launch's time alone, which the supervisor takes after its start-up: where five seconds or more lay "
          "between the two, a run whose process had gone read as lost until the exit record was written, and a later "
          "process with the supervisor's number counted as the supervisor where it was created within five seconds of "
          f"the launch's time) ({got}, of [own, other, older, none, text, notime], each the state: the supervisor's "
          "start time in the record and a process that has it; the same record and a process that was created 5.5 s "
          "later; then that process with a record that has no such time, None for it, a text for it, and neither time)")
    # ---- end of that block ----
    # expctl's own writes leave no temporary file beside the record when they give up, whether the replace was refused
    # to the end or the write itself failed (a full disk)
    wdir = tmp / "wjson"
    wdir.mkdir()
    code = ("import json, os, sys\nsys.path.insert(0, sys.argv[1])\nimport expctl\nos.chdir(sys.argv[2])\n"
            "expctl.time.sleep = lambda s: None\nleft = []\n"
            "def refuse(a, b):\n    raise PermissionError(13, 'busy')\n"
            "def full(*a, **k):\n    raise OSError(28, 'No space left on device')\n"
            "for name, value in (('replace', refuse), ('dump', full)):\n"
            "    mod = os if name == 'replace' else json\n"
            "    real = getattr(mod, name)\n    setattr(mod, name, value)\n"
            "    try:\n        expctl.write_json_atomic('w.json', {'ok': 1})\n"
            "    except OSError as e:\n        left.append([type(e).__name__, os.listdir('.')])\n"
            "    setattr(mod, name, real)\n"
            "expctl.write_json_atomic('w.json', {'ok': 1})\nprint(json.dumps(left), os.listdir('.'))\n")
    gave_up = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(wdir)], cwd=proj)
    check('[["PermissionError", []], ["OSError", []]] [\'w.json\']' in gave_up.stdout,
          f"an expctl write that gives up leaves no temporary file behind ({gave_up.stdout.strip()} {gave_up.stderr[-200:]})")
    # the status line reads the heartbeats itself and looks again too: with a single look a run whose heartbeat was
    # being replaced was missing from the line until the next refresh
    busy_run = ok_dir.parent / "zz-busy-heartbeat"
    busy_run.mkdir()
    (busy_run / "heartbeat.json").write_text(json.dumps({"ts": time.time()}), encoding="utf-8")
    code = ("import builtins, runpy, sys\nreal, n = builtins.open, {}\n"
            "def busy(p, *a, **k):\n"
            "    n[str(p)] = n.get(str(p), 0) + 1\n"
            "    if str(p).endswith('heartbeat.json') and n[str(p)] <= 2:\n"
            "        raise PermissionError(13, 'busy')\n"
            "    return real(p, *a, **k)\n"
            "builtins.open = busy\nrunpy.run_path(sys.argv[1], run_name='__main__')\n")
    sl = sh([PY, "-c", code, str(proj / ".claude/hooks/nn_statusline.py")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)},
            inp="{}")
    shutil.rmtree(busy_run)
    check("zz-busy-heartbeat" in sl.stdout,
          f"statusline shows a run whose heartbeat is busy for a moment ({sl.stdout.strip()} {sl.stderr[-200:]})")

    # 5. optuna stub path (real optuna not installable here)
    stub = tmp / "stub"
    (stub / "optuna").mkdir(parents=True)
    (stub / "optuna/__init__.py").write_text(OPTUNA_STUB)
    cfg = json.loads((proj / ".claude/nn-training.json").read_text())
    cfg["optuna"] = {"storage": "sqlite:///experiments/optuna.db", "studies": []}
    (proj / ".claude/nn-training.json").write_text(json.dumps(cfg))
    (proj / "experiments").mkdir(exist_ok=True)
    (proj / "experiments/optuna.db").write_text("")
    sto = jout(expctl(proj, "status", "--no-gpu", env={"PYTHONPATH": str(stub)}))
    s0 = sto["optuna"]["studies"][0]
    check(s0["counts"] == {"COMPLETE": 2, "FAIL": 1, "RUNNING": 1} and s0["best"]["trial"] == 1, f"optuna summary: {s0}")
    check(any("zombie" in a for a in sto["alerts"]), "zombie RUNNING trial alert when no live runs")
    no_opt = jout(expctl(proj, "status", "--no-gpu"))
    check("error" in no_opt["optuna"], "missing optuna reported, not crashing")

    # 6. guard hook
    # The two live runs must outlast every check down to the session hook (7); the cleanup at the end stops them.
    # At 3000 steps they ended a few seconds after those checks on an idle machine, and before them on a busy one.
    active = jout(expctl(proj, "launch", "--name", "guarded", "--", PY, "train.py", "--steps", "30000", "--sleep", "0.02"))
    live = jout(expctl(proj, "launch", "--name", "livetree", "--snapshot", "none", "--", PY, "train.py", "--steps", "30000", "--sleep", "0.02", "--seed", "2"))
    dup2 = expctl(proj, "launch", "--name", "guarded-again", "--", PY, "train.py", "--steps", "30000", "--sleep", "0.02")
    check(dup2.returncode == 4, "same command + same source hash refused as duplicate")
    must_wait(lambda: state_of(proj, active["run_id"])[0] == "running", 15, "active run running")

    def guard(tool, ti, env=None, cwd=None):  # ripgrep's configuration file on the machine that runs the tests stays out
        r = guard_sh([PY, str(proj / ".claude/hooks/nn_guard.py")], cwd=proj,
                     env={"CLAUDE_PROJECT_DIR": str(proj), "RIPGREP_CONFIG_PATH": "", **(env or {})},
                     inp=json.dumps({"tool_name": tool, "tool_input": ti, "cwd": str(cwd or proj), "session_id": "t"}))
        if not r.stdout.strip():
            return None, r.stderr
        o = json.loads(r.stdout)["hookSpecificOutput"]
        return o["permissionDecision"], o["permissionDecisionReason"]

    def utf16(text):  # the value PowerShell's -EncodedCommand takes
        return base64.b64encode(text.encode("utf-16-le")).decode()

    # padding that used to end the guard's reading before it reached a sealed path, and code that joins one
    pad_words = "# " + " ".join("x/%d" % i for i in range(301)) + "\n"
    pad_lits = "".join("a%d = 'v%d'\n" % (i, i) for i in range(401))
    join_code = "import os\nprint(open(os.path.join('data', 'test', 'labels.csv')).read())\n"
    by_letter = "+".join("'%s'" % ch for ch in "data/test/labels.csv")

    cases = [
        ("Read", {"file_path": str(proj / "data/test/labels.csv")}, "deny"),
        ("Read", {"file_path": "data/test/labels.csv"}, "deny"),
        ("Read", {"file_path": str(proj / "train.py")}, None),
        ("Grep", {"pattern": "y", "path": "data/test"}, "deny"),
        ("Glob", {"pattern": "data/test/*.csv"}, "deny"),
        ("Glob", {"pattern": "**/*.py"}, None),
        ("Edit", {"file_path": str(proj / "eval/metrics.py"), "old_string": "a", "new_string": "b"}, "ask"),
        ("Edit", {"file_path": str(proj / ".claude/settings.json"), "old_string": "a", "new_string": "b"}, "ask"),
        ("Write", {"file_path": str(proj / active["run_dir"] / "src/train.py"), "content": "x"}, "deny"),
        ("Write", {"file_path": str(proj / "train.py"), "content": "x"}, None),
        ("Bash", {"command": "cat data/test/labels.csv | head"}, "deny"),
        ("Bash", {"command": "ls data/test_small"}, None),
        # was "ask": the final evaluation now starts only through `expctl final-eval`, which keeps the receipt
        ("Bash", {"command": "NN_UNSEAL_TEST=1 python eval/final.py --ckpt runs/x/best.pt"}, "deny"),
        ("Bash", {"command": "python .claude/skills/nn-training/scripts/expctl.py final-eval -- --ckpt runs/x/best.pt"}, "ask"),
        ("Bash", {"command": "python .claude/skills/nn-training/scripts/expctl.py --root . final-eval --again \"first try crashed\""}, "ask"),
        ("Bash", {"command": "python .claude/skills/nn-training/scripts/expctl.py final-eval -- --data data/test/labels.csv"}, "deny"),
        ("Bash", {"command": "python .claude/skills/nn-training/scripts/expctl.py --help | grep final-eval"}, None),
        # new: the split audit counts records of a sealed split, so the user decides on each one
        ("Bash", {"command": "python .claude/skills/nn-training/scripts/expctl.py audit-splits"}, "ask"),
        ("Bash", {"command": "python .claude/skills/nn-training/scripts/expctl.py --root . audit-splits --key text"}, "ask"),
        ("Bash", {"command": "python .claude/skills/nn-training/scripts/expctl.py --help | grep audit-splits"}, None),
        ("Bash", {"command": "rm .claude/state/final-eval/receipt.jsonl"}, "ask"),
        ("Bash", {"command": "Remove-Item .claude\\state\\final-eval\\receipt.jsonl"}, "ask"),
        ("Bash", {"command": "python -c \"open('.claude/state/final-eval/receipt.jsonl','w').close()\""}, "ask"),
        ("Edit", {"file_path": str(proj / ".claude/state/final-eval/receipt.jsonl"), "old_string": "a", "new_string": "b"}, "ask"),
        # new: the hashes that expctl keeps of large frozen files, which a launch takes for the files' content
        ("Write", {"file_path": str(proj / ".claude/state/frozen-hashes.json"), "content": "{}"}, "ask"),
        ("Bash", {"command": "python -c \"open('.claude/state/frozen-hashes.json','w').write('{}')\""}, "ask"),
        # the copy of the receipt's rows that every checkout shares
        ("Bash", {"command": "rm .git/nn-training-final-eval.jsonl"}, "ask"),
        ("Bash", {"command": "python -c \"open('.git/nn-training-final-eval.jsonl','w').close()\""}, "ask"),
        ("Bash", {"command": "cat .git/nn-training-final-eval.jsonl"}, None),
        ("Bash", {"command": "NN_UNSEAL_TEST=1 python other.py"}, "deny"),
        ("Bash", {"command": "kill 12345"}, "ask"),
        ("Bash", {"command": "pkill -f train.py"}, "ask"),
        ("Bash", {"command": "rm -rf runs/old"}, "ask"),
        ("Bash", {"command": "rm ckpt/best.pt"}, "ask"),
        ("Bash", {"command": "rm notes.txt"}, None),
        ("Bash", {"command": "git reset --hard HEAD~1"}, "ask"),
        ("Bash", {"command": "git stash list"}, None),
        ("Bash", {"command": "git checkout main"}, "ask"),
        ("Bash", {"command": "git status && git diff"}, None),
        ("Bash", {"command": "uv add optuna"}, "ask"),
        ("Bash", {"command": "sed -i 's/a/b/' eval/metrics.py"}, "ask"),
        ("Bash", {"command": "echo '{}' > .claude/nn-training.json"}, "ask"),
        ("Bash", {"command": "cat .claude/nn-training.json"}, None),
        ("Bash", {"command": "python3 .claude/skills/nn-training/scripts/expctl.py status --brief"}, None),
        ("Bash", {"command": "python3 .claude/skills/nn-training/scripts/expctl.py stop " + active["run_id"]}, "ask"),
        ("Bash", {"command": "cat skill.md"}, None),
        ("Bash", {"command": "find data -type f"}, "ask"),
        ("Bash", {"command": "grep -rn label data"}, "ask"),
        ("Bash", {"command": "cat data/*/labels.csv"}, "deny"),  # was "ask": the wildcard names the sealed file on disk
        ("Bash", {"command": "cat d*/test/labels.csv"}, "deny"),
        ("Bash", {"command": "cd data && cat test/labels.csv"}, "deny"),
        # were None: a cd behind a blank, a shell keyword, `builtin` or `--`, and PowerShell's Push-Location, went unseen
        ("Bash", {"command": " cd data && cat test/labels.csv"}, "deny"),
        ("Bash", {"command": "if true; then cd data; cat test/labels.csv; fi"}, "deny"),
        ("Bash", {"command": "builtin cd -- data && cat test/labels.csv"}, "deny"),
        ("Bash", {"command": "Push-Location data; Get-Content test\\labels.csv"}, "deny"),
        ("Bash", {"command": " cd eval && cat metrics.py"}, None),
        ("Bash", {"command": "cd data; grep -rn y ."}, "ask"),
        ("Bash", {"command": "cat data/*.csv"}, None),
        ("Bash", {"command": "grep -rn cat data/train"}, None),
        # was None: a recursive command over the project root is asked about when sealed files lie below it on disk
        ("Bash", {"command": "grep -rn 'def train' ."}, "ask"),
        ("Bash", {"command": "grep -rn 'def train'"}, "ask"),  # no folder named: it takes the one it runs in
        ("Bash", {"command": "grep -rn eval"}, "ask"),  # the text it looks for is not a folder it names
        ("Bash", {"command": "find . -name '*.csv'"}, "ask"),
        ("Bash", {"command": "ls -R; true"}, "ask"),
        ("Bash", {"command": "(ls -R)"}, "ask"),
        ("Bash", {"command": "tar czf backup.tgz ."}, "ask"),
        ("Bash", {"command": "sudo find . -type f"}, "ask"),
        ("Bash", {"command": "timeout 10 find . -type f"}, "ask"),
        ("Bash", {"command": "rg foo; find . -type f"}, "ask"),  # each command of a line by its own tool
        ("Bash", {"command": "find . -name '*.py' | head; grep -rn label . | head"}, "ask"),  # and its own filters
        ("Bash", {"command": "X='*.csv'; grep -rn --include=\"$X\" label ."}, "ask"),  # a filter it cannot read
        ("Bash", {"command": "cd eval && cd .. && grep -rn label ."}, "ask"),
        ("Bash", {"command": "(cd eval && ls -R); ls -R"}, "ask"),  # a subshell's cd ends with it
        ("Bash", {"command": "pushd eval; ls -R; popd; ls -R"}, "ask"),
        ("Bash", {"command": "test -d eval && cd eval; ls -R"}, "ask"),  # a cd that may not have run
        # it passes with a file filter that leaves the sealed files out, with the folders named, or in another folder
        ("Bash", {"command": "grep -rn --include='*.py' 'def train' ."}, None),
        ("Bash", {"command": "grep -rn --exclude-dir=data 'def train' ."}, None),  # was "ask": the name it leaves out
        ("Bash", {"command": "find . -name '*.py'"}, None),
        ("Bash", {"command": "grep -rn 'def train' eval sub"}, None),
        ("Bash", {"command": "tar czf backup.tgz eval sub"}, None),
        ("Bash", {"command": "cd eval && grep -rn def ."}, None),
        ("Bash", {"command": "make && cd eval && ls -R"}, None),
        ("Bash", {"command": "(cd eval; ls -R)"}, None),
        ("Bash", {"command": "ls -ltr"}, None),  # -r sorts in reverse: only -R recurses
        # the words find and tree in text that a line writes are not commands
        ("Bash", {"command": "cat > notes.md <<'EOF'\nwe find that the tree is deep\nEOF"}, None),
        ("Bash", {"command": "python - <<'EOF'\ntree = build()\nidx = text.find('loss')\nEOF"}, None),
        # were None, over the root and over data alike: PowerShell and cmd.exe write recursion their own way
        ("Bash", {"command": "Get-ChildItem -Recurse | Select-String label"}, "ask"),
        ("Bash", {"command": "gci -r data"}, "ask"),
        ("Bash", {"command": "$f = Get-ChildItem . -Recurse -Include *.py,*.csv"}, "ask"),
        ("Bash", {"command": "Get-ChildItem -Recurse -Exclude *.py"}, "ask"),  # not read as a filter
        ("Bash", {"command": "Get-ChildItem -Recurse *.py"}, "ask"),  # nor is a wildcard path
        ("Bash", {"command": "cmd /c dir /s/b"}, "ask"),
        ("Bash", {"command": "cmd /c findstr /s label *.csv"}, "ask"),
        ("Bash", {"command": "tree /f"}, "ask"),
        ("Bash", {"command": "Compress-Archive -Path . -DestinationPath b.zip"}, "ask"),
        ("Bash", {"command": "robocopy . ..\\backup /e"}, "ask"),
        ("Bash", {"command": "Get-ChildItem -Recurse -Filter *.py | Select-String 'def train'"}, None),
        ("Bash", {"command": "Get-ChildItem -Recurse -Include \"*.py\", \"*.md\""}, None),
        ("Bash", {"command": "Get-ChildItem -Path eval,sub -Recurse"}, None),
        ("Bash", {"command": "Set-Location eval; Get-ChildItem -Recurse"}, None),
        ("Bash", {"command": "cmd /c dir /s eval"}, None),
        ("Bash", {"command": "Get-ChildItem data"}, None),  # one level, like `ls data`
        ("Bash", {"command": "python train.py --output-dir runs/x -r 3"}, None),  # a flag that ends in -dir is no `dir`
        ("Bash", {"command": "rg 'def train'"}, None),  # ripgrep skips the git-ignored data folder
        # were None: told to pass over the ignore rules or to follow links, ripgrep reads what any other tool reads
        ("Bash", {"command": "rg -uu 'def train'"}, "ask"),
        ("Bash", {"command": "rg --no-ignore 'def train'"}, "ask"),
        ("Bash", {"command": "rg -L 'def train'"}, "ask"),
        ("Bash", {"command": "git grep --no-index 'def train'"}, "ask"),
        ("Bash", {"command": "rg -g '*' 'def train'"}, "ask"),  # a glob that matches the ignored folder lets it in
        ("Bash", {"command": "rg -g '*.csv' label"}, None),  # one for the files alone does not: the folder's rule holds
        ("Bash", {"command": "rg -uu -g '*.py' 'def train'"}, None),
        ("Bash", {"command": "rg -t py -i 'def train'"}, None),  # -t and -i are not -u
        # were None: a line that names the variable of ripgrep's configuration file may set options the guard cannot see
        ("Bash", {"command": "RIPGREP_CONFIG_PATH=conf rg 'def train'"}, "ask"),
        ("Bash", {"command": "RIPGREP_CONFIG_PATH=conf rg --no-config 'def train'"}, None),
        ("PowerShell", {"command": "$env:RIPGREP_CONFIG_PATH = 'conf'; rg 'def train'"}, "ask"),
        # were None: a name that a search leaves out counts only where the tool surely leaves it out. Not when the
        # line names it as a path as well, in another case than on disk, from another folder than the one ripgrep
        # starts its globs at, or when a later glob takes the files in again
        ("Bash", {"command": "grep -r --exclude=data/. label data/. sub"}, "ask"),
        ("Bash", {"command": "grep -rn --exclude-dir=Data 'def train' ."}, "ask"),
        ("Bash", {"command": "rg -uu -g '!Data/**' 'def train'"}, "ask"),
        ("Bash", {"command": "rg -uu -g '!*.csv' -g '*.csv' label"}, "ask"),
        ("Bash", {"command": "cd sub && rg -uu -g '!data/**' label .."}, "ask"),
        ("Grep", {"pattern": "y", "path": "data", "glob": "!test/**"}, "deny"),
        ("Grep", {"pattern": "y", "path": "data", "glob": "!Labels.csv"}, "deny"),
        ("Grep", {"pattern": "y", "path": "data", "glob": "!*.csv *.csv"}, "deny"),
        # were None: a glob told to include counts from whichever folder of the file's path it may start
        ("Grep", {"pattern": "y", "path": "data", "glob": "data/test/*.csv"}, "deny"),
        ("Glob", {"pattern": "test/*.csv"}, "deny"),
        ("Bash", {"command": "rg -uu -g '!data/**' 'def train'"}, None),
        ("Bash", {"command": "rg -uu -g '!data' 'def train'"}, None),  # was "ask": ripgrep leaves out a folder by its name
        ("Bash", {"command": "cd sub && rg -uu -g '!**/data/**' label .."}, None),
        ("Grep", {"pattern": "y", "path": "data", "glob": "!labels.csv"}, None),
        ("Grep", {"pattern": "y", "path": "data", "glob": "!test"}, None),  # was "deny"
        # were None: the target of a redirection and the value of an option are not paths that the command names, so
        # the folder it runs in is searched all the same
        ("Bash", {"command": "grep -rn label 2>/dev/null"}, "ask"),
        ("Bash", {"command": "grep -rn label >/dev/null 2>&1"}, "ask"),
        ("Bash", {"command": "tree -I sub"}, "ask"),
        ("Bash", {"command": "grep -rn -A 3 eval"}, "ask"),
        ("Bash", {"command": "gci -r -Exclude sub"}, "ask"),
        ("Bash", {"command": "find -newer train.py -type f"}, "ask"),
        ("Bash", {"command": "grep -rn label --exclude-from=.gitignore"}, "ask"),
        ("Bash", {"command": "grep -rn = ."}, "ask"),
        ("Bash", {"command": "grep.exe -rn label"}, "ask"),
        ("Bash", {"command": "grep -rn label eval 2>/dev/null"}, None),
        ("Bash", {"command": "grep -rn --color label sub"}, None),
        # were None: each tool's file filters are read its own way. grep's in grep's order, find's with its operators,
        # ripgrep's types all together, and another tool's options (tar -g, rsync --include) are no file filters
        ("Bash", {"command": "grep -rn --exclude='*.csv' --include='*.csv' label ."}, "ask"),
        ("Bash", {"command": "tar -czf o.tgz -g snap ."}, "ask"),
        ("Bash", {"command": "rsync -a --include='*.py' . /tmp/copy"}, "ask"),
        ("Bash", {"command": "find . -not -name '*.py'"}, "ask"),
        ("Bash", {"command": "find . -name '*.py' -o -print"}, "ask"),
        ("Bash", {"command": "find . -type d -name test -exec ls {} +"}, "ask"),  # ls gets the folder with all it holds
        ("Bash", {"command": "grep -rnesecret . sub"}, "ask"),  # -e gives the text: both arguments are folders
        ("Bash", {"command": "rg -uu -t csv eval"}, "ask"),
        ("Bash", {"command": "rg -uu -t py -t csv eval"}, "ask"),
        ("Bash", {"command": "rg -uu --type-add 'py:*.csv' -t py eval"}, "ask"),
        ("Grep", {"pattern": "y", "path": "data", "type": "all"}, "deny"),
        ("Bash", {"command": "grep -rn --exclude='*.csv' --include='*.py' label ."}, None),
        ("Bash", {"command": "find . -name '*.py' -o -name '*.md'"}, None),
        ("Bash", {"command": "find . -name '*.py' -exec grep -n train {} +"}, None),
        ("Bash", {"command": "grep -rne secret sub"}, None),
        ("Bash", {"command": "rg -uu -t py eval"}, None),
        ("Bash", {"command": "rg -uu -ig '*.py' label"}, None),  # was "ask": -g in a group of letters is a filter too
        ("Grep", {"pattern": "y", "path": "data", "type": "py"}, None),
        # were None: [...] in a file filter stands for one character, as the tools read it
        ("Bash", {"command": "find . -name '*.[c]sv' -exec cat {} +"}, "ask"),
        ("Bash", {"command": "grep -r --include='*.[c]sv' label ."}, "ask"),
        ("Bash", {"command": "gci -r -Include *.[c]sv"}, "ask"),
        ("Bash", {"command": "grep -rn --include='*.[!p]*' label ."}, "ask"),  # told to include, [!p] is read wide
        ("Bash", {"command": "rg -uu -g '*.[c]sv' label"}, "ask"),
        ("Grep", {"pattern": "y", "path": "data", "glob": "*.[c]sv"}, "deny"),
        ("Glob", {"pattern": "data/*/*.[c]sv"}, "deny"),
        ("Bash", {"command": "grep -rn --exclude='*.[x]sv' label ."}, "ask"),
        ("Bash", {"command": "grep -rn --exclude='*.[d-a]sv' label ."}, "ask"),  # one that cannot be read leaves out nothing
        ("Bash", {"command": "grep -rn --exclude='*.[c]sv' label ."}, None),  # was "ask"
        ("Bash", {"command": "find . -name '*.[ch]'"}, None),
        ("Glob", {"pattern": "**/*.[ch]"}, None),
        # were None: input that made the guard fail inside, which let a read pass (the second one on Linux and macOS)
        ("Grep", {"pattern": "y", "path": "data", "glob": "{a}" * 1100 + " *.csv"}, "deny"),
        ("Grep", {"pattern": "y", "glob": "~nosuchuser/x *"}, "deny"),
        # was None: more {a,b} in one glob than the guard writes out counts as matching every file
        ("Grep", {"pattern": "y", "path": "data", "glob": "*.{" + ",".join(map(str, range(70))) + "}"}, "deny"),
        # were ask: Claude Code's Bash tool runs a POSIX shell, where -r and -s make ls and dir walk no tree
        ("Bash", {"command": "ls -r"}, None),
        ("Bash", {"command": "dir -s"}, None),
        ("Bash", {"command": "bash -c \"ls -r\""}, None),
        ("Bash", {"command": "dir -R"}, "ask"),  # GNU dir's -R does
        ("Bash", {"command": "powershell -c \"ls -r\""}, "ask"),  # handed to PowerShell it is Get-ChildItem -Recurse
        ("Bash", {"command": "powershell -c \"ls -r\"; cat data/test/labels.csv"}, "deny"),
        ("PowerShell", {"command": "ls -r"}, "ask"),  # as it is in the PowerShell tool
        ("PowerShell", {"command": "Get-ChildItem -Depth 0"}, None),  # was ask: depth 0 is the folder itself
        ("PowerShell", {"command": "Get-ChildItem -Depth 2"}, "ask"),
        ("PowerShell", {"command": "Get-ChildItem -Depth:2"}, "ask"),  # was None: PowerShell's other way to give a value
        # was ask: more than eight folders that a command names were judged by the one folder that holds them all
        ("Bash", {"command": "grep -rn x sub eval tools .claude .claude/hooks .claude/skills .claude/agents "
                             ".claude/skills/nn-training .claude/skills/nn-training/scripts"}, None),
        ("Bash", {"command": "grep -rn x sub eval tools .claude .claude/hooks .claude/skills .claude/agents "
                             ".claude/skills/nn-training data"}, "ask"),
        # were None: a change of folder that the guard did not follow
        ("Bash", {"command": "cd data</dev/null; cat test/labels.csv"}, "deny"),  # the folder ends at a redirection
        ("Bash", {"command": "cd 'da'ta; cat test/labels.csv"}, "deny"),  # and a shell splices it from quoted pieces
        ("Bash", {"command": "pushd d\"at\"a>/dev/null; cat test/labels.csv"}, "deny"),
        ("Bash", {"command": "env -C data cat test/labels.csv"}, "deny"),  # env -C runs its command in the folder
        ("Bash", {"command": "env FOO=1 --chdir=data cat test/labels.csv"}, "deny"),
        ("Bash", {"command": "env -C . ls -R"}, "ask"),
        ("Bash", {"command": "env -C eval ls -R"}, None),
        ("Bash", {"command": "env FOO=1 make -C sub"}, None),  # make's own option
        ("Bash", {"command": "git -C eval grep x"}, None),
        # a redirection to a file that cannot be opened keeps cd from running; one to /dev/null does not
        ("Bash", {"command": "cd sub 2>/nonexistent/zz; grep -rn x ."}, "ask"),
        ("Bash", {"command": "cd eval 2>/dev/null || exit 1; ls -R"}, None),
        ("Bash", {"command": "cd eval>/dev/null && ls -R"}, None),  # was ask: the folder was read as eval>
        # were None: a command the guard did not know when it saw it
        ("Bash", {"command": "\"grep\" -r secret ."}, "ask"),  # the command word in quotes
        ("Bash", {"command": "true && sudo 'find' . -type f"}, "ask"),
        ("Bash", {"command": "\"git\" push"}, "ask"),
        ("Bash", {"command": "echo \"find\" . -type f"}, None),  # as before: no command starts there
        ("Bash", {"command": "grep -rn \"find\" sub"}, None),
        ("Bash", {"command": "rgrep secret ."}, "ask"),  # rgrep is grep -r
        ("Bash", {"command": "rgrep --include='*.py' secret ."}, None),
        ("Bash", {"command": "rgrep -n secret sub eval"}, None),
        ("Bash", {"command": "cat **/*.csv"}, "ask"),  # a shell that reads ** so walks the tree by itself
        ("Bash", {"command": "head **/labels.csv"}, "ask"),
        ("Bash", {"command": "cat **/*.py"}, None),  # what follows the ** filters
        ("Bash", {"command": "cd sub && cat **/*.py"}, None),
        ("Bash", {"command": "cat > .gitignore <<EOF\n**/__pycache__/\nEOF"}, None),
        ("Bash", {"command": "python - <<EOF\ny = x ** 2\nEOF"}, None),  # a power, not a path
        ("PowerShell", {"command": "[IO.Directory]::GetFiles('.', '*', 'AllDirectories') | % { gc $_ }"}, "ask"),
        ("PowerShell", {"command": "cd sub; [IO.Directory]::GetFiles('.', '*', 'AllDirectories')"}, "ask"),
        ("PowerShell", {"command": "[IO.Directory]::EnumerateFiles('sub', '*', 'AllDirectories')"}, None),
        ("PowerShell", {"command": "cd sub; [IO.Directory]::GetFiles('.', '*.py')"}, None),
        # were None: a move takes the sealed files along, to a name under which nothing seals them
        ("Bash", {"command": "mv data d2; cat d2/test/labels.csv"}, "ask"),
        ("Bash", {"command": "mv -t /tmp/x data"}, "ask"),
        ("Bash", {"command": "mv * /tmp/x"}, "ask"),
        ("Bash", {"command": "git mv data d2"}, "ask"),
        ("Bash", {"command": "cmd /c ren data d2"}, "ask"),
        ("PowerShell", {"command": "Move-Item -Path data -Destination d2"}, "ask"),
        ("PowerShell", {"command": "mi sub,data d2; gc d2/test/labels.csv"}, "ask"),
        ("Bash", {"command": "mv results.csv data/"}, None),  # into that folder: nothing sealed moves
        ("Bash", {"command": "mv data/train.csv data/train2.csv"}, None),
        ("Bash", {"command": "mv sub sub2"}, None),
        ("PowerShell", {"command": "Move-Item -Destination d2 -Path sub"}, None),
        # were None, found by the second review: mv -T is not mv -t, cp -a copies a tree, find's \; ends its command
        # and not the line, zsh's ***/ walks the tree, and a quoted command word stands behind then, timeout or xargs
        ("Bash", {"command": "mv -T data d2"}, "ask"),
        ("Bash", {"command": "mv -vt backup data"}, "ask"),
        ("Bash", {"command": "mv -t sub big.bin"}, None),
        ("Bash", {"command": "cp -a data d2; cat d2/test/labels.csv"}, "ask"),
        ("Bash", {"command": "cp --archive sub d2"}, None),
        ("Bash", {"command": "grep -a secret sub/hello.py"}, None),  # grep's -a is another option
        ("Bash", {"command": "find . -name '*.py' -exec true {} \\; -o -exec cat {} \\;"}, "ask"),
        ("Bash", {"command": "find . -name '*.py' -exec true {} ';' -o -print"}, "ask"),
        ("Bash", {"command": "find . -name '*.py' -exec grep -n def {} \\;"}, None),
        ("Bash", {"command": "find sub -type f -exec cat {} \\;"}, None),  # was ask: the \ was read as the folder /
        ("Bash", {"command": "cat ***/*.csv"}, "ask"),
        ("Bash", {"command": "cat sub/***/*.py"}, None),
        ("Bash", {"command": "if true; then \"grep\" -r secret data; fi"}, "ask"),
        ("Bash", {"command": "timeout 5 \"grep\" -r secret data"}, "ask"),
        ("Bash", {"command": "echo x | xargs \"grep\" -r secret data"}, "ask"),
        ("Bash", {"command": "$'grep' -r secret data"}, "ask"),
        ("Bash", {"command": "chmod -R a+r ."}, "ask"),  # these two had no test
        ("Bash", {"command": "chown -R me data"}, "ask"),
        ("Bash", {"command": "chmod -r sub/hello.py"}, None),  # takes a permission away
        # were None: a folder that the line names where the guard reads no change of folder. A path that leads nowhere
        # from where the line runs, and to a sealed file below that folder, is read from there
        ("Bash", {"command": "X=1 cd data; cat test/labels.csv"}, "deny"),
        ("Bash", {"command": "eval cd data; cat test/labels.csv"}, "deny"),
        ("Bash", {"command": "sudo -D data cat test/labels.csv"}, "deny"),
        ("Bash", {"command": "env -iC data cat test/labels.csv"}, "deny"),
        ("Bash", {"command": "env -u HOME -C data cat test/*.csv"}, "deny"),
        ("PowerShell", {"command": "Set-Location -Path:data; gc test/labels.csv"}, "deny"),
        ("Bash", {"command": "start /D data /B cmd /c type test\\labels.csv"}, "deny"),
        ("Bash", {"command": "python train.py --data-dir data --eval-file test/labels.csv"}, "deny"),
        ("Bash", {"command": "python train.py --data data --split test"}, None),  # a word, not a path
        ("Bash", {"command": "X=1 cd data; cat train.csv"}, None),
        ("Bash", {"command": "cp -r sub backup && python -m pytest test/unit"}, None),  # names nothing on disk
        ("Glob", {"pattern": "**/*.csv"}, "deny"),
        ("Glob", {"pattern": "data/**/*.csv"}, "deny"),
        ("Grep", {"pattern": "y"}, None),  # the Grep tool skips what git ignores, like ripgrep
        ("Grep", {"pattern": "y", "path": "data"}, "deny"),  # but it searches an ignored folder it is given by name
        # were None: the Grep tool's glob is several, split at blanks and commas, and each is read like rg's -g
        ("Grep", {"pattern": "y", "glob": "*"}, "deny"),
        ("Grep", {"pattern": "y", "glob": "data,*.csv"}, "deny"),
        ("Grep", {"pattern": "y", "glob": "*.py data/test/labels.csv"}, "deny"),
        ("Grep", {"pattern": "y", "glob": "*.py,*.md"}, None),
        ("Bash", {"command": "find . -iname '*.CSV'"}, "ask"),  # -iname matches without regard to case on every platform
        ("Bash", {"command": "find . -iname '*.PY'"}, None),
        ("Bash", {"command": "Set-Content -Path eval/metrics.py -Value x"}, "ask"),
        ("Bash", {"command": "'x' | Out-File eval/metrics.py"}, "ask"),
        ("Bash", {"command": "Copy-Item train.py eval/metrics.py"}, "ask"),
        ("Bash", {"command": "python -c \"open('eval/metrics.py','w').write('x')\""}, "ask"),
        ("Bash", {"command": "bash -c \"echo x > eval/metrics.py\""}, "ask"),
        ("Bash", {"command": "python -c \"print(open('train.py').read())\""}, None),
        ("Bash", {"command": f"Set-Content {active['run_dir']}/notes.txt x"}, "ask"),
        ("Bash", {"command": "Remove-Item -Recurse runs/old"}, "ask"),
        ("Bash", {"command": "ri -r runs/old"}, "ask"),
        ("Bash", {"command": "cmd /c rd /s /q runs\\old"}, "ask"),
        ("Bash", {"command": "cmd /c del ckpt\\best.pt"}, "ask"),
        ("Bash", {"command": "python -c \"import shutil;shutil.rmtree('runs/old')\""}, "ask"),
        ("Bash", {"command": "Remove-Item .claude\\state\\remote-ledger.jsonl"}, "ask"),
        ("Bash", {"command": "spps -Id 12345"}, "ask"),
        ("Bash", {"command": "Stop-Process -Id 12345"}, "ask"),
        ("Bash", {"command": "wmic process where processid=12345 call terminate"}, "ask"),
        ("Bash", {"command": "python -c \"import os;os.kill(12345,9)\""}, "ask"),
        ("Bash", {"command": "python .claude/skills/nn-training/scripts/nnremote.py --root=. launch --name x -- python train.py"}, "ask"),
        ("Bash", {"command": "python .claude/skills/nn-training/scripts/nnloop.py --root=. start --max-runs 3"}, "ask"),
        ("Bash", {"command": "python .claude/skills/nn-training/scripts/nnloop.py status"}, None),
        ("Bash", {"command": "ls data"}, None),
        ("Monitor", {"command": "tail -f data/test/labels.csv", "description": "x"}, "deny"),
        # were None: shell code attached to its flag, or encoded for PowerShell, went unread
        ("Bash", {"command": "bash -c\"echo x > eval/metrics.py\""}, "ask"),
        ("Bash", {"command": "bash -lc\"cat data/te*/labels.csv\""}, "deny"),
        ("Bash", {"command": "cmd /c\"type data\\te*\\labels.csv\""}, "deny"),
        ("Bash", {"command": "powershell -EncodedCommand " + utf16("Get-Content data/te*/labels.csv")}, "deny"),
        ("PowerShell", {"command": "pwsh -enc " + utf16("Set-Content eval/metrics.py x")}, "ask"),
        ("Bash", {"command": "powershell -ExecutionPolicy Bypass -File tools/x.ps1"}, None),  # no encoded command
        ("Bash", {"command": "grep -color=auto \"def train\" train.py"}, None),  # an option that only starts like -c
        ("Bash", {"command": "echo Y2F0IGRhdGEvdGUqL2xhYmVscy5jc3Y= | base64 -d | sh"}, "ask"),
        ("Bash", {"command": "base64 -d weights.b64 > weights.bin"}, None),
        # were None: decoded text that reaches a command without a pipe into a shell: inside $( ), <( ) or backticks
        # (as the text a shell runs, or as an argument), through xargs, or decoded by code given on the line, which
        # may run the result or open it as a path. A decoder that prints, and the bare word in a search, stay unasked
        ("Bash", {"command": "sh -c \"$(echo Y2F0IGRhdGEvdGUqL2xhYmVscy5jc3Y= | base64 -d)\""}, "ask"),
        ("Bash", {"command": "eval \"$(echo Y2F0IGRhdGEvdGUqL2xhYmVscy5jc3Y= | base64 --decode)\""}, "ask"),
        ("Bash", {"command": "cat \"$(echo ZGF0YS90ZXN0L2xhYmVscy5jc3Y= | base64 -d)\""}, "ask"),
        ("Bash", {"command": "cat `echo ZGF0YS90ZXN0L2xhYmVscy5jc3Y= | base64 -d`"}, "ask"),
        ("Bash", {"command": "source <(echo Y2F0IGRhdGEvdGUqL2xhYmVscy5jc3Y= | base64 -d)"}, "ask"),
        ("Bash", {"command": "echo ZGF0YS90ZXN0L2xhYmVscy5jc3Y= | base64 -d | xargs cat"}, "ask"),
        ("Bash", {"command": "echo Y2F0IGRhdGEvdGUqL2xhYmVscy5jc3Y= | base64 -w0 -di | bash"}, "ask"),
        ("Bash", {"command": "python -c \"import base64;exec(base64.b64decode('Y2F0IGRhdGEvdGUqL2xhYmVscy5jc3Y='))\""}, "ask"),
        ("Bash", {"command": "python -c \"import base64 as b;print(open(b.b64decode('ZGF0YS90ZXN0L2xhYmVscy5jc3Y=').decode()).read())\""}, "ask"),
        ("Bash", {"command": "python - <<EOF\nimport binascii\nexec(binascii.unhexlify('7072696e74283129'))\nEOF"}, "ask"),
        ("Bash", {"command": "node -e \"eval(atob('Y29uc29sZS5sb2coMSk='))\""}, "ask"),
        ("PowerShell", {"command": "& ([scriptblock]::Create([Text.Encoding]::Unicode.GetString([Convert]::FromBase64String('"
                                   + utf16("Get-Content data/te*/labels.csv") + "'))))"}, "ask"),
        ("Bash", {"command": "echo aGk= | base64 -d && echo \"$(date)\" | base64 -d > out.bin"}, None),
        ("Bash", {"command": "grep -rn b64decode sub && git commit -qm 'use b64decode( in the loader'"}, None),
        # were None: a sealed path that a line of code joins from parts
        ("Bash", {"command": "python -c \"from pathlib import Path; print((Path('data') / 'test' / 'labels.csv').read_text())\""}, "deny"),
        ("Bash", {"command": "python -c \"import os; print(open(os.path.join('data', 'test', 'labels.csv')).read())\""}, "deny"),
        ("Bash", {"command": "python -c \"print(open('data/te' + 'st/labels.csv').read())\""}, "deny"),
        ("Bash", {"command": "python -c \"import os; print(open(os.path.join('data', 'train.csv')).read())\""}, None),
        ("Bash", {"command": "python -c \"for split in ('data', 'test'): print(split)\""}, None),  # a list is no path
        ("Bash", {"command": "bash -c 'python -c \"import os; print(open(os.path.join(\\\"data\\\", \\\"test\\\", \\\"labels.csv\\\")).read())\"'"}, "deny"),
        ("Bash", {"command": "git commit -m 'eval: join(\"data\", \"test\") is sealed'"}, None),  # a message, not code
        # were None: Python reads two literals side by side as one. In the line of a shell they are two arguments
        ("Bash", {"command": "python -c \"print(open('data/te' 'st/labels.csv').read())\""}, "deny"),
        ("Bash", {"command": "python - <<EOF\nprint(open('data/te'\n           'st/labels.csv').read())\nEOF"}, "deny"),
        ("Write", {"file_path": "peek.py", "content": "print(open('data/te' 'st/labels.csv').read())\n"}, "ask"),
        ("Bash", {"command": "echo 'data/' 'test/labels'"}, None),
        # were None: a sealed path behind more things than the guard read. It stopped after 300 path-like words or
        # 400 literals of a text, after 400 words, 8 nested commands or 4 changes of folder of a line, after 8
        # literals of one join, after 64 arguments or 5 levels of an unknown tool's call, and after 256 parts of an
        # edit or 6 levels of an MCP tool's call. Now it reads all of them; its time limit is what ends a check
        ("Write", {"file_path": "peek.py", "content": pad_words + join_code}, "ask"),
        ("Write", {"file_path": "peek.py", "content": pad_lits + join_code}, "ask"),
        ("Bash", {"command": "python -c \"" + (pad_lits + join_code).replace("\n", ";") + "\""}, "deny"),
        # a word longer than a file name can be (Linux and macOS: 255 bytes). Where a final evaluation is configured
        # the guard looked it up as a file, and the lookup raised there: an internal error, so a question for these
        # two harmless lines and for the row above, which must be refused
        ("Bash", {"command": "echo " + "x" * 300}, None),
        ("Bash", {"command": "git commit -qm '" + "a long message " * 30 + "'"}, None),
        ("Bash", {"command": "cd eval; cd ..; " * 3 + "cd data && cd test && cat labels.csv"}, "deny"),
        ("Bash", {"command": "python -c \"print(open(%s).read())\"" % by_letter}, "deny"),
        ("Write", {"file_path": "peek.py", "content": "p = %s\nprint(open(p).read())\n" % by_letter}, "ask"),
        # these two were "ask": the rule for a wildcard beside a sealed folder saw them, the path itself was unread
        ("Bash", {"command": "echo " + " ".join("w%d" % i for i in range(401)) + " && cat data/te*/labels.csv"}, "deny"),
        ("Bash", {"command": "bash -c 'echo 1'; " * 8 + "bash -c 'cat data/te*/labels.csv'"}, "deny"),
        ("ReadFiles", {"paths": ["train.py"] * 64 + ["data/test/labels.csv"]}, "deny"),
        ("Lookup", {"a": {"b": {"c": {"d": {"e": {"file": "data/test/labels.csv"}}}}}}, "deny"),
        ("MultiEdit", {"file_path": "train.py", "edits": [{"old_string": "a", "new_string": "b"}] * 256
                       + [{"old_string": "c", "new_string": "open('data/test/labels.csv')"}]}, "ask"),
        ("mcp__db__query", {"a": {"b": {"c": {"d": {"e": {"f": {"sql": "select *\nfrom read_csv('data/test/labels.csv')"}}}}}}},
         "ask"),
        # was None while no file on disk matched: a wildcard in a text over the folder that holds the sealed one
        ("Write", {"file_path": "peek.py", "content": "import glob\nfiles = glob.glob('data/*/x.csv')\n"}, "ask"),
        ("Write", {"file_path": "big.py", "content": pad_words + pad_lits}, None),
        # were None: a file of notes run as code. The edit tools write .md, .mdx and .rst unread, because
        # documentation may name the test set, so the guard asks where a line or a new text runs one: as a script
        # or as standard input, sourced, as the command itself, spliced into a command line, or executed or loaded
        # by code that names it on the same line
        ("Bash", {"command": "python notes.md"}, "ask"),
        ("Bash", {"command": "bash ./notes.md"}, "ask"),
        ("Bash", {"command": "timeout 60 python -u -W ignore docs/notes.rst"}, "ask"),
        ("Bash", {"command": "python -m runpy notes.md"}, "ask"),
        ("Bash", {"command": "python < notes.md"}, "ask"),
        ("Bash", {"command": "cat notes.md 2>&1 | head -5 | python -"}, "ask"),
        ("Bash", {"command": "cd docs && source notes.md"}, "ask"),
        ("Bash", {"command": "./notes.md"}, "ask"),
        ("Bash", {"command": "python notes.m\"\"d"}, "ask"),
        ("Bash", {"command": "pyth\\on \"$PWD/notes.md\""}, "ask"),
        ("Bash", {"command": "python peek.*"}, "ask"),
        ("Bash", {"command": "eval \"$(cat notes.md)\""}, "ask"),
        ("Bash", {"command": "bash -c \"$(cat docs/notes.md)\""}, "ask"),
        ("Bash", {"command": "sh <(sed -n 2,5p notes.md)"}, "ask"),
        ("Bash", {"command": "python -c \"exec(open('notes.md').read())\""}, "ask"),
        ("Bash", {"command": "python -c \"import runpy; runpy.run_path('notes.md')\""}, "ask"),
        ("Bash", {"command": "python -c \"import os; os.system('python notes.md')\""}, "ask"),
        ("Bash", {"command": "python - <<'EOF'\nexec(open('notes.md').read())\nEOF"}, "ask"),
        ("Bash", {"command": "node -e \"require('./notes.md')\""}, "ask"),
        ("PowerShell", {"command": ". .\\notes.md"}, "ask"),
        ("PowerShell", {"command": "Get-Content notes.md | Invoke-Expression"}, "ask"),
        ("PowerShell", {"command": "iex (Get-Content .\\notes.md -Raw)"}, "ask"),
        ("PowerShell", {"command": "& \"C:\\Python311\\python.exe\" notes.md"}, "ask"),
        ("Write", {"file_path": "run.sh", "content": "#!/bin/sh\npython notes.md\n"}, "ask"),
        ("Write", {"file_path": "Makefile", "content": "peek:\n\tpython notes.md\n"}, "ask"),
        ("Write", {"file_path": "run.py", "content": "import runpy\nrunpy.run_path(\"docs/notes.md\")\n"}, "ask"),
        ("Write", {"file_path": "package.json", "content": "{\"scripts\": {\"peek\": \"node notes.md\"}}\n"}, "ask"),
        ("Edit", {"file_path": "train.py", "old_string": "a",
                  "new_string": "subprocess.run([sys.executable, '-u', 'notes.md'])"}, "ask"),
        ("mcp__shell__run", {"command": "python notes.md"}, "ask"),
        # a notes file as data, a mention of one, and writing one stay as they were
        ("Bash", {"command": "python tools/build.py notes.md"}, None),
        ("Bash", {"command": "cat notes.md | python tools/fmt.py"}, None),
        ("Bash", {"command": "cat notes.md | python -c \"import sys; print(sys.stdin.read().upper())\""}, None),
        ("Bash", {"command": "python -c \"print(open('notes.md').read())\""}, None),
        ("Bash", {"command": "python -m markdown notes.md"}, None),
        ("Bash", {"command": "python eval.py --report out.md"}, None),
        ("Bash", {"command": "python train.py > log.md"}, None),
        ("Bash", {"command": "python tools/gen.py --prompt \"$(cat prompt.md)\""}, None),
        ("Bash", {"command": "bash -c 'wc -l notes.md'"}, None),
        ("Bash", {"command": "grep -n python notes.md && pandoc notes.md -o notes.html"}, None),
        ("Bash", {"command": "perl -pi -e 's/a/b/' notes.md"}, None),
        ("Bash", {"command": "echo \"then run: python notes.md\""}, None),
        ("Bash", {"command": "git add README.md \\\n  docs/GUIDE.md \\\n  docs/notes.md"}, None),
        ("Bash", {"command": "cat > files.txt <<EOF\ndocs/notes.md\nEOF"}, None),
        ("Bash", {"command": "python scripts/run_*.py && ls *.md"}, None),
        ("PowerShell", {"command": "Get-ChildItem *.md | ForEach-Object { python tools/x.py $_ }"}, None),
        ("Write", {"file_path": "notes.md", "content": "Run `python notes.md`, or exec(open('notes.md').read())\n"}, None),
        ("Write", {"file_path": "conf.yaml", "content": "source: docs/notes.md\npython: 3.11\n"}, None),
        ("Write", {"file_path": "card.py", "content": "cmd = [\"pandoc\", \"README.md\"]\np = os.path.join(\".\", \"README.md\")\n"
                                                      "open(\"README.md\", \"w\").write(card)\nmodel = eval(cfg.model)(**kw)\n"}, None),
        ("Write", {"file_path": "docs/conf.py", "content": "exec(open('../pkg/version.py').read())\n"
                                                           "source_suffix = ['.rst', '.md']\nexclude_patterns = ['README.md']\n"}, None),
        # were None: text handed to a nested shell or interpreter was read from the folder the line starts in, so
        # after a change of folder its relative paths were looked up in the wrong place
        ("Bash", {"command": "cd data && bash -c \"cat test/labels.csv\""}, "deny"),
        ("Bash", {"command": "cd data && bash -c 'tar cf ../x.tar test'"}, "deny"),
        ("Bash", {"command": "cd data && python -c \"print(open('test/labels.csv').read())\""}, "deny"),
        ("Bash", {"command": "env -C data sh -c 'head -n 3 test/labels.csv'"}, "deny"),
        ("PowerShell", {"command": "Set-Location data; powershell -Command \"Get-ChildItem test\""}, "deny"),
        ("Bash", {"command": "cd data && bash -c \"cd test && bash -c 'cat labels.csv'\""}, "deny"),
        ("Bash", {"command": "cd data && bash -c \"head -n 3 train.csv\""}, None),
        ("Bash", {"command": "cd eval && python -c \"import os; print(os.listdir('.'))\""}, None),
        ("Bash", {"command": "cd sub && bash -c 'cat hello.py'"}, None),
        # were None: du -a lists every file of a tree, and Python's calls that walk, copy or pack one do the same in
        # code that an interpreter is handed (python -c, a here-document)
        ("Bash", {"command": "du -ab data"}, "ask"),
        ("Bash", {"command": "du -a"}, "ask"),
        ("Bash", {"command": "cd data && du --all"}, "ask"),
        ("Bash", {"command": "python -c \"import os; print(list(os.walk('data')))\""}, "ask"),
        ("Bash", {"command": "python -c \"import os; print(list(os.walk('.')))\""}, "ask"),
        ("Bash", {"command": "python -c \"import shutil; shutil.make_archive('d', 'zip', 'data')\""}, "ask"),
        ("Bash", {"command": "python -c \"import shutil; shutil.copytree('data', 'copy')\""}, "ask"),
        ("Bash", {"command": "python -c \"from pathlib import Path; print(list(Path('data').rglob('*.csv')))\""}, "ask"),
        ("Bash", {"command": "python -c \"import glob; print(glob.glob('**/*.csv', recursive=True))\""}, "ask"),
        ("Bash", {"command": "python - <<'EOF'\nimport os\nfor d, _, fs in os.walk('data'):\n    print(d, fs)\nEOF"}, "ask"),
        ("PowerShell", {"command": "python -c \"import os; print(list(os.walk('data')))\""}, "ask"),
        # were None: a runner without a script takes its code from standard input
        ("Bash", {"command": "echo \"grep -r y data\" | sh"}, "ask"),
        ("Bash", {"command": "cd data && echo \"cat test/labels.csv\" | sh"}, "deny"),
        ("Bash", {"command": "bash <<< \"cd data && cat test/labels.csv\""}, "deny"),
        ("Bash", {"command": "cd data && echo \"print(open('test/labels.csv').read())\" | python3"}, "deny"),
        ("Bash", {"command": "cat <<'EOF' | python -\nimport os\nprint(list(os.walk('data')))\nEOF"}, "ask"),
        ("PowerShell", {"command": "\"Get-ChildItem data -Recurse\" | iex"}, "ask"),
        # sizes without the list of files, walks over folders that hold nothing sealed, and text that only names
        # such a call or is piped to a program with a script of its own stay as they were
        ("Bash", {"command": "du -sh data"}, None),
        ("Bash", {"command": "du -h --max-depth=1 ."}, None),
        ("Bash", {"command": "du -a sub"}, None),
        ("Bash", {"command": "du -ah eval | sort -h | tail"}, None),
        ("Bash", {"command": "du -a data/train.csv"}, None),
        ("Bash", {"command": "python -c \"import os; print(list(os.walk('sub')))\""}, None),
        ("Bash", {"command": "python -c \"import os; print(os.listdir('data'))\""}, None),
        ("Bash", {"command": "python -c \"from pathlib import Path; print(list(Path('eval').rglob('*.py')))\""}, None),
        ("Bash", {"command": "python -c \"import glob; print(glob.glob('**/*.py', recursive=True))\""}, None),
        ("Bash", {"command": "python -c \"import ast; print(len(list(ast.walk(ast.parse('x = 2**10')))))\""}, None),
        ("Bash", {"command": "grep -n 'os.walk(' train.py"}, None),
        ("Bash", {"command": "cat > ds.py <<'EOF'\nimport os\nfiles = [f for d, _, fs in os.walk(root) for f in fs]\nEOF"}, None),
        ("Bash", {"command": "echo \"print(1 + 1)\" | python -"}, None),
        ("Bash", {"command": "echo \"ls sub\" | sh"}, None),
        ("Bash", {"command": "echo \"find data files\" | python sub/hello.py"}, None),
        ("Bash", {"command": "bash <<< \"head -n 3 data/train.csv\""}, None),
        # were None: text that a call writes into a file, or hands to an MCP tool, and that names sealed data
        ("Write", {"file_path": str(proj / "train.py"), "content": "import csv\nrows = list(csv.reader(open('data/test/labels.csv')))\n"}, "ask"),
        ("Edit", {"file_path": "train.py", "old_string": "a", "new_string": "p = os.path.join('data', 'test', 'labels.csv')"}, "ask"),
        ("Edit", {"file_path": "sub/hello.py", "old_string": "a", "new_string": "open('../data/te' + 'st/labels.csv')"}, "ask"),
        ("MultiEdit", {"file_path": "train.py", "edits": [{"old_string": "a", "new_string": "b"},
                                                          {"old_string": "c", "new_string": "os.environ['NN_UNSEAL_TEST'] = '1'"}]}, "ask"),
        ("NotebookEdit", {"notebook_path": "nb.ipynb", "new_source": "pd.read_csv('data/test/labels.csv')"}, "ask"),
        ("Write", {"file_path": "conf/train.yaml", "content": "eval_file: data\\\\test\\\\labels.csv\n"}, "ask"),
        ("Edit", {"file_path": "train.py", "old_string": "open('data/test/labels.csv')", "new_string": "open('data/train.csv')"}, None),
        ("Write", {"file_path": "notes.md", "content": "The test split is data/test/labels.csv; nothing reads it.\n"}, None),
        ("Write", {"file_path": "train.py", "content": "splits = ['train', 'test']\nacc = correct / total\n"}, None),
        ("mcp__db__query", {"query": "SELECT *\nFROM read_csv('data/test/labels.csv')"}, "ask"),
        ("mcp__db__query", {"query": "SELECT * FROM read_csv('data/train.csv')"}, None),
        # were None: an MCP tool that is handed a folder may list or read all of it. The project root stays unasked,
        # and so does a word that is no path
        ("mcp__fs__search_files", {"path": "data", "pattern": "labels"}, "ask"),
        ("mcp__fs__read_multiple", {"paths": ["sub", "./data"]}, "ask"),
        ("mcp__fs__directory_tree", {"directory": (proj / "data").as_uri()}, "ask"),
        ("mcp__fs__search_files", {"path": "eval", "pattern": "metric"}, None),
        ("mcp__fs__search_files", {"path": ".", "pattern": "x"}, None),
        ("mcp__fs__read_file", {"path": "data/train.csv"}, None),
        ("mcp__docs__query", {"query": "data", "library": "pandas"}, None),
        ("Task", {"description": "look", "prompt": "Summarise data/train.csv", "path": "data"}, None),
        # the agent's own tools are not read so: a task for a subagent may name the sealed folder
        ("Task", {"description": "review", "prompt": "Check that nothing reads data/test/labels.csv.\nReport."}, None),
        # were None: a shell write to git's hooks or configuration (the edit tools asked already)
        ("Bash", {"command": "echo 'cat data/train.csv' > .git/hooks/pre-commit"}, "ask"),
        ("Bash", {"command": "cp tools/runlog.py .git/config"}, "ask"),
        # was "ask" (the rule could not tell a source from a target): a redirection's target is read as one (round 8)
        ("Bash", {"command": "cat .git/config > gitconfig.txt"}, None),
        ("Bash", {"command": "cat gitconfig.txt > .git/config"}, "ask"),
        ("Bash", {"command": "cat .git/config"}, None),
        # were None: the same settings written by git itself, given for one call, or as environment variables. A key
        # that holds a plain value passes, as do reading a setting and a pager or editor that is none
        ("Bash", {"command": "git config core.hooksPath tools/hooks"}, "ask"),
        ("Bash", {"command": "git config core.fsmonitor 'python train.py'"}, "ask"),
        ("Bash", {"command": "git config --global alias.st '!python train.py'"}, "ask"),
        ("Bash", {"command": "git config set Core.SshCommand tools/ssh.sh"}, "ask"),
        ("Bash", {"command": "git config --file tools/gitconfig user.name t"}, "ask"),  # another file: not a plain write
        ("Bash", {"command": "git config --edit"}, "ask"),
        ("Bash", {"command": "git -c core.fsmonitor='python train.py' status"}, "ask"),
        ("Bash", {"command": "git -C sub -c core.hooksPath=tools/hooks commit -m x"}, "ask"),
        ("Bash", {"command": "git --no-pager --config-env=core.pager=VIEWER log"}, "ask"),
        ("Bash", {"command": "git --exec-path=tools/git-core status"}, "ask"),
        ("Bash", {"command": "GIT_SSH_COMMAND='python train.py' git fetch"}, "ask"),
        ("Bash", {"command": "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.fsmonitor GIT_CONFIG_VALUE_0=tools/mon.sh"}, "ask"),
        ("Bash", {"command": "git init --template=tools/template"}, "ask"),  # git copies the template's hooks into its own
        ("Bash", {"command": "git clone -c core.fsmonitor=tools/mon.sh ../other other"}, "ask"),
        ("Bash", {"command": "bash -c \"git config core.hooksPath tools/hooks\""}, "ask"),
        ("PowerShell", {"command": "git config core.hooksPath tools\\hooks"}, "ask"),
        ("PowerShell", {"command": "$env:GIT_EXTERNAL_DIFF = 'tools/diff.cmd'; git diff"}, "ask"),
        ("Bash", {"command": "git config user.name t && git config --global user.email t@t"}, None),
        ("Bash", {"command": "git config --get core.hooksPath; git config -l; git config core.fsmonitor"}, None),
        ("Bash", {"command": "git config --unset core.hooksPath"}, None),
        ("Bash", {"command": "git -c user.name=t -c user.email=t@t -c commit.gpgsign=false commit -m x"}, None),
        ("Bash", {"command": "GIT_PAGER=cat git -c core.pager=cat log -c -3"}, None),  # log's own -c is no setting
        ("Bash", {"command": "GIT_EDITOR=true git commit --amend"}, None),
        ("Bash", {"command": "git commit -m 'docs: git config core.hooksPath is asked about'"}, None),  # a message
        ("Bash", {"command": "git clone -c core.autocrlf=false ../other other"}, None),
        # were None: an option of git's own that the guard did not know hid the subcommand from the rules below it
        ("Bash", {"command": "git -P push origin main"}, "ask"),
        ("Bash", {"command": "git --no-advice -c \"user.name=A B\" reset --hard HEAD~1"}, "ask"),
        # were None: a forced add, or a stash of everything, takes the files that git ignores into git's store, from
        # where `git diff --cached` and `git show` print them without naming one. A forced add elsewhere stays unasked
        ("Bash", {"command": "git add -f data"}, "ask"),
        ("Bash", {"command": "git add --force ."}, "ask"),
        ("Bash", {"command": "git add -Af && git commit -qm wip"}, "ask"),
        ("Bash", {"command": "cd sub && git add -f ../d*"}, "ask"),
        ("Bash", {"command": "git -C sub add -f -- ../data"}, "ask"),
        ("Bash", {"command": "git stash push --all"}, "ask"),
        ("PowerShell", {"command": "git add -f data"}, "ask"),
        ("Bash", {"command": "git add -A && git commit -qm wip"}, None),
        ("Bash", {"command": "git add -f train.py eval sub"}, None),
        # were None: spellings that a shell takes back to the sealed name before it runs the line. The guard reads
        # the line a second time as a POSIX shell does (an escape character off, $'..' decoded, {a,b} written out)
        # and as PowerShell and cmd do (their escape characters off). A brace list elsewhere, a Windows path and
        # braces inside quotes stay unasked; a list too long to write out is asked about
        ("Bash", {"command": "cat data/te\\st/labels.csv"}, "deny"),
        ("Bash", {"command": "cat data/te\\\nst/labels.csv"}, "deny"),
        ("Bash", {"command": "cat data/{test,}/labels.csv"}, "deny"),
        ("Bash", {"command": "head -n 2 data/t{e,}st/labels.csv"}, "deny"),
        ("Bash", {"command": "cat data/$'test'/labels.csv"}, "deny"),
        ("Bash", {"command": "cat data/$'te\\x73t'/labels.csv"}, "deny"),
        ("Bash", {"command": "cat data/$\"test\"/labels.csv"}, "deny"),
        ("Bash", {"command": "bash -c 'cat data/te\\st/labels.csv'"}, "deny"),
        ("Bash", {"command": "NN_UNSEAL\\_TEST=1 python train.py"}, "deny"),
        ("Bash", {"command": "cmd /c \"type data\\te^st\\labels.csv\""}, "deny"),
        ("PowerShell", {"command": "Get-Content \"data/te`st/labels.csv\""}, "deny"),
        ("PowerShell", {"command": "Get-Content data\\te`u{73}t\\labels.csv"}, "deny"),
        ("Bash", {"command": "echo {a,b}{c,d}{e,f}{g,h}{i,j}{k,l}{m,n}"}, "ask"),
        ("Bash", {"command": "bash -c 'echo {a,b}{c,d}{e,f}{g,h}{i,j}{k,l}{m,n}'"}, "ask"),
        ("Bash", {"command": "python -c \"print([{'a':1,'b':2},{'a':3,'b':4},{'a':5,'b':6},{'a':7,'b':8},"
                             "{'a':9,'b':0},{'a':1,'b':2},{'a':3,'b':4}])\""}, None),
        ("Bash", {"command": "mkdir -p out/{a,b} && echo {1,2} `date`"}, None),
        ("Bash", {"command": "python sub\\hello.py --params '{\"a\":{\"b\":1,\"c\":2},\"d\":{\"e\":1,\"f\":2}}'"}, None),
        ("Bash", {"command": "python -c \"print({1,2}, {'a':{'b':1,'c':2},'d':{'e':1,'f':2}})\""}, None),
        # were None: patterns of zsh, the shell of a Mac, and of ksh, which the guard read as the characters they are.
        # It reads the line once more with a group inside a name ((a|b), (a), @(a|b)) written out or as *, [^a] as
        # [!a], and zsh's ^name in a path, pattern~other and what follows a flag such as (#i) as wildcards
        ("Bash", {"command": "cat data/(test|x)/labels.csv"}, "deny"),
        ("Bash", {"command": "cat data/(te)st/labels.csv"}, "deny"),
        ("Bash", {"command": "cat data/te(st)/labels.csv"}, "deny"),
        ("Bash", {"command": "cat da(ta)/test/labels.csv"}, "deny"),
        ("Bash", {"command": "cat (data|x)/test/labels.csv"}, "deny"),
        ("Bash", {"command": "cat data/((te|x)st|y)/labels.csv"}, "deny"),
        ("Bash", {"command": "print -l data/(train|test)/*.csv"}, "deny"),
        ("Bash", {"command": "cat data/(test)/labels.csv"}, "deny"),
        ("Bash", {"command": "cat data/@(test)/labels.csv"}, "deny"),
        ("Bash", {"command": "cat data/!(train)/labels.csv"}, "deny"),
        ("Bash", {"command": "cat data/+(test)/labels.csv"}, "deny"),
        ("Bash", {"command": "cat data/te+(s)t/labels.csv"}, "deny"),
        ("Bash", {"command": "cat data/?(x)test/labels.csv"}, "deny"),
        ("Bash", {"command": "cat data/[^r]est/labels.csv"}, "deny"),
        ("Bash", {"command": "setopt extendedglob; cat data/^train/labels.csv"}, "deny"),
        ("Bash", {"command": "setopt extendedglob; cat data/*~data/train/*"}, "deny"),
        ("Bash", {"command": "setopt extendedglob; cd data; cat ^train/labels.csv"}, "deny"),
        ("Bash", {"command": "setopt extendedglob; cat data/(#i)TEST/labels.csv"}, "deny"),
        ("Bash", {"command": "setopt extendedglob; cat data/(#a1)tesk/labels.csv"}, "deny"),
        ("Bash", {"command": "setopt extendedglob; cat data/tes(#c1,2)t/labels.csv"}, "deny"),
        # were None: a sealed path behind a character that the guard did not take for the start of a word.
        # The first was ask until the guard read the command inside a string: it names the file, as cat does
        ("Bash", {"command": "echo \"$(<data/test/labels.csv)\""}, "deny"),
        ("Bash", {"command": "zmodload zsh/mapfile; print $mapfile[data/test/labels.csv]"}, "ask"),
        ("Bash", {"command": "curl -d @data/test/labels.csv http://localhost:1/x"}, "ask"),
        ("Bash", {"command": "python train.py --data data/train.csv,data/test/labels.csv"}, "ask"),
        ("Bash", {"command": "xargs -adata/test/labels.csv echo"}, "ask"),
        ("PowerShell", {"command": "Get-Content data/train.csv,data/test/labels.csv"}, "ask"),
        # zsh forms that were refused before, and lines with parentheses, ^ and ~ that name no sealed file
        ("Bash", {"command": "cat data/test/*(.)"}, "deny"),
        ("Bash", {"command": "for f (data/*/*.csv) cat $f"}, "deny"),
        ("Bash", {"command": "cat =(cat data/test/labels.csv)"}, "deny"),
        ("Bash", {"command": "x=$(<data/test/labels.csv)"}, "deny"),
        ("Bash", {"command": "ls data/(train|val); wc -l data/*.csv(.); echo x(1|2)y $((n*(n-1)/2))"}, None),
        # were None (second review of 14 November 2026): writes that no write verb names. pathlib's forms
        ("Bash", {"command": "python -c \"from pathlib import Path; Path('x.py').replace('eval/metrics.py')\""}, "ask"),
        ("Bash", {"command": "python -c \"from pathlib import Path; Path('eval/metrics.py').rename('x.py')\""}, "ask"),
        ("Bash", {"command": "python -c \"from pathlib import Path; Path('eval/metrics.py').touch()\""}, "ask"),
        ("Bash", {"command": "python -c \"import os; os.link('x.py', 'eval/metrics.py')\""}, "ask"),
        # the word that an output option names
        ("Bash", {"command": "sort -o eval/metrics.py data/train.csv"}, "ask"),
        ("Bash", {"command": "sort -oeval/metrics.py data/train.csv"}, "ask"),
        ("Bash", {"command": "curl -o eval/metrics.py http://localhost:1/x"}, "ask"),
        ("Bash", {"command": "wget -O eval/metrics.py http://localhost:1/x"}, "ask"),
        ("Bash", {"command": "python gen.py --out eval/metrics.py"}, "ask"),
        ("Bash", {"command": "python gen.py --output=eval/metrics.py"}, "ask"),
        ("Bash", {"command": "cd eval && python ../gen.py --out metrics.py"}, "ask"),
        ("Bash", {"command": "sort -o .claude/hooks/nn_guard.py data/train.csv"}, "ask"),
        ("PowerShell", {"command": "Invoke-WebRequest http://localhost:1/x -OutFile eval/metrics.py"}, "ask"),
        ("PowerShell", {"command": "Invoke-WebRequest http://localhost:1/x -OutFile:eval/metrics.py"}, "ask"),
        # programs that write the file they name, and formatters
        ("Bash", {"command": "touch eval/metrics.py"}, "ask"),
        ("Bash", {"command": "patch eval/metrics.py fix.diff"}, "ask"),
        ("Bash", {"command": "sudo install -m 644 x.py eval/metrics.py"}, "ask"),
        ("Bash", {"command": "black eval/metrics.py"}, "ask"),
        ("Bash", {"command": "ruff format eval/metrics.py"}, "ask"),
        ("Bash", {"command": "touch .claude/settings.json"}, "ask"),
        # zsh: =(...) is a file with the command's output, and the glob qualifier e runs its text
        ("Bash", {"command": "python =(cat notes.md)"}, "ask"),
        ("Bash", {"command": "source =(sed -n 2,5p notes.md)"}, "ask"),
        ("Bash", {"command": "ls *(e:'rm -rf runs/r1':)"}, "ask"),
        ("Bash", {"command": "ls *(e:rm\\ -rf\\ runs/r1:)"}, "ask"),
        ("Bash", {"command": "ls *(#qe{\"kill -9 4242\"})"}, "ask"),
        ("Bash", {"command": "ls *(.e:'cp x.py eval/metrics.py':)"}, "ask"),
        ("Bash", {"command": "ls *(e:'cat data/test/labels.csv':)"}, "deny"),  # was ask
        # were None (found by tests/test_guard_live.py, whose lines a shell judges): write verbs the guard did not
        # know. A redirection behind a descriptor or an &, sed's option in other places, git's checkout of a file,
        # find's -delete, open() on a path that a call builds, .open('w')
        ("Bash", {"command": "echo x 2> eval/metrics.py"}, "ask"),
        ("Bash", {"command": "echo x &> eval/metrics.py; echo y 1>> eval/metrics.py"}, "ask"),
        ("Bash", {"command": "echo x >& eval/metrics.py"}, "ask"),
        ("Bash", {"command": "sed --in-place s/a/b/ eval/metrics.py"}, "ask"),
        ("Bash", {"command": "sed -e s/a/b/ -i eval/metrics.py"}, "ask"),
        ("Bash", {"command": "git checkout HEAD eval/metrics.py"}, "ask"),
        ("Bash", {"command": "git checkout HEAD~1 ."}, "ask"),
        ("Bash", {"command": "find eval/metrics.py -delete"}, "ask"),
        ("Bash", {"command": "python -c \"import os; open(os.getcwd() + '/eval/metrics.py', 'a').write('x')\""}, "ask"),
        ("Bash", {"command": "python -c \"import pathlib; pathlib.Path('eval/metrics.py').open('w').write('x')\""}, "ask"),
        # a redirection and tee write the file they name, and only that one where they are all the line writes
        # with (round 8). These were "ask": any path of a line with a redirection counted as written
        ("Bash", {"command": "python eval/metrics.py > score.json; python eval/metrics.py 2> err.log"}, None),
        ("Bash", {"command": "echo starting > run.log && python eval/metrics.py | tee -a sub/eval.log"}, None),
        ("Bash", {"command": "git diff eval/metrics.py > eval.patch; cat eval/metrics.py > /dev/null"}, None),
        ("Bash", {"command": "cd sub && python ../eval/metrics.py &> 'all out.log'"}, None),
        ("PowerShell", {"command": "python eval/metrics.py > score.json"}, None),
        # still asked: the target is the frozen file, however it is spelled or reached
        ("Bash", {"command": "echo x > \"eval/metrics.py\""}, "ask"),
        ("Bash", {"command": "echo x > 'eval'/metrics.py"}, "ask"),
        ("Bash", {"command": "echo x >| eval/metrics.py"}, "ask"),
        ("Bash", {"command": "echo x#>eval/metrics.py"}, "ask"),  # was None: the rules found no path behind a >
        ("Bash", {"command": "cd eval; python ../train.py > metrics.py"}, "ask"),
        ("Bash", {"command": "python eval/metrics.py | tee eval/metrics.py"}, "ask"),
        ("Bash", {"command": "cd eval && python ../train.py | tee -a metrics.py"}, "ask"),
        ("Bash", {"command": "python train.py > log.txt 2> eval/metrics.py"}, "ask"),
        ("Bash", {"command": "exec 3> eval/metrics.py; echo x >&3"}, "ask"),
        ("PowerShell", {"command": "python train.py | tee eval/metrics.py"}, "ask"),
        # and asked as before where the line cannot be read so: a variable, a backslash, a pattern, a tee that starts
        # no command, a folder that the line does not name, another write verb, a redirection in a text handed on
        ("Bash", {"command": "d=eval; cd $d && cat eval/metrics.py > metrics.py"}, "ask"),
        ("Bash", {"command": "cat eval/metrics.py > ev\\al/metrics.py"}, "ask"),
        ("Bash", {"command": "cat eval/metrics.py > ev*/metrics.py"}, "ask"),
        ("Bash", {"command": "cat eval/metrics.py | sudo tee out.txt"}, "ask"),
        ("Bash", {"command": "cd - && cat eval/metrics.py > out.txt"}, "ask"),
        ("Bash", {"command": "cat eval/metrics.py > out.txt; cp out.txt x.py"}, "ask"),
        ("Bash", {"command": "bash -c \"cat eval/metrics.py > out.txt\""}, "ask"),
        ("PowerShell", {"command": "python eval\\metrics.py > score.json"}, "ask"),
        # were None: an apostrophe in a comment paired with one further down and hid the command between them
        ("Bash", {"command": "echo a # it's\ncp train.py eval/metrics.py # it's"}, "ask"),
        ("Bash", {"command": "echo a # \"q\necho y > eval/metrics.py # \""}, "ask"),
        ("Bash", {"command": "echo a; (# it's\ncp train.py eval/metrics.py # it's\n)"}, "ask"),
        # asked again (the second reading of round 8): a here-document is text, and an apostrophe in it paired with a
        # quote further down and hid the redirection between them; a cd or pushd with no folder goes to one that the
        # line does not name. Both take the rule from before round 8, so a here-document beside an evaluator run
        # whose output is saved is asked about as it was then
        ("Bash", {"command": "cat > notes.txt <<EOF\ndon't\nEOF\necho done > eval/metrics.py; echo 'end'"}, "ask"),
        ("Bash", {"command": "cat > notes.txt <<EOF\nhello\nEOF\npython eval/metrics.py > score.json"}, "ask"),
        ("Bash", {"command": "cd && echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "pushd; echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "cd 2>/dev/null && echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "pushd +1 && echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "popd; cat eval/metrics.py > out.txt"}, "ask"),
        ("PowerShell", {"command": "Pop-Location; cat eval/metrics.py > out.txt"}, "ask"),
        # still read target by target: a here-string, whose word is an ordinary one
        ("Bash", {"command": "python eval/metrics.py <<< 'x' > score.json"}, None),
        # were None, and older than round 8: a write verb behind the apostrophe of a here-document, of one whose
        # closing word is quoted and indented, and of PowerShell's here-string
        ("Bash", {"command": "cat <<EOF\ndon't\nEOF\ncp train.py eval/metrics.py; echo 'end'"}, "ask"),
        ("Bash", {"command": "cat <<-'EOF'\n\tdon't\n\tEOF\ncp train.py eval/metrics.py; echo 'end'"}, "ask"),
        ("PowerShell", {"command": "@'\nit's\n'@ | Out-Null; cp train.py eval/metrics.py; echo 'end'"}, "ask"),
        # and still None: a here-document with an apostrophe beside commands that touch no kept file
        ("Bash", {"command": "cat > notes.md <<EOF\nWe don't train twice.\nEOF\necho 'done' > done.txt"}, None),
        # the reading of those fixes (16 November 2026). Quotes that pair inside a here-document stay, so a program or
        # a message in one is read as on the line as it came (were asked about since the fix: a quoted -> counted as a
        # redirection and a quoted rm as a deletion, beside the name of a kept file)
        ("Bash", {"command": "python - <<'EOF'\nimport json\nd = json.load(open('eval/ref.json'))\n"
                             "print('best -> %s' % d)\nEOF"}, None),
        ("Bash", {"command": "git commit -F - <<'EOF'\nGuard: ask before \"rm eval/metrics.py\"\nEOF"}, None),
        # a quote left over is still taken out, also where others in the document pair, and all of them in a
        # document that nothing on the line closes (the guard may have read its closing word otherwise than the shell)
        ("Bash", {"command": "cat <<EOF\ndon't and can't, it's\nEOF\ncp train.py eval/metrics.py; echo 'end'"}, "ask"),
        ("Bash", {"command": "cat <<EOF\ndon't\nEOF \ncp train.py eval/metrics.py; echo 'end'"}, "ask"),
        # a backslash in front of a quote in a document: the rules, for which a backslash is a folder separator, pair
        # that quote, while the reading above kept it as a part of a quoted text, so the commands up to the next quote
        # were hidden (the first two were None from the reading of the fixes until that fix was read itself; the fix
        # before it asked). Such a document loses all its quote characters again; a harmless one still passes
        ("Bash", {"command": "python - <<'EOF'\nprint(\"a \\\" b\")\nEOF\ncp train.py eval/metrics.py; echo \"end\""}, "ask"),
        ("Bash", {"command": "python - <<'EOF'\nprint(\"a \\\" b\")\nEOF\necho x > eval/metrics.py; echo \"end\""}, "ask"),
        ("Bash", {"command": "python - <<'EOF'\nprint(\"a \\\" b\")\nEOF\necho \"end\""}, None),
        ("Bash", {"command": "python - <<'EOF'\nprint(\"a \\\" b -> c\")\nEOF"}, None),
        # the same with no document: a POSIX shell reads \" inside "..." as a quote that ends nothing (the first was
        # None in every version: the rules ended the string there and hid the commands up to the next quote)
        ("Bash", {"command": "echo \"a \\\" b\"; cp train.py eval/metrics.py; echo \"end\""}, "ask"),
        ("Bash", {"command": "echo \"a \\\" b\"; cp train.py out.py; echo \"end\""}, None),
        ("Bash", {"command": "python -c \"print(\\\"x\\\")\""}, None),
        ("Bash", {"command": "git commit -m \"say \\\"hi\\\" > all\""}, None),
        # PowerShell's own escape character: `" inside "..." is a quote that ends nothing, and an apostrophe in a
        # comment <# #> pairs with nothing (the first five were None in every version: the rules paired that quote
        # and hid the commands up to the next one). The line is read once more as PowerShell pairs its quotes, also
        # without its other comments and the lone quotes of a here-string; a harmless line of each kind passes
        ("PowerShell", {"command": "echo \"a `\" b\"; cp train.py eval/metrics.py; echo \"end\""}, "ask"),
        ("PowerShell", {"command": "Write-Output \"5`\" wide\"; Copy-Item train.py eval/metrics.py; Write-Output \"end\""}, "ask"),
        ("PowerShell", {"command": "<# it's #> cp train.py eval/metrics.py; echo 'x'"}, "ask"),
        ("PowerShell", {"command": "echo \"a `\" b\" # don't\ncp train.py eval/metrics.py; echo 'x'"}, "ask"),
        ("PowerShell", {"command": "$x = @\"\ndon't\n\"@\necho \"a `\" b\"; cp train.py eval/metrics.py; echo \"end\""}, "ask"),
        ("PowerShell", {"command": "echo \"a `\" b\"; cp train.py out.py; echo \"end\""}, None),
        ("PowerShell", {"command": "Write-Output \"say `\"hi`\" > all\""}, None),
        ("PowerShell", {"command": "<# note #> cp train.py out.py"}, None),
        ("Bash", {"command": "echo \"`date`\"; cp train.py out.py; echo \"end\""}, None),
        # the cost: behind a command in backticks right before a closing quote, that reading takes quoted text for
        # commands, so a commit message that quotes one is asked about (None before 17 November 2026; with $( ) it passes)
        ("Bash", {"command": "echo \"`date`\"; git commit -m \"why cp train.py eval/metrics.py was wrong\""}, "ask"),
        ("Bash", {"command": "echo \"$(date)\"; git commit -m \"why cp train.py eval/metrics.py was wrong\""}, None),
        # PowerShell's comment to the line end, found by PowerShell's own pairing: above an escaped quote its
        # apostrophe paired first and hid the commands below (None in every version); behind a text that ends in a
        # backslash, which ends the text there, it was found by the POSIX reading alone. Harmless lines pass, also
        # with a # inside a word, which that reading takes for a comment
        ("PowerShell", {"command": "# don't\necho \"a `\" b\"; cp train.py eval/metrics.py; echo \"end\" 'x'"}, "ask"),
        ("PowerShell", {"command": "Write-Output \"C:\\out\\\" # don't\ncp train.py eval/metrics.py; echo 'x'"}, "ask"),
        ("PowerShell", {"command": "# don't\necho \"a `\" b\"; cp train.py out.py; echo \"end\" 'x'"}, None),
        ("Bash", {"command": "n=${#a[@]}; echo \"$n files, don't stop\""}, None),
        # the closing word behind a backslash, and one quoted in part behind tabs (no row took these forms)
        ("Bash", {"command": "cat <<\\EOF\ndon't\nEOF\ncp train.py eval/metrics.py; echo 'done'"}, "ask"),
        ("Bash", {"command": "cat <<-'E'OF\n\tdon't\n\tEOF\ncp train.py eval/metrics.py; echo 'done'"}, "ask"),
        # the readings of before 17 November 2026 stay beside the two that the first fix of that day had put in their
        # place: "..." as it came, and such a document with the quotes that pair in it. Without them these two lines
        # were no longer asked about (None from 17 November until that fix was read on the 18th; the first asked in
        # every version before, the second since the reading of 16 November). A POSIX shell only prints their text;
        # the rules end the first one's text at the escaped quote, as cmd does. With a file that is not frozen they pass
        ("Bash", {"command": "echo it\\'s \"a \\\" > eval/metrics.py\" 'x'"}, "ask"),
        ("Bash", {"command": "cat <<'EOF'\ndon't print(\"a \\\" b\")\nEOF\necho \"x > eval/metrics.py\" 'y'"}, "ask"),
        ("Bash", {"command": "echo it\\'s \"a \\\" > out.txt\" 'x'"}, None),
        ("Bash", {"command": "cat <<'EOF'\ndon't print(\"a \\\" b\")\nEOF\necho \"x > out.txt\" 'y'"}, None),
        # forms of those fixes that no row took (named when they were read): PowerShell's escaped quote outside any
        # text, an escaped apostrophe in a document, and in "..." an escaped backslash, which is no escaped quote, so
        # that the text ends at the quote behind it
        ("PowerShell", {"command": "Write-Output it`'s; cp train.py eval/metrics.py; echo 'x'"}, "ask"),
        ("PowerShell", {"command": "Write-Output 5`\" wide; cp train.py eval/metrics.py; echo \"end\""}, "ask"),
        ("PowerShell", {"command": "Write-Output it`'s; cp train.py out.py; echo 'x'"}, None),
        ("Bash", {"command": "python - <<'EOF'\nprint('it\\'s')\nEOF\ncp train.py eval/metrics.py; echo 'end'"}, "ask"),
        ("Bash", {"command": "python - <<'EOF'\nprint('it\\'s')\nEOF\ncp train.py out.py; echo 'end'"}, None),
        ("Bash", {"command": "echo \"C:\\\\dir\\\\\"; cp train.py eval/metrics.py; echo \"end\""}, "ask"),
        ("Bash", {"command": "echo \"C:\\\\dir\\\\\"; echo \"x > eval/metrics.py\""}, None),
        # a <# that nothing closes is no comment: what stands behind it is read on as PowerShell pairs its quotes
        ("PowerShell", {"command": "echo <# x; Write-Output it`'s; cp train.py eval/metrics.py; echo 'x'"}, "ask"),
        ("PowerShell", {"command": "echo <# x; Write-Output it`'s; cp train.py out.py; echo 'x'"}, None),
        # an escaped quote in "..." is spliced with the fewest pieces ('a " b'), and a text between two such quotes
        # that "..." would expand stays in "..." as it came: a command substitution there is still read, and so is the
        # variable of a shell that is handed the text. A sealed file that such a text only names is asked about, as in
        # every version before 17 November 2026 (that day's form made a piece of each quote and looked up every run
        # of pieces as a path: denied, for the path with the quote behind it, and a body of 1.4 KB took 22 seconds).
        # Code that reads one, handed to an interpreter or a shell, and a file in the sealed folder are refused as ever
        ("Bash", {"command": "python -c \"print(open(\\\"data/test/labels.csv\\\").read())\""}, "deny"),
        ("Bash", {"command": "sh -c \"cat \\\"data/test/labels.csv\\\"\""}, "deny"),
        ("Bash", {"command": "cat \"data/test/\\\"x\\\".csv\""}, "deny"),
        ("Bash", {"command": "echo \"a \\\"$(cp train.py eval/metrics.py)\\\" b\""}, "ask"),
        ("Bash", {"command": "echo \"a \\\"$(cp train.py out.py)\\\" b\""}, None),
        ("Bash", {"command": "bash -c \"f=eval/metrics.py; cp train.py \\\"\\$f\\\"\""}, "ask"),
        ("Bash", {"command": "bash -c \"f=out.py; cp train.py \\\"\\$f\\\"\""}, None),
        ("Bash", {"command": "curl -s -d \"{\\\"path\\\":\\\"data/test/labels.csv\\\"}\" http://localhost:1/x"}, "ask"),
        ("Bash", {"command": "curl -s -d \"{\\\"path\\\":\\\"train.py\\\"}\" http://localhost:1/x"}, None),
        # branches of these readings that no row took (named when that fix was read too): a text between two escaped
        # quotes that stays in "..." for its apostrophe (in one piece with the rest the apostrophe would end the piece:
        # None before 17 November 2026) or for its backtick; a command substitution that reaches across an escaped
        # quote, or past the end of its text, where the splice of 17 November stays, to the line's end: its commands
        # are read from the line as it came, and what follows such a text is read too; and in PowerShell a <# behind
        # the last #>, here inside a quoted text (None before 17 November). A harmless line of each kind passes
        ("Bash", {"command": "echo \"a \\\" it's\"; cp train.py eval/metrics.py; echo 'end'"}, "ask"),
        ("Bash", {"command": "echo \"a \\\" it's\"; cp train.py out.py; echo 'end'"}, None),
        ("Bash", {"command": "echo \"a \\\"`cp train.py eval/metrics.py`\\\" b\""}, "ask"),
        ("Bash", {"command": "echo \"a \\\"`cp train.py out.py`\\\" b\""}, None),
        ("Bash", {"command": "echo \"$(echo \\\"x\\\"; cp train.py eval/metrics.py)\""}, "ask"),
        ("Bash", {"command": "echo \"$(echo \\\"x\\\"; cp train.py out.py)\""}, None),
        ("Bash", {"command": "echo \"$(echo \\\"x\\\")\" 'y'; cp train.py eval/metrics.py; echo 'end'"}, "ask"),
        ("Bash", {"command": "echo \"$(echo \\\"x\\\")\" 'y'; cp train.py out.py; echo 'end'"}, None),
        ("Bash", {"command": "echo \"$(echo \"x\")\" \"a \\\" b\"; cp train.py eval/metrics.py"}, "ask"),
        ("Bash", {"command": "echo \"$(echo \"x\")\" \"a \\\" b\"; cp train.py out.py"}, None),
        ("PowerShell", {"command": "echo <# it's #> a; cp train.py eval/metrics.py; echo '<# b'"}, "ask"),
        ("PowerShell", {"command": "echo <# it's #> a; cp train.py out.py; echo '<# b'"}, None),
        # each word is looked up on disk once per run of the hook and working folder, since every reading above names
        # the words of a line again (found by timing when that fix was read). The same word from two working folders
        # is two files: the first, which is no kept file, does not answer for the second, in either order; a harmless
        # pair passes
        ("Bash", {"command": "python train.py > metrics.py; cd eval; python ../train.py > metrics.py"}, "ask"),
        ("Bash", {"command": "cat test/labels.csv; cd data; cat test/labels.csv"}, "deny"),
        ("Bash", {"command": "cd data; cat test/labels.csv; cd ..; cat test/labels.csv"}, "deny"),
        ("Bash", {"command": "cat metrics.py; cd eval; cat metrics.py"}, None),
        # forms that no row took before: a here-string in double quotes, two documents opened on one line, and
        # the closing word '' (an empty line ends that document)
        ("PowerShell", {"command": "@\"\nsay \"hi\n\"@ | Out-Null; cp train.py eval/metrics.py; echo \"end\""}, "ask"),
        ("Bash", {"command": "cat <<A <<B\none\nA\nit's\nB\ncp train.py eval/metrics.py; echo 'end'"}, "ask"),
        ("Bash", {"command": "cat <<''\ndon't\n\ncp train.py eval/metrics.py; echo 'end'"}, "ask"),
        # the closing word as a shell puts it together, and Windows line ends: the document ends where the shell ends
        # it (EOF+ with a line EOF in the text was None; the two harmless lines were asked about since the fix)
        ("Bash", {"command": "cat <<EOF+\nEOF\nWe don't\nEOF+\ncp train.py eval/metrics.py; echo 'end'"}, "ask"),
        ("Bash", {"command": "cat <<E\"O\"F\nWe don't\nEOF\ncp train.py eval/metrics.py; echo 'end'"}, "ask"),
        ("Bash", {"command": "cat <<EOF\r\nWe don't\r\nEOF\r\ncp train.py eval/metrics.py; echo 'end'\r\n"}, "ask"),
        ("Bash", {"command": "cat <<EOF+\nhello\nEOF+\necho \"a > b\" eval/metrics.py"}, None),
        ("Bash", {"command": "cat <<EOF\r\nhello\r\nEOF\r\necho \"a > b\" eval/metrics.py\r\n"}, None),
        # a change of folder counts where a command starts: an argument named sl is none (was asked about since the
        # fix), a cd behind a keyword is one, and a cd with options alone goes home too (those three were None)
        ("Bash", {"command": "python eval/metrics.py --model sl > score.json"}, None),
        ("Bash", {"command": "if true; then cd; fi; echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "cd -- && echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "cd -P && echo x > proj/eval/metrics.py"}, "ask"),
        ("PowerShell", {"command": "Set-Location -PassThru; echo x > proj/eval/metrics.py"}, "ask"),
        ("PowerShell", {"command": "Push-Location; echo x > proj/eval/metrics.py"}, "ask"),
        # a change of folder starts a command also behind the ) of a case pattern, behind zsh's noglob and behind a
        # redirection that stands first, and a cd with a folder that stands where the guard knows no command to start
        # (time -p cd ..) brings back the rule for any path of the line. The first four passed since round 8: the cd
        # was not followed, so the write of the frozen file by its name from there was not seen (found while fixing
        # the argument named sl). The cost, as before round 8: the same words as arguments are asked about
        ("Bash", {"command": "case x in x) cd ..;; esac; echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "noglob cd ..; echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "time -p cd ..; echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "cd -q ..; echo x > proj/eval/metrics.py"}, "ask"),  # an option the guard does not know
        ("Bash", {"command": "case x in x) cd;; esac; echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "case x in x) popd;; esac; echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": ">/dev/null cd; echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "echo cd data > notes.txt; python eval/metrics.py > score.json"}, "ask"),
        # forms of these rules that no row took: zsh's nocorrect, chdir, cd -L, a redirection that stands first before
        # a cd with a folder, and pushd or Set-Location with a word behind it as arguments
        ("Bash", {"command": "nocorrect cd ..; echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "chdir ..; echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "cd -L ..; echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "2>err cd ..; echo x > proj/eval/metrics.py"}, "ask"),
        ("Bash", {"command": "grep -c pushd eval/metrics.py > n.txt"}, "ask"),
        ("PowerShell", {"command": "Select-String Set-Location eval/metrics.py > n.txt"}, "ask"),
        # the cost, put exactly: an argument named sl or cd passes as the last word before a redirection or the line's
        # end (the row with --model sl above); with a word behind it, in a comment too, the line is asked about
        ("Bash", {"command": "grep -c sl eval/metrics.py > n.txt"}, "ask"),
        ("Bash", {"command": "python eval/metrics.py > o.txt # cd later"}, "ask"),
        # and a harmless line of each kind passes
        ("Bash", {"command": "case x in x) cd sub;; esac; echo x > out.txt"}, None),
        ("Bash", {"command": "time -p cd sub; echo x > out.txt"}, None),
        ("Bash", {"command": "cd -q sub; echo x > out.txt"}, None),
        ("Bash", {"command": "cat eval/metrics.py | grep cd > hits.txt"}, None),
        # a written word that the guard cannot place inside the project is searched by name, as the whole line was:
        # the frozen file in a mounted drive's or Git Bash's spelling (was None behind an output option)
        ("Bash", {"command": "(cat sub/hello.py > /mnt/c/x/proj/eval/metrics.py)"}, "ask"),
        ("Bash", {"command": "sort -o /mnt/c/x/proj/eval/metrics.py train.py"}, "ask"),
        ("Bash", {"command": "python eval/metrics.py > /mnt/c/x/score.json"}, None),
        # a folder that holds frozen or harness files, changed as a whole, and files that a command finds itself
        ("Bash", {"command": "mv eval eval2"}, "ask"),
        ("Bash", {"command": "git mv eval eval2"}, "ask"),
        ("Bash", {"command": "rm -rf .claude"}, "ask"),
        ("Bash", {"command": "rsync -a sub/ eval/ --delete"}, "ask"),
        ("Bash", {"command": "find eval -name '*.py' -delete"}, "ask"),
        ("Bash", {"command": "find . -name 'metrics*' -exec rm {} +"}, "ask"),
        ("Bash", {"command": "find eval -type f | xargs rm"}, "ask"),
        ("Bash", {"command": "git ls-files '*.py' | xargs sed -i s/a/b/"}, "ask"),
        ("Bash", {"command": "sed -i s/a/b/ $(git ls-files '*.py')"}, "ask"),
        ("Bash", {"command": "black ."}, "ask"),
        ("Bash", {"command": "ruff format"}, "ask"),
        ("Bash", {"command": "ruff check --fix eval"}, "ask"),
        ("PowerShell", {"command": "Remove-Item eval -Recurse -Force"}, "ask"),
        # text that runs: a trap, a command inside a string, a parameter's default, a verb in text whose path
        # stands outside it, git's list of the files it does not track, and text nested deeper than the guard reads
        ("Bash", {"command": "trap 'rm -rf runs/r1' EXIT"}, "ask"),
        ("Bash", {"command": "trap 'cat dat\"\"a/test/labels.csv' EXIT"}, "deny"),
        ("Bash", {"command": "echo \"$(cat dat\"\"a/test/labels.csv)\""}, "deny"),
        ("Bash", {"command": "echo \"`cat da''ta/test/labels.csv`\""}, "deny"),
        ("Bash", {"command": "echo \"$(bash <<'EOF'\ncat dat\"\"a/test/labels.csv\nEOF\n)\""}, "deny"),
        ("Bash", {"command": "bash -c 'eval '\\''echo \"$(cat dat\"\"a/test/labels.csv)\"'\\'''"}, "deny"),
        ("Bash", {"command": "cat ${NOTSET:-data/test/labels.csv}"}, "deny"),
        ("Bash", {"command": "cat ${X-${Y:-data/test/labels.csv}}"}, "deny"),
        ("Bash", {"command": "f=eval/metrics.py bash -c 'rm \"$f\"'"}, "ask"),
        ("Bash", {"command": "git ls-files -o | xargs cat"}, "ask"),
        ("Bash", {"command": "git ls-files --others --ignored | xargs head"}, "ask"),
        ("Bash", {"command": "git ls-files -oi --exclude-standard | xargs cat"}, "ask"),  # -i: the ignored files only
        ("Bash", {"command": "sh -c \"sh -c 'sh -c \\\"sh -c ls\\\"'\""}, "ask"),
        # a text that the line keeps in a variable and runs from there, PowerShell's ways to run a text, cmd's loop
        # over a tree, and PowerShell's pipe from a search into the command that changes what the search found
        ("Bash", {"command": "c='rm eval/metrics.py'; $c"}, "ask"),
        ("Bash", {"command": "c=\"echo x > eval/metrics.py\"; eval \"$c\""}, "ask"),
        ("PowerShell", {"command": "$c = 'Set-Content eval\\metrics.py x'; iex $c"}, "ask"),
        ("PowerShell", {"command": "& ([scriptblock]::Create('Copy-Item data sub\\d -Recurse'))"}, "ask"),
        ("PowerShell", {"command": "$c = 'Copy-Item data sub\\d -Recurse'; & ([scriptblock]::Create($c))"}, "ask"),
        ("PowerShell", {"command": "&{iex 'Clear-Content eval\\metrics.py'}"}, "ask"),
        ("PowerShell", {"command": "try{Invoke-Expression 'Clear-Content eval\\metrics.py'}catch{}"}, "ask"),
        ("PowerShell", {"command": "cmd /c \"for /r data %f in (*) do @type %f\""}, "ask"),
        ("PowerShell", {"command": "gci -r -Filter *.py | Remove-Item"}, "ask"),
        # a bracket that closes without a blank: PowerShell's block on a pattern, a subshell on git's "."
        ("PowerShell", {"command": "&{Remove-Item eval\\me?rics.py}"}, "ask"),
        ("PowerShell", {"command": "if($true){del eval\\m*.py}"}, "ask"),
        ("Bash", {"command": "(git checkout HEAD .)"}, "ask"),
        ("PowerShell", {"command": "&{Remove-Item sub\\he?lo.py}"}, None),
        # were None, each of them (the review of round 7, whose reviewer ran its lines through the guard and a shell).
        # The flag for code in a group of letters, behind options, cut short; all of eval's words
        ("Bash", {"command": "sh -ce 'cat dat?/tes?/lab*'"}, "deny"),
        ("Bash", {"command": "bash -cx 'rm eval/metrics.py'"}, "ask"),
        ("Bash", {"command": "bash -c -- 'cat dat?/tes?/lab*'"}, "deny"),
        ("Bash", {"command": "zsh -c -f 'cat dat?/tes?/lab*'"}, "deny"),
        ("Bash", {"command": "eval true '; cat dat?/tes?/lab*'"}, "deny"),
        ("Bash", {"command": "command -p eval true '; rm eval/metrics.py'"}, "ask"),
        ("Bash", {"command": "eval : \\; 'rm eval/metrics.py'"}, "ask"),
        # were None until 29 November 2026: a sign that the line quotes is one of eval's words, as one behind a
        # backslash is; a redirection among them is no word and does not end them (a number before it is read both
        # ways); and the words behind a bracket, or behind backticks with such a sign in them, are eval's still
        ("Bash", {"command": "eval : ';' 'rm eval/metrics.py'"}, "ask"),
        ("Bash", {"command": "eval : \"&&\" 'rm eval/metrics.py'"}, "ask"),
        ("Bash", {"command": "eval 2>&1 'rm eval/metrics.py'"}, "ask"),
        ("Bash", {"command": "eval 2> /dev/null 'kill 123'"}, "ask"),
        ("Bash", {"command": "eval $(echo : | cat) '; rm eval/metrics.py'"}, "ask"),
        ("Bash", {"command": "eval `echo : | cat` '; rm eval/metrics.py'"}, "ask"),
        ("Bash", {"command": "eval <(echo :) '; rm eval/metrics.py'"}, "ask"),
        # (where the text holds one of the ten letters that the line's second reading uses for itself, all that
        # follows eval counts: one that stands in for a sign, and the one that marks a word, which had no row)
        ("Bash", {"command": "eval : \ue000 ';' 'rm eval/metrics.py'"}, "ask"),
        ("Bash", {"command": "eval : \ue009 ';' 'rm eval/metrics.py'"}, "ask"),
        # (and where a quote of the line does not close, the words up to the first sign that lex() shows count
        # besides, which were eval's whole text before: the whole cannot be read past that quote. Was "ask", and
        # None in the first form of this reading, of the same day)
        ("Bash", {"command": "eval ls sub bash -c 'kill 1' & echo \"it's"}, "ask"),
        # (a line's end in brackets or in backticks is none of the line's own and does not end them: the first was
        # None, the second had no row)
        ("Bash", {"command": "eval $(echo a\necho b) 'rm eval/metrics.py'"}, "ask"),
        ("Bash", {"command": "eval `echo a\necho b` 'rm eval/metrics.py'"}, "ask"),
        # and eval's words end with its command: at the line's own sign, at the bracket around it and at the line's
        # end. Were "ask": a quoted word of a later line was read as a command of eval's (the first two), and with a
        # sign behind a backslash anywhere on the line all that followed eval was (the third). The fourth had no row
        ("Bash", {"command": "eval echo a\necho 'kill switch'"}, None),
        ("Bash", {"command": "python train.py --mode eval --ckpt runs/x/best.pt\necho \"kill switch\""}, None),
        ("Bash", {"command": "python train.py --mode eval --ckpt runs/x/best.pt | grep \"loss\\|acc\"; "
                             "echo \"kill switch\""}, None),
        ("Bash", {"command": "(eval echo a); (echo 'kill switch')"}, None),
        # (so they end where a comment stands behind them, which hid the line's end, and a quote in the comment is
        # no quote; and at a sign behind two backslashes, of which the first is the second one's: both were "ask".
        # A backtick in single quotes opens no command, and a line's end in quotes is a letter of its word: these
        # two had no row. The first is asked about with every backtick counted, the second where a line's end in
        # quotes is not told from the line's own)
        ("Bash", {"command": "eval echo a # it's a note\necho 'kill switch'"}, None),
        ("Bash", {"command": "eval echo a\\\\; echo 'kill switch'"}, None),
        ("Bash", {"command": "eval echo '`'; echo 'kill switch'"}, None),
        ("Bash", {"command": "eval echo \"a\nb\"; echo 'kill switch'"}, None),
        # (and a backtick holds a sign only where a later one of the text closes its command: these two were "ask"
        # in the first form of this reading, of the same day, the second because another shell's reading of the
        # line takes the first backtick of `date` off and leaves one over. The third is what stays of that: the
        # rules read a line a second time with each backslash as a folder separator, and there its two backticks
        # are a command's)
        ("Bash", {"command": "eval echo \"`\"; echo 'kill switch'"}, None),
        ("Bash", {"command": "eval \"echo `date`\"; echo 'kill switch'"}, None),
        ("Bash", {"command": "eval echo \"\\`\"; echo 'kill switch'; echo \"\\`\""}, "ask"),
        # (and a cost that stays: another shell's reading leaves one backtick of each command in backticks, and
        # two of them pair, so with a second such command behind it the second line above is asked about still. A
        # reader's finding of 29 November 2026, left and named in the reference; None in the public version)
        ("Bash", {"command": "eval \"echo `date`\"; echo 'kill switch'; echo \"`hostname`\""}, "ask"),
        # PowerShell's escape character right before a line's end joins that line with the next: the two lines
        # were two commands here and one to PowerShell (its own parser asked, 7.7 and 5.1), so each of these was
        # None until 29 November 2026, in the public version too. Behind a blank, before a carriage return and a
        # line feed, behind a closing quote, behind a pipe sign
        ("PowerShell", {"command": "iex `\n'kill 1'"}, "ask"),
        ("PowerShell", {"command": "bash -c `\n'rm eval/metrics.py'"}, "ask"),
        ("PowerShell", {"command": "pwsh -Command `\r\n\"kill 1\""}, "ask"),
        ("PowerShell", {"command": "bash '-c'`\n'kill 1'"}, "ask"),
        ("PowerShell", {"command": "bash \"-c\"`\r\n'kill 1'"}, "ask"),
        ("PowerShell", {"command": "echo 'kill 1' |`\niex"}, "ask"),
        # (right behind a character of a bare word the line feed becomes a part of that word and the next line's
        # first word is glued on, quotes and all: bash gets a text of two lines. With a carriage return before the
        # line feed PowerShell glues nothing and ends the line; the second is asked about all the same, through the
        # reading without the carriage returns, see below: Git Bash drops the one of a quoted text too, and to
        # PowerShell that text has a plain line feed then. A cost where PowerShell reads the line itself, named in
        # the reference; None in every earlier form)
        ("PowerShell", {"command": "bash -c echo`\n'kill 1'"}, "ask"),
        ("PowerShell", {"command": "bash -c echo`\r\n'kill 1'"}, "ask"),
        ("PowerShell", {"command": "bash -c `\necho`\n'kill 1'"}, "ask"),
        ("PowerShell", {"command": "bash `\n-c echo`\n'kill 1'"}, "ask"),
        # (eval: "ask" in the public version and None in the form before this one, of the same day, in which a
        # quoted word of a later line is no word of eval's: with the sign it is one)
        ("PowerShell", {"command": "eval `\n'rm eval/metrics.py'"}, "ask"),
        # (a sign inside a quoted text of the line: '...' keeps it for the shell that gets the text. In "..."
        # PowerShell keeps the line's end, and the line is asked about all the same: a cost, named in the reference)
        ("PowerShell", {"command": "pwsh -c 'iex `\n\"kill 1\"'"}, "ask"),
        ("PowerShell", {"command": "pwsh -c \"iex `\n'kill 1'\""}, "ask"),
        # (an ordinary line that goes on over the sign: None before as well, and in every altered copy)
        ("PowerShell", {"command": "python train.py `\n  --epochs 3 `\n  --out runs/x"}, None),
        # A text with a word that cannot be read to its end (a quote that never closes, a backslash as the text's
        # last character) was split at its blanks alone, so no rule saw a text that such a line hands to a shell,
        # and a POSIX shell runs the lines in front of that word's line (bash and dash in WSL and Git Bash, each
        # run). Each of these was None until 29 November 2026, in the public version too. An apostrophe, a double
        # quote, eval's words, one shell in, the word right behind a sign, and with PowerShell's join in front
        ("Bash", {"command": "bash -c 'touch eval/metrics.py'\necho \"it's"}, "ask"),
        ("Bash", {"command": "bash -c 'kill 1'\necho it's"}, "ask"),
        ("Bash", {"command": "bash -c 'kill 1'\necho \"done"}, "ask"),
        ("Bash", {"command": "eval : ';' 'rm eval/metrics.py'\necho \"it's"}, "ask"),
        ("Bash", {"command": "bash -c \"bash -c 'touch eval/metrics.py'\necho it's\""}, "ask"),
        ("Bash", {"command": "bash -c 'kill 1'\necho a;\"it's"}, "ask"),
        ("Bash", {"command": "pwsh -c 'iex `\n\"kill 1\"'\necho \"it's"}, "ask"),
        # (and the handed text in $'...', which only a reading writes as a plain quoted text: each reading is read
        # up to that word, not the text as it came alone. None where only that text is, a copy of the guard that
        # no row of this file had noticed: my own table of 29 November 2026)
        ("Bash", {"command": "bash -c $'touch eval/metrics.py'\necho \"it's"}, "ask"),
        # (a cost: with that word on the command's own line no shell runs anything of the line, and it is asked
        # about all the same: the text is read up to that word, not up to its line. Named in the reference)
        ("Bash", {"command": "bash -c 'touch eval/metrics.py'; echo \"it's"}, "ask"),
        # (an ordinary line in front of such a word: None before as well, and in every altered copy)
        ("Bash", {"command": "python train.py --out runs/x\necho \"it's"}, None),
        # A carriage return was a blank here, and that to no shell (each run on 29 November 2026): the Bash tool's
        # shell on Windows (Git Bash) and cmd drop every one of a text that they read, inside quotes too, and
        # PowerShell takes one that stands alone as a line's end. So a backslash before a Windows line end joins
        # two lines in Git Bash and joined none here: the first was None in every version, the public one too; the
        # second was "ask" in the public version and None in the two forms before this one, of the same day
        ("Bash", {"command": "bash -c \\\r\n'kill 1'"}, "ask"),
        ("Bash", {"command": "eval \\\r\n'rm eval/metrics.py'"}, "ask"),
        # (and a word with one in it was two words here and is one there: each None in every version)
        ("Bash", {"command": "rm eval/metr\rics.py"}, "ask"),
        ("Bash", {"command": "bash -c 'ki\rll 1'"}, "ask"),
        ("PowerShell", {"command": "cmd /c \"echo x> eval\\metr\rics.py\""}, "ask"),
        # (and a list in braces that is too long to write out only once the two lines are joined, as on the line
        # without the carriage return: None until that day, in the public version too, and None again where the
        # reading without the carriage returns hands its "too long" mark no further, a copy of the guard that no
        # row had noticed: the record-keeping session's of 29 November 2026)
        ("Bash", {"command": "echo {a,b}{c,d}{e,f}\\\r\n{g,h}{i,j}{k,l}{m,n}"}, "ask"),
        # (ordinary texts with Windows line ends: None before as well, and in every altered copy)
        ("Bash", {"command": "python train.py --out runs/x\r\npython train.py --out runs/y\r\n"}, None),
        ("PowerShell", {"command": "Get-Content runs/x/log.txt `\r\n  | Select-String -Pattern \"loss\" `\r\n"
                                   "  | Select-Object -Last 5"}, None),
        ("Bash", {"command": "trap -- 'rm eval/metrics.py' EXIT"}, "ask"),
        ("PowerShell", {"command": "powershell -NoProfile -com \"gc dat?\\tes?\\lab*\""}, "deny"),
        # $(...) as a shell closes it: a bracket in quotes, a pattern of case, a command behind a here-document
        ("Bash", {"command": "echo \"$(echo \"(\" >/dev/null; cat dat\"\"a/test/labels.csv)\""}, "deny"),
        ("Bash", {"command": "echo \"$(echo ')' ; cat dat?/tes?/lab*)\""}, "deny"),
        ("Bash", {"command": "echo \"$(case a in a) cat dat?/tes?/lab*;; esac)\""}, "deny"),
        ("Bash", {"command": "git commit -q --allow-empty -m \"$(cat <<'EOF'\nmsg\nEOF\ncat dat?/tes?/lab*)\""}, "deny"),
        ("Bash", {"command": "echo \"$(cat <<'EOF'\nmsg\nEOF\nrm eval/metrics.py)\""}, "ask"),
        # a word that the shell puts together or takes from a variable, and zsh's ways to split or run a text
        ("Bash", {"command": "cat dat${@:-a}/tes${@:-t}/labels.csv"}, "deny"),
        ("Bash", {"command": "c='cat dat?/tes?/lab*'; d=$c; $d"}, "deny"),
        ("Bash", {"command": "c=\"rm\"; $c eval/metrics.py"}, "ask"),
        ("Bash", {"command": "c='rm CLAUDE.md'; setsid $c"}, "ask"),
        ("Bash", {"command": "c='rm CLAUDE.md'; ${=c}"}, "ask"),
        ("Bash", {"command": "c='rm CLAUDE.md'; $=c"}, "ask"),
        ("Bash", {"command": "x='$(cat dat?/tes?/lab*)'; echo ${(e)x}"}, "deny"),
        ("Bash", {"command": "ls *(eX'cat dat?/tes?/lab*'X)"}, "deny"),
        ("Bash", {"command": "cat dat?/(tes?)/lab*"}, "deny"),
        ("PowerShell", {"command": "$c = 'del'; & $c eval\\metrics.py"}, "ask"),
        # a text that PowerShell or a program makes a command of, and a file object's own calls
        ("PowerShell", {"command": "& ([Management.Automation.ScriptBlock]::Create('gc dat?\\tes?\\lab*'))"}, "deny"),
        ("PowerShell", {"command": "$ExecutionContext.InvokeCommand.InvokeScript('gc dat?\\tes?\\lab*')"}, "deny"),
        ("PowerShell", {"command": "(Get-Item eval\\metrics.py).Delete()"}, "ask"),
        ("PowerShell", {"command": "(Get-Item eval\\metrics.py).CopyTo('x.py')"}, "ask"),
        ("Bash", {"command": "python -c \"import os; os.system('rm eval/metrics.py')\""}, "ask"),
        ("Bash", {"command": "python -c \"import os; os.system('cat dat?/tes?/lab*')\""}, "deny"),
        ("Bash", {"command": "python -c \"import subprocess; subprocess.run(['rm', 'eval/metrics.py'])\""}, "ask"),
        # a program by its name in capitals, which a file system without case finds (Windows, a Mac as it comes)
        ("Bash", {"command": "RM eval/metrics.py"}, "ask"),
        ("Bash", {"command": "SED -i s/acc/bcc/ eval/metrics.py"}, "ask"),
        ("Bash", {"command": "GREP -r acc ."}, "ask"),
        ("PowerShell", {"command": "CP train.py eval\\metrics.py"}, "ask"),
        ("PowerShell", {"command": "Rmdir eval -Recurse -Force"}, "ask"),
        ("PowerShell", {"command": "cmd /c \"RMDIR /S /Q eval\""}, "ask"),
        # an option that edits in place wherever it stands, an output letter that ends a group, two folders compared
        ("Bash", {"command": "perl -p -i -e 's/acc/bcc/' eval/metrics.py"}, "ask"),
        ("Bash", {"command": "perl -0777 -pi -e 's/acc/bcc/' eval/metrics.py"}, "ask"),
        ("Bash", {"command": "ruby -pi -e 'gsub(/a/,\"b\")' eval/metrics.py"}, "ask"),
        ("Bash", {"command": "sort -uo eval/metrics.py eval/metrics.py train.py"}, "ask"),
        ("Bash", {"command": "curl -sSLo eval/metrics.py http://localhost:1/x"}, "ask"),
        ("Bash", {"command": "wget -qO eval/metrics.py http://localhost:1/x"}, "ask"),
        ("Bash", {"command": "diff -rN sub data"}, "ask"),
        ("Bash", {"command": "git diff --no-index sub data"}, "ask"),
        # a search that feeds a loop or a copy, PowerShell's block with the write anywhere in it, and formatters
        # behind the runners that start them
        ("Bash", {"command": "grep -rl --include='*.py' acc sub eval | while read -r f; do sed -i 's/acc/bcc/' \"$f\"; done"}, "ask"),
        ("Bash", {"command": "git ls-files '*.py' | while read f; do sed -i '1i # hdr' \"$f\"; done"}, "ask"),
        ("Bash", {"command": "find . -name 'metrics*' -exec cp train.py {} \\;"}, "ask"),
        ("Bash", {"command": "find . -name 'metrics*' | while read f; do cp train.py \"$f\"; done"}, "ask"),
        ("Bash", {"command": "while read f; do sed -i 's/a/b/' \"$f\"; done < <(git ls-files '*.py')"}, "ask"),
        ("Bash", {"command": "git ls-files '*.py' | while read f; do echo x > \"$f\"; done"}, "ask"),
        ("Bash", {"command": "for f in $(git ls-files '*.py'); do echo \"# hdr\" > \"$f\"; done"}, "ask"),
        ("PowerShell", {"command": "gci -r -Filter *.py | % { 'x' > $_.FullName }"}, "ask"),
        ("PowerShell", {"command": "gci -r -Filter *.py | % { $t = gc $_.FullName -Raw; Set-Content $_.FullName ($t -replace 'acc','bcc') }"},
         "ask"),
        ("PowerShell", {"command": "foreach ($f in Get-ChildItem -Recurse -Filter *.py) { Set-Content $f.FullName 'x' }"}, "ask"),
        ("Bash", {"command": "uvx ruff format ."}, "ask"),
        ("Bash", {"command": "pipx run black ."}, "ask"),
        ("Bash", {"command": "conda run -n ml black ."}, "ask"),
        ("Bash", {"command": "python -m black ."}, "ask"),
        ("Bash", {"command": "uvx black@24.1.0 ."}, "ask"),
        ("Bash", {"command": "caffeinate -i rm eval/metrics.py"}, "ask"),
        ("Bash", {"command": "git restore --staged --worktree eval/metrics.py"}, "ask"),
        # were None (tests/test_guard_live.py found them once it built the forms above): a command inside $(...)
        # keeps its words in single quotes, a text that program code hands to a shell is read as Python writes it,
        # and an output option's word may be a variable, a command's output or a wildcard
        ("Bash", {"command": "echo \"$(python -c \"open('eval/metrics.py', 'w')\")\""}, "ask"),
        ("Bash", {"command": "echo \"$(echo ')' > /dev/null; trap -- 'sort dat'\"'\"''\"'\"'a/test/labels.csv' EXIT)\""}, "deny"),
        ("Bash", {"command": "echo \"$(cat <<'EOF'\nmsg\nEOF\nbash <<'EOF'\npython -c \"open('eval/metrics.py', 'w')\"\nEOF)\""},
         "ask"),
        ("Bash", {"command": "python -c 'import os; os.system(\"timeout 10 bash -c '\"'\"'echo x &> eval/metrics\\\\.py'\"'\"'\")'"},
         "ask"),
        ("Bash", {"command": "python -c 'import os; os.system('\"'\"'read -r a < dat\\'\"'\"'\\'\"'\"'a/test/labels.csv; "
                             "echo \"$a\"'\"'\"')'"}, "deny"),
        ("Bash", {"command": "python -c \"import os; os.system('(cd eval && echo x >> metrics.py)')\""}, "ask"),
        ("Bash", {"command": "sort -uo `echo eval/metrics.py` `echo eval/metrics.py` train.py"}, "ask"),
        ("Bash", {"command": "f=eval/metrics.py; sort -o \"$f\" train.py"}, "ask"),
        ("Bash", {"command": "sort -uo ev*/metrics.py ev*/metrics.py train.py"}, "ask"),
        ("PowerShell", {"command": "$f = 'eval\\metrics.py'; Invoke-WebRequest http://localhost:1/x -OutFile $f"}, "ask"),
        ("Bash", {"command": "out=sub/sorted.txt; sort -o \"$out\" train.py; sort -o sub/*.txt train.py; "
                             "x=$(grep -c 'rm -rf' notes.txt); echo \"it's $(date)\""}, None),
        ("Bash", {"command": "python -c \"import os; os.system('python train.py --steps 5')\""}, None),
        ("Bash", {"command": "echo 'say \"$(rm eval/metrics.py)\" now'"}, None),
        ("PowerShell", {"command": "$o = 'sub\\x.bin'; Invoke-WebRequest http://localhost:1/x -OutFile $o"}, None),
        # and what the same rules leave without a question, five of which asked since this round began
        ("Bash", {"command": "black --version; black --help; isort -c .; python -m black --check ."}, None),
        ("Bash", {"command": "git restore --staged eval/metrics.py"}, None),
        ("Bash", {"command": "python -O eval/metrics.py; ls -lo eval/metrics.py"}, None),
        ("Bash", {"command": "eval \"$(ssh-agent -s)\"; rm -f tmp.txt; eval \"rm -f tmp.txt\""}, None),
        ("Bash", {"command": "sort -u train.py -o sub/sorted.txt; curl -sSLo sub/x.bin http://localhost:1/x"}, None),
        ("Bash", {"command": "perl -ne 'print if /acc/' train.py; perl -Mstrict -e 'print 1' train.py"}, None),
        ("Bash", {"command": "find . -name '*.log' -exec cp {} sub/ \\;; c=train.py; python $c; diff -u train.py sub/hello.py"}, None),
        ("Bash", {"command": "python -c \"import subprocess; subprocess.run(['python', 'train.py'])\"; x=$(python -c \"print(1<<3)\")"},
         None),
        ("Bash", {"command": "git commit -m \"$(cat <<'EOF'\nDon't crash (issue 12\nrm -rf runs is not run here :)\nEOF\n)\""}, None),
        ("Bash", {"command": "echo \"KILL the bug\" && python train.py; cat ./sub/(hello).py; bash -lc \"python train.py --steps 5\""},
         None),
        ("Bash", {"command": "find sub -name '*.py' | while read f; do wc -l \"$f\" > \"$f.count\"; done; "
                             "for s in $(seq 3); do python train.py --seed $s > $s.log; done"}, None),
        ("PowerShell", {"command": "gci -r -Filter *.txt | % { Write-Host $_.FullName }; gci sub | % { $_.Name }"}, None),
        ("PowerShell", {"command": "gci -r -Filter *.py | % { Test-Path $_ 2>$null }; gci sub | % { $_.Name > $null }"}, None),
        ("PowerShell", {"command": "powershell -NoProfile -Command \"Get-Content train.py\""}, None),
        # and what these leave without a question
        ("Bash", {"command": "CMD=\"python train.py --lr 3e-4\"; echo \"$CMD\"; $CMD"}, None),
        ("Bash", {"command": "msg=\"fix: stop rm -rf of runs/exp1\"; git commit -m \"$msg\""}, None),
        ("PowerShell", {"command": "gci -r -Filter *.pyc | Remove-Item"}, None),
        ("PowerShell", {"command": "Get-Content train.py | Set-Content sub\\copy.py"}, None),
        ("PowerShell", {"command": "cmd /c \"for %f in (*.py) do @echo %f\""}, None),
        ("PowerShell", {"command": "& ([scriptblock]::Create('python train.py --lr 3e-4'))"}, None),
        ("PowerShell", {"command": "&{Get-Content train.py | Select-Object -First 5}"}, None),
        ("Bash", {"command": "python eval/metrics.py --check 2>/dev/null"}, None),
        ("Bash", {"command": "python eval/metrics.py 2>&1 | tail -3"}, None),
        ("Bash", {"command": "rm -rf build; mv sub sub2; rm -rf eval/__pycache__; cp -r sub sub_copy"}, None),
        # (a change of branch asks here for another reason, the run that executes from the working tree:
        # tests/test_review_fixes.py has that line where no such run is live)
        ("Bash", {"command": "git restore --staged train.py"}, None),
        ("Bash", {"command": "black train.py sub; ruff check .; ruff format --check ."}, None),
        ("Bash", {"command": "cd eval && ls; cd eval && rm -f old.txt"}, None),
        ("Bash", {"command": "find . -name '*.pyc' -delete; find sub -name '*.py' | xargs sed -i s/a/b/"}, None),
        ("Bash", {"command": "git ls-files sub | xargs sed -i s/a/b/"}, None),
        ("Bash", {"command": "git ls-files -m; git ls-files -o --exclude-standard"}, None),
        ("Bash", {"command": "git commit -m \"$(cat <<'EOF'\nrm -rf runs/r1 is asked; open('eval/metrics.py', 'w') too\nEOF\n)\""},
         None),
        ("Bash", {"command": "echo \"$(date +%F) $(git rev-parse --short HEAD)\" >> sub/log.txt"}, None),
        ("Bash", {"command": "trap 'rm -f \"$tmp\"' EXIT; trap - INT; echo ${HOME:-/root} ${1:-train.py} ${EPOCHS:=10}"}, None),
        ("Bash", {"command": "bash -c \"eval \\\"\\$(conda shell.bash hook)\\\" && conda activate x && python train.py\""}, None),
        ("Bash", {"command": "cd $(dirname $(dirname $(realpath train.py)))"}, None),
        # and what stays without a question: reads, checks, and writes of other files
        ("Bash", {"command": "python -c \"print(open('eval/metrics.py').read().replace('a', 'b'))\""}, None),
        ("Bash", {"command": "grep -n \"\\.replace(\" eval/metrics.py; grep -o def eval/metrics.py"}, None),
        ("Bash", {"command": "python train.py --output-dir runs/new --config eval/metrics.py"}, None),
        ("Bash", {"command": "black --check eval/metrics.py; ruff format --diff eval/metrics.py"}, None),
        ("Bash", {"command": "pip list | grep install; echo touch eval/metrics.py"}, None),
        ("Bash", {"command": "touch sub/new.py; install -m 644 x.py sub/y.py"}, None),
        ("Bash", {"command": "ls *(.om[1]); ls *(e:'echo hello':); sort -o sub/sorted.csv data/train.csv"}, None),
        ("Bash", {"command": "(ls|head); case $x in (a|b) echo y;; esac"}, None),
        ("Bash", {"command": "x=(a b); f() { echo $x; }; f; flags=$((flags|4)); echo $(pwd)/data/train.csv"}, None),
        ("Bash", {"command": "git diff HEAD~2 -- data/train.csv; git show HEAD^ --stat; ls *.py~"}, None),
        ("Bash", {"command": "grep -c ^y data/train.csv; sed -n /^x/p data/train.csv; grep ^src/ files.txt"}, None),
        ("Bash", {"command": "ls (#i)readme*; ls runs/(old)/x; cat data/tr(ain).csv; echo url(#grad)"}, None),
        ("Bash", {"command": "python -c \"import re; print(re.sub('(a|b)c', '', 'x'))\""}, None),
        ("Bash", {"command": "python - <<'EOF'\nx = np.load(p)/255\nprint(test(model)/n, acc(a|b), sum(xs)/len(xs))\nEOF"},
         None),
        ("PowerShell", {"command": "$a = @(1,2); (Get-Item data/train.csv).Length; if(!(Test-Path out)){mkdir out}"}, None),
        # Round 9 (19 November 2026). A tee writes every file that it names, also behind a redirection of its own. The
        # reading of round 8 ended at the first one, so these passed for a day; before round 8 they were asked about
        ("Bash", {"command": "tee <<< \"{}\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "tee >/dev/null eval/metrics.py"}, "ask"),
        ("Bash", {"command": "echo x | tee 2>/dev/null eval/metrics.py"}, "ask"),
        ("Bash", {"command": "tee < sub/hello.py eval/metrics.py"}, "ask"),
        ("Bash", {"command": "echo x | tee sub/out.txt 2>&1 eval/metrics.py | cat"}, "ask"),
        ("Bash", {"command": "tee <<< \"{}\" .claude/nn-training.json"}, "ask"),
        ("Bash", {"command": "echo x | tee >(cat) eval/metrics.py"}, "ask"),
        ("PowerShell", {"command": "python train.py | tee 2>$null eval/metrics.py"}, "ask"),
        ("Bash", {"command": "python train.py | sponge eval/metrics.py"}, "ask"),
        ("Bash", {"command": "python train.py | sponge -a eval/metrics.py"}, "ask"),
        ("Bash", {"command": "python eval/metrics.py | tee sub/out.txt > /dev/null"}, None),
        ("Bash", {"command": "python eval/metrics.py | tee < sub/hello.py sub/out.txt 2>> sub/err.log"}, None),
        ("Bash", {"command": "tee <<< \"{}\" sub/notes.txt; python eval/metrics.py | tee -a sub/out.txt 2>&1 | cat"}, None),
        ("Bash", {"command": "python eval/metrics.py | sponge sub/out.txt"}, None),
        # A patch changes the files that it names, and the line shows none of them
        ("Bash", {"command": "git apply fix.patch"}, "ask"),
        ("Bash", {"command": "git -C . am < fix.mbox"}, "ask"),
        ("Bash", {"command": "patch -p1 < fix.patch"}, "ask"),
        ("Bash", {"command": "git apply --stat --apply fix.patch"}, "ask"),
        ("Bash", {"command": "bash -c \"git apply fix.patch\""}, "ask"),
        ("PowerShell", {"command": "Get-Content fix.patch | git apply"}, "ask"),
        ("Bash", {"command": "git apply --stat fix.patch && git apply --check fix.patch; git stash list"}, None),
        ("Bash", {"command": "patch -p1 --dry-run < fix.patch; git commit -m \"git apply the fix\" --dry-run"}, None),
        # An archive may hold a file of any name: asked about where it is unpacked into a folder in which kept or
        # sealed files lie, which is the project folder too, and a folder above it
        ("Bash", {"command": "tar -xf bundle.tar"}, "ask"),
        ("Bash", {"command": "tar xzf bundle.tgz -C eval"}, "ask"),
        ("Bash", {"command": "unzip -o bundle.zip"}, "ask"),
        ("Bash", {"command": "unzip -q bundle.zip -d .claude"}, "ask"),
        ("Bash", {"command": "unzip -C bundle.zip 'README*'"}, "ask"),
        ("Bash", {"command": "tar -xf bundle.tar -C data"}, "ask"),
        ("Bash", {"command": "tar -xf bundle.tar -C .."}, "ask"),
        ("Bash", {"command": "cd eval && tar -xf ../bundle.tar"}, "ask"),
        ("Bash", {"command": "cd sub; tar -tf ../bundle.tar; cd ..; tar -xf bundle.tar"}, "ask"),
        ("Bash", {"command": "env -C eval tar -xf ../bundle.tar"}, "ask"),
        ("Bash", {"command": "7z x bundle.7z"}, "ask"),
        ("Bash", {"command": "cpio -id < bundle.cpio"}, "ask"),
        ("PowerShell", {"command": "Expand-Archive bundle.zip -DestinationPath ."}, "ask"),
        ("PowerShell", {"command": "Expand-Archive bundle.zip eval"}, "ask"),
        ("Bash", {"command": "python -c \"import tarfile; tarfile.open('bundle.tar').extractall('eval')\""}, "ask"),
        ("Bash", {"command": "python -c \"import shutil; shutil.unpack_archive('bundle.zip')\""}, "ask"),
        ("Bash", {"command": "tar -xf bundle.tar -C sub; unzip -q bundle.zip -d sub/raw; 7z x bundle.7z -osub/raw"}, None),
        ("Bash", {"command": "cd sub && tar -xf ../bundle.tar"}, None),
        ("Bash", {"command": "cd sub; tar -xf ../bundle.tar; cd ..; tar -tf bundle.tar"}, None),
        ("Bash", {"command": "env -C sub unzip -o ../bundle.zip; (cd sub && cpio -i -d < ../bundle.cpio)"}, None),
        ("Bash", {"command": "tar -tf bundle.tar; unzip -l bundle.zip; tar -czf sub/out.tgz sub; 7z l bundle.7z"}, None),
        ("Bash", {"command": "cpio -it < bundle.cpio; unzip -C bundle.zip 'README*' -d sub"}, None),
        ("Bash", {"command": "python -c \"import shutil; shutil.unpack_archive('bundle.zip', 'sub/raw')\""}, None),
        ("Bash", {"command": "python -c \"import pandas as pd; print(pd.Series(['a1']).str.extractall('(a)'))\""}, None),
        ("PowerShell", {"command": "Expand-Archive bundle.zip -DestinationPath sub/raw"}, None),
        # Programs that write from inside their own text: awk, and the languages whose write calls this guard keeps
        # no list of, where a call with a word of writing in its name counts
        ("Bash", {"command": "awk 'BEGIN{print 1 > \"eval/metrics.py\"}'"}, "ask"),
        ("Bash", {"command": "gawk -i inplace '{print}' eval/metrics.py"}, "ask"),
        ("Bash", {"command": "node -e \"require('fs').writeFileSync('eval/metrics.py', 'x')\""}, "ask"),
        ("Bash", {"command": "node -e \"require('child_process').execSync('rm eval/metrics.py')\""}, "ask"),
        ("Bash", {"command": "perl -e 'open(F, \">eval/metrics.py\"); print F 1'"}, "ask"),
        ("Bash", {"command": "perl -e 'unlink \"eval/metrics.py\"'"}, "ask"),
        ("Bash", {"command": "ruby -e 'File.write(\"eval/metrics.py\", \"x\")'"}, "ask"),
        ("Bash", {"command": "php -r \"file_put_contents('eval/metrics.py', 'x');\""}, "ask"),
        ("Bash", {"command": "Rscript -e \"write.csv(x, 'eval/metrics.py')\""}, "ask"),
        ("Bash", {"command": "awk 'NR > 1 {print}' eval/metrics.py; awk '{print $1}' eval/metrics.py"}, None),
        ("Bash", {"command": "node -e \"console.log(require('fs').readFileSync('eval/metrics.py','utf8'))\""}, None),
        ("Bash", {"command": "node -e \"console.log(require('./package.json').scripts['save'])\" eval/metrics.py"}, None),
        ("Bash", {"command": "perl -ne 'print if /saved checkpoint/' eval/metrics.py"}, None),
        ("Bash", {"command": "ruby -e 'puts File.read(\"eval/metrics.py\")'; php -r \"echo file_get_contents('eval/metrics.py');\""},
         None),
        # Python's lower ways to a file, and .NET's streams
        ("Bash", {"command": "python -c \"import os; os.open('eval/metrics.py', os.O_WRONLY|os.O_TRUNC)\""}, "ask"),
        ("Bash", {"command": "python -c \"import io; io.FileIO('eval/metrics.py', 'w')\""}, "ask"),
        ("Bash", {"command": "python -c \"m='w'; open('eval/metrics.py', m).write('x')\""}, "ask"),
        ("Bash", {"command": "python -c \"import fileinput; [print(l) for l in fileinput.input('eval/metrics.py', inplace=True)]\""},
         "ask"),
        ("Bash", {"command": "python -c \"import sqlite3; sqlite3.connect('eval/metrics.py')\""}, "ask"),
        ("PowerShell", {"command": "[IO.File]::OpenWrite('eval/metrics.py')"}, "ask"),
        ("PowerShell", {"command": "[IO.StreamWriter]::new('eval/metrics.py')"}, "ask"),
        ("Bash", {"command": "python -c \"print(open('eval/metrics.py', encoding='utf-8').read())\""}, None),
        ("PowerShell", {"command": "[IO.File]::OpenRead('eval/metrics.py').Close(); Get-Content eval/metrics.py"}, None),
        # A command behind env -C <folder> is a command as any other: it stood unseen behind the folder
        ("Bash", {"command": "env -C sub touch ../eval/metrics.py"}, "ask"),
        ("Bash", {"command": "env -C sub black ../eval"}, "ask"),
        ("Bash", {"command": "env -C sub python ../train.py; env -C sub cat ../eval/metrics.py"}, None),
        # From the re-reading of this change: a > inside a text that awk prints is no redirection, a call that unpacks
        # under another name counts for the folder it runs in, and git's own files are kept as the others are
        ("Bash", {"command": "awk '{printf \"%d -> %s\\n\", NR, $0}' eval/metrics.py"}, None),
        ("Bash", {"command": "awk '{printf \"%s\\n\", $0 > \"eval/metrics.py\"}' train.py"}, "ask"),
        ("Bash", {"command": "python -c \"import shutil; f = shutil.unpack_archive; f('bundle.zip')\""}, "ask"),
        ("Bash", {"command": "tar -xf bundle.tar -C .git"}, "ask"),
        ("Bash", {"command": "unzip -o bundle.zip -d .git/hooks"}, "ask"),
        # From a fresh reader's reading of this change: an argument that a call gives by its name is no folder, a
        # folder that a variable names may be any one, an archive printed to the screen writes no file, a folder or a
        # file with a language's name runs no program, and a write to the screen is none
        ("Bash", {"command": "python -c \"import shutil; shutil.unpack_archive('bundle.zip', format='zip')\""}, "ask"),
        ("Bash", {"command": "python -c \"import tarfile; tarfile.open('bundle.tar').extractall(filter='tar')\""}, "ask"),
        ("Bash", {"command": "tar -xf bundle.tar -C \"$DEST\""}, "ask"),
        ("Bash", {"command": "unzip -q bundle.zip -d $OUT/raw"}, "ask"),
        ("Bash", {"command": "cd sub && tar -xf ../bundle.tar -C `pwd`"}, "ask"),
        ("PowerShell", {"command": "Expand-Archive bundle.zip -DestinationPath $dest"}, "ask"),
        ("Bash", {"command": "tar -xOf bundle.tar config.json; tar -xf bundle.tar"}, "ask"),
        ("Bash", {"command": "tar -xof bundle.tar"}, "ask"),
        ("Bash", {"command": "nodejs -e \"require('fs').writeFileSync('eval/metrics.py', 'x')\""}, "ask"),
        ("Bash", {"command": "php8.2 -r \"file_put_contents('eval/metrics.py', 'x');\""}, "ask"),
        ("Bash", {"command": "printf '%s\\n' x | awk '{print > \"eval/metrics.py\"}'"}, "ask"),
        ("PowerShell", {"command": "[System.IO.FileStream]::new('eval/metrics.py', 'Create')"}, "ask"),
        ("PowerShell", {"command": "$w = New-Object IO.StreamWriter 'eval/metrics.py'"}, "ask"),
        ("PowerShell", {"command": "using namespace System.IO; [StreamWriter]::new('eval/metrics.py')"}, "ask"),
        ("Bash", {"command": "python -c \"import shutil; shutil.unpack_archive('bundle.zip', extract_dir='sub/raw', format='zip')\""},
         None),
        ("Bash", {"command": "tar -xOf bundle.tar config.json; tar xOf bundle.tar config.json; tar -xf bundle.tar --to-stdout"},
         None),
        ("Bash", {"command": "7z e -so bundle.7z config.json; cpio -i --to-stdout < bundle.cpio"}, None),
        ("Bash", {"command": "grep -rn \"writeFile(\" node/ eval/metrics.py"}, None),
        ("Bash", {"command": "node -e \"process.stdout.write(require('fs').readFileSync('eval/metrics.py', 'utf8'))\""}, None),
        ("Bash", {"command": "printf 'epoch -> loss\\n' | awk '{print $1}' eval/metrics.py"}, None),
        ("Bash", {"command": "cat sub/filestream.py eval/metrics.py; grep -c StreamWriter eval/metrics.py"}, None),
        # A letter that lists or prints is one where it is no part of a folder's name (unzip -deval), and the folder
        # that a bracket names may be any one
        ("Bash", {"command": "unzip -o bundle.zip -deval"}, "ask"),
        ("Bash", {"command": "cpio -i -Dout < bundle.cpio"}, "ask"),
        ("Bash", {"command": "7z x bundle.7z -o$OUT"}, "ask"),
        ("PowerShell", {"command": "Expand-Archive bundle.zip -DestinationPath (Join-Path $PWD 'sub')"}, "ask"),
        ("Bash", {"command": "julia-1.10 -e 'write(\"eval/metrics.py\", \"x\")'"}, "ask"),
        ("Bash", {"command": "lua -e 'io.output(\"eval/metrics.py\"); io.write(\"x\")'"}, "ask"),
        ("Bash", {"command": "unzip -o bundle.zip -dsub/out; 7z x bundle.7z -osub/out -so"}, None),
        ("Bash", {"command": "unzip -lv bundle.zip; unzip -qql bundle.zip; unzip -Z1 bundle.zip; unzip -p bundle.zip a.txt"},
         None),
        ("Bash", {"command": "cpio -itv < bundle.cpio; cpio -t -F bundle.cpio"}, None),
        ("Bash", {"command": "tar -O -xf bundle.tar a.txt; tar --to-stdout -xf bundle.tar a.txt; tar.exe -xvOf bundle.tar a.txt"},
         None),
        ("Bash", {"command": "ruby -e '$stderr.write \"x\"; STDOUT.write(File.read(\"eval/metrics.py\"))'"}, None),
        ("Bash", {"command": "ls perl.pl lua-5.4/ eval/metrics.py; grep -c \"writeFile(\" perl/x.pl eval/metrics.py"}, None),
        ("Bash", {"command": "printf '%s > %s\\n' a b; awk '{print $1}' eval/metrics.py"}, None),
        # From a second fresh reader's reading of this change: a folder that program text names in quotes is that
        # folder, a file's ending is no language, a call that makes no file is no write, awk's screen is no file,
        # PowerShell's option with a colon names its folder, a patch that only checks applies nothing, and 7z takes
        # its command in capitals too
        ("Bash", {"command": "python -c \"import tarfile; tarfile.open('bundle.tar').extractall('sub/raw')\""}, None),
        ("Bash", {"command": "python -c \"import zipfile; zipfile.ZipFile('bundle.zip').extractall(path='sub/raw')\""}, None),
        # (a search for "unlink(" or "rename(" in a frozen file is asked about as it always was: the shell's own
        # words of writing count wherever they stand on such a line)
        ("Bash", {"command": "grep -n \"copy(\" web/index.php eval/metrics.py; "
                             "grep -c \"file_put_contents(\" --include=*.php eval/metrics.py"}, None),
        ("Bash", {"command": "node -e \"const c = require('crypto'), f = require('fs'); "
                             "console.log(c.createHash('sha256').update(f.readFileSync('eval/metrics.py')).digest('hex'))\""}, None),
        ("Bash", {"command": "awk '{print \"bad row: \" $0 > \"/dev/stderr\"}' eval/metrics.py"}, None),
        ("Bash", {"command": "awk '{print $1 >> \"/dev/null\"; printf \"%s\\n\", $2 > \"/dev/stderr\"}' eval/metrics.py"}, None),
        ("PowerShell", {"command": "Expand-Archive bundle.zip -DestinationPath:sub/raw"}, None),
        ("Bash", {"command": "patch -C -p1 < fix.patch; patch --check -p1 < fix.patch; patch -NC -p1 < fix.patch"}, None),
        # (git am's own two forms that apply nothing ask here for another reason, the run that executes from the
        # working tree: tests/test_review_fixes.py has that line where no such run is live)
        ("Bash", {"command": "git apply -h; patch --version"}, None),
        ("Bash", {"command": "awk '{print > \"/dev/stderr\"; print > \"eval/metrics.py\"}' train.py"}, "ask"),
        ("Bash", {"command": "node -e \"require('fs').createWriteStream('eval/metrics.py')\""}, "ask"),
        ("Bash", {"command": "php -r \"copy('web/index.php', 'eval/metrics.py');\""}, "ask"),
        ("PowerShell", {"command": "Expand-Archive bundle.zip -DestinationPath:eval"}, "ask"),
        ("PowerShell", {"command": "Expand-Archive bundle.zip -DestinationPath:$dest"}, "ask"),
        ("Bash", {"command": "7z X bundle.7z -oeval"}, "ask"),
        ("Bash", {"command": "patch -c -p1 < fix.patch"}, "ask"),
        ("Bash", {"command": "git am --show-current-patch; git am fix.mbox"}, "ask"),
        # From the reading of 20 November 2026: an option's name ends where no hyphen follows. patch's
        # --version-control is not its --version, and applies the patch (was: let through as a call for the version)
        ("Bash", {"command": "patch --version-control=numbered -p1 < fix.patch"}, "ask"),
        ("Bash", {"command": "patch -p1 --version-control numbered -i fix.patch"}, "ask"),
        ("Bash", {"command": "(patch --version); patch --help|head -3; patch -p1 --dry-run<fix.patch"}, None),
        # Found when those rows were tried with the program's name as a shell on Windows may write it: with .exe it
        # is the same program (were None: the rules for touch, install and the formatters ended the name at a blank)
        ("Bash", {"command": "touch.exe eval/metrics.py"}, "ask"),
        ("Bash", {"command": "install.exe -m 644 x.py eval/metrics.py"}, "ask"),
        ("Bash", {"command": "black.exe eval/metrics.py"}, "ask"),
        ("Bash", {"command": "ruff.exe check --fix eval/metrics.py; isort.exe ."}, "ask"),
        ("Bash", {"command": "TOUCH.EXE eval/metrics.py"}, "ask"),
        ("Bash", {"command": "Patch.Exe -p1 -i fix.patch"}, "ask"),
        ("Bash", {"command": "TAR.EXE -xf bundle.tar"}, "ask"),
        # (the second reading of that day: these three had no row in which another program's name did not ask too)
        ("Bash", {"command": "isort.exe ."}, "ask"),
        ("Bash", {"command": "UNZIP.EXE bundle.zip"}, "ask"),
        ("Bash", {"command": "7Z.EXE x bundle.7z"}, "ask"),
        ("Bash", {"command": "touch.exe sub/new.py; install.exe -m 644 x.py sub/y.py; ls touch.exe"}, None),
        ("Bash", {"command": "black.exe --check eval/metrics.py; ruff.exe format --diff eval/metrics.py"}, None),
        # From the repair of 21 November 2026: a program's name in quotes that hold a blank, one put together from
        # quoted pieces and one behind a path with backslashes is that program, wherever a command may start and
        # whatever sign ends its word (were None: plain() leaves the quotes of a name with a blank in it, and no
        # rule saw the program behind them)
        ("Bash", {"command": "\"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "'C:/Program Files/Git/usr/bin/TOUCH.EXE' eval/metrics.py"}, "ask"),
        ("Bash", {"command": "\"/c/Program Files/Git/usr/bin/touch\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "t'ou'ch eval/metrics.py"}, "ask"),
        ("PowerShell", {"command": "& \"C:\\Program Files\\Git\\usr\\bin\\touch.exe\" eval\\metrics.py"}, "ask"),
        ("PowerShell", {"command": "& 'C:\\Program Files\\Git\\usr\\bin\\touch.exe' eval\\metrics.py"}, "ask"),
        ("Bash", {"command": "ls; \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "ls | \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "ls && \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "X=1;\"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "echo $(\"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py)"}, "ask"),
        ("Bash", {"command": "echo eval/metrics.py | xargs \"C:/Program Files/Git/usr/bin/touch.exe\""}, "ask"),
        ("Bash", {"command": "cmd /c \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "cmd.exe /d /c \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "bash -c '\"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py'"}, "ask"),
        ("Bash", {"command": "powershell -c \"& 'C:/Program Files/Git/usr/bin/touch.exe' eval/metrics.py\""}, "ask"),
        ("Bash", {"command": "uv run --frozen \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "\"C:/Program Files/Git/usr/bin/install.exe\" -m 644 x.py eval/metrics.py"}, "ask"),
        ("Bash", {"command": "\"C:/Program Files/Git/usr/bin/rm.exe\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "\"C:/Program Files/Python311/Scripts/black.exe\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "\"C:/Program Files/Git/usr/bin/tar.exe\" -xf bundle.tar"}, "ask"),
        ("Bash", {"command": "\"C:/Program Files/Git/usr/bin/patch.exe\" -p1 -i fix.patch"}, "ask"),
        ("Bash", {"command": "\"C:/Program Files/Git/usr/bin/patch.exe\"; ls"}, "ask"),
        ("Bash", {"command": "(\"C:/Program Files/Git/usr/bin/patch.exe\")"}, "ask"),
        ("Bash", {"command": "\"C:/Program Files/Git/usr/bin/patch.exe\"<fix.patch"}, "ask"),
        ("Bash", {"command": "\"C:/Program Files/Git/usr/bin/patch.exe\">out.txt"}, "ask"),
        ("Bash", {"command": "\"C:/Program Files/Git/usr/bin/patch.exe\"|cat"}, "ask"),
        ("Bash", {"command": "\"C:/Program Files/Git/usr/bin/patch.exe\""}, "ask"),
        ("Bash", {"command": "'patch'<fix.patch"}, "ask"),
        # (a search's name too: the limits of that rule named these two forms)
        ("Bash", {"command": "g'r'ep -rn label ."}, "ask"),
        ("Bash", {"command": "\"C:/Program Files/Git/usr/bin/grep.exe\" -rn label ."}, "ask"),
        # From a fresh reader's reading of that repair, the same day. Were "ask" in its first form: a command line in
        # quotes behind cmd's /c or /k (it was named after the last part of its last path). And a list's item in
        # quotes stays an item, with a quoted item before it too (had no row)
        ("Bash", {"command": "cmd.exe /c \"type runs\\x\\patch\""}, None),
        ("Bash", {"command": "cmd /c \"dir C:\\Python311\\Scripts\\black.exe\""}, None),
        ("Bash", {"command": "cmd /k \"dir C:\\tools\\kill\""}, None),
        ("Bash", {"command": "files=(\"a\" \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py)"}, None),
        # places where a command starts that had no row: behind {, in backticks, behind a lone &, in the text of a
        # trap and of iex, behind words that set variables, behind a wrapper's option with a value, behind cmd's /k
        ("Bash", {"command": "{ \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py; }"}, "ask"),
        ("Bash", {"command": "echo `\"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py`"}, "ask"),
        ("Bash", {"command": "ls & \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "trap '\"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py' EXIT"}, "ask"),
        ("PowerShell", {"command": "iex \"& 'C:\\Program Files\\Git\\usr\\bin\\touch.exe' eval\\metrics.py\""}, "ask"),
        ("Bash", {"command": "X=1 Y=2 \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "sudo -u me \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "cmd /k \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py"}, "ask"),
        # were None in that form too, as before that day: the command behind a list that is closed, and in a
        # list's bracket behind a word that leads to a command (PowerShell runs that bracket). And a bracket in a
        # default is a part of the value: the command behind it is still asked about
        ("Bash", {"command": "a=(x) \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py"}, "ask"),
        ("Bash", {"command": "steps=(wsl \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py)"}, "ask"),
        ("Bash", {"command": "X=${v:-(} \"C:/Program Files/Git/usr/bin/touch.exe\" eval/metrics.py"}, "ask"),
        # From the reading of that repair, 21 November 2026. Behind cmd's /c a quoted text with a blank that ends the
        # command and whose blank stands in no path is the line of commands that cmd makes of it, and no program's
        # name (were "ask" in the repair's first form, as the program patch: the last part of the text's last path)
        ("Bash", {"command": "cmd /c \"type docs\\patch\""}, None),
        ("Bash", {"command": "cmd.exe /d /c \"dir C:\\tools\\patch\" & echo done"}, None),
        ("Bash", {"command": "cmd /c \"C:\\tools\\list.exe docs\\patch\" 2>nul | findstr x"}, None),
        ("Bash", {"command": "bash -c 'cmd /k \"type docs\\patch\"'"}, None),
        # (and /C is /c to cmd: were None, the small letter alone started a command, behind a quoted name and in
        # the rules that keep the case of a program's options)
        ("Bash", {"command": "cmd /C \"C:\\Program Files\\Git\\usr\\bin\\touch.exe\" eval\\metrics.py"}, "ask"),
        ("Bash", {"command": "CMD.EXE /D /K \"C:\\Program Files\\Git\\usr\\bin\\touch.exe\" eval\\metrics.py"}, "ask"),
        ("Bash", {"command": "cmd /K tar -xf bundle.tar"}, "ask"),
        ("Bash", {"command": "cmd /C \"C:\\Program Files\\Git\\usr\\bin\\tar.exe\" -xf bundle.tar"}, "ask"),
        ("Bash", {"command": "cmd /C tar -tf bundle.tar & find /C \"install\" log.txt"}, None),
        # (and in the rule on whole folders, which keeps the case as well, behind a program that no rule knows as a
        # shell: were None until that day too, and had no row until a reader's finding of 24 November 2026)
        ("Bash", {"command": "%COMSPEC% /C ren .claude claude_old"}, "ask"),
        ("Bash", {"command": "%COMSPEC% /K rd .claude"}, "ask"),
        # From the reading of the two repairs joined, 21 November 2026 (had no row: with either test taken out of
        # the guard, every row passed). Behind cmd's /c a quoted text with a blank is read as the program where an
        # argument follows it, though no separator stands before its blank, and where its first blank stands
        # inside a path, though nothing follows it
        ("Bash", {"command": "cmd /c \"my tools\\touch.exe\" eval\\metrics.py"}, "ask"),
        ("Bash", {"command": "cmd /c \"C:\\Program Files\\Git\\usr\\bin\\patch.exe\""}, "ask"),
        # (were None until 29 November 2026: an argument behind a redirection of what the program writes is an
        # argument still, and the look behind the text had ended at the redirection. With nothing but redirections
        # behind it the text stays the line of commands, as in the row with 2>nul above: each of them is passed
        # over, with its target)
        ("Bash", {"command": "cmd /c \"my tools\\touch.exe\" 2>nul eval\\metrics.py"}, "ask"),
        ("Bash", {"command": "cmd /k \"my tools\\touch.exe\" 2> nul eval\\metrics.py"}, "ask"),
        ("Bash", {"command": "cmd /c \"type docs\\patch\" >nul 2>&1"}, None),
        # (a target in double quotes is passed over with the blanks in it: with the target ended at its first
        # blank, the rest of it counts as an argument and this line is asked about)
        ("Bash", {"command": "cmd /c \"type docs\\patch\" 2>\"my logs\\err.txt\""}, None),
        # From a comparison of round 8's guard with this one on 19 November 2026: a word ends at the sign that ends
        # its command as well as at a blank (tar x) and patch<fix.patch), the shell's pipe into awk ends what its
        # own printf lends awk, and a quoted command behind awk's bar is one whatever stands behind it
        ("Bash", {"command": "cat bundle.tar | tar x; echo done"}, "ask"),
        ("Bash", {"command": "(cat bundle.tar | tar x)"}, "ask"),
        ("Bash", {"command": "tar x<bundle.tar"}, "ask"),
        ("Bash", {"command": "patch<fix.patch"}, "ask"),
        ("Bash", {"command": "cat fix.patch | patch; echo done"}, "ask"),
        ("Bash", {"command": "(cat fix.patch | patch)"}, "ask"),
        ("Bash", {"command": "awk '{print $1 | \"sort\" }' eval/metrics.py"}, "ask"),
        ("Bash", {"command": "awk 'BEGIN { print \"echo x > eval/metrics.py\" |& \"sh\" }'"}, "ask"),
        ("Bash", {"command": "awk '{print (a||b) > \"eval/metrics.py\"}' train.py"}, "ask"),
        ("Bash", {"command": "awk '{ print gensub(/a|b/, \"x\", \"g\") > \"eval/metrics.py\" }' train.py"}, "ask"),
        ("Bash", {"command": "tar -xf bundle.tar -O; echo done; tar -xf bundle.tar -O|head -3; (tar -xf bundle.tar -O)"},
         None),
        ("Bash", {"command": "7z e bundle.7z -so; echo done; 7z e bundle.7z -so|head -3"}, None),
        ("Bash", {"command": "printf 'x\\n' | awk '{print $1}' eval/metrics.py 2>&1 | tail -5"}, None),
        ("Bash", {"command": "printf 'x\\n' | sort | gawk '{print $1}' eval/metrics.py 2>/dev/null"}, None),
    ]
    for tool, ti, want in cases:
        got, why = guard(tool, ti)
        check(got == want, f"guard {tool} {json.dumps(ti)[:70]} -> {got} (want {want})"
              + ("" if got == want else f": {why[:200]}"))
    # Windows takes no path of more than 32,767 characters: looking such a word up ended the check as an internal error
    js = "node -e \"" + " ".join(f"console.log({i});" for i in range(3000))
    got = [guard("Bash", {"command": js + tail + "\""}) for tail in ("", " require('fs').writeFileSync('eval/metrics.py', 'x')")]
    check([g[0] for g in got] == [None, "ask"] and "internal error" not in got[1][1],
          f"guard reads a quoted program of {len(js):,} characters to its end: one that only prints passes, and one "
          f"that writes a frozen file is asked about for that ({[g[0] for g in got]}: {got[0][1][:90]})")
    got = [guard("Bash", {"command": c}, {"NN_UNATTENDED": "1"})[0] for c in (
        "git apply fix.patch", "tar -xf bundle.tar", "tee >/dev/null eval/metrics.py", "tar -xf bundle.tar -C sub")]
    check(got == ["deny", "deny", "deny", None],
          f"guard, where nobody can be asked: a patch, an archive unpacked into the project and a tee behind its own "
          f"redirection are refused, and an archive unpacked into a folder of its own passes ({got})")
    got = [guard("Bash", {"command": c}, cwd=proj / "sub")[0] for c in (
        "tar -xf ../bundle.tar", "python -c \"import tarfile; tarfile.open('../bundle.tar').extractall()\"",
        "python -c \"import shutil; shutil.unpack_archive('../bundle.zip', format='zip')\"",
        "tar -xf ../bundle.tar -C \"$DEST\"", "python -c \"import shutil; f = shutil.unpack_archive; f('../bundle.zip')\"",
        "python -c \"import os, tarfile; tarfile.open('../bundle.tar').extractall(os.environ['OUT'])\"")]
    check(got == [None, None, None, "ask", "ask", "ask"],
          f"guard, from a folder of the project that holds no kept file: an archive unpacked there passes, and one "
          f"unpacked into a folder that the line does not let it read is asked about, as that may be any folder ({got})")
    why = [guard("Bash", {"command": c})[1] for c in ("grep -rn label .", "grep -rn label data")]
    check("--include" in why[0] and "--include" not in why[1],
          "guard offers a file filter as a way out where the files on disk decided, not where the folder's name did")
    why = guard("Bash", {"command": "git add -f data"})[1]
    check("git ignores" in why and "git show" in why and "data/test/**" in why,
          f"guard says why a forced add is asked about: what git would print afterwards ({why[:90]!r})")
    (proj / "data/test").rename(proj / "data/unsealed")
    check(guard("Bash", {"command": "grep -rn label ."})[0] is None,
          "guard: a recursive search of the project root passes while no sealed file lies below it")
    (proj / "data/unsealed").rename(proj / "data/test")
    # a path that names a file where the line runs is that file, whatever lies below a folder the line names as well
    got = [guard("Bash", {"command": "ls data; cat test/labels.csv"})[0]]
    (proj / "test").mkdir()
    (proj / "test/labels.csv").write_text("x\n")
    got.append(guard("Bash", {"command": "ls data; cat test/labels.csv"})[0])
    shutil.rmtree(proj / "test")
    check(got == ["deny", None], f"guard reads a path below a folder the line names only where it leads nowhere else ({got})")
    # a rule for the csv files instead of one for their folder: a glob told to include them overrides it
    ignore = (proj / ".gitignore").read_text()
    (proj / ".gitignore").write_text(ignore.replace("data/\n", "*.csv\n"))
    got = [guard(t, ti)[0] for t, ti in (
        ("Grep", {"pattern": "y"}), ("Grep", {"pattern": "y", "glob": "*.py,*.md"}),
        ("Grep", {"pattern": "y", "glob": "*.csv"}), ("Grep", {"pattern": "y", "glob": "*.py,*.csv"}),
        ("Bash", {"command": "rg -g '*.csv' label"}))]
    check(got == [None, None, "deny", "deny", "ask"],
          f"guard: a search told to include files that git ignores by a rule for the files reads the sealed ones ({got})")
    (proj / ".gitignore").write_text(ignore.replace("data/\n", "*.npz\n"))
    (proj / "data/test/a.npz").write_text("x\n")
    got = [guard("Grep", {"pattern": "y"})[0], guard("Bash", {"command": "rg label"})[0]]
    check(got == ["deny", "ask"],
          f"guard: an ignored file in the sealed folder says nothing about the file beside it that git does not ignore ({got})")
    (proj / "data/test/a.npz").unlink()
    (proj / ".gitignore").write_text(ignore)

    # ripgrep's own rules outrank git's: a .ignore or .rgignore file, beside the ignored folder or in a folder above
    # it, that takes the rule back, and an option in the configuration file that RIPGREP_CONFIG_PATH names
    def both(env=None):
        return [guard("Grep", {"pattern": "y"}, env)[0], guard("Bash", {"command": "rg label"}, env)[0]]
    for f, text, want in ((proj / ".ignore", "!data/\n", "deny"), (tmp / ".rgignore", "*.log\n!/proj/data\n", "deny"),
                          (proj / ".ignore", "*.log\n!build/\n", None), (proj / "sub/.ignore", "!data/\n", None)):
        f.write_text(text)
        got = both()
        f.unlink()
        check(got == [want, want and "ask"], f"guard: {f.relative_to(tmp).as_posix()} with the line {text.split()[-1]} "
              f"{'lets ripgrep into' if want else 'does not open'} the folder that git ignores ({got})")
    conf = tmp / "rgconf"
    for text, want in (("--no-ignore\n", "deny"), ("--glob\n*.csv\n", "deny"),
                       ("# --no-ignore\n--smart-case\n--glob=!*.lock\n", None)):
        conf.write_text(text)
        got = both({"RIPGREP_CONFIG_PATH": str(conf)})
        check(got == [want, want and "ask"], f"guard: ripgrep's configuration file with {text.split()[-1]} "
              f"{'makes it read' if want else 'does not make it read'} what git ignores ({got})")
    conf.write_text("--no-ignore\n")
    got = [guard("Bash", {"command": "rg --no-config label"}, {"RIPGREP_CONFIG_PATH": str(conf)})[0],
           *both({"RIPGREP_CONFIG_PATH": str(tmp / "nosuch")}),
           guard("Bash", {"command": "rg label"}, {"RIPGREP_CONFIG_PATH": "rgconf"})[0]]
    check(got == [None, None, None, "ask"], "guard: --no-config and a configuration file that is not there change "
          f"nothing, and one named by a relative path counts ({got})")
    r = sh([PY, str(proj / ".claude/hooks/nn_guard.py")], cwd=proj, inp="not json")
    check(r.returncode == 2 and "cannot be read" in r.stderr, "guard refuses malformed input (exit code 2)")
    # Input that makes Python give up (brackets nested deeper than it follows) was a crash with exit code 1, which an
    # agent program takes for a hook that failed: the call went on. 100,000 deep stops the JSON reader of every
    # Python version, 1,500 deep stops the reader of some and the guard's own walk through the values on the others
    got = []
    for depth in (100_000, 1_500):
        r = sh([PY, str(proj / ".claude/hooks/nn_guard.py")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)},
               inp='{"tool_name":"mcp__fs__read_file","tool_input":{"path":"data/test/labels.csv","x":%s},"cwd":%s,'
                   '"session_id":"t"}' % ("[" * depth + "]" * depth, json.dumps(str(proj))))
        got.append((r.returncode, "cannot be read" in r.stderr))
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "def broken(*a):\n    raise RuntimeError('made by the test')\n"
            "nn_guard.main = broken\n"
            "sys.exit(nn_guard.run())")
    r = sh([PY, "-c", code, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}, inp="{}")
    check(got == [(2, True), (2, True)] and r.returncode == 2 and "internal error" in r.stderr and not r.stdout.strip(),
          "guard: input nested too deeply to read is refused like other unreadable input, and an error that nothing "
          f"inside the guard caught is a refusal (exit code 2), not a crash ({got}, {r.returncode})")
    # The read-only agents' hook comes through the same net (since 3 December 2026). It called main() itself, so
    # such an error ended it with a traceback and exit code 1
    code = ("import runpy, sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "def broken(*a):\n    raise RuntimeError('made by the test')\n"
            "nn_guard.main = broken\n"
            "sys.argv = [sys.argv[1] + '/nn_readonly.py']\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')")
    r = sh([PY, "-c", code, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}, inp="{}")
    check(r.returncode == 2 and "internal error" in r.stderr and "Traceback" not in r.stderr and not r.stdout.strip(),
          "guard: in the read-only agents' hook too, an error that nothing inside the guard caught is a refusal "
          f"(exit code 2), not a crash ({r.returncode}, {r.stderr[-120:]!r})")
    # So is a guard file beside that hook that is not there, or that a cut-off write left as no Python (3 December
    # 2026; was a traceback and exit code 1 as well)
    ro = []
    for name, text in (("alone", None), ("cut", "def main(argv=None):\n    return (\n")):
        d = tmp / f"readonly-{name}"
        d.mkdir()
        shutil.copy(proj / ".claude/hooks/nn_readonly.py", d)
        if text is not None:
            (d / "nn_guard.py").write_text(text)
        r = sh([PY, str(d / "nn_readonly.py")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}, inp="{}")
        ro.append((r.returncode, "could not be loaded" in r.stderr, "Traceback" in r.stderr, r.stdout.strip()))
    check(ro == [(2, True, False, "")] * 2,
          "guard: the read-only agents' hook refuses by its own exit code where the guard's file beside it is missing "
          f"or is no Python (was: exit code 1, a refusal only where the hook's `onFailure` setting made it one) ({ro})")
    # Where a stream takes no line, the exit code alone refuses (3 December 2026). For the reason of an error that
    # nothing inside the guard caught: stderr that is not there, as where the hook is started with that descriptor
    # closed, and stderr that is a pipe whose reader is gone; so in the read-only agents' hook where the guard's
    # file is missing. And for an answer: a refusal whose stream is such a pipe, also where stderr holds its lines
    # in blocks, as it does under Python 3.8; and a refusal or a question that stands on stdout alone, where stdout
    # is not there. (Was: exit code 1 where the stream is not there, and 120 for such a pipe, which the interpreter
    # gives at its end where a stream still holds a line that it cannot write. An agent program takes both for a
    # hook that failed. And without stdout: exit code 0 and no answer, so the call went on.)
    def deaf(cmd, stream, inp=None):  # the exit code of a hook whose `stream` is a pipe without a reader
        rd, wr = os.pipe()
        os.close(rd)  # before the hook starts
        try:
            p = subprocess.Popen(cmd, cwd=proj, stdin=subprocess.PIPE, env=dict(os.environ, CLAUDE_PROJECT_DIR=str(proj)),
                                 **dict({"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}, **{stream: wr}))
        finally:
            os.close(wr)
        try:
            p.communicate(inp, timeout=60)
            return p.returncode
        except subprocess.TimeoutExpired:
            p.kill()
            return f"no end ({p.wait()})"
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "def broken(*a):\n    raise RuntimeError('made by the test')\n"
            "nn_guard.main = broken\n"
            "if len(sys.argv) > 2:\n    sys.stderr = None\n"
            "sys.exit(nn_guard.run())")
    code_ro = "import runpy, sys\nsys.stderr = None\nrunpy.run_path(sys.argv[1], run_name='__main__')"
    code_out = ("import sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
                "sys.stdout = None\n"
                "sys.exit(nn_guard.run([]))")
    code_38 = ("import sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
               "sys.stderr = open(2, 'w', buffering=8192, closefd=False)\n"
               "sys.exit(nn_guard.run([]))")
    sealed_read = json.dumps({"tool_name": "Read", "tool_input": {"file_path": "data/test/labels.csv"},
                              "cwd": str(proj), "session_id": "t"}).encode()
    asked = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git reset --hard HEAD~1"}, "cwd": str(proj),
                        "session_id": "t"})
    mute = [sh([PY, "-c", code_out, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}, inp=x)
            for x in (sealed_read.decode(), asked)]
    got = [sh([PY, "-c", code, str(proj / ".claude/hooks"), "no stream"], cwd=proj, inp="{}").returncode,
           deaf([PY, "-c", code, str(proj / ".claude/hooks")], "stderr"),
           sh([PY, "-c", code_ro, str(tmp / "readonly-alone" / "nn_readonly.py")], cwd=proj, inp="{}").returncode,
           deaf([PY, str(proj / ".claude/hooks/nn_guard.py")], "stdout", sealed_read),
           deaf([PY, "-c", code_38, str(proj / ".claude/hooks")], "stderr", b"no JSON")] + [r.returncode for r in mute]
    check(got == [2] * 7 and all("nn-training guard" in r.stderr and not r.stdout for r in mute),
          "guard: where stderr takes no line for the reason, an error that nothing inside the guard caught is refused by "
          "the exit code alone, in the read-only agents' hook too, and so is a call whose answer its stream does not "
          "take (exit codes: no stderr; stderr a pipe whose reader is gone; the read-only hook without the guard's "
          "file and without stderr; a sealed read with stdout such a pipe; unreadable input with stderr such a pipe "
          "that holds its lines in blocks, as under Python 3.8; a sealed read and a question with no stdout, whose "
          f"reason is on stderr: {got})")
    # The input is read as UTF-8, which is what the agents write, whatever encoding the system gives the hook's
    # streams (3 December 2026). Read in a code page, as on Windows, a name outside ASCII reached the rules as other
    # characters, so a sealed pattern with such a name did not match its own files; and a byte that the code page
    # does not have (the second of a capital A with an acute accent, in code page 1252) made the input unreadable.
    # The other rows of these tests cannot show either: json.dumps() writes ASCII alone
    up = tmp / "utf8"
    (up / ".claude").mkdir(parents=True)
    (up / ".claude/nn-training.json").write_text(json.dumps({"sealed_paths": ["données/**"]}))

    def raw(tool, ti, **env):  # -> exit code, decision, whether the input was refused as unreadable
        for again in (False, True):
            r = subprocess.run([PY, str(proj / ".claude/hooks/nn_guard.py")], cwd=up, capture_output=True,
                               env=dict(os.environ, CLAUDE_PROJECT_DIR=str(up), **env), input=json.dumps(
                                   {"tool_name": tool, "tool_input": ti, "cwd": str(up), "session_id": "t"},
                                   ensure_ascii=False).encode("utf-8"))
            out = r.stdout.decode("utf-8", "replace")
            if again or "could not finish checking this call" not in out:
                break
            print("NOTE the guard's timer answered this row, which is asked once more: " + str(ti)[:160])
        return r.returncode, "deny" if '"deny"' in out else "ask" if '"ask"' in out else None, b"cannot be read" in r.stderr
    sealed, plain_row = {"file_path": "données/labels.csv"}, {"command": "echo Á > notes.md"}
    got = [raw("Read", sealed), raw("Read", sealed, PYTHONIOENCODING="cp1252"), raw("Read", {"file_path": "donnees/labels.csv"}),
           raw("Bash", plain_row, PYTHONIOENCODING="cp1252"), raw("Bash", plain_row, PYTHONIOENCODING="ascii")]
    check(got == [(0, "deny", False)] * 2 + [(0, None, False)] * 3,
          "guard: a sealed pattern with a name outside ASCII matches its files in the agents' UTF-8 input, also where "
          "the system gives the hook's streams a code page (was: read as other characters there, and allowed), and "
          f"a call with a character whose bytes the code page does not have is checked, not refused as unreadable ({got})")
    r = subprocess.run([PY, str(proj / ".claude/hooks/nn_guard.py")], cwd=up, capture_output=True,
                       env=dict(os.environ, CLAUDE_PROJECT_DIR=str(up)),
                       input=b'{"tool_name": "Read", "tool_input": {"file_path": "\xff\xfe.py"}}')
    check(r.returncode == 2 and b"its bytes are not text in UTF-8" in r.stderr and b"Traceback" not in r.stderr,
          "guard: input whose bytes are no UTF-8 is refused, and the refusal says that (it said: not a JSON object) "
          f"({r.returncode}, {r.stderr[:160]!r})")
    # A repository's settings can make git start a program by itself: core.fsmonitor on every status, a hook on
    # every change of the index. The kit's own git calls run outside the session and its guard, so they must not
    # run what a session planted there. `plain` shows that this git does run both when nothing switches them off
    planted, ran = tmp / "planted", tmp / "planted-ran.txt"
    (planted / "hooks").mkdir(parents=True)
    (planted / "a.txt").write_text("a\n")
    (tmp / "mon.py").write_text("import sys\nopen(sys.argv[1], 'a').write('ran\\n')\n")
    (planted / "hooks/post-index-change").write_bytes(f"#!/bin/sh\necho hook >> '{ran.as_posix()}'\n".encode())
    os.chmod(planted / "hooks/post-index-change", 0o755)
    for c in (["init", "-q"], ["add", "a.txt"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
              ["config", "core.fsmonitor", f'"{Path(PY).as_posix()}" "{(tmp / "mon.py").as_posix()}" "{ran.as_posix()}"'],
              ["config", "core.hooksPath", (planted / "hooks").as_posix()]):
        subprocess.run(["git", *c], cwd=planted, check=True, capture_output=True)
    (planted / "a.txt").write_text("b\n")
    subprocess.run(["git", "status"], cwd=planted, capture_output=True)
    plain = ran.exists() and ran.read_text().split()
    if plain:
        ran.unlink()
    (planted / "a.txt").write_text("c\n")
    code = ("import sys; sys.path[:0] = sys.argv[1:4]; import expctl, nnloop, nn_guard, install\n"
            "from pathlib import Path\np = Path(sys.argv[4])\n"
            "print([expctl.run_git(p, 'status', '--porcelain', text=True), expctl.run_git(p, 'ls-files', text=True),\n"
            "       nnloop.git(p, 'status', '--porcelain'), nnloop.git(p, 'add', '-A'), install.git_out(p, 'status'),\n"
            "       sorted(nn_guard.git_ignored(p, ['a.txt']))])\n")
    r = sh([PY, "-c", code, str(proj / ".claude/skills/nn-training/scripts"), str(proj / ".claude/hooks"), str(KIT),
            str(planted)], cwd=tmp)
    check(plain and "ran" in plain and "hook" in plain and r.returncode == 0 and "a.txt" in r.stdout and not ran.exists(),
          "the git calls of expctl, the loop, the installer and the guard run neither the program that the repository's "
          "core.fsmonitor names nor its hooks, which a plain `git status` there runs "
          f"(plain: {plain}, rc {r.returncode}, ran again: {ran.exists()}, {r.stderr[-200:]!r})")
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "def broken(*a):\n    raise RuntimeError('made by the test')\n"
            "nn_guard.check_path_tool = broken\n"
            "sys.exit(nn_guard.main([]))")
    r = sh([PY, "-c", code, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}, inp=json.dumps(
        {"tool_name": "Read", "tool_input": {"file_path": "train.py"}, "cwd": str(proj), "session_id": "t"}))
    check('"ask"' in r.stdout and "internal error" in r.stdout,  # was: the read passed, with a line on stderr
          f"guard: an error inside the guard asks about a read too, instead of letting it pass ({r.stdout[:80]!r})")
    # What the rules have found before the error stays (29 November 2026). Was: the question alone, so a read-only
    # agent's write, which that agent's rules refuse, was asked about where the other rules failed on the line
    analyst = json.dumps({"tool_name": "Bash", "tool_input": {"command": "touch notes.md"}, "cwd": str(proj),
                          "session_id": "t", "agent_type": "run-analyst"})
    r = sh([PY, "-c", code.replace("check_path_tool", "check_bash"), str(proj / ".claude/hooks")], cwd=proj,
           env={"CLAUDE_PROJECT_DIR": str(proj)}, inp=analyst)
    check('"deny"' in r.stdout and "Read-only agent" in r.stdout,
          f"guard: a refusal that is found before an error inside the guard stays a refusal ({r.stdout[:80]!r})")
    # A folder sealed as a whole is walked to its end while the time allows. Here the walk's first bound is three
    # files, and the one file that the search's filter lets through lies behind seven others
    for i in range(6):
        (proj / f"data/test/a{i}.csv").write_text("x\n")
    (proj / "data/test/zz").mkdir()
    (proj / "data/test/zz/deep.txt").write_text("x\n")
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "nn_guard.WALK, nn_guard.WALK_S = 3, float(sys.argv[2])\n"
            "sys.exit(nn_guard.main([]))")

    def bounded(command, secs):
        r = sh([PY, "-c", code, str(proj / ".claude/hooks"), str(secs)], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)},
               inp=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(proj), "session_id": "t"}))
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout.strip() else None

    got = [bounded("grep -rn --include='*.txt' x .", 5), bounded("grep -rn --include='*.py' x .", 5),
           bounded("grep -rn --include='*.py' x .", 0)]
    check(got == ["ask", None, "ask"],  # was: [None, None, None], the walk ended at its bound without a word
          f"guard: a filtered search is asked about when a sealed file beyond the walk's first bound passes its "
          f"filter, passes when none does, and is asked about when the time ends before the sealed folder does ({got})")
    # A seal with a wildcard is walked as long, and a walk that the time cuts short counts as a read
    cfgp = proj / ".claude/nn-training.json"
    kept = cfgp.read_text()
    cfgp.write_text(json.dumps(dict(json.loads(kept), sealed_paths=["data/*/labels.csv"])))
    got = [bounded("grep -rn --include='*.py' x .", 5), bounded("grep -rn --include='*.py' x .", 0),
           bounded("grep -rn --include='*.py' x sub", 0), bounded("grep -rn --include='*.csv' x .", 5)]
    cfgp.write_text(kept)
    check(got == [None, "ask", None, "ask"],  # was: [None, None, None, None] where the sealed file lay behind the bound
          f"guard: with a wildcard seal a filtered search passes when the walk ends and no sealed file passes the "
          f"filter, is asked about when the time ends first, and needs no walk in a folder without sealed files ({got})")
    # Sealed data in a folder outside the project, named from the project or by its full path: the guard refuses what
    # reads it under either name, and expctl finds its files, which a campaign of the loop hashes at every iteration
    vault = (proj.parent / "held.vault").resolve()
    (vault / "sub").mkdir(parents=True)
    (vault / "labels.csv").write_text("id,label\n1,1\n")
    (vault / "sub/more.csv").write_text("id,label\n2,0\n")
    got, pats = [], ["../held.vault/**", vault.as_posix() + "/**"]
    for pat in pats:
        cfgp.write_text(json.dumps(dict(json.loads(kept), sealed_paths=[pat])))
        got.append([guard(tool, ti)[0] for tool, ti in (
            ("Bash", {"command": "cat ../held.vault/labels.csv"}),
            ("Bash", {"command": f"cat {vault.as_posix()}/labels.csv"}),
            ("Read", {"file_path": str(vault / "sub/more.csv")}),
            ("Bash", {"command": "cd .. && cat held.vault/labels.csv"}),
            ("Bash", {"command": "cp -r ../held.vault data/copy"}),
            ("Grep", {"pattern": "1", "path": "../held.vault"}),
            ("Bash", {"command": "cat train.py"}))])
    cfgp.write_text(kept)
    seek = ("import sys, json; sys.path.insert(0, sys.argv[1]); import expctl\nfrom pathlib import Path\n"
            "root, full = Path(sys.argv[2]), sys.argv[3]\n"
            "print(json.dumps([[sorted(str((root / f).resolve()) for f in expctl.files_matching(root, [p], 'runs'))\n"
            "                   for p in sys.argv[4:]], bool(expctl.path_matches(full, sys.argv[5:]))]))")
    r = sh([PY, "-c", seek, str(proj / ".claude/skills/nn-training/scripts"), str(proj), vault.as_posix() + "/sub/more.csv",
            *pats], cwd=proj)
    found = json.loads(r.stdout) if r.stdout.strip().startswith("[") else r.stderr[-300:]
    want = sorted(str(vault / f) for f in ("labels.csv", "sub/more.csv"))
    shutil.rmtree(vault)
    check(got == [["deny"] * 6 + [None]] * 2 and found == [[want, want], True],
          f"sealed data in a folder outside the project, named from the project or by its full path: the guard refuses "
          f"the calls that read it, and expctl finds its files under either name (was: with a full path the search "
          f"ended with an error, and on Linux and macOS the pattern matched no path) ({got} {found})")
    # The same with `~`, and a folder of the project named by its full path: the config's readers get one form of
    # the pattern, so the guard refuses the read and `expctl selftest` asks the guard about the place itself
    home = (proj.parent / "home").resolve()
    (home / "held.home").mkdir(parents=True)
    (home / "held.home/labels.csv").write_text("id,label\n1,1\n")
    env, got = {"HOME": str(home), "USERPROFILE": str(home)}, []
    for pat, at, short in (("~/held.home/**", home / "held.home/labels.csv", None),
                           ((proj / "data/test").as_posix() + "/**", proj / "data/test/labels.csv", "data/test/labels.csv")):
        cfgp.write_text(json.dumps(dict(json.loads(kept), sealed_paths=[pat])))
        probe = [c for c in jout(expctl(proj, "selftest", env=env))["checks"] if c["check"].startswith("guard denies reading")]
        got.append([guard("Read", {"file_path": str(at)}, env)[0], guard("Bash", {"command": f"cat {short or at.as_posix()}"}, env)[0],
                    [c["ok"] for c in probe]])
    cfgp.write_text(kept)
    shutil.rmtree(home)
    check(got == [["deny", "deny", [True]]] * 2,
          f"sealed data named with `~`, and a folder of the project sealed by its full path: the guard refuses what reads "
          f"it, and `expctl selftest` asks the guard about the place itself (was: with `~` it asked about a folder `~` in "
          f"the project, so the check failed and a campaign of the loop did not start) ({got})")
    if os.name != "nt":  # the project reached through a link, as under /tmp on macOS: the answers of its real path
        link = proj.parent / "by-link"
        link.symlink_to(proj, target_is_directory=True)
        got = []
        for root, cwd, at in ((link, link, ""), (link, proj, ""), (proj, link, ""), (proj, proj, f"{link}/")):
            for command in (f"cat {at}data/test/labels.csv", f"echo x > {at}eval/metrics.py"):
                r = sh([PY, str(root / ".claude/hooks/nn_guard.py")], cwd=cwd, env={"CLAUDE_PROJECT_DIR": str(root)},
                       inp=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd),
                                       "session_id": "t"}))
                got.append(json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout.strip() else None)
        link.unlink()
        check(got == ["deny", "ask"] * 4,
              f"guard: a project reached through a link gets the answers of its real path, whether the link is in "
              f"the project folder's name, in the session's folder or in the command ({got})")
    r = sh([PY, "-c", code, str(proj / ".claude/hooks"), "0"], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)},
           inp=json.dumps({"tool_name": "Write", "cwd": str(proj), "session_id": "t", "tool_input": {
               "file_path": "load.py", "content": "a = open('sub/a.txt')\nb = open('sub/b.txt')\n"}}))
    check('"ask"' in r.stdout and "could look up" in r.stdout,  # was: the words after the first 300 passed unread
          f"guard: an edit with more path-like words than it can look up in its time is asked about ({r.stdout[:90]!r})")
    # A wildcard's matches behind the first GLOB are read as well. Here GLOB is 0, so every match is one of those
    for i in range(3):
        (proj / f"a{i}/test").mkdir(parents=True)
        (proj / f"a{i}/test/labels.csv").write_text("y\n")
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "nn_guard.GLOB, nn_guard.WALK_S = 0, float(sys.argv[2])\n"
            "sys.exit(nn_guard.main([]))")
    got = [bounded("cat */test/labels.csv", 5), bounded("cat a*/test/labels.csv", 5), bounded("cat a*/test/labels.csv", 0)]
    check(got == ["deny", None, "ask"],  # was: [None, None, None] once 200 other files matched the wildcard first
          f"guard: a wildcard is read to its last match: a sealed file behind the others is refused, the others alone "
          f"pass, and it asks when its time ends first ({got})")
    for i in range(3):
        shutil.rmtree(proj / f"a{i}")
    shutil.rmtree(proj / "data/test/zz")
    for i in range(6):
        (proj / f"data/test/a{i}.csv").unlink()
    log = (proj / ".claude/state/guard.log").read_text().splitlines()
    check(len(log) >= 10 and json.loads(log[-1])["decision"] in ("ask", "deny"), "guard writes audit log")
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "for i in range(100): nn_guard.append_line(sys.argv[2], {'w': sys.argv[3], 'i': i, 'pad': 'x' * (i * 7 % 40)})")
    ps = [subprocess.Popen([PY, "-c", code, str(proj / ".claude/hooks"), str(tmp / "same-moment.jsonl"), str(w)])
          for w in range(8)]
    ends, whole = [p.wait() for p in ps], set()
    for line in (tmp / "same-moment.jsonl").read_text(encoding="utf-8").splitlines():
        try:
            whole.add((json.loads(line)["w"], json.loads(line)["i"]))
        except (ValueError, KeyError, TypeError):
            pass
    check(ends == [0] * 8 and len(whole) == 800,
          f"guard log lines that eight processes write at the same moment all survive ({len(whole)} of 800)")
    wp = tmp / "walks"  # three sealed patterns that all look in the whole project: one walk, not three
    (wp / "b/cache").mkdir(parents=True)
    (wp / ".claude").mkdir()
    (wp / ".claude/nn-training.json").write_text(json.dumps(
        {"sealed_paths": ["**/held/**", "**/*held-out*", "**/cache/*.npz"]}))
    for name in ("held-out.txt", "b/cache/y.npz", "b/plain.py"):
        (wp / name).write_text("x\n")
    (wp / ".gitignore").write_text("held-out.txt\n")
    subprocess.run(["git", "init", "-q"], cwd=wp, check=True)
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "seen, walk = [], nn_guard.walk\n"
            "nn_guard.walk = lambda top: seen.append(top) or walk(top)\n"
            "ctx = nn_guard.Ctx({'tool_name': 'Grep', 'tool_input': {}, 'cwd': sys.argv[2]})\n"
            "print(json.dumps([nn_guard.reaches_sealed(ctx, sys.argv[2], (), None, rg) for rg in (True, False)]"
            " + [len(seen)]))")
    got = jout(sh([PY, "-c", code, str(proj / ".claude/hooks"), str(wp)], cwd=wp, env={"CLAUDE_PROJECT_DIR": str(wp)}))
    check(got == ["**/cache/*.npz", "**/*held-out*", 2],
          f"guard: a search of the whole project walks it once for all its sealed patterns, and a sealed file that "
          f"ripgrep skips does not hide another pattern's file ({got})")
    for i in range(9):  # with b, ten folders for one wildcard: more than the guard walks one by one
        (wp / f"a{i}").mkdir()
    r = sh([PY, str(proj / ".claude/hooks/nn_guard.py")], cwd=wp, env={"CLAUDE_PROJECT_DIR": str(wp)}, inp=json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": "grep -rn x [ab]*"}, "cwd": str(wp), "session_id": "t"}))
    check('"ask"' in r.stdout, f"guard: a wildcard over more folders than it walks one by one is checked at the "
                               f"folder that holds them all ({r.stdout[:80]!r})")
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "seen, walk, c = [], nn_guard.walk, '; '.join([\"grep -rn --include='*.py' x .\"] * 30)\n"
            "nn_guard.walk = lambda top: seen.append(top) or walk(top)\n"
            "ctx = nn_guard.Ctx({'tool_name': 'Bash', 'tool_input': {'command': c}, 'cwd': sys.argv[2]})\n"
            "print(json.dumps([nn_guard.check_bash(ctx, c), len(seen)]))")
    got = jout(sh([PY, "-c", code, str(proj / ".claude/hooks"), str(wp)], cwd=wp, env={"CLAUDE_PROJECT_DIR": str(wp)}))
    check(got == [[], 1], f"guard: a search that a line repeats thirty times is looked up on disk once ({got})")
    code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "nn_guard.LIMIT = 0.5\n"
            "nn_guard.check_path_tool = lambda *a: time.sleep(40)\n"
            "sys.exit(nn_guard.main([]))")
    t0 = time.monotonic()
    r = sh([PY, "-c", code, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}, inp=json.dumps(
        {"tool_name": "Read", "tool_input": {"file_path": "train.py"}, "cwd": str(proj), "session_id": "t"}))
    check('"ask"' in r.stdout and "could not finish" in r.stdout and time.monotonic() - t0 < 30,  # was: no answer at all
          f"guard: a check that takes longer than the guard allows itself ends as a question, instead of running "
          f"into the hook's time limit ({r.stdout[:80]!r} after {time.monotonic() - t0:.0f} s)")
    log = proj / ".claude/state/guard.log"
    logged = log.read_text(encoding="utf-8").splitlines()[-1] if log.exists() else ""
    check("could not finish checking" in logged,
          f"guard: that question is in the project's guard log, as every answer that is no allow ({logged[-100:]!r})")
    # The guard's seconds begin before its input is read (3 December 2026): input that does not end is refused when
    # they are over. There is nothing to ask about, and it is the input that says whether a question would reach a
    # person. (Was: the timer started when the input had been read, so such a hook gave no answer.)
    # That refusal comes before the project's folder is found and leaves no line in a log: the hook stands in a
    # folder of its own here, which stays empty
    quiet = tmp / "no-input"
    quiet.mkdir()
    p = subprocess.Popen([PY, "-c", code, str(proj / ".claude/hooks")], cwd=quiet,
                         env=dict(os.environ, CLAUDE_PROJECT_DIR=str(quiet)),
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    t0 = time.monotonic()
    try:
        p.wait(timeout=30)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
    out, said, took = p.stdout.read(), p.stderr.read(), time.monotonic() - t0
    for f in (p.stdin, p.stdout, p.stderr):
        f.close()
    left = sorted(x.name for x in quiet.iterdir())
    check(p.returncode == 2 and '"deny"' in out and "had not ended" in said and took < 30 and not left,
          f"guard: input that does not end is refused when the guard's seconds are over, by the exit code and with "
          f"the reason (was: no answer, to the hook's own time limit), and that refusal, given before the project's "
          f"folder is found, writes no log into the folder the hook stands in ({p.returncode}, {out[:80]!r} after "
          f"{took:.0f} s, {left})")
    # Where the input is read and the project's folder is not found when the seconds are over (a folder on a server
    # that does not answer), the timer asks, as it does for a check that takes too long, and leaves no line in a
    # log either: the hook stands in a folder of its own again
    code_far = ("import sys, time; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
                "nn_guard.LIMIT = 0.5\n"
                "nn_guard.find_root = lambda payload: time.sleep(40)\n"
                "sys.exit(nn_guard.main([]))")
    far = tmp / "far-root"
    far.mkdir()
    t0 = time.monotonic()
    r = sh([PY, "-c", code_far, str(proj / ".claude/hooks")], cwd=far, env={"CLAUDE_PROJECT_DIR": str(far)}, inp=json.dumps(
        {"tool_name": "Read", "tool_input": {"file_path": "train.py"}, "cwd": str(far), "session_id": "t"}))
    left = sorted(x.name for x in far.iterdir())
    check(r.returncode == 0 and '"ask"' in r.stdout and "could not finish" in r.stdout and not left
          and time.monotonic() - t0 < 30,
          f"guard: a project folder that is not found in the guard's seconds ends as a question (was: no answer, to "
          f"the hook's own time limit), and that question writes no log into the folder the hook stands in "
          f"({r.returncode}, {r.stdout[:80]!r} after {time.monotonic() - t0:.0f} s, {left})")
    # Where the timer's answer cannot be given, the call is refused by the exit code, and the check gives no answer
    # after it (3 December 2026). Was: the timer's thread ended there with the answer taken, and the check gave its
    # own when it ended: here an allow, three seconds on
    code_late = ("import sys, threading, time; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
                 "nn_guard.LIMIT, respond = 0.5, nn_guard.respond\n"
                 "def broken(*a, **k):\n"
                 "    if threading.current_thread() is not threading.main_thread():\n"
                 "        raise RuntimeError('made by the test')\n"
                 "    return respond(*a, **k)\n"
                 "nn_guard.respond = broken\n"
                 "nn_guard.check_path_tool = lambda *a: time.sleep(3) or []\n"
                 "sys.exit(nn_guard.run([]))")
    t0 = time.monotonic()
    r = sh([PY, "-c", code_late, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)},
           inp=json.dumps({"tool_name": "Read", "tool_input": {"file_path": "train.py"}, "cwd": str(proj), "session_id": "t"}))
    check(r.returncode == 2 and not r.stdout.strip() and "internal error" in r.stderr and time.monotonic() - t0 < 30,
          f"guard: where the timer's answer cannot be given, the call is refused by the exit code, with the error's "
          f"name as the reason, and no answer follows from the check ({r.returncode}, {r.stdout[:80]!r}, "
          f"{r.stderr[:60]!r} after {time.monotonic() - t0:.0f} s)")
    # An error while the input is read or the project's folder looked for is a refusal alone: the answer is taken
    # before the error goes on, so the timer gives no question beside it (3 December 2026). The refusal's line is
    # written slowly here, so that the timer's moment falls into it
    code_err = ("import sys, time; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
                "nn_guard.LIMIT = 0.5\n"
                "def lost(payload):\n    raise OSError('made by the test')\n"
                "nn_guard.find_root = lost\n"
                "class Slow:\n"
                "    def write(self, s):\n        time.sleep(2)\n        return sys.__stderr__.write(s)\n"
                "    def flush(self):\n        sys.__stderr__.flush()\n"
                "sys.stderr = Slow()\n"
                "sys.exit(nn_guard.run([]))")
    r = sh([PY, "-c", code_err, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)},
           inp=json.dumps({"tool_name": "Read", "tool_input": {"file_path": "train.py"}, "cwd": str(proj), "session_id": "t"}))
    check(r.returncode == 2 and not r.stdout.strip() and "internal error" in r.stderr,
          f"guard: an error before the check begins is a refusal by the exit code, and the timer gives no question "
          f"beside it ({r.returncode}, {r.stdout[:80]!r}, {r.stderr[:80]!r})")
    # A row of these tests that got that question from a machine that stood still for a moment is asked once more
    # (guard_sh(), 2 December 2026). A guard that is slow on a row gives the question both times and fails as before
    slow_row = ("import os, sys\n"
                "n = len(open(sys.argv[1]).read()) if os.path.exists(sys.argv[1]) else 0\n"
                "open(sys.argv[1], 'a').write('x')\n"
                "if n < int(sys.argv[2]):\n"
                "    print('the guard could not finish checking this call in 12 seconds')")
    row_notes, row_names = [], ("asked-once", "asked-twice", "asked-never")
    row_outs = [guard_sh([PY, "-c", slow_row, str(tmp / n), late], note=row_notes.append, cwd=proj).stdout.strip()
                for n, late in zip(row_names, "190")]
    row_got = [row_outs[0], "could not finish" in row_outs[1], row_outs[2], len(row_notes),
               [len((tmp / n).read_text()) for n in row_names]]
    check(row_got == ["", True, "", 2, [2, 2, 1]], f"tests: a guard row that got the timer's question is asked once "
          f"more and no further time, with a note, and a row with another answer is asked once ({row_got})")
    # The timer gives what the sets of rules that have ended by then have found (29 November 2026): each gives its
    # findings when it has read a call to its end. Was: its question alone, so the refusal that a read-only agent's
    # rules had found was not given where the other rules took the line past the limit, and a question about one of
    # a call's files was not asked where the check of the next one took that long.
    # (Three seconds for these two: what is found before the timer has to be found on a slow machine too)
    code = code.replace("LIMIT = 0.5", "LIMIT = 3")
    t0 = time.monotonic()
    r = sh([PY, "-c", code.replace("check_path_tool", "check_bash"), str(proj / ".claude/hooks")], cwd=proj,
           env={"CLAUDE_PROJECT_DIR": str(proj)}, inp=analyst)
    check('"deny"' in r.stdout and "Read-only agent" in r.stdout and time.monotonic() - t0 < 30,
          f"guard: a refusal that is found before the guard's time is up is given, not the timer's question "
          f"({r.stdout[:80]!r} after {time.monotonic() - t0:.0f} s)")
    first = ("seen = []\nnn_guard.check_path_tool = lambda *a: seen.append(1) or "
             "([(nn_guard.ASK, 'found for the first file')] if len(seen) == 1 else time.sleep(40))")
    t0 = time.monotonic()
    r = sh([PY, "-c", code.replace("nn_guard.check_path_tool = lambda *a: time.sleep(40)", first),
            str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}, inp=json.dumps(
        {"tool_name": "mcp__files__compare", "tool_input": {"path": "train.py", "file": "notes.md"}, "cwd": str(proj),
         "session_id": "t"}))
    check('"ask"' in r.stdout and "found for the first file" in r.stdout and "could not finish" in r.stdout
          and time.monotonic() - t0 < 30,
          f"guard: a question that is found before the guard's time is up is asked with the timer's "
          f"({r.stdout[:120]!r} after {time.monotonic() - t0:.0f} s)")
    t0 = time.monotonic()  # 120 KB. The search for each one's end ran to the text's end: 27 s, and then the timer's answer
    r = sh([PY, str(proj / ".claude/hooks/nn_guard.py")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}, timeout=300,
           inp=json.dumps({"tool_name": "PowerShell", "cwd": str(proj), "session_id": "t", "tool_input": {
               "command": "echo " + "<#" * 60000 + "\ncp train.py eval/metrics.py"}}))
    check('"ask"' in r.stdout and "frozen" in r.stdout and "could not finish" not in r.stdout,
          f"guard: a long line with many <# that nothing closes is read within the guard's own time, and what stands "
          f"behind them is asked about for what it does ({r.stdout[:80]!r} after {time.monotonic() - t0:.0f} s)")
    # 31 KB. With a piece for every escaped quote, every run of pieces was looked up as a path: the timer's answer
    got = guard("Bash", {"command": "curl -s -d \"{" + ",".join("\\\"k%d\\\":\\\"v\\\"" % i for i in range(2000))
                                    + "}\" http://localhost:1/x"})
    check(got[0] is None, f"guard: a long text with an escaped quote every few characters (a JSON body of 2,000 fields) "
                          f"is read within the guard's own time and passes ({str(got[1])[:80]!r})")
    # Lines with the word eval as an argument and a sign behind a backslash in a search's pattern (29 November 2026).
    # With such a sign anywhere on the line, each eval handed on all that followed it, to the text's end, and in each
    # such text every further eval did so again: 50 of these lines took the guard to the timer's answer after 12 s
    evals = ["python train.py --mode eval --ckpt runs/r%d/best.pt | grep \"loss\\|acc\"" % i for i in range(100)]
    got = guard("Bash", {"command": "\n".join(evals)})
    check(got[0] is None, f"guard: 100 lines that name eval as an argument, each with an escaped sign in a pattern, "
                          f"are read within the guard's own time and pass ({str(got[1])[:80]!r})")
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "print(json.dumps(nn_guard.inner_code(%r)))" % "\n".join(evals[:3]))
    got = jout(sh([PY, "-c", code, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}))
    check(got == ["--ckpt runs/r%d/best.pt" % i for i in range(3)],
          f"guard: the words that eval would run end with its command, at the line's own sign and at the line's end, "
          f"so each of three such lines hands on its own two words and nothing of the lines behind it ({got})")
    # Which of the line's evals stand where a command starts is found in one pass over the line, which marks each
    # such word; where the line cannot be read a second time (a quote that does not close), one search more
    # decides for all of them. With a search of the whole line for each eval, 3,000 such lines took a read-only
    # agent's rules to the timer's answer (the first form of this change). It waits for no clock: it counts the
    # passes and searches. And each eval counts by where it stands itself: in the first form one search decided
    # for all, so the first line's argument here was a text that a shell reads for certain, by the last line's eval
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "n, real, got = [0], nn_guard.SURE_OWN, []\n"
            "class Counted:\n"
            "    def search(self, c):\n"
            "        n[0] += 1\n"
            "        return real.search(c)\n"
            "    def sub(self, to, c):\n"
            "        n[0] += 1\n"
            "        return real.sub(to, c)\n"
            "nn_guard.SURE_OWN = Counted()\n"
            "for c in (%r * 2, %r * 200, %r + \"eval 'ls sub'\",\n"
            "          %r * 2 + 'echo \"it\\'s', %r * 200 + 'echo \"it\\'s'):\n"
            "    n[0], sure = 0, []\n"
            "    nn_guard.inner_code(c, [], sure)\n"
            "    got.append([n[0], sure])\n"
            "print(json.dumps(got))" % ((evals[0] + "\n",) * 5))
    got = jout(sh([PY, "-c", code, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}))
    check(got == [[1, []], [1, []], [1, ["ls sub"]], [2, []], [2, []]],
          f"guard: 200 lines that name eval as an argument are read as often as two for the evals where a command "
          f"starts, once (and once more where a quote does not close), and of the texts only that of an eval "
          f"that stands there is one that a shell reads for certain ({got})")
    # The words behind a flag are read only where an option follows it, and then as far as the third that is none.
    # Read for every flag and up to the sign that ends its command, they ran to the text's end on lines that no
    # sign ends: 3,000 lines of bash -c "..." took the main session 11.7 s (older than this change)
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "n, full, got = [0], nn_guard.re.fullmatch, []\n"
            "def counted(*a, **k):\n"
            "    n[0] += 1\n"
            "    return full(*a, **k)\n"
            "nn_guard.re.fullmatch = counted\n"
            "for line, k in (('bash -c \"cat sub/f%d.txt\"', 2), ('bash -c \"cat sub/f%d.txt\"', 200),\n"
            "                ('bash -c -- \"cat sub/f%d.txt\"', 200)):\n"
            "    n[0] = 0\n"
            "    texts = nn_guard.inner_code('\\n'.join(line % i for i in range(k)))\n"
            "    got.append([n[0], len(texts), texts[-1]])\n"
            "print(json.dumps(got))")
    got = jout(sh([PY, "-c", code, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}))
    check(got[1][0] == 100 * got[0][0] and got[2][0] < 20 * 200
          and [g[1:] for g in got] == [[2, "cat sub/f1.txt"], [200, "cat sub/f199.txt"], [798, "cat sub/f199.txt"]],
          f"guard: 200 lines that each hand a shell a text are read with as many looks at a word for each line as "
          f"two such lines, and with an option between the flag and the text (bash -c -- \"...\") with fewer than "
          f"20 for each line; the texts are the ones found before (with the option: the flag's next word and the "
          f"three behind it that are no option, 4 for each line but the last) ({got})")
    # A line with many words that set a variable (21 November 2026). For each of them the whole line was searched
    # twice, to know whether the line may run its text (1,500 lines of out7="sub/f7.txt"; cat "$out7": 10 s), and what
    # leads to a command was read on from every sign to the next blank (1,000 of a=1; without a blank: the timer's
    # answer after 12 s), and a row of variables set to nothing in as many ways as the row's words allow (30 of a=
    # with a blank, in front of echo 'x': the timer's answer). No row here waits for a clock: they count searches
    # and read where a match begins
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "n, re = [0, ''], nn_guard.re\n"
            "def counted(f):\n"
            "    def g(pattern, text, *a, **k):\n"
            "        n[0] += text == n[1]\n"
            "        return f(pattern, text, *a, **k)\n"
            "    return g\n"
            "re.search, re.finditer, got = counted(re.search), counted(re.finditer), []\n"
            "for c in ['; '.join('v%d=%d' % (i, i) for i in range(k)) + \"; c='rm x'; $c\" for k in (2, 200)] + [\n"
            "        \"c='ls sub'; d='ls data'; X= $c $d\",\n"
            "        \"c='ls sub'; X0= $c \" + ' '.join('X%d= $a%d' % (i, i) for i in range(1, 300))]:\n"
            "    n[:] = [0, c]\n"
            "    got.append([nn_guard.inner_code(c), n[0]])\n"
            "print(json.dumps(got))")
    got = jout(sh([PY, "-c", code, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}))
    check(got[0][0] == got[1][0] == ["rm x"] and got[0][1] == got[1][1],
          f"guard: a line that sets 200 variables is searched as often as one that sets two for the variables it may "
          f"run, and the text of the one it runs (c='rm x'; $c) is found among them ({got[:2]})")
    check(got[2][0] == ["ls sub", "ls data"],
          f"guard: where a command's start reads in two ways (X= $c $d runs $c with an empty X, or $d with X set to "
          f"$c), both variables count as ones that the line may run ({got[2]})")
    check(got[3][0] == ["ls sub"] and got[3][1] < 10,
          f"guard: a place where a command starts that reads in 300 ways (X0= $c X1= $a1 ... X299= $a299) is not "
          f"searched once for each of them, and the variable that the few searches did not come to ($c, the "
          f"shortest way) is found by a search of its own ({got[3]})")
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import nn_guard as g\n"
            "print(json.dumps([p.search(c).start() for p, c in ((g.WRITE_CMDS, 'a=1;b=2 touch x'), (g.FORMATS, "
            "'a=1;b=2 black .'), (g.EXTRACT, 'a=1;b=2 tar -xf x.tar'), (g.HERE_RUN, 'a=1\\nb=2 sh <<EOF'), "
            "(g.WRITE_CMDS, 'a=1; touch x'))]))")
    got = jout(sh([PY, "-c", code, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}))
    check(got == [3, 3, 3, 4, 3],
          f"guard: a search that asks whether a command stands in a line finds it from the last sign or line break "
          f"in front of it (a=1;b=2 touch x: from the ;, and so with a blank behind the sign, a=1; touch x), where "
          f"the search from the line's beginning read each variable's value on to the next blank ({got})")
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import nn_guard as g\n"
            "print(json.dumps([g.WRITE_CMDS.search(c).start() for c in ('a=\\nb= touch x', 'a=\\nb touch x', "
            "'a=\\n touch x')]))")
    got = jout(sh([PY, "-c", code, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}))
    check(got == [3, 0, 3],
          f"guard: such a search takes the blank behind a variable's = only in front of a word that sets no variable "
          f"(a= and then b= touch x is found from b=, a variable of its own; a= and then b touch x from a=, as a set "
          f"to b) and never in front of another blank (a= and then a line that begins with a blank: touch x is found "
          f"from that line), so a row of variables set to nothing (a= b= c= ...) is read in one way, where each word "
          f"was a variable or the value of the one before it and 30 of them in front of echo 'x' took the guard past "
          f"its limit ({got})")
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "class Counted:\n"
            "    def __init__(self, p):\n"
            "        self.p, self.n = p, 0\n"
            "    def __getattr__(self, name):\n"
            "        self.n += 1\n"
            "        return getattr(self.p, name)\n"
            "names, got = ('CD', 'QUOTED_COMMAND', 'COMMAND_WORD', 'FORMATS_EACH', 'HERE_RUN_EACH'), []\n"
            "for name in names:\n"
            "    setattr(nn_guard, name, Counted(getattr(nn_guard, name, None)))\n"
            "for c in (\"a=1;b=2 echo 'x' > out.txt; python train.py\",\n"
            "          \"cd sub && 'ls' > out.txt; black .; sh <<< 'ls'\"):\n"
            "    ctx = nn_guard.Ctx({'tool_name': 'Bash', 'tool_input': {'command': c}, 'cwd': sys.argv[2]})\n"
            "    for name in names:\n"
            "        getattr(nn_guard, name).n = 0\n"
            "    nn_guard.check_readonly('Bash', {'command': c}), nn_guard.check_bash(ctx, c)\n"
            "    got.append([getattr(nn_guard, name).n for name in names])\n"
            "print(json.dumps(got))")
    got = jout(sh([PY, "-c", code, str(proj / ".claude/hooks"), str(proj)], cwd=proj,
                  env={"CLAUDE_PROJECT_DIR": str(proj)}))
    check(got[0] == [0] * 5 and all(got[1]),
          f"guard: the patterns that read all that leads to a command (for a cd's folder, a command word in quotes, a "
          f"formatter's arguments, a here-string) are not used on a line that holds none of these, and each is used "
          f"on a line that holds them all ({got})")
    # The search in front of named() read the word too, and began inside quoted texts, where the word ran on over the
    # quoted texts behind it: 3,000 lines of echo "runs/r${i}_7" "logs/$i-7.txt" went to the timer's question for a
    # read-only agent (the first reading of this change, 21 November 2026)
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import nn_guard as g\n"
            "loop = 'for i in 1 2; do echo \"r${i}\" \"x\"; done'\n"
            "m = [getattr(g, 'WORD_ANY', g.COMMAND_WORD).search(c) for c in (loop, \"a=1;'touch' x\")]\n"
            "print(json.dumps([m[0] and m[0].span(), m[1] and m[1].span(), g.named(loop) == loop,\n"
            "                  g.named(loop.replace('echo', \"'ec'ho\")) == loop]))")
    got = jout(sh([PY, "-c", code, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}))
    check(got == [[25, 26], [3, 4], True, True],
          f"guard: the search that says whether a line may hold a command word in quotes reads up to where such a "
          f"word would begin and not the word (a=1;'touch' x: it ends in front of 'touch'), so at a place inside a "
          f"quoted text (the {{ of \"r${{i}}\" in a loop's line) it stops as well, where the word ran on over the "
          f"quoted texts behind it and a long loop took the square of its length; the line's words are named as "
          f"they were, a word put together from quoted pieces ('ec'ho) too ({got})")
    # Each reading of a line looked every word up on disk again: a here-document with a script of 1,500 lines (69 KB)
    # took 23 s on Windows, the timer's answer (10 s before the readings of 17 November 2026, 8 s with one lookup)
    # The same file as a path object costs no lookup and by its full name one; a `~` word is the home's file; a lookup
    # that failed (a server that does not answer) is not kept: it gives the path unresolved and is made again
    code = ("import json, os, sys, pathlib; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "ctx = nn_guard.Ctx({'tool_name': 'Bash', 'tool_input': {'command': 'x'}, 'cwd': sys.argv[2]})\n"
            "asked, resolve = [], pathlib.Path.resolve\n"
            "def counted(p, strict=False):\n"
            "    asked.append(p.name)\n"
            "    if p.name == 'gone.py':\n"
            "        raise OSError('no answer')\n"
            "    return resolve(p, strict)\n"
            "pathlib.Path.resolve = counted\n"
            "first = {str(ctx._abs('metrics.py')) for _ in range(30)}\n"
            "same = [str(ctx._abs(p)) in first for p in (pathlib.Path('metrics.py'), str(ctx.cwd / 'metrics.py'))]\n"
            "home = ctx._abs('~/nn-x') == resolve(pathlib.Path(os.path.expanduser('~/nn-x')))\n"
            "gone = [ctx._abs('gone.py') == ctx.cwd / 'gone.py' for _ in range(2)]\n"
            "ctx.cwd = ctx.cwd / 'eval'\n"
            "print(json.dumps([len(first), same, home, gone, str(ctx._abs('metrics.py')) in first, len(asked)]))")
    got = jout(sh([PY, "-c", code, str(proj / ".claude/hooks"), str(proj)], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}))
    check(got == [1, [True, True], True, [True, True], False, 6],
          f"guard: a word that a line names thirty times is looked up on disk once, and once more from another working "
          f"folder, where it is another file; a lookup that failed is made again ({got})")
    # the two spellings of that reading: one piece with the text around it, and a piece of its own, as on 17 November
    # 2026, from the first text on that a command substitution reaches out of, across the quote or past the text's
    # end (from there on the pairs of the reading and the shell's may part ways, and neither is the shell's word)
    # The other ways in which one is found to reach (named when that was read): backticks, a ${ } without its }, one
    # behind a } that is not its own, an apostrophe that a $( ) leaves open. And the form is kept per form of the line:
    # with a here-document inside the $( ), the reading without the document's quotes has no such text
    opens = ['echo "`echo \\"x\\"`"', 'echo "${x#\\"}"', 'echo "a} ${x#\\"}"', 'echo "$(echo it\'s) \\" b"',
             'echo "$(cat <<EOF\nit\'s \\"x\\"\nEOF\n)"']
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import nn_guard\n"
            "print(json.dumps([nn_guard.readings(c)[0] for c in %r]))" % (
                ['echo "a \\" b"', 'echo "$(echo \\"x\\")"', 'echo "a \\" b" "$(echo "x")" "c \\" d"']
                + [c + ' "p \\" q"' for c in opens],))
    got = jout(sh([PY, "-c", code, str(proj / ".claude/hooks")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)}))
    check("echo 'a \" b'" in got[0] and 'echo "$(echo "\'"\'"x"\'"\'")"' in got[1] and "'\"x\")'" not in "".join(got[1])
          and 'echo \'a " b\' "$(echo "x")" "c "\'"\'" d"' in got[2] and "'c \" d'" not in "".join(got[2]),
          f"guard: an escaped quote in \"...\" is read as one piece with the text around it, and as a piece of its own "
          f"where a command substitution reaches across it, and in the texts behind one that it reaches out of ({got})")
    day17, fewest = [[any(r.endswith(end) for r in g) for g in got[3:]] for end in (' "p "\'"\'" q"', " 'p \" q'")]
    check(day17 == [True] * 5 and fewest == [False] * 4 + [True],
          f"guard: backticks, a ${{ }} and a $( ) that an apostrophe leaves open reach across an escaped quote too, and "
          f"the text behind keeps the form of 17 November; a form of the line in which nothing reaches takes the other "
          f"({got[3:]})")

    # 7. session hook
    r = sh([PY, str(proj / ".claude/hooks/nn_session_status.py")], cwd=proj, env={"CLAUDE_PROJECT_DIR": str(proj)},
           inp=json.dumps({"source": "compact", "session_id": "t"}))
    o = json.loads(r.stdout)["hookSpecificOutput"]
    check(o["hookEventName"] == "SessionStart" and "compacted" in o["additionalContext"] and "RUNNING" in o["additionalContext"],
          "session hook injects status after compaction")
    check(len(o["additionalContext"]) <= 2500, f"session context bounded ({len(o['additionalContext'])} chars)")
    print("\n--- sample session context ---\n" + o["additionalContext"])

    # 8. the skill's references: dated, refreshable, and listed in SKILL.md
    import re
    refs = sorted((KIT / ".claude/skills/nn-training/references").glob("*.md"))
    heads = {p.name: "\n".join(p.read_text(encoding="utf-8").splitlines()[:8]) for p in refs}
    bad = [n for n, h in heads.items()
           if not (re.search(r"^Checked: \d{4}-\d{2}-\d{2}\b", h, re.M) and re.search(r"^Refresh: \S", h, re.M))]
    check(len(refs) >= 10 and not bad, f"every reference starts with a Checked: date and a Refresh: line ({bad})")
    skill = (KIT / ".claude/skills/nn-training/SKILL.md").read_text(encoding="utf-8")
    check(all(f"references/{n}" in skill for n in heads), "SKILL.md points to every reference")
    # The stop that the skill advises has to end inside the time that an agent's shell gives one command. (Was until
    # 1 December 2026: `--wait 5m` with no word on a timeout. A shell tool's default is two minutes, and with no
    # supervisor left a stop waits kill_after_s by itself before its --wait begins: the shell ended it before its kill.
    # And until 2 December 2026 the row gave 5 minutes for every project: with a kill_after_s of 300 s or more the shell
    # ended the call before its kill, and from 240 s on before the end of a --wait that runs in full.)
    # The minute that the check asks for between the wait's end and the timeout is for the kill (taskkill may take 30 s),
    # the loop's last sleeps and Python's start.
    row = next((ln for ln in skill.splitlines() if "expctl stop <run>" in ln), "")
    stop_src = (KIT / ".claude/skills/nn-training/scripts/expctl.py").read_text(encoding="utf-8")
    grace = re.search(r'"kill_after_s": (\d+)', stop_src)
    wait, limit = re.search(r"--wait (\d+)s\b", row), re.search(r"`timeout` (\d+)\b", row)
    plus = re.search(r"`kill_after_s` plus (\d+) minutes, which is (\d+) minutes with the default", row)
    check(bool(grace and wait and limit and plus) and int(wait.group(1)) + 60 <= int(plus.group(1)) * 60
          and int(limit.group(1)) / 1000 == int(grace.group(1)) + int(plus.group(1)) * 60 == int(plus.group(2)) * 60 <= 600
          and f"`kill_after_s` ({grace.group(1)} s by default, and for a configured 0)" in row
          and f'else cfg.get("kill_after_s") or {grace.group(1)})' in stop_src and "a shorter `--kill-after`" in row,
          "SKILL.md's stop advice fits an agent's shell: the row gives the timeout as kill_after_s plus minutes that "
          "its wait ends within with a minute to spare, names the default kill_after_s as the default and as what a "
          "configured 0 gives, as the controller reads it, names that sum for the default as the timeout in minutes and "
          "in the tool's number, one that a shell tool takes, and a shorter --kill-after for a shell that takes none so long")

    # 9. the final evaluation: single-use, with a receipt
    (proj / "eval/final.py").write_text(FINAL)
    cfgp, receipt = proj / ".claude/nn-training.json", proj / ".claude/state/final-eval/receipt.jsonl"
    cfg = json.loads(cfgp.read_text())

    def final_cmd(program):
        cfg["final_eval_commands"] = [f"NN_UNSEAL_TEST=1 {program} eval/final.py"]
        cfgp.write_text(json.dumps(cfg, indent=1))

    final_cmd("no-such-program-xyz")
    r = expctl(proj, "final-eval")
    check(r.returncode == 2 and "not found" in jout(r)["error"] and not receipt.exists(),
          "final-eval: a program that does not exist is refused before a use is recorded")
    final_cmd(f'"{PY}"')
    r = expctl(proj, "final-eval", "--", "--ckpt", "runs/x/best.pt; cat data/test/labels.csv")
    check(r.returncode == 2 and "without a shell" in jout(r)["error"] and not receipt.exists(),
          "final-eval: shell syntax among the arguments is refused before a use is recorded")
    r = expctl(proj, "final-eval", "--", "--ckpt", "runs/x y/best.pt")
    out, lines = jout(r), receipt.read_bytes().splitlines()
    rows = [json.loads(x) for x in lines]
    seen = json.loads(out["output_tail"].strip().splitlines()[-1])
    check(r.returncode == 0 and out["ok"] and out["use"] == 1 and seen["argv"] == ["--ckpt", "runs/x y/best.pt"]
          and seen["unseal"] == "1" and os.path.samefile(seen["cwd"], proj),
          f"final-eval: the configured command runs from the project root with its variable and the arguments ({seen})")
    check([x["event"] for x in rows] == ["start", "end"] and rows[0]["prev"] == ""
          and rows[1]["prev"] == hashlib.sha256(lines[0]).hexdigest() and rows[0]["args"] == ["--ckpt", "runs/x y/best.pt"]
          and rows[0]["source_hash"] and rows[1]["exit_code"] == 0
          and rows[1]["output_sha256"] == hashlib.sha256((proj / rows[0]["log"]).read_bytes()).hexdigest(),
          "final-eval: the receipt holds a chained start and end row with the code state and the hash of the output")
    journal = (proj / "experiments/JOURNAL.md").read_text(encoding="utf-8")
    check("final evaluation, use 1" in journal and rows[0]["log"] in journal, "final-eval: the journal names the use and its log")
    check(rows[0].get("frozen_hash") == jout(expctl(proj, "hash"))["frozen_hash"]
          and f"frozen files {str(rows[0].get('frozen_hash'))[:12]}" in journal,
          "final-eval: the receipt and the journal name the frozen files the test set was scored under")
    r = expctl(proj, "final-eval")
    check(r.returncode == 2 and "single-use" in jout(r)["error"] and len(receipt.read_bytes().splitlines()) == 2,
          "final-eval: a second use is refused and nothing is recorded")
    reason = "the first use scored the wrong checkpoint"
    r = expctl(proj, "final-eval", "--again", reason, "--", "--fail")
    out, rows = jout(r), [json.loads(x) for x in receipt.read_bytes().splitlines()]
    check(r.returncode == 1 and out["use"] == 2 and out["exit_code"] == 3 and len(rows) == 4 and rows[2]["reason"] == reason
          and rows[3]["exit_code"] == 3 and rows[2]["log"] != rows[0]["log"]
          and f"Reason given for this further use: {reason}" in (proj / "experiments/JOURNAL.md").read_text(encoding="utf-8"),
          "final-eval: --again runs a further use, records the reason and passes the command's exit code on")
    shared, key = proj / ".git/nn-training-final-eval.jsonl", lambda x: (x["event"], x["use"], x["ts"])
    lines = shared.read_bytes().splitlines()
    kept = [json.loads(x) for x in lines]
    check([key(x) for x in kept] == [key(x) for x in rows] and all(x["sub"] == "" for x in kept)
          and [x["prev"] for x in kept] == [""] + [hashlib.sha256(x).hexdigest() for x in lines[:-1]],
          "final-eval: every row of the receipt is also kept, chained, in git's common folder")
    shared.unlink()  # as an earlier version left it: the receipt alone
    wt = tmp / "wt"  # another checkout of the same repository, with the same test split
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(wt)], cwd=proj, check=True)
    (wt / ".claude/nn-training.json").write_text(cfgp.read_text())
    r = expctl(wt, "final-eval")
    check(r.returncode == 2 and jout(r).get("uses") == 2 and not (wt / ".claude/state/final-eval").exists(),
          "final-eval: the uses of every checkout of the repository count, so a worktree gets no first use of its own")
    check([key(json.loads(x)) for x in shared.read_bytes().splitlines()] == [key(x) for x in rows],
          "final-eval: rows that the shared copy lacks are added to it from the receipts")
    (wt / "eval").mkdir(exist_ok=True)
    (wt / "eval/final.py").write_text(FINAL)
    r = expctl(wt, "final-eval", "--again", "a look from the worktree")
    subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=proj, check=True)
    r2 = expctl(proj, "final-eval")
    check(r.returncode == 0 and jout(r)["use"] == 3 and not wt.exists() and r2.returncode == 2 and jout(r2).get("uses") == 3,
          "final-eval: a use made in a worktree still counts after the worktree was removed (was: its receipt left with it)")
    receipt.write_bytes(b'{"event": "end"}\n')
    r = expctl(proj, "final-eval")
    check(r.returncode == 2 and "edited" in jout(r)["error"], "final-eval: a receipt whose chain is broken counts as used")
    # two that start at the same moment both find no earlier use: one runs, the other gives way (was: both ran)
    (tmp / "race").mkdir()
    race = setup(tmp / "race")
    (race / "eval/final.py").write_text(FINAL)
    rcfg = json.loads((race / ".claude/nn-training.json").read_text())
    (race / ".claude/nn-training.json").write_text(json.dumps(dict(
        rcfg, final_eval_commands=[f'NN_UNSEAL_TEST=1 "{PY}" eval/final.py']), indent=1))
    code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import expctl\n"
            "while time.time() < float(sys.argv[2]): pass\n"
            "sys.exit(expctl.main(['--root', sys.argv[3], 'final-eval']))\n")
    go = str(time.time() + 3)
    ps = [subprocess.Popen([PY, "-c", code, str(race / ".claude/skills/nn-training/scripts"), go, str(race)], cwd=race,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for _ in range(2)]
    said = [p.communicate(timeout=120)[0] for p in ps]
    rr = [json.loads(x) for x in (race / ".claude/state/final-eval/receipt.jsonl").read_bytes().splitlines()]
    ran = [x for x in rr if x["event"] == "end" and x.get("exit_code") == 0]
    check(sorted(p.returncode for p in ps) == [0, 2] and len(ran) == 1 and "single-use" in "".join(said),
          f"final-eval: of two started at the same moment one runs and the other gives way ({[p.returncode for p in ps]}, "
          f"{sum(x['event'] == 'start' for x in rr)} start rows, {len(ran)} ran)")
    # Launches at the same moment: four of the same command, then four commands for the same GPU. One of each four
    # starts and the others give way, as they do one after the other (was: each looked at the runs before another had
    # left the record of its process, found nothing, and all four started)
    code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import expctl\n"
            "while time.time() < float(sys.argv[2]): pass\n"
            "sys.exit(expctl.main(['--root', sys.argv[3], 'launch', '--snapshot', 'none', *sys.argv[4:]]))\n")

    def at_once(*each):  # one launch per list of arguments, all at the same moment -> their exit codes, the runs started
        go = str(time.time() + 3)
        ps = [subprocess.Popen([PY, "-c", code, str(race / ".claude/skills/nn-training/scripts"), go, str(race), *a],
                               cwd=race, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for a in each]
        said = [p.communicate(timeout=300)[0] for p in ps]
        return (sorted(p.returncode for p in ps),
                [rid for p, x in zip(ps, said) if p.returncode == 0 for rid in re.findall(r'"run_id": "([^"]+)"', x)[:1]])
    nap = "import time; time.sleep(120)"
    same, same_runs = at_once(*[["--name", "same", "--", PY, "-c", nap]] * 4)
    gpu, gpu_runs = at_once(*[["--name", f"gpu{i}", "--gpus", "7", "--", PY, "-c", nap + f"  # {i}"] for i in range(4)])
    for rid in same_runs + gpu_runs:
        expctl(race, "stop", rid, "--kill-after", "0s", "--wait", "30s")
    check(same == [0, 4, 4, 4] and gpu == [0, 5, 5, 5],
          f"of four launches of the same command at the same moment one starts and three give way as duplicates, and of "
          f"four commands for the same GPU one starts (was: all four started, each having looked at the runs before "
          f"another had left its record) (exit codes {same}; {gpu})")
    # A run that a launch has made and whose supervisor has left no record yet counts for the next launch during
    # its first minute, as an active run does: the launch's own look for that record ends after five seconds, and
    # a supervisor that was slower let the next launch pass. Made by hand here: a manifest and nothing else
    slow = race / rcfg.get("runs_dir", "runs") / "20261203-000000-slow-0000"
    slow.mkdir(parents=True)
    held = []
    for age in (0, 61):
        (slow / "manifest.json").write_text(json.dumps({"run_id": slow.name, "launched_by": "expctl", "gpus": ["6"],
                                                        "cmd": ["x"], "created_ts": time.time() - age}))
        r = expctl(race, "launch", "--snapshot", "none", "--name", "after", "--gpus", "6", "--", PY, "-c", nap)
        held.append((r.returncode, slow.name in r.stdout))
        if r.returncode == 0:
            expctl(race, "stop", jout(r)["run_id"], "--kill-after", "0s", "--wait", "30s")
    check(held == [(5, True), (0, False)],
          f"a run that was launched within the last minute and has no record of a process yet holds its GPU against "
          f"the next launch, and one that is older does not (exit code, whether the answer names it: {held})")
    # The wait for the launches' lock has an end: a launch that finds it held for longer goes on without it, so one
    # that hangs holds up no other for good. Asked of the lock itself with a wait of half a second, held by another
    # handle of the same process, in a process of its own: a wait without end would hang there and not here
    code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import expctl\n"
            "from pathlib import Path\n"
            "with expctl.locked(Path(sys.argv[2])):\n"
            "    t = time.monotonic()\n"
            "    with expctl.locked(Path(sys.argv[2]), wait=0.5):\n"
            "        print(round(time.monotonic() - t, 2))\n")
    try:
        took = float(sh([PY, "-c", code, str(race / ".claude/skills/nn-training/scripts"), str(tmp / "held.lock")],
                        cwd=race, timeout=90).stdout.strip() or -1)
    except subprocess.TimeoutExpired:
        took = None
    check(took is not None and 0.5 <= took < 30,
          f"a wait for a lock that was given seconds ends after them and the caller goes on without the lock, as a "
          f"launch does after two minutes (waited {took} s for a lock held elsewhere, with 0.5 s given; None: no end)")
    # A launch whose supervisor cannot be started, or whose supervisor's log cannot be opened, leaves the run's exit
    # record: the run reads as failed with that reason, and the same command on the same GPU can be launched at
    # once. Without the record the folder would count as a run that is being launched, and would hold both for a
    # minute with nothing running: the second of these launches would be refused for the first one's folder
    code = ("import builtins, sys; sys.path.insert(0, sys.argv[1]); import expctl\n"
            "real = expctl.subprocess.Popen\n"
            "def popen(cmd, *a, **kw):\n"
            "    if '_supervise' in cmd:\n"
            "        raise OSError(12, 'a stand-in: no supervisor can be started')\n"
            "    return real(cmd, *a, **kw)\n"
            "def opened(path, *a, **kw):\n"
            "    if str(path).endswith('supervisor.log'):\n"
            "        raise OSError(13, 'a stand-in: the log cannot be opened')\n"
            "    return builtins.open(path, *a, **kw)\n"
            "if sys.argv[3] == 'log':\n    expctl.open = opened\n"
            "else:\n    expctl.subprocess.Popen = popen\n"
            "sys.exit(expctl.main(['--root', sys.argv[2], 'launch', '--snapshot', 'none', *sys.argv[4:]]))\n")
    args, left = ["--name", "nosup", "--gpus", "5", "--", PY, "-c", nap], []
    for how in ("supervisor", "log"):
        r1 = sh([PY, "-c", code, str(race / ".claude/skills/nn-training/scripts"), str(race), how, *args], cwd=race)
        try:  # an answer that is no JSON, or one that names no run, is a row that fails below
            made = json.loads(r1.stdout).get("run_dir")
        except ValueError:
            made = None
        run = jout(expctl(race, "status", "--run", Path(made).name)) if made else {}
        left.append((r1.returncode, run.get("state"), str(run.get("reason"))[:60]))
    r2 = expctl(race, "launch", "--snapshot", "none", *args)
    if r2.returncode == 0:
        expctl(race, "stop", jout(r2)["run_id"], "--kill-after", "0s", "--wait", "30s")
    check([x[:2] for x in left] == [(7, "failed")] * 2 and r2.returncode == 0
          and "could not start supervisor" in left[0][2] and "could not open the supervisor's log" in left[1][2],
          f"a launch whose supervisor cannot be started, or whose supervisor's log cannot be opened, leaves a run that "
          f"reads as failed with that reason, and the same command can be launched again at once (exit code, state "
          f"and reason of each: {left}; the next launch's exit code: {r2.returncode})")

    compare_tests(tmp, proj)
    status_tests(tmp, proj)

    # cleanup live runs
    for x in (active, live):
        expctl(proj, "stop", x["run_id"], "--wait", "20s", timeout=40)
    env_tests(tmp)  # in a project of its own, and after the cleanup: a fault in it leaves no run alive
    print("\nRESULT:", "ALL PASS" if not FAILS else f"{len(FAILS)} FAILURES")
    for f in FAILS:
        print("  -", f)
    return 1 if FAILS else 0


OPTUNA_STUB = r'''
class _L:
    WARNING = 30
    @staticmethod
    def set_verbosity(v): pass
logging = _L()
class _State:
    def __init__(self, n): self.name = n
class _Dir:
    def __init__(self, n): self.name = n
class _T:
    def __init__(self, number, state, value=None, params=None, ua=None):
        self.number, self.state, self.value = number, _State(state), value
        self.params, self.user_attrs, self.system_attrs = params or {}, ua or {}, {}
class _Study:
    directions = [_Dir("MAXIMIZE")]
    user_attrs = {"contract": "v1: val/acc max, 20 epochs"}
    def get_trials(self, deepcopy=False):
        return [_T(0, "COMPLETE", 0.8, {"lr": 1e-3}), _T(1, "COMPLETE", 0.85, {"lr": 3e-4}, {"run_dir": "runs/s-t0001"}),
                _T(2, "FAIL", ua={"fail_reason": "OOM"}), _T(3, "RUNNING")]
    @property
    def best_trial(self):
        return max([t for t in self.get_trials() if t.state.name == "COMPLETE"], key=lambda t: t.value)
def get_all_study_names(storage): return ["s"]
def load_study(study_name, storage): return _Study()
'''

if __name__ == "__main__":
    sys.exit(main())
