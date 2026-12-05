#!/usr/bin/env python3
"""Tests of the remote module (nnremote.py) and of `expctl resume`, against a stand-in for `ssh HOST`
(tests/fake_ssh.py) and a stand-in for the `hf` CLI (tests/fake_hf.py).
No network, no account, no GPU, no money. Run: python tests/test_remote.py   (about two minutes)"""
import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
import fake_hf  # noqa: E402
import test_kit as tk  # noqa: E402
import test_ports as tp  # noqa: E402

KIT, PY = tk.KIT, sys.executable
SCRIPTS = ".claude/skills/nn-training/scripts"
sys.path.insert(0, str(KIT / SCRIPTS))
import nnremote  # noqa: E402

FAILS = []
ENV = {}
TOKEN, SECRET, DOTENV = "tok-4f1d9a7c2b", "sec-83be61c0aa", "env-5c7e22d914"  # values that must not leak
TRAIN = r'''
import hashlib, json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(here, ".claude", "skills", "nn-training", "scripts"))
from runlog import RunLog
steps, mode = int(sys.argv[1]), (sys.argv[2] if len(sys.argv) > 2 else "ok")
tok = os.environ.get("NN_TEST_TOKEN")
with RunLog(config={"steps": steps}, total_steps=steps, metric="val/acc", direction="maximize", heartbeat_every=0.2) as rl:
    start = 0
    if rl.resume_from is not None and (rl.resume_from / "ckpt.json").exists():
        start = json.loads((rl.resume_from / "ckpt.json").read_text())["step"] + 1
    rl.path("seen.json").write_text(json.dumps({
        "start": start, "token_sha": hashlib.sha256(tok.encode()).hexdigest() if tok else None,
        "other_secret": "NN_LOCAL_SECRET" in os.environ,
        "files": {n: os.path.exists(os.path.join(here, n)) for n in
                  (".env", "data/train.csv", "data/test/labels.csv", "extra/notes.txt", "eval/metrics.py")}}))
    for step in range(start, steps):
        time.sleep(0.05)
        rl.log(step, **{"train/loss": 1.0 / (1 + step), "val/acc": step / steps})
        tmp = rl.path("ckpt.json.tmp")
        tmp.write_text(json.dumps({"step": step}))
        for _ in range(200):
            try:
                os.replace(tmp, rl.path("ckpt.json"))
                break
            except PermissionError:  # Windows: the file is being read for the mirror at this moment
                time.sleep(0.02)
        rl.checkpoint(rl.path("ckpt.json"), step=step)
        if mode != "deaf" and rl.should_stop():
            break
print("done", flush=True)
'''


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)
    return bool(cond)


def remote(proj, *args, env=None, timeout=90):
    return tk.sh([PY, str(proj / SCRIPTS / "nnremote.py"), *args], cwd=proj, env=dict(ENV, **(env or {})), timeout=timeout)


def parsed(r):
    try:
        return json.loads(r.stdout)
    except ValueError:
        print("STDOUT:", r.stdout[-1500:], "\nSTDERR:", r.stderr[-1500:])
        return {"ok": False, "error": "no JSON"}


def launch(proj, *args, env=None):
    return parsed(remote(proj, "launch", *args, env=env))


def state(proj, rid):
    return tk.jout(tk.expctl(proj, "status", "--run", rid))["state"]


def until(proj, rid, states, timeout=45):
    tk.wait_for(lambda: state(proj, rid) in states, timeout=timeout, every=0.3)
    return state(proj, rid)


def read(path):
    v = nnremote.expctl.read_json(path)
    return v if isinstance(v, dict) and "_error" not in v else {}


def step_of(d):
    return read(d / "ckpt.json").get("step", -1)


def ended(d, timeout=45):
    """The exit record of a mirror, written when its controller has torn down and settled."""
    tk.wait_for(lambda: (d / "exit.json").exists(), timeout=timeout)
    return read(d / "exit.json")


def stop(proj, rid):
    return tk.jout(tk.expctl(proj, "stop", rid, "--wait", "40s", timeout=70))


def deaf_stop(proj, on, *more):
    """A run that does not end when it is asked to, under a configured kill_after_s of 60 s, stopped with
    `--kill-after 4s`. Returns the run's id, the seconds from the stop to the mirror's exit record, and that record."""
    path = proj / ".claude/nn-training.json"
    was = path.read_text(encoding="utf-8")
    path.write_text(json.dumps(dict(json.loads(was), kill_after_s=60), indent=1), encoding="utf-8")
    try:
        out = launch(proj, "--name", "deaf" + on, "--on", on, *more, "--", "{python}", "train_remote.py", "100000", "deaf")
        rid, d = out.get("run_id"), proj / "runs" / str(out.get("run_id"))
        tk.wait_for(lambda: step_of(d) >= 3, timeout=40)
        t = nnremote.time.monotonic()
        tk.expctl(proj, "stop", rid, "--kill-after", "4s", "--wait", "40s", timeout=70)
        ex = ended(d, 90)
        return rid, nnremote.time.monotonic() - t, ex
    finally:
        path.write_text(was, encoding="utf-8")


def ledger(proj, rid):
    return [r for r in nnremote.ledger(proj) if r["run"] == rid]


def set_remote(proj, tmp, on_finish=None, **over):
    fake = [PY, str(TESTS / "fake_ssh.py")]
    cfg = json.loads((proj / ".claude/nn-training.json").read_text(encoding="utf-8"))
    cfg["remote"] = dict({
        "cap_usd": None, "env": ["NN_TEST_TOKEN"], "files": ["extra/notes.txt"], "poll_s": 0.3, "unreachable_s": 3,
        "price_url": (tmp / "prices.json").as_uri(),
        "targets": {
            "box": dict({"type": "ssh", "exec": fake, "dir": str(tmp / "remote"), "python": PY},
                        **({"on_finish": on_finish} if on_finish else {})),
            "paid": {"type": "ssh", "exec": fake, "dir": str(tmp / "remote"), "python": PY, "usd_per_hour": 2.0},
            "hf": {"type": "hfjobs", "hf": [PY, str(TESTS / "fake_hf.py")], "flavor": "a10g-small",
                   "image": "python:3.12", "bucket": "tester/nn-runs", "python": PY, "usd_per_hour": 0.5,
                   "copy_every_s": 0.3}}}, **over)
    (proj / ".claude/nn-training.json").write_text(json.dumps(cfg, indent=1), encoding="utf-8")


def make_project(tmp):
    proj = tk.setup(tmp)
    (proj / "train_remote.py").write_text(TRAIN)
    (proj / "extra").mkdir()
    (proj / "extra/notes.txt").write_text("named for the remote run\n")
    (proj / ".env").write_text(f"API_KEY={DOTENV}\n")
    with open(proj / ".gitignore", "a") as f:
        f.write(".env\nextra/\n")
    (tmp / "remote").mkdir()
    (tmp / "remote/keep.txt").write_text("not the harness's to remove\n")
    bucket = tmp / "hf/buckets/tester/nn-runs"
    bucket.mkdir(parents=True)
    (bucket / "keep.txt").write_text("not the harness's to remove\n")
    (tmp / "prices.json").write_text(json.dumps([{"name": "cpu-basic", "unitCostMicroUSD": 167},
                                                 {"name": "a10g-small", "unitCostMicroUSD": 16667}]))
    set_remote(proj, tmp)
    return proj


def unit_tests(tmp):
    print("== units ==")
    rows = [{"event": "reserve", "run": "a", "usd": 2.0}, {"event": "settle", "run": "a", "usd": 0.5},
            {"event": "reserve", "run": "b", "usd": 1.0}]
    check(nnremote.committed(rows) == 1.5, "committed dollars = what ended runs were charged + open reservations in full")
    # how the controller of a run is started, and with the same word the run itself on a target of the ssh kind
    how, sub = [], nnremote.subprocess

    class Sub:  # the module, with the start replaced
        def __getattr__(self, name):
            return (lambda a, **kw: how.append(kw)) if name == "Popen" else getattr(sub, name)
    (tmp / "controller-start").mkdir()
    nnremote.subprocess = Sub()
    try:
        nnremote.spawn_controller(tmp, tmp / "controller-start")
    finally:
        nnremote.subprocess = sub
    want = {"creationflags": 0x08000000 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
    flags = [{k: v for k, v in h.items() if k in ("creationflags", "start_new_session")} for h in how]
    check(flags == [want] and nnremote.DETACH == want,
          "the controller of a remote run, and the run on a target of the ssh kind, are started as a run's supervisor "
          "is: in a session of their own, and on Windows in a process group of their own with a console that has no "
          "window (was, on Windows: with no console, so that under a virtual environment's python.exe a terminal "
          f"window stood on the screen for as long as each ran) ({flags}, {nnremote.DETACH})")
    # launches and controllers book at the same moment. On Windows two appends could land on one offset: a row
    # was lost (a reservation the cap then did not count) or torn (and a torn line refuses every paid start)
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import nnremote; from pathlib import Path\n"
            "for i in range(100): nnremote.book(Path(sys.argv[2]), event='reserve', run=sys.argv[3] + '-' + str(i), "
            "usd=0.01, pad='x' * (i * 7 % 40))")
    ps = [subprocess.Popen([PY, "-c", code, str(KIT / SCRIPTS), str(tmp / "same-moment"), str(w)]) for w in range(8)]
    ends = [p.wait() for p in ps]
    try:
        booked = nnremote.ledger(tmp / "same-moment")
    except nnremote.Refuse as e:
        booked = [{"run": str(e)}]
    check(ends == [0] * 8 and len({r["run"] for r in booked}) == 800 and abs(nnremote.committed(booked) - 8) < 1e-6,
          f"ledger rows that eight processes book at the same moment all survive ({len(booked)} of 800, {booked[0]['run'][:60]})")
    # Two launches reserve at the same moment, and together they exceed the cap. A launch holds the ledger's lock
    # from its read to its write, so the rival here is a writer that got no lock (expctl.locked gives up after
    # about 3 s on Windows, and not every file system has one): its row lands behind this launch's read, or behind
    # its write. The ledger's order decides: the earlier row holds, the later launch gives way. In the third case
    # this launch's own row is not in the ledger when it looks again
    real_ledger, got = nnremote.ledger, []
    rival = (json.dumps({"event": "reserve", "run": "rival", "usd": 0.8}) + "\n").encode()
    for where in ("before", "after", "lost"):
        looks = []

        def racing(root):
            looks.append(root)  # a launch looks three times: before the lock, under it, and after its own row
            at = (len(looks), where)
            if at == (3, "after"):
                with open(nnremote.ledger_path(root), "ab") as f:
                    f.write(rival)
            rows = [] if at == (3, "lost") else real_ledger(root)
            if at == (2, "before"):
                with open(nnremote.ledger_path(root), "ab") as f:
                    f.write(rival)
            return rows
        nnremote.ledger = racing
        try:
            got.append(nnremote.reserve(tmp / ("race-" + where), {"cap_usd": 1.0}, "mine", "t", 0.8, 1))
        except nnremote.Refuse as e:
            got.append("gave way" if "same moment" in str(e) else "not booked" if "did not reach" in str(e) else str(e))
        nnremote.ledger = real_ledger
    left = [nnremote.committed(nnremote.ledger(tmp / ("race-" + where))) for where in ("before", "lost")]
    check(got == ["gave way", 0.8, "not booked"] and abs(left[0] - 0.8) < 1e-9 and left[1] == 0,
          f"of two reservations at the same moment the earlier row holds and the later gives way, and a launch whose "
          f"own row is missing from the ledger starts nothing (was: it went on) ({got}, {left})")
    # Three launches at the same moment, $4, $4 and $1 against a cap of $5. Each one's look at the ledger takes
    # 0.3 s, so that without the lock all three have read before one writes
    code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import nnremote; from pathlib import Path\n"
            "read = nnremote.ledger\n"
            "def slow(root):\n    rows = read(root)\n    time.sleep(0.3)\n    return rows\n"
            "nnremote.ledger = slow\n"
            "try:\n    nnremote.reserve(Path(sys.argv[2]), {'cap_usd': 5.0}, sys.argv[3], 't', float(sys.argv[4]), 1)\n"
            "except nnremote.Refuse:\n    sys.exit(3)")
    ps = [subprocess.Popen([PY, "-c", code, str(KIT / SCRIPTS), str(tmp / "three"), run, usd])
          for run, usd in (("a", "4"), ("b", "4"), ("c", "1"))]
    ends = [p.wait() for p in ps]
    three = nnremote.ledger(tmp / "three")
    check(sorted(ends[:2]) == [0, 3] and ends[2] == 0 and abs(nnremote.committed(three) - 5) < 1e-9
          and [r["event"] for r in three] == ["reserve", "reserve"],
          f"of three launches at the same moment one large one reserves and the small one beside it (was: the small "
          f"one was refused in three rounds of four, although it fitted) ({ends}, {three})")
    counted = type("Drv", (), {"since": nnremote.time.monotonic() - 36})  # its controller has counted 36 s
    check(nnremote.used_s({"started_ts": 2000.0}, counted, 1000.0) >= 36 and nnremote.used_s({}, counted, 1000.0) == 0
          and nnremote.used_s({"started_ts": 964.0}, object(), 1000.0) == 36,
          "a clock that was set back during a run does not shorten the time booked: the controller's own count holds")
    # reserved 5 s, lasted 10 s by the controller's count, 2 s by a clock that was set back 8 s on the way
    late = type("Drv", (), {"since": nnremote.time.monotonic() - 10, "pull": lambda self: {"alive": False}})()
    over = {"remote": {"started_ts": nnremote.time.time() - 2, "hours": 5 / 3600}}
    check(nnremote.follow(late, tmp, over, {"poll_s": 0.01, "unreachable_s": 5}, {}, {"stop": False}, 0.0)[0]
          == nnremote.USED_UP,
          "a job that ended after its reserved time has used it up, although the clock was set back during the run "
          "(was: taken for a job that was taken away, and resumed as a new one)")
    # A stop's own --kill-after counts for a remote run: the controller waits that long before it kills, and hands
    # the seconds to the target with the request. (Was until 2 December 2026: the configuration's kill_after_s on
    # both sides, whatever the stop named.) The target here stays alive until it is killed
    real = nnremote.time

    class Stepped:  # the system's clock, set forward by 100 s once the stop is taken; the clock that is never set
        monotonic, sleep = staticmethod(real.monotonic), staticmethod(real.sleep)

        def __init__(self, calls):
            self.calls = calls

        def time(self):
            return real.time() + (100 if self.calls else 0)

    def stopped(name, req, configured, later=None, signal=False, step=False, rem=None, full=False, race=None, slow=None,
                seen=None):
        """`req` with a time of its own is a request that the folder held at the controller's start, and `seen` is
        what the controller's read of it gave where that is not `req`."""
        d, calls, t, todo, late = tmp / ("grace-" + name), [], real.time(), [later] if later else [], [slow] if slow else []
        ctl, flag = nnremote.expctl, {"stop": (req is None or signal) and not (race or slow)}
        read_json, write = ctl.read_json, ctl.write_json_atomic
        d.mkdir()
        if req is not None:
            write(d / "stop.json", dict({"requested_ts": t}, **req))

        def pull(self):
            if late:  # a pull of half a second, and the stop comes at its end
                real.sleep(0.5)
                write(d / "stop.json", dict({"requested_ts": real.time()}, **late.pop()))
            if todo and calls:  # a second stop, once the first was taken
                write(d / "stop.json", dict(todo.pop(), requested_ts=real.time()))
            # ten seconds at most, so that a controller which never kills fails the check and does not hold the pass
            return {"alive": not any(c[0] == "kill" for c in calls) and real.monotonic() - m < 10}

        def racing(p):  # the stop writes its request and signals while the controller reads the file
            was = read_json(p)
            if race and not flag["stop"]:
                write(d / "stop.json", dict(race, requested_ts=real.time()))
                flag["stop"] = True
            return was

        def no_room(*a):
            raise OSError(28, "No space left on device")
        m = real.monotonic()
        drv = type("Drv", (), {"pull": pull, "stop": lambda self, grace=None: calls.append(("stop", grace)),
                               "kill": lambda self: calls.append(("kill", real.monotonic() - m))})()
        nnremote.time, ctl.read_json, ctl.write_json_atomic = Stepped(calls) if step else real, racing, no_room if full else write
        try:
            why = nnremote.follow(drv, d, {"remote": rem or {}}, {"poll_s": 0.02, "unreachable_s": 5},
                                  {"kill_after_s": configured}, flag, t - 1, seen or req)[0]
        except Exception as e:  # a row that fails, and the checks behind this one still run
            why = f"the controller ended with {type(e).__name__}"
        finally:
            nnremote.time, ctl.read_json, ctl.write_json_atomic = real, read_json, write
        left, got = read(d / "stop.json"), {c[0]: c[1] for c in reversed(calls)}  # the first stop and the first kill
        return [why, got.get("stop", "no stop"), round(got.get("kill", -1), 2), "kill_after_s" in left,
                left.get("requested_ts", 0) >= t - 1]
    got = [stopped("short", {"kill_after_s": 0.4}, 8), stopped("none", {}, 0.4), stopped("long", {"kill_after_s": 1.0}, 0.05),
           stopped("signal", None, 0.3), stopped("second", {"kill_after_s": 8}, 8, later={"kill_after_s": 0.2}),
           stopped("nan", {"kill_after_s": float("nan")}, 0.3), stopped("text", {"kill_after_s": "9"}, 0.3),
           stopped("older", {"kill_after_s": 0, "requested_ts": real.time() - 100}, 0.4, signal=True),
           stopped("stepped", {"kill_after_s": 0.6}, 8, step=True),
           stopped("race", None, 8, race={"kill_after_s": 0.4}), stopped("full", None, 0.3, full=True),
           stopped("over", {"kill_after_s": 8}, 0.3, rem={"started_ts": real.time() - 100, "hours": 1 / 3600}),
           stopped("more", {"kill_after_s": 0.2}, 8, later={"kill_after_s": 0.6}),
           stopped("slow", None, 8, slow={"kill_after_s": 0.3}),
           stopped("back", None, 8, slow={"kill_after_s": 0.3, "requested_ts": real.time() - 100}),
           stopped("anew", {"kill_after_s": 0, "requested_ts": real.time() - 50}, 8,
                   slow={"kill_after_s": 0.3, "requested_ts": real.time() - 100}),
           stopped("notime", {"kill_after_s": 0, "requested_ts": float("nan")}, 0.4, signal=True),
           stopped("ahead", {"kill_after_s": 0, "requested_ts": real.time() + 100}, 0.4, signal=True),
           stopped("unread", {"kill_after_s": 0, "requested_ts": real.time() - 100}, 0.4, signal=True,
                   seen={"_error": "PermissionError: [Errno 13] Permission denied"})]
    want = [(0.4, 0.4, True, True), (None, 0.4, False, True), (1.0, 1.0, True, True), (None, 0.3, False, True),
            (8.0, 0.2, True, True), (None, 0.3, True, True), (None, 0.3, True, True), (None, 0.4, False, True),
            (0.6, 0.6, True, True), (0.4, 0.4, True, True), (None, 0.3, False, False), (8.0, 0.3, True, True),
            (0.2, 0.6, True, True), (0.3, 0.7, True, True), (0.3, 0.7, True, False), (0.3, 0.7, True, False),
            (None, 0.4, False, True), (None, 0.4, False, True), (None, 0.4, False, True)]
    check(all(g[:2] + g[3:] == ["stop requested", w[0], w[2], w[3]] and w[1] <= g[2] < w[1] + 5 for g, w in zip(got, want)),
          "a stop's own --kill-after is what the controller of a remote run waits before it kills, under a longer "
          "configured kill_after_s and over a shorter one, and what it hands to the target with the request; a stop "
          "that names none, one that came by a signal and one whose value is no finite number get the configured "
          "seconds; a second stop that names a shorter one cuts the wait, and one that names a longer one makes the "
          "controller wait longer, while the target keeps what it was handed; a request from before the controller's start "
          "gives a later stop by a signal nothing of its own and is written anew; a system clock that is set forward "
          "during the wait does not cut it; a stop whose signal comes while the controller reads the request keeps what "
          "it names; a request that cannot be written here does not end the controller; and past the run's reserved "
          "time a stop's own seconds count up to the configured ones; and the seconds of a stop that comes during a "
          "pull of half a second count from the stop, not from the pull's start; and a request that was written after the "
          "controller's start is taken with what it names where its time reads as older than that start, as after a "
          "clock that was set back, in a folder that held no request and in one that held one from before, whose time "
          "reads as later than the new one's; while a "
          "request from before stays one from before where its time is no number, where its time reads as later than "
          "the start, and, by its time, where the controller's read of it at the start failed "
          "(was: the configured seconds, whatever the stop "
          "named, on the system's clock) (what the target got, the seconds to the kill, the request's value kept, its "
          f"time: {[g[1:] for g in got]})")
    # a run that has used up its reserved time is killed at once, also where a stop that names a long wait comes then
    # (the target here outlives the first kill, and the stop comes between the two)
    used, acts, t = tmp / "grace-used", [], real.time()
    used.mkdir()

    def pull_used(self):
        acts.append("pull")
        if acts.count("pull") == 2:
            nnremote.expctl.write_json_atomic(used / "stop.json", {"requested_ts": real.time(), "kill_after_s": 8})
        return {"alive": acts.count("kill") < 2 and real.monotonic() - m < 10}
    drv = type("Drv", (), {"pull": pull_used, "stop": lambda self, grace=None: acts.append("stop"),
                           "kill": lambda self: acts.append("kill")})()
    m = real.monotonic()
    why = nnremote.follow(drv, used, {"remote": {"started_ts": t - 100, "hours": 1 / 3600}},
                          {"poll_s": 0.02, "unreachable_s": 5}, {"kill_after_s": 0.05}, {"stop": False}, t - 1)[0]
    check(why == nnremote.USED_UP and acts[:4] == ["pull", "kill", "pull", "kill"] and "stop" not in acts
          and real.monotonic() - m < 5,
          "a run past its reserved time is killed at once, and a stop that comes then and names a wait of its own does "
          f"not put the next kill off ({why}, {acts[:6]}, {real.monotonic() - m:.2f} s)")

    # a stop whose call to the target fails goes to it again at the next round, until one call got through or the
    # kill is due; one that did not come back in its time is not made again
    def resent(name, errs):
        d, acts, m, errs = tmp / ("grace-" + name), [], real.monotonic(), list(errs)
        d.mkdir()
        # two seconds until the kill: the second round has to come within them, on a machine under load too
        nnremote.expctl.write_json_atomic(d / "stop.json", {"requested_ts": real.time(), "kill_after_s": 2})

        def stop(self, grace=None):
            acts.append("stop")
            err = errs.pop(0) if len(errs) > 1 else errs[0]  # the last one is what every later call gets
            if err:
                raise err
        def pull(self):
            acts.append("round")
            return {"alive": "kill" not in acts and real.monotonic() - m < 10}
        drv = type("Drv", (), {"pull": pull, "stop": stop, "kill": lambda self: acts.append("kill")})()
        try:
            why = nnremote.follow(drv, d, {"remote": {}}, {"poll_s": 0.02, "unreachable_s": 5}, {"kill_after_s": 8},
                                  {"stop": False}, real.time() - 1)[0]
        except Exception as e:  # a row that fails, and the checks behind this one still run
            why = f"the controller ended with {type(e).__name__}"
        return [why] + [a for a, b in zip(acts, [None] + acts) if a != b]  # rounds in which nothing was sent count once
    down = nnremote.Transport("remote command failed (exit 255): connection refused")
    got = [resent("refused", [down, None]), resent("nossh", [OSError(2, "no such program"), None]),
           resent("late", [subprocess.TimeoutExpired("ssh", 120), None]), resent("down", [down])]
    twice, last = ["stop requested", "round", "stop", "round", "stop"], ["round", "kill", "round"]
    check(got[:3] == [twice + last] * 2 + [twice[:3] + last] and got[3][:5] == twice and got[3][-4:] == ["stop"] + last
          and got[3].count("kill") == 1,
          "a stop whose call to the target fails is sent again at the next round, where the target refused it and "
          "where the call could not be made; one that did not come back in its time is not made again; and to a "
          "target that takes none it goes at every round up to the one of the kill, and neither in that round nor "
          "after it (was: one call, and a run that it did not reach was killed after the wait without having been "
          f"asked) ({[g[:8] for g in got[:3]]}, {got[3][-5:]}, {len(got[3])})")

    # a stop that comes while the job goes away: the run ends as stopped, which finish() does not start anew
    def vanish(name, req, signal=False, was=None):
        d, n, acts, flag = tmp / ("grace-" + name), [], [], {"stop": False}
        d.mkdir()
        if was:
            nnremote.expctl.write_json_atomic(d / "stop.json", was)

        def pull(self):
            n.append(1)
            if len(n) == 2:  # one round with the job alive, then the stop, and the job is not seen alive again
                if req is not None:
                    nnremote.expctl.write_json_atomic(d / "stop.json", dict({"requested_ts": real.time()}, **req))
                flag["stop"] = signal
            return {"alive": len(n) < 2}
        drv = type("Drv", (), {"pull": pull, "stop": lambda self, grace=None: acts.append("stop"),
                               "kill": lambda self: acts.append("kill")})()
        try:
            why = nnremote.follow(drv, d, {"remote": {}}, {"poll_s": 0.02, "unreachable_s": 5}, {"kill_after_s": 8},
                                  flag, real.time() - 1, was)[0]
        except Exception as e:  # a row that fails, and the checks behind this one still run
            why = f"the controller ended with {type(e).__name__}"
        return [why] + acts
    before = {"requested_ts": real.time() - 100}
    got = [vanish("file", {}), vanish("sig", None, signal=True), vanish("both", {"kill_after_s": 3}, signal=True),
           vanish("cut", None), vanish("held", None, was=before), vanish("anew2", {}, was=before)]
    check(got == [["stop requested"]] * 3 + [[nnremote.GONE]] * 2 + [["stop requested"]],
          "a stop that comes while the job goes away, by the request file alone, by a signal alone or by both, ends "
          "the run as stopped and not as cut off from outside, so that no automatic resume follows it, and nothing "
          "more is sent to a job that is gone; a job that goes away with no stop asked, or with only a request from "
          "before the controller's start in its folder, is cut off as before (was: the request was read only in a "
          f"round with the job alive, and a run with retries left was started anew after a stop) ({got})")

    # gone means not seen alive twice in a row: a single round without a sign of life does not count for a later one
    def flapped(name, alive):
        d, n = tmp / ("grace-" + name), []
        d.mkdir()
        drv = type("Drv", (), {"pull": lambda self: n.append(1) or {"alive": alive[min(len(n), len(alive)) - 1]}})()
        try:
            why = nnremote.follow(drv, d, {"remote": {}}, {"poll_s": 0.02, "unreachable_s": 5}, {}, {"stop": False}, 0)[0]
        except Exception as e:  # a row that fails, and the checks behind this one still run
            why = f"the controller ended with {type(e).__name__}"
        return why, len(n)
    got = [flapped("once", [False, True, True, False, False]), flapped("flap", [False, True] * 3 + [False]),
           flapped("first", [False])]
    check(got == [(nnremote.GONE, 5), (nnremote.GONE, 8), (nnremote.GONE, 2)],
          "a remote job counts as gone when two rounds in a row do not see it alive: a round that sees it alive "
          "starts the count anew (was: the count was never set back, and a job whose liveness check had failed once "
          f"was taken for gone at the next such round, killed, and with retries left started anew) ({got})")
    times = []
    me = type("Me", (), {"call": lambda self, *a, **k: times.append(k.get("timeout")), "d": tmp, "prefix": "b/r",
                         "man": {"remote": {"handle": {"job": "j"}}}})()
    nnremote.HfJobs.stop(me)
    nnremote.HfJobs.kill(me)
    check(times == [120] * 2,
          "a stop's and a kill's call to a target of the hfjobs type is given two minutes, as the ssh type's below "
          f"(was: an hour, in which the controller fetched nothing and watched no reserved time) ({times})")
    # the end of a run for which nothing was sent makes no call to the target
    torn = []
    drv = type("Drv", (), {"teardown": lambda self, state: torn.append(self.d.name), "where": "nowhere"})()
    for name, more in (("unsent", {}), ("partly", {"starting_ts": real.time()})):
        drv.d = tmp / ("grace-" + name)
        drv.d.mkdir()
        nnremote.finish(tmp, {}, {"targets": {}}, drv, drv.d, {"run_id": name, "created_ts": real.time(), "remote": dict(
            {"target": "box"}, **more)}, "stop requested", {}, {"stop": False})
    closed = [read(tmp / ("grace-" + n) / "exit.json").get("stopped_for") for n in ("unsent", "partly")]
    check(torn == ["grace-partly"] and closed == ["stop requested"] * 2,
          "a run that ends before anything was sent, as after a stop before the start, is closed without a call to "
          "the target, and one whose start had begun is torn down there as before (was: a teardown call in both "
          "cases, and a target that did not answer held the exit record back for as long as that call took) "
          f"({torn}, {closed})")
    asks = [{"kill_after_s": 7}, {"kill_after_s": 0}, {"kill_after_s": 2.5, "requested_ts": 1.0}, {}, None, [7], "7",
            {"kill_after_s": None}, {"kill_after_s": True}, {"kill_after_s": "7"}, {"kill_after_s": float("inf")},
            {"kill_after_s": float("nan")}, {"kill_after_s": 10 ** 400}, {"_error": "unreadable"}]
    def asked(a):  # an error is a row that fails, and the checks behind this one still run
        try:
            return nnremote.own_grace(a)
        except (ArithmeticError, TypeError, ValueError) as e:
            return type(e).__name__

    check([asked(a) for a in asks] == [7.0, 0.0, 2.5] + [None] * 11,
          "the seconds that a stop's request names are read as the supervisor reads them: a finite number counts, a 0 "
          "too, and a request that names none, is no object or names what is no finite number gives none, a whole "
          "number too large for a float among them (was: that one ended the reader with an error, the supervisor too)")
    box, lines, two = object.__new__(nnremote.Ssh), [], {"timeout": 120}
    box.py, box.tool, box.work, box.id = "py", "kit/", "w", "r1"
    box.call = lambda argv, **kw: lines.append(argv[6:] + [kw])
    for arg in ((), (7.5,), (0.0,), (-3.0,), (1e9,)):
        box.stop(*arg)
    box.kill()
    check(lines == [[two], ["--kill-after", "7.500s", two], ["--kill-after", "0.000s", two], ["--kill-after", "0.000s", two],
                    ["--kill-after", "1000000000.000s", two], ["--kill-after", "1s", two]]
          and [nnremote.expctl.parse_duration(ln[1], None) for ln in lines[1:]] == [7.5, 0.0, 0.0, 1e9, 1.0],
          "the stop that an ssh-type target gets names the stop's own --kill-after in a form that expctl reads, none "
          "where the stop named none, and one second for a kill, as before; and the call has two minutes, so that a "
          f"stop which waits on the target does not hold the controller for as long as it names ({lines})")
    # Amounts that are no finite number. No comparison with a NaN is true, so `--hours nan` passed every check and
    # booked a reservation of NaN dollars; after that the ledger's sum was NaN, which no cap refuses
    nan, inf, went = float("nan"), float("inf"), []
    for cap, rate, hours in ((1.0, 0.8, nan), (1.0, 0.8, inf), (nan, 0.8, 1), (inf, 0.8, 1), (1.0, nan, 1), (1.0, inf, 1)):
        try:
            went.append((cap, rate, hours, nnremote.reserve(tmp / "nonfinite", {"cap_usd": cap}, "r", "t", rate, hours)))
        except nnremote.Refuse:
            pass
    check(not went and not nnremote.ledger_path(tmp / "nonfinite").exists(),
          f"hours, a price or a cap that is NaN or infinite reserves nothing and leaves no ledger row (was: NaN hours or "
          f"a NaN price booked NaN dollars, which switched the cap off for every later launch; a NaN cap refused "
          f"nothing) ({went})")
    for row in ('{"event": "reserve", "run": "x", "usd": NaN}', '{"event": "settle", "run": "x", "usd": -5}'):
        p = nnremote.ledger_path(tmp / ("row" + str(len(went))))
        p.parent.mkdir(parents=True)
        p.write_text(row + "\n", encoding="utf-8")
        try:
            went.append(nnremote.reserve(p.parents[2], {"cap_usd": 1.0}, "r", "t", 0.8, 1))
        except nnremote.Refuse as e:
            went.append("not a ledger row" in str(e))
    check(went == [True, True], f"a ledger row whose amount is NaN or below zero refuses every paid start (was: the "
                                f"first switched the cap off, the second widened it) ({went})")
    ends, sync, led = [], os.fsync, nnremote.ledger_path(tmp / "synced")
    os.fsync = lambda fd: ends.append(led.read_bytes()[-1:])
    try:
        nnremote.book(tmp / "synced", event="reserve", run="r", usd=0.1)
    finally:
        os.fsync = sync
    check(ends == [b"\n"], f"a row of the money ledger is handed to the disk when it is written, whole, before the paid "
                           f"start that it reserves for (was: left to the system) ({ends})")
    joined = []
    for name, tail in (("row", b'{"event": "reserve", "run": "q", "usd": 0.2}'), ("part", b'{"event": "reserve", "run": "q", "us')):
        led = nnremote.ledger_path(tmp / ("endless-" + name))
        led.parent.mkdir(parents=True)
        led.write_bytes(b'{"event": "reserve", "run": "p", "usd": 0.1}\n' + tail)
        nnremote.book(tmp / ("endless-" + name), event="settle", run="p", usd=0.05)
        lines = led.read_bytes().splitlines()
        try:
            last = json.loads(lines[-1]).get("event")
        except ValueError:
            last = None
        try:
            said = round(nnremote.committed(nnremote.ledger(tmp / ("endless-" + name))), 4)
        except nnremote.Refuse as e:
            said = "line 2 of 3;" in str(e)
        joined.append((len(lines), lines[1] == tail, last, said))
    check(joined == [(3, True, "settle", 0.25), (3, True, "settle", True)],
          "a row that is booked behind a last line without its line end stands on a line of its own: behind a whole row "
          "the ledger reads on, with both rows counted, and behind a line that was cut off the refusal names that line "
          "(was: the new row stood on that line, which then was no row, so nothing paid started, and a row that settles "
          f"a run was lost in it) ({joined})")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name in ("../escape.txt", "/abs.txt", "manifest.json", "exit.json", "pid.json", "sub/../../up.txt",
                     "c:evil.txt", "ok/metrics.jsonl", nnremote.STATE):
            data = b'{"alive": true}' if name == nnremote.STATE else b"x"
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo("link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(link)
    buf.seek(0)
    dest = tmp / "unit" / "mirror"
    dest.mkdir(parents=True)
    got_state = nnremote.extract(buf, dest)
    got = sorted(p.relative_to(tmp / "unit").as_posix() for p in (tmp / "unit").rglob("*") if not p.is_dir())
    check(got == ["mirror/ok/metrics.jsonl"] and got_state == {"alive": True},
          f"an archive from the remote side cannot write outside the mirror, over its records, or links ({got})")
    run, store, seen = tmp / "unit2" / "run", tmp / "unit2" / "store", {}
    run.mkdir(parents=True)
    for name in ("ckpt.json", "exit.json", "metrics.jsonl"):
        (run / name).write_text(name, encoding="utf-8")
    (store / "metrics.jsonl").mkdir(parents=True)  # the store cannot take this file at the moment
    first = nnremote.copy_out(run, store, seen, last=True)
    early = (store / "remote-exit.json").exists()
    (store / "metrics.jsonl").rmdir()
    mid = nnremote.copy_out(run, store, seen) and not (store / "remote-exit.json").exists()
    check(first is False and not early and mid and nnremote.copy_out(run, store, seen, last=True) is True
          and (store / "remote-exit.json").read_text(encoding="utf-8") == "exit.json"
          and (store / "metrics.jsonl").read_text(encoding="utf-8") == "metrics.jsonl",
          "a job's exit record reaches the result store only in its last round, after every other file")
    sha = lambda b: hashlib.sha256(b).hexdigest()  # noqa: E731
    check(read(store / nnremote.SUMS) == {n: sha(n.encode()) for n in ("ckpt.json", "metrics.jsonl")},
          "the store lists the checksum of every file copied to it; the exit record, which comes last, is not in it")
    # a training script may remove a folder of its run directory at any moment, an old checkpoint for instance. The
    # listing with rglob raised FileNotFoundError before Python 3.12 when that happened while it listed, which ended
    # the helper of a rented job and with it the job. The kit's own temporary files stay out of the store; a file of
    # the training script's stays in, whatever its name
    run, store, seen, churning = tmp / "unit3" / "runs" / "r1", tmp / "unit3" / "store", {}, [1]
    run.mkdir(parents=True)
    (run / "metrics.jsonl").write_text("{}\n", encoding="utf-8")
    (run / ".heartbeat.json.1.abc123.tmp").write_text("{}", encoding="utf-8")
    (run / ".mine.tmp").write_text("{}", encoding="utf-8")

    def pack():  # the ssh side of the same listing: op_pack writes its archive to stdout
        real, sys.stdout = sys.stdout, argparse.Namespace(buffer=io.BytesIO())
        try:
            nnremote.op_pack(argparse.Namespace(work=str(tmp / "unit3"), id="r1", newer=0.0, sums=False))
            return sys.stdout.buffer.getvalue()
        finally:
            sys.stdout = real

    def churn():
        while churning:
            for i in range(5):
                try:
                    (run / f"ckpt-{i}" / "sub").mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass  # Windows: the folder of that name is still being removed
                shutil.rmtree(run / f"ckpt-{i}", ignore_errors=True)

    side = threading.Thread(target=churn)
    side.start()
    errs = []
    for listing in (lambda: nnremote.copy_out(run, store, seen), pack):
        try:
            for _ in range(300):
                listing()
            errs.append(None)
        except OSError as e:
            errs.append(repr(e))
    churning.clear()
    side.join()
    want = [".mine.tmp", "metrics.jsonl"]
    got = sorted(p.name for p in store.iterdir() if p.name != nnremote.SUMS)
    check(errs[0] is None and got == want,
          f"the copy to the store goes on while folders of the run vanish, without the kit's temporary files ({got} {errs[0]})")
    with tarfile.open(fileobj=io.BytesIO(pack())) as tar:
        got = sorted(n for n in tar.getnames() if n != nnremote.STATE)
    check(errs[1] is None and got == want, f"and so does the archive for an ssh target ({got} {errs[1]})")
    # an automatic resume that cannot start, for whatever reason, does not cost the ended run its exit record
    d = tmp / "unit4" / "runs" / "gone"
    d.mkdir(parents=True)
    man = {"run_id": "gone", "created_ts": 0.0, "cmd": ["x"], "remote": {"type": "ssh", "target": "t", "retries": 1}}

    def vanished(*a, **k):
        raise FileNotFoundError(2, "a folder vanished while it was listed")

    real_start, nnremote.start_run = nnremote.start_run, vanished
    try:
        nnremote.finish(tmp / "unit4", {}, {}, type("Drv", (), {"teardown": lambda self, state: None})(), d, man,
                        nnremote.GONE, {}, {"stop": False})
        err = None
    except OSError as e:
        err = repr(e)
    nnremote.start_run = real_start
    ex = read(d / "exit.json") if (d / "exit.json").exists() else {}
    check(err is None and "FileNotFoundError" in str((ex.get("remote") or {}).get("not_resumed")),
          f"a run whose automatic resume cannot start still gets its exit record, which says why ({ex.get('remote')} {err})")
    # the last pull of a rented job: the sync, like the real one, passes over a file of the same size that is not
    # newer by its date, which is what a checkpoint rewritten while a clock was set back looks like
    rid, hf = "unit-run", Path(os.environ["FAKE_HF_HOME"])
    mirror, out = tmp / "unit3" / rid, hf / "buckets/tester/unit" / rid / "out"
    for folder in (mirror, out, hf / "jobs/j1"):
        folder.mkdir(parents=True)
    (hf / "jobs/j1/job.json").write_text(json.dumps({"id": "j1", "flavor": "x", "stage": "COMPLETED"}))
    (out / "last.pt").write_bytes(b"step 59")
    (mirror / "last.pt").write_bytes(b"step 58")
    (mirror / "remote-exit.json").write_text("{}")  # the job ended by itself: its list is whole
    (out / nnremote.SUMS).write_text(json.dumps({"last.pt": sha(b"step 59")}))
    drv = nnremote.HfJobs({"targets": {"hf": {"hf": [PY, str(TESTS / "fake_hf.py")], "bucket": "tester/unit"}}}, mirror,
                          {"run_id": rid, "remote": {"target": "hf", "handle": {"job": "j1"}}})
    st = drv.pull(last=True)
    stale = (mirror / "last.pt").read_bytes() == b"step 58" and not nnremote.complete(mirror, st)
    drv.again(st)
    check(stale and (mirror / "last.pt").read_bytes() == b"step 59" and nnremote.complete(mirror, st),
          "a file the sync passed over is found by its checksum and fetched by itself: only then may the store go")
    (out / "last.pt").write_bytes(b"step 100")  # a copy the list does not name: it still says step 59
    st = drv.pull(last=True)
    drv.again(st)
    kept = not nnremote.complete(mirror, st)
    (mirror / "remote-exit.json").unlink()  # no exit record: the job was cut off, perhaps before it listed that copy
    st = drv.pull(last=True)
    drv.again(st)
    check(kept and nnremote.complete(mirror, st) and (mirror / "last.pt").read_bytes() == b"step 100",
          "a copy that differs from the list keeps the store of a job that ended by itself; of a job that was cut off, "
          "the store's copy counts")
    for name in ("up.txt", "manifest.json"):
        (out.parent / name).write_text("x")
        (out / name).write_text("x")
    (out / nnremote.SUMS).write_text(json.dumps({"../up.txt": sha(b"x"), "manifest.json": sha(b"x")}))
    st = drv.pull(last=True)
    drv.again(st)
    check(not (mirror.parent / "up.txt").exists() and not (mirror / "manifest.json").exists()
          and not nnremote.complete(mirror, st),
          "a listed name outside the mirror or over its records is not fetched, and the store is then kept")
    (mirror.parent / "up.txt").write_text("x")
    check(not nnremote.complete(mirror, {"files": {"../up.txt": 1}}) and not nnremote.complete(mirror, {"sums": {"../up.txt": sha(b"x")}}),
          "nor does such a name count as mirrored where a file of that size and content lies outside the mirror (was: it counted)")


def refusals(tmp, proj):
    print("== nothing starts without a target, the named inputs, and a cap that covers the run ==")
    cmd = ["--", "{python}", "train_remote.py", "5"]

    def refused(args, **cfg):
        set_remote(proj, tmp, **cfg)
        out = launch(proj, "--name", "no", *args, *cmd)
        return (out.get("error") or "?") if out.get("ok") is False else f"NOT REFUSED: {out}"

    e = refused(["--on", "nowhere"])
    check("no usable target" in e, f"an unknown target is refused ({e[:80]})")
    e = refused(["--on", "box"], env=["NN_TEST_TOKEN", "NN_NOT_SET_ANYWHERE"])
    check("NN_NOT_SET_ANYWHERE" in e and "does not set" in e, "a named variable that is not set is refused, not sent empty")
    e = refused(["--on", "box"], files=["data/test/labels.csv"])
    check("sealed" in e, f"a sealed file named in remote.files is refused ({e[:80]})")
    e = refused(["--on", "box"], files=["../outside.txt"])
    check("outside the project" in e, "a path outside the project is refused")
    e = refused(["--on", "box"], files=["no/such/file"])
    check("does not exist" in e, "a named file that does not exist is refused")
    e = refused(["--on", "box", "--hours", "0"])
    check("more than zero" in e, "--hours 0 is refused")
    e = refused(["--on", "box"], on_finish="sudo shutdown -h +1")
    check("argument list" in e, f"an on_finish command that is not an argument list is refused at the launch ({e[:60]})")
    e = refused(["--on", "paid"])
    check("needs --hours" in e, "a paid target without --hours is refused")
    e = refused(["--on", "paid", "--hours", "0.25"])
    check("no spending cap" in e, f"a paid target without a cap is refused ({e[:80]})")
    e = refused(["--on", "paid", "--hours", "0.25"], cap_usd=0.4)
    check("does not cover" in e and "$0.5" in e, f"a cap smaller than hours x price is refused, with the numbers ({e})")
    e = refused(["--on", "hf", "--hours", "1"], cap_usd=0.9)
    check("does not cover" in e and "$1/h" in e,
          f"a rented target is priced at the higher of the configured and the listed price ({e})")
    e = refused(["--on", "hf", "--hours", "1"], cap_usd=0.9, price_url=(tmp / "missing.json").as_uri(),
                targets={"hf": {"type": "hfjobs", "flavor": "x", "image": "i", "bucket": "b"}})
    check("no price is known" in e, "a rented target with no known price is refused")
    runs = [p for p in (proj / "runs").glob("*")] if (proj / "runs").exists() else []
    check(not runs and not nnremote.ledger_path(proj).exists() and not list((tmp / "remote").glob("2*")),
          "the refusals created no run directory, no ledger entry and nothing on the target")
    set_remote(proj, tmp)
    names = ("client_secret.json", "keys/id_rsa", "hf_token.txt", "added_tokens.json", "tokenizer.py")
    for n in names:  # untracked and not ignored: git would call all five source
        (proj / n).parent.mkdir(exist_ok=True)
        (proj / n).write_text("x\n")
    cfg = nnremote.expctl.load_config(proj)
    got = set(nnremote.bundle(proj, cfg, nnremote.settings(cfg)))
    check(not got & set(names[:3]) and set(names[3:]) <= got and nnremote.held_back(proj, cfg) == sorted(names[:3]),
          f"files whose name says credentials stay at home unless remote.files names them ({sorted(got & set(names))})")
    set_remote(proj, tmp, files=["extra/notes.txt", "hf_token.txt"])
    cfg = nnremote.expctl.load_config(proj)
    check("hf_token.txt" in nnremote.bundle(proj, cfg, nnremote.settings(cfg)), "one that remote.files names is sent")
    for n in names:
        (proj / n).unlink()
    (proj / "keys").rmdir()
    set_remote(proj, tmp)
    # A folder of the project sealed by its full path, whose files git lists as source: they stay at home all the same
    cfgp = proj / ".claude/nn-training.json"
    kept = cfgp.read_text(encoding="utf-8")
    (proj / "held").mkdir()
    (proj / "held/labels.csv").write_text("id,label\n1,1\n")
    (proj / "heldout.txt").write_text("a source file beside the sealed folder\n")
    cfgp.write_text(json.dumps(dict(json.loads(kept), sealed_paths=[(proj / "held").as_posix() + "/**"])), encoding="utf-8")
    cfg = nnremote.expctl.load_config(proj)
    got = nnremote.bundle(proj, cfg, nnremote.settings(cfg))
    went, sent = sorted(n for n in got if n.startswith("held")), json.loads(got[nnremote.expctl.CONFIG_REL])["sealed_paths"]
    cfgp.write_text(kept, encoding="utf-8")
    shutil.rmtree(proj / "held")
    (proj / "heldout.txt").unlink()
    check(cfg["sealed_paths"] == ["held/**"] and went == ["heldout.txt"] and sent == [(proj / "held").as_posix() + "/**"],
          f"a folder of the project that is sealed by its full path stays out of a remote run's archive (was: its files "
          f"travelled, because the full path was taken for a place outside the project), a source file beside it "
          f"travels, and the config that travels is the file as written ({went})")
    # The archive holds what a link leads to. A link into sealed data (where Windows gives no privilege for links:
    # a junction, which git lists file by file) or to a credentials file must not carry it along under another name.
    nnremote.expctl._link(proj / "data/test", proj / "peek")
    try:
        os.symlink(proj / ".env", proj / "plain.txt")
    except OSError:
        pass  # Windows without the privilege to create links
    cfg = nnremote.expctl.load_config(proj)
    got = sorted(n for n in nnremote.bundle(proj, cfg, nnremote.settings(cfg)) if n.startswith(("peek", "plain")))
    held = nnremote.held_back(proj, cfg)
    check(not got and ("plain.txt" in held) == (proj / "plain.txt").exists(),
          f"a link into a sealed folder, or to a credentials file, does not travel under its own name ({got}, held back: {held})")
    e = refused(["--on", "box"], files=["extra/notes.txt", "peek"])
    check("sealed" in e, f"and remote.files cannot name a link that leads into a sealed folder ({e[:90]})")
    for n in ("peek", "plain.txt"):
        if os.path.lexists(proj / n):
            try:
                os.unlink(proj / n)
            except OSError:
                os.rmdir(proj / n)  # a junction
    set_remote(proj, tmp)


def ssh_tests(tmp, proj):
    print("== ssh-type target: the same run contract, named inputs only, teardown ==")
    rroot = tmp / "remote"
    out = launch(proj, "--name", "free", "--on", "box", "--seed", "7", "--tag", "k=v", "--", "{python}",
                 "train_remote.py", "100")
    rid = out.get("run_id")
    if not check(out.get("ok") and rid and out.get("reserved_usd") == 0,
                 f"a run on a free target starts without a cap ({str(out)[:200]})"):
        return None
    d = proj / "runs" / rid
    check(until(proj, rid, ("running",), 30) == "running", "expctl status shows the remote run as running")
    w = tk.expctl(proj, "watch", rid, "--until", "terminal", "--max-time", "60s", timeout=90)
    check(w.returncode == 0 and state(proj, rid) == "completed", f"expctl watch follows it to completed ({w.stdout[-200:]})")
    ex = ended(d)
    c = tk.expctl(proj, "curve", rid)
    check(c.returncode == 0 and "val/acc" in c.stdout, "expctl curve reads the mirrored metrics")
    have = {n: (d / n).is_file() for n in ("metrics.jsonl", "result.json", "stdout.log", "ckpt.json", "heartbeat.json",
                                           "remote-exit.json", "remote-manifest.json", "seen.json")}
    check(all(have.values()) and step_of(d) == 99, f"logs, metrics and the last checkpoint are in the local run directory ({have})")
    seen = read(d / "seen.json")
    check(seen.get("token_sha") == hashlib.sha256(TOKEN.encode()).hexdigest() and seen.get("other_secret") is False,
          "the run received the variable named in remote.env and no other variable of the launching environment")
    check(seen.get("files") == {".env": False, "data/train.csv": False, "data/test/labels.csv": False,
                                "extra/notes.txt": True, "eval/metrics.py": True},
          f"it received the source and the named file, but not .env, other git-ignored data or sealed data ({seen.get('files')})")
    check(read(d / "remote-manifest.json").get("seed") == 7 and read(d / "manifest.json")["remote"]["sent_env"] == ["NN_TEST_TOKEN"],
          "seed and the names (not the values) of the sent variables are recorded")
    check(not (rroot / rid).exists() and (rroot / "keep.txt").is_file() and str(ex.get("remote", {}).get("teardown")).startswith("removed"),
          f"after the run its directory on the target is removed, and nothing else ({ex.get('remote')})")
    check(len(read(d / "manifest.json")["remote"].get("bundle_sha256") or "") == 64 and not (d / nnremote.BUNDLE).exists(),
          "the manifest names the SHA-256 of the archive that was sent, and the archive is gone once the run has ended")
    fz = tk.jout(tk.expctl(proj, "hash")).get("frozen_hash")
    check(fz and read(d / "manifest.json").get("frozen_hash") == fz,
          "the manifest holds the hash of the frozen files, as a local run's does")  # was: no hash in a remote run's

    print("== stop, and resume from the mirrored checkpoint ==")
    out = launch(proj, "--name", "stopme", "--on", "box", "--", "{python}", "train_remote.py", "4000")
    rid, d = out.get("run_id"), proj / "runs" / str(out.get("run_id"))
    tk.wait_for(lambda: step_of(d) >= 5, timeout=40)
    # the controller's record as one writes it whose start-up took six seconds more: the time of its first lines
    # (started_at) is that much later, and its own start time (supervisor_start) is what the system gives
    pj = read(d / "pid.json")
    nnremote.expctl.write_json_atomic(d / "pid.json", dict(pj, started_at=(pj.get("started_at") or 0) + 6))
    stp = stop(proj, rid)
    ex = ended(d)
    last = step_of(d)
    check(stp.get("ok") and state(proj, rid) == "interrupted" and ex.get("stopped_for") == "stop requested" and last >= 5,
          f"expctl stop ends the remote run gracefully ({stp}, {ex.get('stopped_for')})")
    check(stp.get("via") == "supervisor" and "supervisor_start" in pj and pj["supervisor_start"] == pj.get("proc_start"),
          "and it goes by the controller although the controller's record names a start-up of six seconds: the record "
          "holds the controller's own start time, as a launch's supervisor's does (was: the time of its first lines "
          "alone, and where those came five seconds after its start, a stop on Windows or macOS took the controller for "
          "the run's process, and one that waits for that process and then kills it ended a controller that had not "
          f"finished by then, with the machine not torn down; on Linux a key proves the controller) (via "
          f"{stp.get('via')}, the record's fields: {sorted(pj)})")
    check(not (rroot / rid).exists() and (d / "ckpt.json").is_file(), "a stopped run is torn down and its checkpoint kept locally")
    r = tk.expctl(proj, "resume", rid)
    check(r.returncode == 2 and "nnremote.py resume" in r.stdout, "expctl resume sends a remote run to nnremote.py resume")
    out2 = parsed(remote(proj, "resume", rid, "--retries", "0"))
    rid2, d2 = out2.get("run_id"), proj / "runs" / str(out2.get("run_id"))
    tk.wait_for(lambda: (d2 / "seen.json").exists(), timeout=40)
    check(read(d2 / "seen.json").get("start") == last + 1 and read(d2 / "manifest.json").get("resume_of") == rid,
          f"nnremote resume continues at the step after the last checkpoint ({read(d2 / 'seen.json').get('start')} after {last})")
    stop(proj, rid2)
    ended(d2)
    src, n = proj / "train_remote.py", len(list((proj / "runs").glob("*")))
    code = src.read_bytes()
    src.write_bytes(code + b"# changed after the launch\n")
    r = remote(proj, "resume", rid, "--retries", "0")
    check("the source has changed" in r.stdout and "--allow-code-change" in r.stdout and len(list((proj / "runs").glob("*"))) == n,
          "nnremote resume refuses when the source differs from what the run was launched with (was: it sent today's "
          f"tree without a word) ({r.stdout.strip()[-200:]})")
    out3 = parsed(remote(proj, "resume", rid, "--retries", "0", "--allow-code-change"))
    d3 = proj / "runs" / str(out3.get("run_id"))
    man3 = read(d3 / "manifest.json")
    check(out3.get("ok") and man3.get("resume_of_source_hash") == read(d / "manifest.json")["snapshot"]["source_hash"]
          != man3["snapshot"]["source_hash"],
          "with --allow-code-change it resumes, and the new run records the source hash it continues from beside its own")
    stop(proj, str(out3.get("run_id")))
    ended(d3)
    src.write_bytes(code)
    rid4, took, ex4 = deaf_stop(proj, "box")
    sent4 = [ln.split(f" stop {rid4}")[1] for ln in (tmp / "logs/ssh.log").read_text(encoding="utf-8").splitlines()
             if f" stop {rid4}" in ln]
    check(took < 30 and ex4.get("stopped_for") == "stop requested" and sent4[:1] == [" --kill-after 4.000s"],
          "a stop's own --kill-after reaches a run on an ssh-type target: a run that does not end when asked is ended "
          "after the 4 s that the stop names, under a configured kill_after_s of 60 s, and the target's stop names them "
          f"(was: the configured seconds on both sides, whatever the stop named) ({took:.1f} s, {sent4}, {ex4.get('stopped_for')})")

    print("== preemption: automatic resume from the last checkpoint ==")
    # the target's on_finish command (the user's: it stops a rented machine) notes each call in a file
    set_remote(proj, tmp, on_finish=[PY, "-c", "import sys;open(sys.argv[1],'a').write('x')", str(tmp / "finished.txt")])
    out = launch(proj, "--name", "preempt", "--on", "box", "--retries", "1", "--", "{python}", "train_remote.py", "120")
    rid, d = out.get("run_id"), proj / "runs" / str(out.get("run_id"))
    tk.wait_for(lambda: step_of(d) >= 10, timeout=40)
    fake_hf.kill_tree(read(rroot / rid / ".nnremote.json").get("pid"))  # the machine goes away mid-run
    ex = ended(d)
    last, rid2 = step_of(d), (ex.get("remote") or {}).get("resumed_as")
    check(state(proj, rid) == "interrupted" and ex.get("stopped_for") == nnremote.GONE and rid2,
          f"a run whose remote process vanished is interrupted and resumed as a new run ({ex})")
    if rid2:
        d2 = proj / "runs" / rid2
        check(until(proj, rid2, ("completed",), 60) == "completed" and read(d2 / "seen.json").get("start") == last + 1
              and last >= 10 and step_of(d2) == 119,
              f"the new run starts after the last mirrored checkpoint and finishes ({read(d2 / 'seen.json').get('start')} after {last})")
        ex2 = ended(d2)
        man2 = read(d2 / "manifest.json")
        check(man2.get("resume_of") == rid and man2["remote"]["retries"] == 0 and "resumed_as" not in (ex2.get("remote") or {}),
              "the resumed run records what it continues and has one retry fewer")
        check(not (rroot / rid).exists() and not (rroot / rid2).exists(), "both remote directories are removed")
        hooks = [(e.get("remote") or {}).get("on_finish") or {} for e in (ex, ex2)]
        calls = (tmp / "finished.txt").read_text() if (tmp / "finished.txt").exists() else ""
        check(rid2 in str(hooks[0].get("skipped")) and hooks[1] == {"returncode": 0} and calls == "x",
              "the target's on_finish command runs when the last run on the target has ended and its files are here, "
              f"not while the resumed run is on the machine ({hooks}, calls: {calls!r})")
    set_remote(proj, tmp)
    out = launch(proj, "--name", "preempt2", "--on", "box", "--retries", "2", "--", "{python}", "train_remote.py", "4000")
    rid, d = out.get("run_id"), proj / "runs" / str(out.get("run_id"))
    tk.wait_for(lambda: step_of(d) >= 3, timeout=40)
    man, sha = read(d / "manifest.json"), hashlib.sha256((d / nnremote.BUNDLE).read_bytes()).hexdigest()
    src.write_bytes(code + b"# changed while the run was out\n")
    fake_hf.kill_tree(read(rroot / rid / ".nnremote.json").get("pid"))
    rem = ended(d).get("remote") or {}
    rid2 = str(rem.get("resumed_as"))
    d2 = proj / "runs" / rid2
    tk.wait_for(lambda: (d2 / "seen.json").exists(), timeout=40)
    man2 = read(d2 / "manifest.json")
    there = (rroot / rid2 / "train_remote.py").read_bytes() if (rroot / rid2 / "train_remote.py").is_file() else None
    check("not_resumed" not in rem and there == code and man2.get("snapshot") == man["snapshot"]
          and man2["remote"].get("bundle_sha256") == man["remote"].get("bundle_sha256") == sha
          and not (d / nnremote.BUNDLE).exists() and (d2 / nnremote.BUNDLE).is_file(),
          "a preempted run is resumed with the code it was launched with, from the archive of that launch, although the "
          f"working tree changed meanwhile (was: resumed with the changed tree) ({rem})")
    (d2 / nnremote.BUNDLE).unlink()  # without that archive a resume can only go by the working tree
    fake_hf.kill_tree(read(rroot / rid2 / ".nnremote.json").get("pid"))
    rem = ended(d2).get("remote") or {}
    src.write_bytes(code)
    check("the source has changed" in str(rem.get("not_resumed")) and "resumed_as" not in rem,
          f"and where the archive is gone it is not resumed with changed code: its exit record says why ({rem})")

    print("== what is sent is what the launch packed ==")
    prep = ("import sys;sys.path.insert(0,sys.argv[1]);import nnremote as n,expctl as e;n.spawn_controller=lambda *a:None;"
            "root=e.find_root(None);cfg=e.load_config(root);print(n.start_run(root,cfg,n.settings(cfg),name=sys.argv[2],"
            "target='box',cmd=['{python}','train_remote.py','4000'],hours=None,retries=0)['run_id'])")

    def packed(name):  # a launch whose controller has not started yet
        rid = tk.sh([PY, "-c", prep, str(proj / SCRIPTS), name], cwd=proj, env=ENV).stdout.strip()
        return rid, proj / "runs" / (rid or "none")

    rid, d = packed("late")
    src.write_bytes(code + b"# changed between the launch and the start of its controller\n")
    side = threading.Thread(target=remote, args=(proj, "_control", str(d)), kwargs={"timeout": 150})
    side.start()
    tk.wait_for(lambda: (d / "seen.json").exists(), timeout=40)
    there = (rroot / rid / "train_remote.py").read_bytes() if (rroot / rid / "train_remote.py").is_file() else None
    src.write_bytes(code)
    check(there == code, "the controller sends the archive of the launch, whose hash the manifest holds, not the working "
                         "tree as it is when the controller starts (was: it packed the tree a second time)")
    stop(proj, rid)
    ended(d)
    side.join(60)
    rid, d = packed("swapped")
    with open(d / nnremote.BUNDLE, "ab") as f:
        f.write(b"x")
    remote(proj, "_control", str(d))
    ex = ended(d, 10)
    check("not the archive the launch packed" in str(ex.get("error")) and not (rroot / rid).exists(),
          f"an archive that is not the one the launch packed is not sent ({ex.get('error')})")
    # a stop in the controller's first moment, right after it went on record: by the request file, and where the
    # platform has signals by the signal (Windows has none)
    first = ("import os,signal,sys;sys.path.insert(0,sys.argv[1]);import nnremote as n;n.expctl.keep_awake=lambda pid:"
             "%s;sys.exit(n.main(['_control',sys.argv[2]]))")
    ways = {"early-file": "n.expctl.write_json_atomic(n.Path(sys.argv[2])/'stop.json',{'requested_ts':n.time.time()})"}
    if os.name != "nt":
        ways["early-signal"] = "os.kill(pid,signal.SIGTERM)"
    got = {}
    for name, way in ways.items():
        rid, d = packed(name)
        r = tk.sh([PY, "-c", first % way, str(proj / SCRIPTS), str(d)], cwd=proj, env=ENV, timeout=150)
        ex = ended(d, 60) if r.returncode == 0 else {}
        rem = read(d / "manifest.json").get("remote") or {}
        got[name] = (r.returncode, ex.get("stopped_for"), ex.get("returncode", "none"), state(proj, rid),
                     sorted(k for k in rem if k in ("starting_ts", "started_ts", "handle")), (rroot / rid).exists())
    check(all(g == (0, "stop requested", None, "failed", [], False) for g in got.values()),
          "a stop that reaches the controller of a remote run right after it went on record, before anything was "
          "sent, is taken, and nothing is started: the run ends with the stop as its reason (was: the job was "
          "started and then stopped; and until the controller listened for the signal that early, it was ended by "
          f"it and the run stood without an end until an attach) ({got})")

    print("== target unreachable: nothing torn down, attach picks the run up ==")
    out = launch(proj, "--name", "split", "--on", "box", "--", "{python}", "train_remote.py", "4000")
    rid, d = out.get("run_id"), proj / "runs" / str(out.get("run_id"))
    tk.wait_for(lambda: step_of(d) >= 3, timeout=40)
    Path(ENV["FAKE_SSH_DOWN"]).write_text("x")
    st = until(proj, rid, ("lost",), 40)
    check(st == "lost" and not (d / "exit.json").exists() and (rroot / rid).is_dir()
          and "attach" in (d / "supervisor.log").read_text(errors="replace"),
          f"after the target stops answering the run is 'lost', nothing is removed, and the log names attach ({st})")
    os.remove(ENV["FAKE_SSH_DOWN"])
    # the folder holds a stop request from before: the controller that attaches now does not take it for a stop of its
    # own. The mirror first catches up with the run, the run then goes on for two seconds more, and no request has
    # reached the target by then
    nnremote.expctl.write_json_atomic(d / "stop.json", {"requested_ts": nnremote.time.time() - 3600, "kill_after_s": 0})
    at = step_of(d)
    att = parsed(remote(proj, "attach", rid))
    back = until(proj, rid, ("running",), 30) == "running" and tk.wait_for(lambda: step_of(d) > at and step_of(d), timeout=30)
    on = back and tk.wait_for(lambda: step_of(d) >= back + 40, timeout=30)
    asked = [str(p.relative_to(rroot)) for p in (rroot / rid).rglob("stop.json")]
    check(att.get("attached") and on and until(proj, rid, ("running",), 15) == "running" and not asked
          and "expctl.py stop" in str(att.get("stop_not_carried_over")),
          "nnremote attach takes control again, and a stop request that the folder held before is not a stop for it, "
          "which the attach's answer says "
          f"({att}, steps {at}, {back}, {on}, requests on the target: {asked})")
    stop(proj, rid)
    ex = ended(d)
    check(state(proj, rid) == "interrupted" and not (rroot / rid).exists(), "and the run can then be stopped and torn down")
    return rid


def cap_tests(tmp, proj):
    print("== spending cap on a paid target ==")
    set_remote(proj, tmp, cap_usd=1.0)
    cmd = ["--", "{python}", "train_remote.py", "4000"]
    a = launch(proj, "--name", "paid1", "--on", "paid", "--hours", "0.25", *cmd)
    rid, d = a.get("run_id"), proj / "runs" / str(a.get("run_id"))
    check(a.get("ok") and a.get("reserved_usd") == 0.5 and a.get("committed_usd") == 0.5,
          f"a covered run starts and hours x price is reserved ({str(a)[:160]})")
    b = launch(proj, "--name", "paid2", "--on", "paid", "--hours", "0.3", *cmd)
    check(b.get("ok") is False and "does not cover" in b.get("error", "") and "$0.5 already committed" in b["error"],
          f"a second run that would pass the cap is refused while the first is reserved ({b.get('error')})")
    s = parsed(remote(proj, "status"))
    check(s.get("committed_usd") == 0.5 and [o["run"] for o in s.get("open", [])] == [rid], "nnremote status shows the open reservation")
    tk.wait_for(lambda: step_of(d) >= 3, timeout=40)
    if os.name == "nt":
        try:
            seen = tk.consoles([json.loads((d / "pid.json").read_text())["supervisor_pid"]], proj)
        except (ValueError, KeyError, OSError) as e:
            seen = f"{type(e).__name__}: {e}"
        check(seen == [[True, False]],
              "on Windows the controller of a remote run has a console of its own without a window (was: no console, "
              "[False, 6], and where an environment's python.exe starts it, a console with a window for the "
              f"interpreter, for as long as the run took) ({seen}, of [console, a window that is shown])")
    stop(proj, rid)
    ended(d)
    rows = ledger(proj, rid)
    check([r["event"] for r in rows] == ["reserve", "settle"] and 0 < rows[1]["usd"] <= 0.05 and rows[1]["confirmed_end"],
          f"when the run ends, the ledger books the time used, not more than the reservation ({rows})")
    c = launch(proj, "--name", "paid2", "--on", "paid", "--hours", "0.3", *cmd)
    check(c.get("ok") and c.get("reserved_usd") == 0.6, "after that the freed part of the cap can be used again")
    if c.get("ok"):
        stop(proj, c["run_id"])
        ended(proj / "runs" / c["run_id"])
    text = nnremote.ledger_path(proj).read_text(encoding="utf-8")
    nnremote.ledger_path(proj).write_text(text + "not a ledger row\n", encoding="utf-8")
    e = launch(proj, "--name", "paid3", "--on", "paid", "--hours", "0.1", *cmd)
    check(e.get("ok") is False and "not a ledger row" in e.get("error", ""), "a damaged ledger refuses every paid start")
    n, part = len(text.splitlines()) + 1, b'{"event": "reserve", "run": "x", "us'
    nnremote.ledger_path(proj).write_bytes(text.encode("utf-8") + part)
    e2 = launch(proj, "--name", "paid3b", "--on", "paid", "--hours", "0.1", *cmd)
    check(f"line {n} of {n};" in e.get("error", "") and "To repair it" in e.get("error", "") and e2.get("ok") is False
          and f"line {n} of {n}, which has no line end (a write that was cut off);" in e2.get("error", "")
          and nnremote.ledger_path(proj).read_bytes().endswith(part),
          "the refusal names the line that is no ledger row and what repairs it, and says of a last line without its "
          "end that its write was cut off; that line stays where it is, because it may be the reservation of a run "
          f"that was started (was: neither which line nor what to do) ({e.get('error', '')[:160]}; {e2.get('error', '')[:160]})")
    nnremote.ledger_path(proj).write_text(text, encoding="utf-8")
    away = nnremote.ledger_path(proj).with_suffix(".away")
    nnremote.ledger_path(proj).rename(away)
    e = launch(proj, "--name", "paid4", "--on", "paid", "--hours", "0.1", *cmd)
    check(e.get("ok") is False and "is gone" in e.get("error", ""),
          "a ledger that vanished after paid runs refuses every paid start, instead of counting the cap from zero")
    away.rename(nnremote.ledger_path(proj))
    e = [launch(proj, "--name", "paid5", "--on", "paid", "--hours", h, *cmd) for h in ("nan", "inf")]
    check(all(x.get("ok") is False and "--hours" in x.get("error", "") for x in e)
          and nnremote.ledger_path(proj).read_text(encoding="utf-8") == text,
          f"--hours nan and --hours inf are refused before anything is booked ({[x.get('error') for x in e]})")
    # a launch whose controller cannot be started, for a reason that is no OSError
    code = ("import sys;sys.path.insert(0,sys.argv[1]);import nnremote as n,expctl as e\n"
            "def broken(*a):\n    raise RuntimeError('no controller')\n"
            "n.spawn_controller=broken;root=e.find_root(None);cfg=e.load_config(root)\n"
            "n.start_run(root,cfg,n.settings(cfg),name='paid6',target='paid',cmd=['{python}','train_remote.py','1'],"
            "hours=0.1,retries=0)")
    r = tk.sh([PY, "-c", code, str(proj / SCRIPTS)], cwd=proj, env=ENV)
    rows = nnremote.ledger(proj)[-2:]
    check("no controller" in r.stderr and [(x["event"], x["usd"]) for x in rows] == [("reserve", 0.2), ("settle", 0.0)]
          and rows[0]["run"] == rows[1]["run"],
          f"a launch that fails after its reservation gives the reservation back, whatever the failure (was: only "
          f"after an OSError; otherwise the money stayed reserved for a run that did not exist) ({rows}, "
          f"{r.stderr.strip().splitlines()[-1:]})")


def hf_tests(tmp, proj):
    print("== Hugging Face Jobs (stand-in CLI): rented GPU job with a provider-side time limit ==")
    set_remote(proj, tmp, cap_usd=5.0)
    bucket = tmp / "hf/buckets/tester/nn-runs"
    out = launch(proj, "--name", "hf1", "--on", "hf", "--hours", "0.05", "--", "{python}", "train_remote.py", "60")
    rid = out.get("run_id")
    if not check(out.get("ok") and out.get("reserved_usd") == 0.05 and abs(out.get("usd_per_hour", 0) - 1.00002) < 1e-9,
                 f"a covered job starts; the reservation uses the listed price ({str(out)[:200]})"):
        return
    d = proj / "runs" / rid
    check(until(proj, rid, ("completed",), 60) == "completed", "the job's run shows as completed through expctl status")
    ex = ended(d)
    seen = read(d / "seen.json")
    check(step_of(d) == 59 and (d / "metrics.jsonl").is_file() and (d / "stdout.log").is_file()
          and seen.get("token_sha") == hashlib.sha256(TOKEN.encode()).hexdigest() and seen.get("other_secret") is False
          and seen.get("files", {}).get(".env") is False and seen["files"].get("data/test/labels.csv") is False
          and seen["files"].get("extra/notes.txt") is True,
          f"results are mirrored; the job got the named variable and file only ({seen})")
    rm = read(d / "remote-manifest.json")
    check(rm.get("deadline_s") == 162.0 and nnremote.expctl.is_num(rm.get("deadline")),
          f"the job's manifest gives its deadline as a duration too (162 s of the 180 reserved), which its supervisor "
          f"counts from the run's start ({rm.get('deadline_s')}, {rm.get('deadline')})")
    calls = [json.loads(x) for x in Path(ENV["FAKE_HF_LOG"]).read_text(encoding="utf-8").splitlines()]
    run = next(c for c in calls if c[:2] == ["jobs", "run"])
    check(run[run.index("--timeout") + 1] == "3m" and run[run.index("-s") + 1] == "NN_TEST_TOKEN"
          and f"kit_run={rid}" in run and run[run.index("--flavor") + 1] == "a10g-small",
          "the job is started with a provider-side time limit of the reserved hours, a label and the secret's name")
    check(not (bucket / rid).exists() and (bucket / "keep.txt").is_file() and "removed" in str(ex.get("remote", {}).get("teardown")),
          "after the job its prefix in the bucket is removed; the bucket and its other content stay")
    rows = ledger(proj, rid)
    check([r["event"] for r in rows] == ["reserve", "settle"] and 0 < rows[1]["usd"] <= rows[0]["usd"],
          f"the ledger settles at the time used ({rows})")

    out = launch(proj, "--name", "hfstop", "--on", "hf", "--hours", "0.05", "--", "{python}", "train_remote.py", "4000")
    rid, d = out.get("run_id"), proj / "runs" / str(out.get("run_id"))
    tk.wait_for(lambda: step_of(d) >= 5, timeout=40)
    stop(proj, rid)
    ex = ended(d)
    check(state(proj, rid) == "interrupted" and ex.get("stopped_for") == "stop requested" and not (bucket / rid).exists()
          and step_of(d) >= 5, f"expctl stop ends a job gracefully and it is torn down ({ex.get('stopped_for')})")
    rid, took, ex = deaf_stop(proj, "hf", "--hours", "0.05")
    asked = [read(p).get("kill_after_s") for p in (tmp / "hf/work").glob(f"*/runs/{rid}/stop.json")]
    check(took < 30 and ex.get("stopped_for") == "stop requested" and asked == [4.0],
          "a stop's own --kill-after reaches a job: one that does not end when asked is ended after the 4 s that the "
          "stop names, under a configured kill_after_s of 60 s, and the request that the job's side hands to the run's "
          f"supervisor names them (was: the configured seconds on both sides) ({took:.1f} s, {asked}, {ex.get('stopped_for')})")

    out = launch(proj, "--name", "hfpre", "--on", "hf", "--hours", "0.05", "--retries", "1", "--", "{python}",
                 "train_remote.py", "120")
    rid, d = out.get("run_id"), proj / "runs" / str(out.get("run_id"))
    tk.wait_for(lambda: step_of(d) >= 10, timeout=40)
    fake_hf.preempt(read(d / "manifest.json")["remote"]["handle"]["job"])
    ex = ended(d)
    last, rid2 = step_of(d), (ex.get("remote") or {}).get("resumed_as")
    ok = check(state(proj, rid) == "interrupted" and rid2, f"a job that is taken away is resumed as a new job ({ex})")
    if ok:
        d2 = proj / "runs" / rid2
        check(until(proj, rid2, ("completed",), 60) == "completed" and read(d2 / "seen.json").get("start") == last + 1
              and last >= 10, f"which continues after the last mirrored checkpoint ({read(d2 / 'seen.json').get('start')} after {last})")
        ended(d2)
        check(not (bucket / rid).exists() and not (bucket / rid2).exists() and len(ledger(proj, rid2)) == 2,
              "both prefixes are removed, and the resumed job was reserved and settled on its own")

    out = launch(proj, "--name", "hfover", "--on", "hf", "--hours", "0.001", "--retries", "2", "--", "{python}",
                 "train_remote.py", "100000", "deaf", env={"FAKE_HF_TIMEOUT_S": "5"})
    rid, d = out.get("run_id"), proj / "runs" / str(out.get("run_id"))
    ex = ended(d, 60)
    rows = ledger(proj, rid)
    check(ex.get("stopped_for") == nnremote.USED_UP and "resumed_as" not in (ex.get("remote") or {})
          and state(proj, rid) == "interrupted" and len(rows) == 2 and rows[1]["usd"] == rows[0]["usd"] == 0.001,
          f"a job the provider ends at its time limit is not resumed, and costs its reservation at most ({ex}, {rows})")


def local_resume(tmp, proj, remote_rid):
    print("== expctl resume (local runs) ==")
    out = tk.jout(tk.expctl(proj, "launch", "--name", "loc", "--snapshot", "none", "--seed", "3", "--tag", "a=b", "--",
                            PY, "train_remote.py", "4000"))
    rid, d = out["run_id"], proj / "runs" / out["run_id"]
    tk.wait_for(lambda: step_of(d) >= 5, timeout=40)
    r = tk.expctl(proj, "resume", rid)
    check(r.returncode == 4 and "has ended" in r.stdout, "expctl resume refuses a run that is still active")
    stop(proj, rid)
    last = step_of(d)
    out2 = tk.jout(tk.expctl(proj, "resume", rid))
    rid2, d2 = out2["run_id"], proj / "runs" / out2["run_id"]
    tk.wait_for(lambda: (d2 / "seen.json").exists(), timeout=40)
    man2 = read(d2 / "manifest.json")
    check(out2.get("resume_of") == rid and read(d2 / "seen.json").get("start") == last + 1 and man2.get("resume_of") == rid
          and man2.get("seed") == 3 and man2.get("tags") == {"a": "b"} and man2.get("cmd") == read(d / "manifest.json")["cmd"],
          f"expctl resume repeats the command with the same seed and tags and continues after the last checkpoint ({out2})")
    stop(proj, rid2)
    check(read(d2 / "result.json").get("meta", {}).get("resume_of") == rid, "the result of a resumed run names the run it continues")
    src = proj / "train_remote.py"
    code = src.read_bytes()
    src.write_bytes(code + b"# changed after the launch\n")
    r = tk.expctl(proj, "resume", rid)
    out3 = tk.jout(tk.expctl(proj, "resume", rid, "--allow-code-change"))
    man3 = read(proj / "runs" / str(out3.get("run_id")) / "manifest.json")
    src.write_bytes(code)
    check(r.returncode == 2 and "the source has changed" in r.stdout and "--allow-code-change" in r.stdout,
          "expctl resume refuses when the source differs from what the run was launched with (was: it ran today's tree "
          "without a word)")
    check(man3.get("resume_of_source_hash") == read(d / "manifest.json")["snapshot"]["source_hash"] != man3["snapshot"]["source_hash"],
          "with --allow-code-change it resumes, and the new run records the source hash it continues from beside its own")
    stop(proj, str(out3.get("run_id")))
    r = remote(proj, "resume", rid)
    check("not a remote run" in r.stdout, "nnremote resume refuses a local run")
    if remote_rid:
        r = remote(proj, "attach", remote_rid)
        check("has ended" in r.stdout, "nnremote attach refuses a run that has ended")


def guard_tests(proj):
    print("== guard: starting remote work asks; looking does not ==")

    def bash(cmd, env=None):
        return tp.guard(proj, dict(tp.CLAUDE, cwd=str(proj), tool_input=dict(tp.CLAUDE["tool_input"], command=cmd)), env=env)

    tool = f"python {SCRIPTS}/nnremote.py"
    check(bash(f"{tool} launch --name x --on hf --hours 1 -- python train.py")[1] == "ask", "nnremote launch asks")
    check(bash(f"{tool} resume 20261111-000000-x-abcd")[1] == "ask", "nnremote resume asks")
    check(bash(f"{tool} launch --name x --on hf --hours 1 -- python train.py", {"NN_UNATTENDED": "1"})[1] == "deny",
          "and is denied when nobody can be asked")
    check(bash(f"{tool} status")[1] in (None, "allow"), "nnremote status does not ask")
    code, dec, out, _ = tp.guard(proj, dict(tp.CLAUDE, cwd=str(proj), tool_name="Edit", tool_input={
        "file_path": str(nnremote.ledger_path(proj)), "old_string": "a", "new_string": "b"}))
    check(dec == "ask", f"an edit of the spending ledger asks ({dec})")
    code, dec, out, _ = tp.guard(proj, dict(tp.CLAUDE, cwd=str(proj), tool_name="Edit", tool_input={
        "file_path": str(proj / ".claude/nn-training.json"), "old_string": '"cap_usd": 1', "new_string": '"cap_usd": 99'}))
    check(dec == "ask", f"an edit of the config that holds the cap asks ({dec})")


def leak_scan(tmp, proj):
    print("== no secret value anywhere on disk ==")
    hits = []
    for top in (proj, tmp / "remote", tmp / "hf", tmp / "logs"):
        for p in top.rglob("*"):
            if p.is_file() and ".git" not in p.relative_to(top).parts and p != proj / ".env" and p.name != "train_remote.py":
                data = p.read_bytes()
                hits += [f"{name} in {p.relative_to(tmp)}" for name, val in
                         (("the named token", TOKEN), ("the unnamed secret", SECRET), ("the .env value", DOTENV))
                         if val.encode() in data]
    check(not hits, f"neither the sent secret, nor an unnamed one, nor .env content is in a run directory, the ledger, "
                    f"a log, a command line or on the target ({hits[:4]})")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="nnkit-remote-"))
    (tmp / "logs").mkdir()
    ENV.update(NN_TEST_TOKEN=TOKEN, NN_LOCAL_SECRET=SECRET, FAKE_SSH_LOG=str(tmp / "logs/ssh.log"),
               FAKE_SSH_DOWN=str(tmp / "down"), FAKE_HF_HOME=str(tmp / "hf"), FAKE_HF_LOG=str(tmp / "logs/hf.log"))
    os.environ["FAKE_HF_HOME"] = ENV["FAKE_HF_HOME"]  # for fake_hf.preempt in this process
    try:
        unit_tests(tmp)
        proj = make_project(tmp)
        refusals(tmp, proj)
        rid = ssh_tests(tmp, proj)
        cap_tests(tmp, proj)
        hf_tests(tmp, proj)
        local_resume(tmp, proj, rid)
        guard_tests(proj)
        leak_scan(tmp, proj)
    finally:
        for x in tk.jout(tk.expctl(proj, "status", "--no-gpu")).get("active", []) if "proj" in locals() else []:
            tk.expctl(proj, "stop", x["run_id"], "--wait", "20s", timeout=40)
        shutil.rmtree(tmp, ignore_errors=True)
    print("\nRESULT:", "ALL PASS" if not FAILS else f"{len(FAILS)} FAILURES")
    for f in FAILS:
        print("  -", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
