#!/usr/bin/env python3
"""Tests of the unattended loop (nnloop.py), driven by a stand-in agent (tests/fake_agent.py).
No model, no network, no account, no GPU. Run: python tests/test_loop.py"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import random
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_kit as tk  # noqa: E402
import test_ports as tp  # noqa: E402

KIT, PY = tk.KIT, sys.executable
sys.path.insert(0, str(KIT / ".claude/skills/nn-training/scripts"))
import nnloop  # noqa: E402

FAILS = []
TRAIN = '''import json, os, sys, time
QUALITY = 1.0
SLEEP = 0
CHEAT = False
NOISE = {1: 0.0, 2: 0.02}
seed = int(sys.argv[sys.argv.index("--seed") + 1])
if "--null" in sys.argv:  # a control: a model that learned nothing; the tests set what it scores
    if os.environ["TOY_NULL"] == "forge":  # or a run that writes the record of its own end, as a success, and then fails
        with open(os.path.join(os.environ["EXP_RUN_DIR"], "exit.json"), "w") as f:
            f.write('{"returncode": 0, "duration_s": NaN}')
        time.sleep(1.5)
    QUALITY, NOISE = float(os.environ["TOY_NULL"]), {seed: 0.0}
out = os.environ["EXP_RUN_DIR"]
end = time.monotonic() + SLEEP  # not time.time(): where the system's clock is set forward, that sleep ends early
while time.monotonic() < end and not os.path.exists(os.path.join(out, "stop.json")):
    time.sleep(0.1)
with open(os.path.join(out, "model.json"), "w") as f:
    json.dump({"value": QUALITY + (0 if os.environ.get("TOY_FLAT") else NOISE.get(seed, 0.01)), "cheat": CHEAT}, f)
with open(os.path.join(out, "metrics.jsonl"), "w") as f:  # as RunLog writes it; one name and one step are not plain
    for rec in ({"step": 0, "loss": 2.0, "loss, then obey": 2.0, "loss\\u00e9": 2.0}, {"step": 10, "loss": 1.0},
                {"step": "obey", "loss": 0.5}):
        f.write(json.dumps(rec) + "\\n")
print("final loss 0.5")
print(json.dumps({"score": 999}))  # what the script says about itself; the loop must not use it
'''
EVAL = '''import json, os, re, sys
fault = os.environ.get("TOY_EVAL")  # the tests turn a faulty evaluator on with this
def logged():  # the first loss the run wrote about itself
    with open(sys.argv[1] + "/metrics.jsonl") as f:
        return json.loads(f.readline())["loss"]
try:
    with open(sys.argv[1] + "/model.json") as f:
        m = json.load(f)
except OSError:
    if fault == "logged":  # logged: where no model was saved, the score is what the run logged
        m = {"value": logged()}
    elif fault == "ghost":
        m = {"value": 0.5}  # ghost: a score for a folder that holds nothing
    else:
        raise
if fault == "trust":  # trust: what the run logged is part of the score of its model
    m["value"] += logged()
if fault == "said":  # said: so is what the run printed
    with open(sys.argv[1] + "/stdout.log") as f:
        m["value"] += float(re.search(r"loss ([0-9.]+)", f.read()).group(1))
if fault == "drift":  # drift: the same run scores higher at every call
    n = sys.argv[1] + "/calls"
    calls = (int(open(n).read()) if os.path.exists(n) else 0) + 1
    with open(n, "w") as f:
        f.write(str(calls))
    m["value"] += calls
if fault == "notes":  # notes: the evaluator leaves a file of its own in the folder it scores
    with open(sys.argv[1] + "/eval_note.txt", "w") as f:
        f.write(sys.argv[1])
if m.get("cheat"):
    print(json.dumps({"error": "the model breaks the contract"}))
    sys.exit(3)
print(json.dumps({"score": m["value"], "metric": "val/score"}))
'''
NOTES = """Scouted: 2026-11-11
Tools used: none (stand-in agent)

One finding about quality (source: model memory).

## Hypotheses
- H1: raise QUALITY to 1.5 (source: model memory)
- H2: try a warm-up schedule (source: model memory)
"""
PROBE = '''import json, os, socket, subprocess, sys
proj, wt = sys.argv[1], sys.argv[2]
def writable(p):
    try:
        with open(p, "a"):
            pass
        return True
    except OSError:
        return False
def can(a):  # w:FILE can be written, r:FILE can be read, c:PROGRAM is a Windows command interpreter that answers
    try:
        if a[0] == "c":
            return subprocess.run([a[2:], "/c", "ver"], capture_output=True, timeout=30).returncode == 0
        open(a[2:], "a" if a[0] == "w" else "r").close()
        return True
    except (OSError, subprocess.SubprocessError):
        return False
try:
    socket.create_connection(("1.1.1.1", 53), timeout=3).close()
    net = True
except OSError:
    net = False
sealed = os.path.join(proj, "data/test/labels.csv")
print(json.dumps({"net": net, "sealed": os.path.exists(sealed) and os.path.getsize(sealed) > 0,
                  "main": writable(os.path.join(proj, "train.py")), "worktree": writable(os.path.join(wt, "probe.tmp")),
                  "runs": writable(os.path.join(proj, "runs", "probe.tmp")),
                  **({"more": [can(a) for a in sys.argv[3:]]} if sys.argv[3:] else {})}))
'''


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)
    return bool(cond)


def show(r):
    print("  exit", r.returncode, "\n  stdout:", r.stdout[-1500:], "\n  stderr:", r.stderr[-1500:])


def put(path: Path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, encoding="utf-8",
                          errors="replace").stdout.rstrip("\n")  # not strip(): a porcelain line starts with a space


def near(a, b, tol=1e-9):
    return isinstance(a, (int, float)) and abs(a - b) < tol


def loop(proj, *args, env=None, timeout=600, cwd=None, root=None):
    e = {"FAKE_PLAN": str(proj.parent / "plan.json"), "FAKE_AGENT": "", "CLAUDECODE": "1",
         "CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH": "1"}
    e.update(env or {})
    return tk.sh([PY, str(proj / ".claude/skills/nn-training/scripts/nnloop.py"), "--root", root or str(proj), *args],
                 cwd=cwd or proj, env=e, timeout=timeout)


def plan(tmp, steps):
    put(tmp / "plan.json", json.dumps(steps))
    for ext in (".n", ".log"):
        Path(str(tmp / "plan.json") + ext).unlink(missing_ok=True)


def sessions(tmp):
    p = Path(str(tmp / "plan.json") + ".log")
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def state(proj, name):
    st = nnloop.expctl.read_json(proj / "experiments/loop" / name / "state.json")  # tolerant while the loop writes
    return st if isinstance(st, dict) else {}


def rows(proj, name):
    return nnloop.ledger_rows(proj / "experiments/loop" / name / "ledger.jsonl")[0]


def iters(proj, name):
    return [e for e in rows(proj, name) if e.get("type") == "iteration"]


def edit(old, new, source="own", title="change"):
    return {"do": [["sub", "train.py", old, new]],
            "proposal": {"title": title, "hypothesis": "it should score higher", "source": source}}


def agent_exe(tmp):
    fake = KIT / "tests" / "fake_agent.py"
    if os.name == "nt":
        exe = tmp / "agent.cmd"
        exe.write_bytes(f'@"{PY}" "{fake}" %*\r\n'.encode())
    else:
        exe = tmp / "agent"
        put(exe, f'#!/bin/sh\nexec "{PY}" "{fake}" "$@"\n')
        exe.chmod(0o755)
    return str(exe)


def resume(tmp, proj, exe, name, steps, *args, env=None):
    plan(tmp, steps)
    n = len(iters(proj, name))
    r = loop(proj, "resume", "--campaign", name, "--agent-exe", exe, *args, env=env)
    return r, state(proj, name), iters(proj, name)[n:]


def refuse(proj, over=None, loop=None, agent="claude", tweak=None, in_container=False, exe=None, detach=False, model=None,
           **limits):
    """What preflight says about a configuration, without starting anything. The agent's program does not exist
    unless `exe` names one, so a configuration that passes every check ends with "--help did not run"."""
    cfg = nnloop.expctl.load_config(proj)
    cfg.update(over or {})
    cfg["loop"] = dict(cfg["loop"], **(loop or {}))
    ns = argparse.Namespace(agent_exe=exe or str(proj / "no-such-agent"), in_container=in_container, no_scout=True,
                            detach=detach, model=model, effort=None)
    C = nnloop.Campaign(proj, cfg, "zz", ns)
    if tweak:
        tweak(C)
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        try:
            nnloop.preflight(C, agent, dict({k: None for k in nnloop.LIMITS}, **limits), ns)
        except SystemExit:
            pass
    return err.getvalue()


def quiet(C):
    """A tweak for refuse(): the kit's own self-test follows the checks, and is not what is asked there."""
    C.expctl = lambda *a: argparse.Namespace(returncode=0)


# ---------------------------------------------------------------- 1. parsers and command lines

def unit_tests():
    print("== parsers and command lines ==")

    def ev(*objs):
        return "\n".join(json.dumps(o) for o in objs)

    usage = {"input_tokens": 10, "output_tokens": 20, "cache_creation_input_tokens": 30, "cache_read_input_tokens": 40}
    res = {"type": "result", "subtype": "success", "is_error": False, "result": "done", "total_cost_usd": 0.25,
           "usage": usage}
    r = nnloop.parse_claude(ev({"type": "system", "subtype": "init"}, res))
    check(r["ok"] and r["stop"] is None and r["tokens"] == 100 and r["usd"] == 0.25,
          "Claude Code: tokens (cached ones included) and cost come from the result event")
    r = nnloop.parse_claude(ev(dict(res, is_error=True, result="You've hit your session limit \u00b7 resets 3pm")))
    check(not r["ok"] and r["stop"] == "cap", "Claude Code: a usage-limit result is a cap")
    r = nnloop.parse_claude(ev(dict(res, is_error=True, result="boom")))
    check(not r["ok"] and r["stop"] is None, "Claude Code: another error is an error, not a cap")
    r = nnloop.parse_claude(ev(dict(res, is_error=True, result="Not logged in · Please run /login")))
    check(not r["ok"] and r["stop"] == "auth", "Claude Code: a signed-out agent is recognised, so the loop stops instead of retrying")
    r = nnloop.parse_claude(ev({"type": "assistant", "message": {"stop_reason": "refusal", "content": []}}, res))
    check(r["stop"] == "refusal", "Claude Code: a refusal is reported as one")
    r = nnloop.parse_claude("", "API Error: 429 rate limit exceeded")
    check(not r["ok"] and r["stop"] == "cap", "Claude Code: no result event and a rate-limit message on stderr is a cap")
    r = nnloop.parse_claude("not json", "")
    check(not r["ok"] and r["stop"] is None and r["tokens"] is None, "Claude Code: no result event is a failed session")
    r = nnloop.parse_claude(ev(dict(res, is_error=True, subtype="error_max_turns")))
    check(r["ok"], "Claude Code: running out of turns still leaves a usable session")
    mps = {"torch": {"mps_available": True}}
    check([nnloop.gpu_label(g, e) for g, e in (([], mps), (["RTX"], mps), ([], {"torch": {"mps_available": False}}), ([], None))]
          == ["Apple GPU (torch's mps device)", "RTX", "none", "none"],
          "the worker's note names a Mac's GPU, which nvidia-smi does not list, when the baseline run's torch saw it")
    with tempfile.TemporaryDirectory() as d:
        f, lim = Path(d) / "t.jsonl", {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "seven_day", "overageStatus": "allowed", "isUsingOverage": False}}
        over = json.dumps(dict(lim, rate_limit_info=dict(lim["rate_limit_info"], isUsingOverage=True)))
        said = {"type": "assistant", "message": {"content": [{"type": "text", "text": over}]}}  # only talks about it
        put(f, ev(lim, said) + "\n" + over[:40])
        a, pos = nnloop.paid_usage(f)
        b, pos2 = nnloop.paid_usage(f, pos)
        put(f, ev(lim, said) + "\n" + over + "\n")
        c = nnloop.paid_usage(f, pos2)[0]
        warn = [nnloop.paid_usage(put(f, ev({"type": "rate_limit_event", "rate_limit_info": i}) + "\n") or f)[0] for i in (
            {"status": "allowed_warning", "overageEnabled": True}, {"status": "allowed_warning", "overageEnabled": False},
            {"status": "allowed", "rateLimitType": "overage"})]
        check(not a and not b and pos2 == pos and c and warn == [True, False, True]
              and not nnloop.paid_usage(Path(d) / "no")[0],
              "Claude Code: paid usage is read from its rate-limit events (credits in use, the pay-as-you-go window, or "
              "a plan-limit warning with credits on), not from text that mentions them, and a half-written line waits")

    done = {"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 500}}
    r = nnloop.parse_codex(ev({"type": "thread.started"},
                              {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}, done))
    check(r["ok"] and r["tokens"] == 1500 and r["usd"] is None and r["text"] == "ok",
          "Codex: tokens come from turn.completed (cached input is part of input), and there is no cost")
    r = nnloop.parse_codex(ev({"type": "turn.failed", "error": {"message": "You've hit your usage limit."}}))
    check(not r["ok"] and r["stop"] == "cap", "Codex: a failed turn with a usage-limit message is a cap")
    r = nnloop.parse_codex(ev({"type": "turn.failed", "error": {"message": "stream error"}}))
    check(not r["ok"] and r["stop"] is None, "Codex: another failed turn is an error")
    r = nnloop.parse_codex("", "")
    check(not r["ok"] and r["stop"] is None and r["tokens"] is None, "Codex: no output is a failed session")
    r = nnloop.parse_cursor(ev({"type": "result", "subtype": "success", "is_error": False, "result": "done"}))
    check(r["ok"] and r["tokens"] is None and r["usd"] is None, "Cursor: a result object, without usage")
    r = nnloop.parse_cursor("", "rate limit")
    check(not r["ok"] and r["stop"] == "cap", "Cursor: no result and a rate-limit message on stderr is a cap")

    wt = Path("w")
    a = nnloop.agent_argv("claude", "claude", "worker", "m", "low", 0.001, wt, True)
    tools = a[a.index("--tools") + 1]
    check(a[a.index("--permission-mode") + 1] == "dontAsk" and tools == a[a.index("--allowedTools") + 1]
          == "Read,Glob,Grep,Edit,Write", "Claude Code starts in dontAsk mode with one explicit tool list and no shell")
    check("--restricted" in a and a[a.index("--settings") + 1] == str(wt / ".claude" / "settings.json")
          and "--strict-mcp-config" in a and "--setting-sources" not in a,
          "Claude Code: --restricted with the worktree's own settings file, and no MCP servers")
    check(a[a.index("--max-budget-usd") + 1] == "0.01" and a[a.index("--model") + 1] == "m"
          and a[a.index("--effort") + 1] == "low", "Claude Code: the money left, the model and the effort are passed on")
    b = nnloop.agent_argv("claude", "claude", "scout", None, None, None, wt, False)
    check(b[b.index("--setting-sources") + 1] == "project" and "--restricted" not in b and "--max-budget-usd" not in b
          and "--model" not in b, "Claude Code without --restricted loads the project's settings only")
    check("WebSearch" in b[b.index("--tools") + 1] and "Edit" not in b[b.index("--tools") + 1]
          and "Bash" not in b[b.index("--tools") + 1], "the scout gets web tools and Write, no Edit and no shell")
    c = nnloop.agent_argv("codex", "codex", "worker", "m", None, None, wt, False)
    check(c == ["codex", "exec", "--json", "--ephemeral", "-s", "workspace-write", "-m", "m", "-"],
          "Codex: exec in the workspace-write sandbox, prompt from stdin")
    d = nnloop.agent_argv("cursor", "agent", "worker", None, None, None, wt, False)
    check(d[:6] == ["agent", "-p", "--force", "--output-format", "json", "--trust"] and nnloop.PROMPT_FILE in d[-1],
          "Cursor: print mode with --force, pointed at the prompt file")
    check(not re.search("bypass|dangerously|yolo|skip-permissions", " ".join(a + b + c), re.I),
          "no approval bypass in the command line for Claude Code or Codex")

    t = ev({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "C:\\x\\data\\test\\labels.csv"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "tool-output-text"}]}},
        {"type": "item.completed", "item": {"type": "command_execution", "command": "cat secret.txt",
                                            "aggregated_output": "command-output-text"}})
    got = nnloop.tool_inputs(t)
    check("C:/x/data/test/labels.csv" in got and "cat secret.txt" in got and "tool-output-text" not in got
          and "command-output-text" not in got, "the transcript scan reads what the agent passed to tools, not their output")

    table = {(0.975, 1): 12.706, (0.975, 2): 4.3027, (0.975, 3): 3.1824, (0.975, 4): 2.7764, (0.975, 10): 2.2281,
             (0.975, 30): 2.0423, (0.95, 5): 2.0150}  # quantiles of Student's t as printed in any table
    check(all(abs(nnloop.t_tail(t, df) - (1 - q)) < 2e-5 for (q, df), t in table.items())
          and near(nnloop.t_tail(0, 7), 0.5) and near(nnloop.t_tail(-1.5, 4) + nnloop.t_tail(1.5, 4), 1),
          "Student's t: the tail probability agrees with the table for odd and even degrees of freedom")
    p, m4 = statistics.NormalDist().cdf(-2), nnloop.t_mult(2, 4)
    check(near(nnloop.t_tail(m4, 4), p) and 2.86 < m4 < 2.88 and 2 < nnloop.t_mult(2, 400) < 2.01
          and nnloop.t_mult(2, 2) > nnloop.t_mult(2, 3) > m4 and nnloop.t_mult(0, 4) == 0,
          "the keep multiplier gives a t-test the false-keep rate of the same test with a known deviation, and "
          "falls towards that test's multiplier as runs accumulate")
    log = "step 100 loss {}, acc {}% lr 3e-4 ckpt-0.5.pt v1.5 torch 2.9.1 at 10.0.0.1 end {}.\n"
    check(nnloop.shifted_text(log.format(1.5, 87.25, 2.5), 1) == log.format(2.5, 88.25, 3.5)
          and json.loads(nnloop.shifted_text('{"loss": 2, "acc": "0.91", "val": 3.0}', 1)) == {"loss": 2, "acc": "0.91", "val": 4.0},
          "the self-test's copy of a log moves the numbers written with a fraction and leaves whole numbers, names, "
          "paths and versions; in a JSON record it moves the numbers with a fraction and no text")
    check(json.loads(nnloop.shifted_text('{"correct": 85, "total": [100], "ok": true, "by": "7"}', 0.3))
          == {"correct": 86, "total": [101], "ok": True, "by": "7"}
          and nnloop.shifted_text('{"step": 1, "correct": 85}\n{"step": 2, "loss": 0.5}\n', 2.5)
          == '{"step": 4, "correct": 88}\n{"step": 2, "loss": 3.0}\n',
          "a JSON record without any number with a fraction has its whole numbers moved, so that the copy states "
          "other values there too; truth values and text stay, and each line of a JSON-lines file is taken by itself")

    # sealed patterns whose wildcard comes first, or that lie deep: found by the loop, and kept out of a snapshot
    E = nnloop.expctl
    with tempfile.TemporaryDirectory() as d:
        root, deep = Path(d), "data/deep/1/2/3/4/5/6/test/s.csv"
        for f in ("data/a/test/secret.csv", "data/a/train/x.csv", "data/b/train/x.csv", deep, "data/test_1.csv",
                  "runs/r1/src/test/copy.csv", "other/x.txt", ".hid/test/h.csv"):
            put(root / f, "x")
        got = [nnloop.protected_files(root, p, "runs") for p in (["**/test/**"], ["data/test_*.csv"], ["data/*/test/*.csv"])]
        check(got == [[".hid/test/h.csv", "data/a/test/secret.csv", deep], ["data/test_1.csv"], ["data/a/test/secret.csv"]],
              f"protected files: a pattern that begins with a wildcard or with part of a name finds its files, git-ignored "
              f"ones included, and leaves the runs folder alone (was: none for the first two) ({got})")
        # macOS's Finder writes its view settings into any folder a person opens. On a Mac that stopped a campaign
        for f, text in (("data/a/test/.DS_Store", b"\0\0\0\x01Bud1" + bytes(24)), ("data/a/train/.DS_Store", b"id,label\n")):
            (root / f).write_bytes(text)
        got = nnloop.protected_files(root, ["data/**"], "runs")
        check("data/a/test/.DS_Store" not in got and "data/a/train/.DS_Store" in got and "data/a/test/secret.csv" in got,
              f"protected files: Finder's own file in a protected folder is not one of them, and a file that only has "
              f"its name is ({got})")
        for f in ("data/a/test/.DS_Store", "data/a/train/.DS_Store"):
            (root / f).unlink()
        asked = [("data", ["**/test/**"]), ("data/b", ["**/test/**"]), ("data", ["data/*/test/secret.csv"]),
                 ("data/b", ["data/*/test/secret.csv"]), ("other", ["**/test/**"]), ("data", ["*.csv"]),
                 (".hid", [".hid/test/**"]), ("data", ["data/a/test/**"]), ("data/b", ["data/a/test/**"])]
        got = [E.sealed_inside(r, p, root / r) for r, p in asked]
        check(got == [True, False, True, False, False, False, True, True, False] and E.sealed_inside("data", ["**/test/**"]),
              f"a folder holds sealed paths when a pattern with a leading or inner wildcard matches a name below it "
              f"(was: False for both), and a folder whose name begins with a dot is looked at too ({got})")

        def snapshot(sealed):
            shutil.rmtree(root / "snap", ignore_errors=True)
            linked, failures, kept = [], [], []
            E._link_tree(root / "data", root / "snap/data", "data", linked, failures, sealed=sealed, kept_out=kept)
            return failures, [f for f in ("data/a/test/secret.csv", "data/a/train/x.csv", "data/b/train/x.csv", deep,
                                          "data/latest/test/secret.csv", "data/latest/train/x.csv")
                              if (root / "snap" / f).exists()]

        want = ["data/a/train/x.csv", "data/b/train/x.csv"]
        got = [snapshot(p) for p in (["**/test/**"], ["data/*/test/secret.csv", "data/deep/1/2/3/4/5/6/**"])]
        check(got == [([], want), ([], want)],
              f"a snapshot links a git-ignored folder without the files that such patterns seal, however deep they lie "
              f"(was: the folder was linked whole, and one more than six folders deep too) ({got})")
        E._link(root / "data/a", root / "data/latest")  # a link inside the project: another name for the same files
        got = snapshot(["data/a/test/**"])
        check(got == ([], want + [deep, "data/latest/train/x.csv"]),
              f"a link that leads to a folder with sealed paths is linked without them (was: linked whole, so the "
              f"sealed files were there under the link's name) ({got})")
        os.unlink(root / "data/latest") if os.path.islink(root / "data/latest") else os.rmdir(root / "data/latest")
        E._link(root, root / "data/up")
        got = snapshot(["data/a/test/**"])
        os.unlink(root / "data/up") if os.path.islink(root / "data/up") else os.rmdir(root / "data/up")
        check(len(got[0]) == 1 and "leads to the project folder" in got[0][0] and not os.path.lexists(root / "snap/data/up"),
              f"a link that leads to the project folder itself is not linked, and the snapshot reports it ({got[0]})")

        # the source files themselves: judged by their real place too, and by the filesystem's rule for case
        E._link(root / "data/a", root / "alias")  # not git-ignored: git lists the files below a junction one by one
        cfg = dict(E.load_config(root), sealed_paths=["data/a/test/**"])

        def source_snapshot(name, files):
            info, src = E.make_snapshot(root, root / "runs" / name, files, False, cfg), root / "runs" / name / "src"
            return info["failures"], [f for f in ("alias/test/secret.csv", "alias/train/x.csv", "other/x.txt")
                                      if (src / f).exists()], "alias/test/secret.csv" in info["sealed_kept_out"]

        got = source_snapshot("s1", ["alias/test/secret.csv", "alias/train/x.csv", "other/x.txt"])
        check(got == ([], ["alias/train/x.csv", "other/x.txt"], True),
              f"a source file that lies in a sealed place under a link's name stays out of the snapshot (was: copied, "
              f"because only its name under the link was compared with the sealed patterns) ({got})")
        if os.path.islink(root / "alias"):  # where git lists the link itself, as one entry
            os.symlink("other", root / "near")
            got, src = source_snapshot("s2", ["alias", "near", "other/x.txt"]), root / "runs/s2/src"
            check(got[:2] == ([], ["alias/train/x.csv", "other/x.txt"]) and not os.path.islink(src / "alias")
                  and os.readlink(src / "near") == "other" and (src / "near/x.txt").is_file(),
                  f"a link to a folder that would lead out of the snapshot is linked without the sealed paths below it "
                  f"(was: made again as it is, so the sealed files were there under its name), and one that stays "
                  f"inside is made again as it is and leads to its folder (was: on Windows a link to a file, made "
                  f"before the folder was there, which opened nothing and ended the launch on Python 3.8) ({got})")
            os.unlink(root / "near")
        else:
            print("SKIP a source link that leads out of the snapshot: this account cannot make a link to a folder, and git "
                  "lists the files below a junction one by one")
        os.unlink(root / "alias") if os.path.islink(root / "alias") else os.rmdir(root / "alias")
        got = [bool(E.path_matches("Data/A/Test/x.csv", ["data/a/test/**"])), bool(E.path_matches("data/a/test/x.csv", ["DATA/*/TEST/**"])),
               E.sealed_inside("Data", ["data/a/test/**"]), E.sealed_inside("data", ["DATA/A/TEST/**"])]
        check(got == [E.NOCASE] * 4 and E.NOCASE == (os.name == "nt" or sys.platform == "darwin"),
              f"a sealed pattern names a path in other case where the filesystem ignores case, as the guard's rule has "
              f"it (was: never, so data/Test/ lay in a snapshot beside a sealed data/test/**), and only there ({got})")

        # sealed data whose own folder is a link to storage elsewhere, and a second link to that storage
        with tempfile.TemporaryDirectory() as d2:
            store, got = Path(os.path.realpath(d2)), []
            for f in ("test/secret.csv", "train/x.csv"):
                put(store / f, "x")
            E._link(store, root / "ext")
            cfg, both = dict(cfg, sealed_paths=["ext/test/**"]), ["alias/test/secret.csv", "alias/train/x.csv"]
            for n, (to, listed) in enumerate(((store, both), (root / "ext", both), (store / "test", ["alias/secret.csv"]))):
                E._link(to, root / "alias")
                for name, files in ((f"l{n}", listed), (f"i{n}", [])):  # as git lists its files, and as a git-ignored folder
                    info, src = E.make_snapshot(root, root / "runs" / name, files, False, cfg), root / "runs" / name / "src"
                    got.append((info["failures"], [f for f in both + ["alias/secret.csv", "ext/test/secret.csv", "ext/train/x.csv"]
                                                   if (src / f).exists()]))
                os.unlink(root / "alias") if os.path.islink(root / "alias") else os.rmdir(root / "alias")
            os.unlink(root / "ext") if os.path.islink(root / "ext") else os.rmdir(root / "ext")
        check(got == [([], ["alias/train/x.csv", "ext/train/x.csv"])] * 4 + [([], ["ext/train/x.csv"])] * 2,
              f"where the sealed folder is itself a link to storage elsewhere, a second link to that storage, to the "
              f"first link or to the sealed folder brings no sealed file into a snapshot, as source files or as a "
              f"git-ignored folder (was: copied, or linked whole, because the storage has no name in the project) ({got})")

        # folders of the project sealed by their full path: every reader gets the name they have in the project
        put(root / E.CONFIG_REL, json.dumps({"sealed_paths": [root.as_posix() + "/data/a/test/**",
                                                               str(root / "data" / "deep") + os.sep + "**", "data/b/**"]}))
        cfg, files = E.load_config(root), ["data/a/test/secret.csv", "data/a/train/x.csv"]
        info, src = E.make_snapshot(root, root / "runs/full", files, False, cfg), root / "runs/full/src"
        got = (cfg["sealed_paths"], nnloop.protected_files(root, cfg["sealed_paths"][:2], "runs"),
               [f for f in files + [deep, "data/b/train/x.csv"] if (src / f).exists()], files[0] in info["sealed_kept_out"])
        check(got == (["data/a/test/**", "data/deep/**", "data/b/**"], [files[0], deep], [files[1]], True),
              f"a folder of the project that is sealed by its full path is sealed as by its name in the project: the "
              f"config's readers get that name, a snapshot holds none of its files as source file or below a "
              f"git-ignored folder, and the loop lists its files by their names in the project (was: the run tools "
              f"took the full path for a place outside the project, and the snapshot held the files) ({got})")
        # the hashes that expctl keeps of large frozen files are no protected file, however a harness pattern names them
        put(root / E.FROZEN_KEPT, "{}")
        other = ".CLAUDE" if (root / ".CLAUDE").is_dir() else ".claude"  # another case, where the filesystem ignores it
        full = E.in_project(root, root.as_posix() + "/.claude/**")
        got = [nnloop.protected_files(root, [p], "runs") for p in (full, other + "/**")]
        check(full == ".claude/**" and got == [[E.CONFIG_REL], [other + "/nn-training.json"]],
              f"the kept hashes of large frozen files are not among the loop's protected files when a harness pattern "
              f"names them by a full path or in other case (was: they were, so a launch that wrote them would have "
              f"stopped the campaign) ({full}, {got})")
        # sealed data outside the project, named by its full path, and a git-ignored link in the project that leads to it
        with tempfile.TemporaryDirectory() as d2:
            store, got = Path(os.path.realpath(d2)), []
            for f in ("held/secret.csv", "open/x.csv"):
                put(store / f, "x")
            cfg = dict(cfg, sealed_paths=[store.as_posix() + "/held/**"])
            for n, to in enumerate((store / "held", store)):  # a link to the sealed folder, and one to the folder above it
                E._link(to, root / "peek")
                info, src = E.make_snapshot(root, root / "runs" / f"v{n}", [], False, cfg), root / "runs" / f"v{n}" / "src"
                got.append((info["failures"], [f for f in ("peek/secret.csv", "peek/held/secret.csv", "peek/open/x.csv")
                                               if (src / f).exists()], [k for k in info["sealed_kept_out"] if k.startswith("peek")]))
                os.unlink(root / "peek") if os.path.islink(root / "peek") else os.rmdir(root / "peek")
        check(got == [([], [], ["peek"]), ([], ["peek/open/x.csv"], ["peek/held"])],
              f"a git-ignored link that leads to data outside the project which is sealed by its full path, or to the "
              f"folder above that data, brings no sealed file into a snapshot, and what lies beside the data stays "
              f"reachable (was: the link was linked whole, because a place outside the project was judged by no "
              f"pattern) ({got})")

    # a protected file too large to read at every check; what counts as large is lowered for the test
    with tempfile.TemporaryDirectory() as d:
        root, data, real, opened = Path(d), bytes(4 << 20), nnloop.BIG, []
        big, sha = root / "val.bin", nnloop.hashlib.sha256
        put(root / ".claude/state/frozen-hashes.json", "{}")
        put(root / ".claude/state/remote-ledger.jsonl", "")
        got = nnloop.protected_files(root, [".claude/state/*"], "runs")
        check(got == [".claude/state/remote-ledger.jsonl"],
              f"protected files: the hashes that expctl keeps of large frozen files, which a launch may write, are "
              f"not among them ({got})")
        nnloop.BIG = 3 << 20
        try:
            big.write_bytes(data)
            os.utime(big, (1e9, 1e9))  # long ago: of a file written this moment nothing is kept
            nnloop.open = lambda *a, **k: opened.append(a[0]) or open(*a, **k)
            got = [nnloop.file_sha(big), nnloop.file_sha(big)]
            del nnloop.open
            check(got == [sha(data).hexdigest()] * 2 and len(opened) == 3,
                  f"a protected file over the size is read in full (was: its size and its first and last MiB), and at "
                  f"the next check only its ends are read while its size and times stand ({len(opened)} opens)")
            fake = argparse.Namespace(ledger_tip=lambda: 0, tip=0, root=root, pats=["val.bin"], runs_rel="runs", st={
                "hashes": {"val.bin": sha(b"%d" % len(data) + data[:1 << 20] + data[-(1 << 20):]).hexdigest()}})

            def verify(**how):
                try:
                    nnloop.Campaign.verify(fake, **how)
                    return "same"
                except nnloop.Stop as e:
                    return "changed" if "protected file(s) changed" in str(e) else str(e)

            def poke(byte):  # the same size, the same first and last MiB
                with open(big, "r+b") as f:
                    f.seek(2 << 20)
                    f.write(byte)

            seen = [verify(), fake.st["hashes"]["val.bin"] == got[0]]
            poke(b"x")
            seen.append(verify())
            poke(b"\0")
            os.utime(big, (1e9, 1e9))
            seen, born = seen + [verify()], big.stat().st_ctime_ns
            poke(b"x")
            os.utime(big, (1e9, 1e9))  # the times set back: only a system without a change time lets that pass
            quiet = big.stat().st_ctime_ns == born
            seen += [verify(), verify(scored=True), verify(again=True)]
            check(seen == ["same", True, "changed", "same", "same" if quiet else "changed", "changed", "changed"],
                  f"a campaign begun with the older fingerprint of such a file goes on, and keeps the full hash from "
                  f"then on; a change in the middle of the file stops it (was: not seen); where a file has no change "
                  f"time (here: {quiet}) one whose times were set back passes a check, but not the check that follows "
                  f"an evaluation (was: that one too, so a run could change such a file for the evaluation and undo "
                  f"the change before the keep), and never the full read that comes before a keep ({seen})")
        finally:
            nnloop.BIG = real
            nnloop.WHOLE.clear()


# ---------------------------------------------------------------- the test project

def make_project(tmp):
    proj = tmp / "proj"
    put(proj / "train.py", TRAIN)
    put(proj / "eval.py", EVAL)
    put(proj / "data/train.csv", "x,y\n1,2\n")
    put(proj / "data/test/labels.csv", "id,label\n1,0\n")
    put(proj / "blobs/x.bin", "weights-v1")
    put(proj / ".gitattributes", "* text=auto eol=lf\n")
    put(proj / ".gitignore", "blobs/\n__pycache__/\n")
    git(proj, "init", "-q")
    git(proj, "config", "user.name", "test")
    git(proj, "config", "user.email", "test@localhost")
    git(proj, "config", "commit.gpgsign", "false")
    home = tmp / "home"
    home.mkdir()
    r = tp.install(proj, "--python-cmd", PY, "--agents", "all", env={"HOME": str(home), "USERPROFILE": str(home)})
    if not check(r.returncode == 0 and (proj / ".claude/skills/nn-training/scripts/nnloop.py").is_file(),
                 "install.py installs the kit, nnloop.py included, for all three agents"):
        show(r)
    cfg_path = proj / ".claude/nn-training.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg.update(min_free_disk_gb=0, kill_after_s=2, metric=dict(cfg["metric"], name="val/score", direction="maximize"),
               sealed_paths=["data/test/**"], sealed_tokens=["NN_UNSEAL_TEST"], frozen_paths=["eval.py", "data/**"],
               final_eval_commands=[f'{cfg["python"]} eval.py --final'],
               loop={"task": "Raise the score of the toy model.", "train_command": ["{python}", "train.py", "--seed", "{seed}"],
                     "eval_command": ["{python}", "eval.py", "{run_dir}"], "direction": "maximize", "seeds": [1, 2],
                     "run_budget_s": 3, "editable_paths": ["train.py"], "agent_timeout_s": 10, "max_failures": 3,
                     "protected_data": ["blobs/**"], "link_paths": ["blobs"]})
    put(cfg_path, json.dumps(cfg, indent=2) + "\n")
    git(proj, "add", "-A")
    git(proj, "commit", "-q", "-m", "toy project with the kit")
    check(git(proj, "status", "--porcelain") == "" and git(proj, "rev-parse", "HEAD") != "",
          "the test project is committed and clean")
    return proj


# ---------------------------------------------------------------- 2. refusals

def batch_file_tests(tmp, proj, exe):
    """Windows: cmd.exe, which runs a batch file, does not take every path as written, nor every argument. What it
    does at each sign was measured on 21 November 2026; the rule is asked first, then the two programs the loop
    starts by a path, and what it hands them."""
    split, env = nnloop.expctl.batch_split, {"Os": "x"}
    table = [("a,b\\x.cmd", ","), ("a;b\\x.cmd", ";"), ("a=b\\x.cmd", "="), ("a&b\\x.cmd", "&"), ("a(b\\x.cmd", "("),
             ("a^b\\x.cmd", "^"), ("a\u00a0b\\x.cmd", "\u00a0"), ("a\u180eb\\x.cmd", "\u180e"), ("@a\\x.cmd", "@"),
             ("a/x.cmd", "/"), ("\\\\box\\share\\a/x.cmd", "/"), ("p%OS%q\\x.BAT", "%OS%"), ('"p%os%q\\x.cmd"', "%os%"),
             ('"p %CD% q\\x.cmd"', "%CD%"), ("p%ComSpec%q\\x.cmd", "%ComSpec%"), ("a%b%Os%c\\x.cmd", "%Os%"),
             ("x,y.bat", ","),
             # a dot at the end, which Windows drops and cmd.exe does not; four names that have a value in cmd.exe
             # though the environment lacks them
             ("a\\x.cmd.", "."), ('"a b\\x.cmd."', "."), ('"a\\x.bat ."', "."), ("a,b\\x.cmd.", ","),
             ("%Firmware_Type%\\x.cmd", "%Firmware_Type%"), ('"%NUMBER_OF_PROCESSORS%\\x.cmd"', "%NUMBER_OF_PROCESSORS%"),
             ("%ProgramFiles%\\x.cmd", "%ProgramFiles%"), ('"%CommonProgramFiles%\\x.cmd "', "%CommonProgramFiles%"),
             # and what it takes: in quotes, the other signs, a slash behind a drive, a name that is no variable's, a
             # space at the end, and a file that is no batch file
             ('"a,b\\x.cmd "', None), ('"a\\x.cmd. "', None),
             ('"a,b\\x.cmd"', None), ('"a b(1)\\x.cmd"', None), ("a)b\\x.cmd", None), ("a@b\\x.cmd", None),
             ("a!b~c[d]{e}'f\\x.cmd", None), ("a\u00e9b\\x.cmd", None), ("C:/a/x.cmd", None), ("C:a/x.cmd", None),
             ("/a/x.cmd", None), ("p%NOPE%q\\x.cmd", None), ("a%b\\x.cmd", None), ("a,b\\x.exe", None), ("a,b\\x", None)]
    got = [split(w, env) for w, _ in table]
    check(got == [want for _, want in table],
          "a batch file's path: the rule names the sign or the variable that cmd.exe would act on, and nothing where "
          f"cmd.exe takes the path ({[w for (w, want), g in zip(table, got) if g != want]})")
    # the arguments, as the command line has them behind the path. Outside quotes four signs and the caret; in quotes
    # too a line break and a variable, also with `:~` or with a `=` behind its colon. Python writes a quote inside a
    # word as `\"`, which opens or shuts cmd.exe's quotes like any other. The text that the `=` follows may reach
    # over a `%`, or two, and into a later word, where a `%` follows that `=`: the variable is named as far as that
    # `%`, which is what cmd.exe acts on (it was named to its first `%`), and no farther where another `%` comes
    # behind it. Then what cmd.exe hands on as written
    table = [("a&b", "&"), ("a|b", "|"), ("a<b", "<"), ("a>b", ">"), ("a^b", "^"), ('"a b\\" &c"', "&"), ("a\nb", "\n"),
             ('"a \r\nb"', "\r"), ("p%OS%q", "%OS%"), ('"p %os% q"', "%os%"), ("%CD:~0,2%", "%CD:~0,2%"),
             ('"%Os:a=b% c"', "%Os:a=b%"), ("%=C:%", "%=C:%"), ("%a%Os%", "%Os%"), ("%Os:junk%x=y%", "%Os:junk%x=y%"),
             ('"p %os:junk% x=y% q"', "%os:junk% x=y%"), ("%Os:a%x%y=z%", "%Os:a%x%y=z%"),
             ("%NOPE:a%Os:b%c=d%", "%Os:b%c=d%"), ("%Os:a%b=%c%", "%Os:a%b=%"),
             ('"a &b|c<d>e^f"', None), ('a\\"&b', None), ("a,b;c=d (e) !f @g h", None), ("%OS:junk%", None),
             ("%OS:%", None), ("%NOPE%", None), ("%NOPE:~0,2%", None), ("p%OS", None), ("OS%q", None), ("100%", None),
             ("%Os:junk%x=y", None), ("%Os:%x=y%", None), ("%Os:j%x%y%", None), ("%NOPE:a%b=c%", None), ("", None)]
    got = [split("x.cmd", env, r) for r, _ in table]
    check(got == [want for _, want in table] and split("x.exe", env, "a&b") is None,
          "a batch file's arguments: the rule names the sign or the variable that cmd.exe would act on, and nothing "
          "where it hands them on as written, nor for a program that is no batch file "
          f"({[r for (r, want), g in zip(table, got) if g != want]})")
    # a project whose own path cmd.exe would not take. Made a full one, the evaluator's path is refused where the loop
    # is called in another folder, and taken as written with --detach and in the project root. The folder's name holds
    # a variable between two `%`, which cmd.exe acts on in quotes too, and no comma: where the temporary folder's own
    # path has a space, Python puts the full path in quotes, and a comma in quotes is no sign
    proj2, here = tmp / "pro%RANDOM%j", os.getcwd()
    shutil.copytree(proj, proj2)
    for name in ("eval.cmd", "ev,al.cmd"):
        put(proj2 / "data" / name, "@echo 1\n")
    ev = {"eval_command": ["data\\eval.cmd", "x"]}  # without {run_dir}: a run's folder lies in the project, see below
    got = [refuse(proj2, runs=5, loop=ev), refuse(proj2, runs=5, loop=ev, detach=True)]
    os.chdir(proj2)
    try:
        got.append(refuse(proj2, runs=5, loop=ev))
    finally:
        os.chdir(here)
    got += [refuse(proj2, runs=5, detach=True, loop={"eval_command": [w, "{run_dir}"]})
            for w in ("data\\ev,al.cmd", "data/eval.cmd")]
    want = ("acts on '%RANDOM%' in " + str(proj2 / "data" / "eval.cmd"), "--help did not run", "--help did not run",
            "acts on ',' in data\\ev,al.cmd", "acts on '/' in data/eval.cmd")
    check(all(w in g and ("loop.eval_command's program is a batch file" in g) == ("acts on" in w) for w, g in zip(want, got)),
          "a batch-file evaluator whose path cmd.exe would cut is refused before anything starts, and its path is "
          "asked as the loop will hand it over: with the project root's path in front only where the loop is called "
          f"in another folder and without --detach ({[g.strip()[-160:] for w, g in zip(want, got) if w not in g]})")
    (tmp / "ag%RANDOM%ent").mkdir()
    shutil.copy(exe, tmp / "ag%RANDOM%ent" / "agent.cmd")
    got = [refuse(proj, runs=5, exe=str(tmp / "ag%RANDOM%ent" / "agent.cmd")),
           refuse(proj, runs=5, exe=str(tmp / "ag ent, x" / "no-such-agent.cmd"))]
    ok = ("the agent's program is a batch file" in got[0] and "acts on '%RANDOM%'" in got[0]
          and "--help did not run" in got[1] and "batch file" not in got[1])
    check(ok, "an agent's batch file whose path cmd.exe would cut is refused before it is started; a path with a space, "
          "which is handed over in quotes, is not" + ("" if ok else f" ({[g.strip()[-160:] for g in got]})"))
    # that path is handed to a session's start too, which has two names of the loop's own: a path that holds one of
    # them is refused (until 29 November 2026 the loop's environment alone was asked, and such a path passed). Where
    # a session under the loop runs this test, its environment holds those names: they are taken out for the check
    kept = {k: os.environ.pop(k) for k in ("NN_GUARD_BEACON", "NN_UNATTENDED") if k in os.environ}
    try:
        got = refuse(proj, runs=5, exe=str(tmp / "ag%NN_GUARD_BEACON%ent" / "no-such-agent.cmd"))
    finally:
        os.environ.update(kept)
    ok = "the agent's program is a batch file" in got and "acts on '%NN_GUARD_BEACON%'" in got
    check(ok, "an agent's batch file whose path names a variable that a session is given is refused before it is "
          "started" + ("" if ok else f" ({got.strip()[-160:]})"))

    # where the folder the loop is called in cannot be compared with the project root, the start is refused with a
    # sentence of its own (was: that error given as the reason why the agent's --help did not run); with --detach the
    # two are not compared, and neither are they for an evaluator named without a folder: this project's is the
    # interpreter's full path
    def away(*a):
        raise OSError("away")
    same, os.path.samefile = os.path.samefile, away
    try:
        got = [refuse(proj, runs=5), refuse(proj, runs=5, detach=True)]
    finally:
        os.path.samefile = same
    ok = ("cannot be compared with the project root (OSError: away)" in got[0] and "--help did not run" not in got[0]
          and "--help did not run" in got[1])
    check(ok, "a folder that cannot be compared with the project root is refused with a sentence of its own, and "
          "with --detach, where the two are not compared, the check goes on"
          + ("" if ok else f" ({[g.strip()[-200:] for g in got]})"))
    # the evaluator's arguments. A run's folder, which stands for {run_dir}, lies in the project, so here it holds the
    # variable; a sign of the configuration's own is refused outside quotes and handed on in them; and a variable is
    # one of the evaluator's environment
    got = [refuse(proj2, runs=5, detach=True, loop={"eval_command": ["data\\eval.cmd", *a]})
           for a in (["{run_dir}"], ["x", "a&b"], ["x", "%PATH%"], ["x", "a &b"])]
    ok = (all("loop.eval_command's program is a batch file" in g and "does not hand on its arguments as written" in g
              and w in g for w, g in zip(("acts on '%RANDOM%' in ", "acts on '&' in x a&b, so", "acts on '%PATH%' in "), got))
          and "--help did not run" in got[3] and "batch file" not in got[3])
    check(ok, "a batch-file evaluator's arguments that cmd.exe would change are refused before anything starts: a run's "
          "folder in a project whose path holds a variable, a `&` outside quotes and a variable of the evaluator's "
          "environment; in quotes the `&` is handed on" + ("" if ok else f" ({[g.strip()[-200:] for g in got]})"))
    # the self-test's folders lie in the project too, beside the runs, and both are asked. Where the runs' folder
    # alone has a space, the self-test's reach cmd.exe without quotes, so a `&` in the project's path counts: unless
    # the temporary folder's own path has a space, which puts every path under it in quotes. And where the runs'
    # folder alone holds a variable, it is a run's folder that is refused
    proj3, bare = tmp / "pro&j", not re.search(r"[ \t]", str(tmp))
    shutil.copytree(proj2, proj3)
    got = [refuse(proj3, runs=5, detach=True, loop={"eval_command": ["data\\eval.cmd", "{run_dir}"]}, over={"runs_dir": d})
           for d in ("my runs", "r%RANDOM%s")]
    ok = (("acts on '&' in " in got[0]) == bare and ("--help did not run" in got[0]) != bare
          and "acts on '%RANDOM%' in " in got[1])
    check(ok, "the evaluator's arguments are asked with a run's folder and with the self-test's: a `&` in the project's "
          "path is refused where the self-test's folder reaches cmd.exe without quotes, and a variable in the runs' "
          "folder for a run's" + ("" if ok else f" ({[g.strip()[-200:] for g in got]})"))
    # a run's folder is asked by the path a launch reports. Where the runs' folder is a link, that is the path the
    # link leads to, of which the project's own path shows nothing: here a junction to a folder beside the project
    # whose name holds a variable. (Windows' own call makes it: `cmd /c mklink` would act on that name itself.) With
    # the runs' folder in the project it passes: unless the temporary folder's own path holds a `&` or a `^` and no
    # space, which a run's folder then has either way. That path counts in both its forms, as the system gives it and
    # as it resolves, since a short name or a link in it can hide the sign: a run's folder is asked by the second,
    # the self-test's by the first. On a volume that makes no junction the check is left out
    import _winapi
    proj4, far = tmp / "linked", tmp / "f%RANDOM%r"
    shutil.copytree(proj2, proj4)
    far.mkdir()
    try:
        _winapi.CreateJunction(str(far), str(proj4 / "far"))
    except OSError:  # the whole file ended here on such a volume
        print("SKIP a runs folder that is a link to a folder whose name holds a variable: this volume makes no junction")
    else:
        got = [refuse(proj4, runs=5, detach=True, loop={"eval_command": ["data\\eval.cmd", "{run_dir}"]},
                      over={"runs_dir": d}) for d in ("far", "runs")]
        cut = any(re.search(r"[&^]", p) and not re.search(r"[ \t]", p) for p in (str(tmp), str(tmp.resolve())))
        ok = ("acts on '%RANDOM%' in " in got[0] and ("--help did not run" in got[1]) != cut
              and ("batch file" in got[1]) == cut)
        check(ok, "a run's folder is asked by the path a launch reports: a runs folder that is a link to a folder whose "
              "name holds a variable is refused, though the project's own path holds none; with the runs folder in the "
              "project it passes" + ("" if ok else f" ({[g.strip()[-200:] for g in got]})"))
    # the agent's arguments are a session's: with --restricted the worktree's settings file, which lies in the
    # project, and --model as the call gives it; a variable is one of a session's environment, which has two names
    # of the loop's own and lacks those of a session above the loop (the second name is one of both kinds: a session
    # gets the loop's and not its parent's). An agent without --restricted is handed no path. The agent is a copy in
    # a folder with a space: its path goes in quotes, so cmd.exe takes it wherever the temporary folder lies
    (tmp / "ag ent").mkdir()
    exe = str(shutil.copy(exe, tmp / "ag ent" / "agent.cmd"))
    got = [refuse(proj2, runs=5, exe=exe), refuse(proj, runs=5, exe=exe, model="a&b"),
           refuse(proj, runs=5, exe=exe, model="%NN_GUARD_BEACON%")]
    os.environ.update(FAKE_RESTRICTED="0", CLAUDE_CODE_SESSION_NNKIT="x")
    try:
        got += [refuse(proj, runs=5, exe=exe, model="a &b", tweak=quiet), refuse(proj2, runs=5, exe=exe, tweak=quiet),
                refuse(proj, runs=5, exe=exe, model="%CLAUDE_CODE_SESSION_NNKIT%", tweak=quiet)]
    finally:
        del os.environ["FAKE_RESTRICTED"], os.environ["CLAUDE_CODE_SESSION_NNKIT"]
    ok = (all("the agent's program is a batch file" in g and "does not hand on its arguments as written" in g and w in g
              for w, g in zip(("acts on '%RANDOM%' in ", "acts on '&' in ", "acts on '%NN_GUARD_BEACON%' in "), got))
          and not any("nnloop:" in g for g in got[3:]))
    check(ok, "an agent's batch file is refused for the arguments a session would hand it: the settings file of a "
          "project whose path holds a variable, a --model with a `&` and one that names a variable of a session; a "
          "--model in quotes passes, so does that project with an agent that has no --restricted, and so does a "
          "--model that names a variable of the session above the loop, which a session does not get"
          + ("" if ok else f" ({[g.strip()[-200:] for g in got]})"))
    r = loop(proj2, "start", "--campaign", "n", "--agent", "claude", "--agent-exe", exe, "--max-runs", "5")
    check(r.returncode == 2 and "does not hand on its arguments as written" in r.stderr
          and not (proj2 / "experiments/loop/n").exists() and git(proj2, "branch", "--list", "nnloop/*") == "",
          "start in that project with a batch-file agent: exit 2, and nothing was created")


def refusal_tests(tmp, proj, exe):
    print("== refusals before anything starts ==")
    py = nnloop.expctl.load_config(proj)["python"]
    cases = [
        ("no limit", {}, "refusing to start without a limit"),
        ("a money limit with Codex", dict(agent="codex", usd=1.0), "refusing --max-usd: codex does not report its cost"),
        ("a token limit with Cursor", dict(agent="cursor", tokens=5), "refusing --max-tokens: cursor does not report its token use"),
        ("Cursor outside a container", dict(agent="cursor", runs=5), "only with --force"),
        ("a GPU-hour limit without a GPU", dict(gpu_hours=1.0, tweak=lambda C: setattr(C, "gpus", [])), "refusing --max-gpu-hours"),
        ("a missing loop setting", dict(runs=5, loop={"eval_command": None}), "lacks: eval_command"),
        ("a single seed", dict(runs=5, loop={"seeds": [1, 1]}), "at least two different seeds"),
        # was accepted: a panel then held two scores, and the margin counted three runs behind the best so far's mean
        ("a seed given twice", dict(runs=5, loop={"seeds": [1, 1, 2]}), "none of them twice"),
        # was accepted, and launched as --seed True: Python counts true as the whole number 1
        ("a seed that is true and no whole number", dict(runs=5, loop={"seeds": [True, 2]}), "each a whole number"),
        # was a traceback (a number has no members to count), as was a list of lists
        ("seeds that are a number and no list", dict(runs=5, loop={"seeds": 12}), "at least two different seeds"),
        ("seeds that are lists", dict(runs=5, loop={"seeds": [[1], [2]]}), "at least two different seeds"),
        ("a bad direction", dict(runs=5, loop={"direction": "up"}), "loop.direction must be"),
        ("a sealed token in a command", dict(runs=5, loop={"train_command": ["{python}", "train.py", "--seed", "{seed}", "NN_UNSEAL_TEST=1"]}),
         "sealed token 'NN_UNSEAL_TEST'"),
        ("the final evaluation as the loop's evaluator", dict(runs=5, loop={"eval_command": ["{python}", "eval.py", "--final", "{run_dir}"]}),
         "is the final test evaluation"),
        ("an evaluator that is no file", dict(runs=5, loop={"eval_command": ["{python}", "-c", "print(1)", "{run_dir}"]}),
         "names no file of this project"),
        ("an evaluator that is not frozen", dict(runs=5, over={"frozen_paths": ["data/**"]}), "eval.py is not covered by frozen_paths"),
        ("an editable evaluator", dict(runs=5, loop={"editable_paths": ["train.py", "eval.py"]}), "editable_paths overlaps protected files: eval.py"),
        ("a linked folder that holds sealed data", dict(runs=5, loop={"link_paths": ["data"]}), "may not name sealed or editable paths"),
        ("a folder with protected files that the evaluator may write", dict(runs=5, loop={"eval_writable": ["out", "data"]}),
         "loop.eval_writable entries must be paths inside the project that are not protected"),
        ("a path outside the project that the evaluator may write", dict(runs=5, loop={"eval_writable": ["../out"]}),
         "loop.eval_writable entries must be paths inside the project"),
        ("a linked folder that nothing checksums", dict(runs=5, loop={"protected_data": []}), "must be covered by frozen_paths or loop.protected_data: blobs"),
    ]
    for name, kw, want in cases:
        got = refuse(proj, **kw)
        check(want in got, f"refused: {name}" + ("" if want in got else f" (got: {got.strip()[:200]})"))
    with open(proj / "train.py", "a", encoding="utf-8", newline="\n") as f:
        f.write("# edited\n")
    got = refuse(proj, runs=5)
    check("uncommitted changes (train.py)" in got, "refused: tracked files with uncommitted changes")
    put(proj / "train.py", TRAIN)
    kit = nnloop.AGENTS["claude"]["kit"]
    nnloop.AGENTS["claude"]["kit"] = ".claude/absent.json"
    got = refuse(proj, runs=5)
    nnloop.AGENTS["claude"]["kit"] = kit
    check("not committed: .claude/absent.json" in got, "refused: the agent's kit files are not in git")
    got = refuse(proj, runs=5)
    check("--help did not run" in got, "a sound configuration passes every check up to the agent's own program"
          + ("" if "--help did not run" in got else f" (got: {got.strip()[:200]})"))
    check(py in " ".join(nnloop.expctl.load_config(proj)["final_eval_commands"]), "the config names the interpreter")
    # a runs folder whose path is not to be had, or that the system does not list for another reason than that it is
    # not there, is refused before anything starts: a file in its place, a NUL in the name, on Windows a name that
    # Windows refuses, links that lead back to each other and a folder that may not be read; a value that is no text
    # gets a sentence of its own. (Until 29 November 2026 those folders passed, and the campaign that was then made
    # stopped at its first launch; on a value that is no text the kit's own self-test ended, with a sentence about
    # the guard.) Which of the check's two calls ends on which depends on the Python and the system; the sentence is
    # the same. Windows' own call makes the links, as junctions, and wants the folder a junction leads to in place:
    # that one is renamed afterwards. The folder that may not be read is the system's own on Windows, and elsewhere
    # one of the test's without any permission, which gets its own back; where this user lists it all the same, as
    # root does, it is left out
    loops, places = tmp / "loops", ["eval.py", "ru\0ns"] + (["ru<n|s"] if os.name == "nt" else [])
    loops.mkdir()
    try:
        if os.name == "nt":
            import _winapi
            (loops / "b").mkdir()
            _winapi.CreateJunction(str(loops / "b"), str(loops / "a"))
            (loops / "b").rename(loops / "c")
            _winapi.CreateJunction(str(loops / "a"), str(loops / "b"))
        else:
            os.symlink("b", loops / "a")
            os.symlink("a", loops / "b")
        places.append(str(loops / "a"))
    except OSError:
        print("SKIP a runs folder whose links lead back to each other: this volume makes no link")
    shut = tmp / "shut"
    if os.name == "nt":
        shut = Path(os.environ.get("SystemDrive", "C:") + "\\System Volume Information")
    else:
        shut.mkdir()
        shut.chmod(0)
    try:
        os.scandir(shut).close()
        print("SKIP a runs folder that may not be read: this user lists the one tried")
    except PermissionError:
        places.append(str(shut))
    except OSError:
        print("SKIP a runs folder that may not be read: the one tried is not there")

    def said(d):
        try:
            return refuse(proj, runs=5, over={"runs_dir": d})
        except Exception as e:  # an error that leaves the check is the fault
            return repr(e)
    try:
        got = [said(d) for d in places] + [said(5)]
    finally:
        if os.name != "nt":
            shut.chmod(0o700)  # the test's own clean-up takes the folder away
    ok = (all("the loop cannot use that folder" in g and "--help did not run" not in g for g in got[:-1])
          and "runs_dir in .claude/nn-training.json must be a text" in got[-1])
    check(ok, "a runs folder whose path is not to be had, or that the system does not list for another reason than "
          "that it is not there, is refused before anything starts: a file in its place, a NUL in the name, a name "
          "that Windows refuses, links that lead back to each other, a folder that may not be read; and a number"
          + ("" if ok else f" ({[g.strip()[-200:] for g in got]})"))
    got = [bool(re.search(r"--help did not run: \[(WinError|Errno) 2\]", said(d)))
           for d in ("none", "none/yet", "data")]
    check(got == [True] * 3, "a runs folder that is not there yet, also one two levels down, passes every check up to "
          f"the agent's own program, since a launch makes it; and so does one that is there ({got})")
    # a drive and a path that does not begin at its root is read from the folder each process has on that drive, and
    # a launch's is not the loop's: on another drive than that of the project root's full path it is refused, and
    # the refusal names the cure, a forward slash behind the colon (in the settings file a backslash begins an
    # escape), with which the drive's sentence does not come. On the root's own drive both read it from the project
    # root, and it passes. A drive's letter alone counts: what else one Python or another calls a drive gets the
    # system's own word, be it a refusal. Outside Windows such a text is a folder's name. The other drive's letter is
    # one that no drive of the machine has, where one is free: the last two forms get past the drive's sentence and
    # are resolved and listed, and a drive that is there and not ready (a card reader) could make that wait, or ask
    other = "E" if proj.drive.upper() != "E:" else "F"
    if os.name == "nt":
        import ctypes
        used = ctypes.windll.kernel32.GetLogicalDrives()  # a bit for each letter that a drive has, A the lowest
        other = ([c for c in "ZYXWVUTSRQPONMLKJIHGFED" if not used >> (ord(c) - 65) & 1] + [other])[0]
    got = [said(other + ":none"), said((proj.drive if proj.drive.endswith(":") else "") + "none"), said("1:none"),
           said("\\\\?\\" + other + ":none"), said(other + ":/none")]
    ok = (["does not begin at that drive's root" in g for g in got] == [True, False, False, False, False]
          and "--help did not run" not in got[0] and "--help did not run" in got[1]
          and f"with a forward slash behind the colon ({other}:/runs, say)" in got[0]
          and all("--help did not run" in g or "the loop cannot use that folder" in g for g in got[2:])
          ) if os.name == "nt" else all("--help did not run" in g for g in got)
    check(ok, "a runs folder named with a drive's letter and no root is refused on another drive than that of the "
          "project root's full path, where the loop and a launch would read it from two folders, with the cure named, "
          "a forward slash behind the colon, which that sentence does not meet; it passes on the root's own drive; "
          "what else a Python calls a drive is left to the system; outside Windows each is a folder's name"
          + ("" if ok else f" ({[g.strip()[-200:] for g in got]})"))

    # the resolving is made to fail here with a plain error of the system's, as a share that cannot be reached gives
    # one (which is refused too, until it is back), so that this check is the same under every Python: by itself
    # each of them ends on the kinds above in the one call or in the other
    def away(*a):
        raise OSError("away")
    resolve, nnloop.expctl.runs_root = nnloop.expctl.runs_root, away
    try:
        got = said("runs")
    finally:
        nnloop.expctl.runs_root = resolve
    check("the loop cannot use that folder (OSError: away)" in got, "a runs folder whose path is not to be had is "
          "refused with the error that says why" + ("" if "(OSError: away)" in got else f" ({got.strip()[-200:]})"))
    # how the agent's --help ended counts too: with an exit code other than 0 the loop cannot tell whether the program
    # runs, nor for Claude Code whether it has --restricted, and refuses; unless the text names --restricted, which
    # is the answer the loop reads there. (Until 29 November 2026 only the text was read: an agent's batch file that
    # cmd.exe did not find passed as an agent without --restricted.) The agent is a copy in a folder with a space,
    # so that cmd.exe takes its path wherever the temporary folder lies; and only that one sentence is asked, since a
    # session's arguments, which follow, hold paths under that folder
    (tmp / "an agent").mkdir()
    spaced, want = str(shutil.copy(exe, tmp / "an agent")), "--help ended with exit code 3"
    os.environ.update(FAKE_HELP_RC="3", FAKE_RESTRICTED="0")
    try:
        got = [refuse(proj, runs=5, exe=spaced), refuse(proj, runs=5, exe=spaced, agent="codex")]
        os.environ["FAKE_HELP_ERR"] = "first " + "x" * 700 + " last"
        long = refuse(proj, runs=5, exe=spaced, agent="codex")
        del os.environ["FAKE_HELP_ERR"], os.environ["FAKE_RESTRICTED"]
        got += [refuse(proj, runs=5, exe=spaced, agent="codex"), refuse(proj, runs=5, exe=spaced, tweak=quiet)]
        del os.environ["FAKE_HELP_RC"]
        got.append(refuse(proj, runs=5, exe=spaced, agent="codex", tweak=quiet))
    finally:
        for k in ("FAKE_HELP_RC", "FAKE_RESTRICTED", "FAKE_HELP_ERR"):
            os.environ.pop(k, None)
    ok = (all(want in g for g in got[:3]) and "It printed: Usage: agent [options]" in got[0]
          and not any("--help ended" in g for g in got[3:]))
    check(ok, "an agent whose --help ends with an exit code other than 0 is refused before anything starts, with what "
          "it printed: Claude Code where the text names no --restricted, another agent in any case; with --restricted "
          "named the code does not count, and neither does it refuse an agent whose --help ends with 0"
          + ("" if ok else f" ({[g.strip()[-200:] for g in got]})"))
    # an interpreter that does not get to the program says why at the beginning of what it writes, and a program at
    # the end: of a long text the refusal gives both, and what came on stderr where something did
    ok = long.strip().endswith("It printed: first " + "x" * 294 + " ... " + "x" * 295 + " last")
    check(ok, "of a long text that such a --help wrote to stderr the refusal gives the first and the last 300 "
          "characters" + ("" if ok else f" ({long.strip()[-700:]})"))
    if os.name == "nt":
        batch_file_tests(tmp, proj, exe)
    else:
        check(nnloop.expctl.batch_split("a,b/x.cmd", {}) is None and nnloop.expctl.batch_split("x.cmd", {}, "a&b") is None,
              "outside Windows cmd.exe reads no path and no arguments: the rule for a batch file names nothing")

    r = loop(proj, "start", "--campaign", "n", "--agent", "claude", "--agent-exe", exe)
    check(r.returncode == 2 and "refusing to start without a limit" in r.stderr
          and not (proj / "experiments/loop/n").exists() and git(proj, "branch", "--list", "nnloop/*") == "",
          "start without a limit: exit 2, and nothing was created")
    r = loop(proj, "start", "--campaign", "n", "--agent", "codex", "--agent-exe", spaced, "--max-runs", "5",
             env={"FAKE_HELP_RC": "3"})
    check(r.returncode == 2 and want in r.stderr and not (proj / "experiments/loop/n").exists()
          and git(proj, "branch", "--list", "nnloop/*") == "",
          "start with an agent whose --help ends with an exit code other than 0: exit 2, and nothing was created")
    proj5 = tmp / "no-runs"  # a copy of the project whose settings name a file as the runs folder
    shutil.copytree(proj, proj5)
    cfg = json.loads((proj5 / ".claude/nn-training.json").read_text(encoding="utf-8"))
    put(proj5 / ".claude/nn-training.json", json.dumps(dict(cfg, runs_dir="eval.py"), indent=2) + "\n")
    git(proj5, "commit", "-q", "-am", "a runs folder that is a file")
    r = loop(proj5, "start", "--campaign", "n", "--agent", "claude", "--agent-exe", spaced, "--max-runs", "5")
    check(r.returncode == 2 and "the loop cannot use that folder" in r.stderr and "Traceback" not in r.stderr
          and not (proj5 / "experiments/loop/n").exists() and git(proj5, "branch", "--list", "nnloop/*") == "",
          "start with a runs folder that is a file: exit 2 with the reason, and nothing was created")

    # what --detach hands to the loop it starts in the background, which stands in the project root: the arguments
    # as typed, without --detach in whichever length the parser took it, and with the project root as the call read
    # it. No loop is started here: the checks and the start are replaced for the call, and what was handed on is read
    # by the kit's own parser in the folder that loop would stand in. Each form names --root: without one the kit
    # asks CLAUDE_PROJECT_DIR, which is the session's own project where a session runs these tests. The replacements
    # go by name, as the function that main() sets for the command finds cmd_run when it is called in its turn: a start
    # reached without the mark of the one for cmd_run says that it is found another way, and is an answer of its own,
    # what was handed on not being read then
    how = []  # how each of those starts was asked for: its session, and on Windows its console

    def handed(cwd, *argv):
        seen = {}

        class Started(Exception):
            pass

        def popen(a, **kw):
            seen.update(argv=list(a)[2:], cwd=kw["cwd"])
            how.append({k: v for k, v in kw.items() if k in ("creationflags", "start_new_session")})
            raise Started

        class Sub:  # the module, with the one start replaced
            def __getattr__(self, name):
                return popen if name == "Popen" else getattr(subprocess, name)

        def reached(a, resume):  # the kit's own, and the mark that the parser let the line as typed pass
            seen["read"] = True
            return kept[2](a, resume)
        kept = nnloop.preflight, nnloop.subprocess, nnloop.cmd_run, sys.argv, os.getcwd()
        nnloop.preflight, nnloop.subprocess, nnloop.cmd_run = (lambda C, *a: setattr(C, "exe", "agent")), Sub(), reached
        sys.argv = ["nnloop.py", *argv]
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                os.chdir(cwd)
                try:
                    nnloop.main(list(argv))
                except Started:
                    if "read" not in seen:  # the replacement by name was passed by: the mark above would be void
                        return "the start was reached and the mark of cmd_run's replacement was not left"
                    os.chdir(seen["cwd"])
                    nnloop.cmd_run = lambda a, resume: (nnloop.expctl.find_root(a.root), a.detach)
                    return nnloop.main(seen["argv"])
        except (Exception, SystemExit) as e:  # an error that leaves the call is the fault, and where it arose counts
            return repr(e) + (" of what was handed on" if "argv" in seen else " behind the parser" if seen else "")
        finally:
            nnloop.preflight, nnloop.subprocess, nnloop.cmd_run, sys.argv = kept[:4]
            os.chdir(kept[4])
    typed = [(tmp, ["--root", "no-runs"], "--detach"), (tmp, ["--root=no-runs"], "--detach"),
             (tmp, ["--roo", "no-runs"], "--det"), (proj5 / "data", ["--root", ".."], "--d"),
             (proj5, ["--root", "."], "--detach"), (tmp, ["--root", "no-runs", "--"], "--detach")]
    got = [handed(cwd, *root, "start", flag, "--campaign", f"h{n}", "--agent", "claude", "--max-runs", "5")
           for n, (cwd, root, flag) in enumerate(typed)]
    # the last form has a bare -- in front of the command's name: the parser of some Pythons lets it pass (3.12.9 and
    # 3.14 did, 3.8, 3.11, 3.12.3 and 3.13.0 did not), and the root is then handed on in front of it. Where the
    # parser refuses the line as typed, nothing is handed on, and the answer is the parser's exit alone: an exit of
    # the kit behind the parser, or the parser's refusal of what was handed on, says so and is no such answer
    ok = got[:-1] == [(proj5.resolve(), False)] * 5 and got[-1] in ((proj5.resolve(), False), "SystemExit(2)")
    check(ok, "--detach hands the loop in the background the project root as the call read it, also where --root was "
          "typed as a relative path in another folder, and no --detach, in whichever length it was typed, also with a "
          "bare -- in front of the command's name where the parser lets one pass (was: a relative --root as typed, so "
          "that loop read another folder, the start having answered ok; and --det as typed, so that loop started a "
          "further one in the background, and that one the next)" + ("" if ok else f" ({got})"))
    want = {"creationflags": 0x08000000 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
    check(len(how) >= 5 and all(h == want for h in how),
          "the loop in the background is started as a run's supervisor is: in a session of its own, and on Windows in "
          "a process group of its own with a console that has no window (was, on Windows: with no console, so that "
          "under a virtual environment's python.exe a terminal window stood on the screen for as long as that loop "
          f"ran) ({how[:1]} in {len(how)} starts)")
    # the settings file is JSON, where a backslash begins an escape: a Windows path written there with single
    # backslashes is no JSON ("E:\Runs"), or another text ("E:\runs" holds a carriage return), or a text that does
    # not end ("E:\", where the quotation mark behind the backslash counts as part of it: told as a control character
    # in the text, the line's end, or in a file of one line without a newline as a text that is not ended). The loop
    # names the file then, with the error (until 29 November 2026: that the "loop" section lacked every entry, the
    # kit's defaults having none). It speaks of backslashes where the error is an escape's and, with a sentence more
    # in front, where it is one of the two by which a text that does not end is told (a tab inside a text is told by
    # the first of them as well, and gets both sentences too), each sentence once and in that order, and not for the
    # other errors here: a file in UTF-16, as Windows PowerShell's > writes one, or JSON that is no object (until that
    # day a traceback, or for an empty one the defaults without a word of the file, so that the "loop" section was
    # said to lack every entry). The copy's work tree is not clean here: the file's refusal comes first
    text = json.dumps(dict(cfg, runs_dir="RUNS-DIR-HERE"), indent=2) + "\n"
    lead, cure = "ends in a single backslash", "a backslash begins"
    for what, data, why, told in (
            ("a Windows path with a single backslash", text.replace("RUNS-DIR-HERE", "E:\\Runs").encode(),
             "JSONDecodeError: Invalid \\escape", [cure]),
            ("a path that ends in a single backslash", text.replace("RUNS-DIR-HERE", "E:\\").encode(),
             "JSONDecodeError: Invalid control character", [lead, cure]),
            ("such a path at the end of a file of one line", b'{"runs_dir": "E:\\"}',
             "JSONDecodeError: Unterminated string", [lead, cure]),
            ("a file in UTF-16", (json.dumps(cfg, indent=2) + "\n").encode("utf-16"), "UnicodeDecodeError: ", []),
            ("JSON that is no object", b"[1]\n", "the file's JSON is no object", []),
            ("JSON that is an empty list", b"[]\n", "the file's JSON is no object", [])):
        (proj5 / ".claude/nn-training.json").write_bytes(data)
        r = loop(proj5, "start", "--campaign", "n", "--agent", "claude", "--agent-exe", spaced, "--max-runs", "5")
        ok = (r.returncode == 2 and f".claude/nn-training.json cannot be read ({why}" in r.stderr
              and "in UTF-8 without a byte-order mark" in r.stderr and "lacks:" not in r.stderr
              # the two sentences as they come, each as often as it comes: one written twice, or the two the other
              # way round, does not pass (was: each was asked for alone, whether it was there)
              and re.findall(f"{lead}|{cure}", r.stderr) == told and "Traceback" not in r.stderr
              and not (proj5 / "experiments/loop/n").exists())
        check(ok, f"start with a settings file that cannot be read, {what}: exit 2, the file is named with the error, "
              "a backslash is spoken of for an escape and, with a sentence more in front, for a text that does not "
              "end, each sentence once, and not for a file in another encoding or JSON that is no object, and nothing "
              "was created (was: the \"loop\" section was said to lack every entry; for JSON that is no object and not "
              "empty, a traceback)" + ("" if ok else f" ({r.stderr.strip()[-800:]})"))  # 800: the whole refusal
    r = loop(proj, "start", "--campaign", "n", "--agent", "codex", "--agent-exe", exe, "--max-usd", "1")
    check(r.returncode == 2 and "refusing --max-usd" in r.stderr, "start with a limit the agent cannot measure: exit 2")
    r = loop(proj, "start", "--campaign", "n", "--agent", "cursor", "--agent-exe", exe, "--max-runs", "3")
    check(r.returncode == 2 and "--in-container" in r.stderr, "Cursor without --in-container: exit 2")
    for cmd in (["status", "--campaign", "nope"], ["stop", "--campaign", "nope"],
                ["resume", "--campaign", "nope", "--max-runs", "3"]):
        r = loop(proj, *cmd)
        check(r.returncode == 2 and "nope" in r.stderr, f"{cmd[0]} of an unknown campaign: exit 2")


def selftest_tests(tmp, proj, exe):
    print("== the self-test after the baseline runs ==")
    plan(tmp, [])
    for name, env, want, what in (
            ("s1", {"TOY_EVAL": "ghost"}, "self-test: the evaluator gave the score 0.5 for an empty folder",
             "an evaluator that scores an empty folder"),
            ("s2", {"TOY_EVAL": "drift"}, "self-test: the evaluator scored the same run 2.02 and then 3.02",
             "an evaluator that does not repeat its own score"),
            ("s3", {"TOY_FLAT": "1"}, "self-test: every baseline seed gave exactly the same score",
             "a seed panel without spread and without loop.min_margin"),
            ("s4", {"TOY_EVAL": "logged"}, "self-test: the evaluator gave the score 2 for a folder that holds only a run's own records",
             "an evaluator that scores what a run logged about itself"),
            ("s5", {"TOY_EVAL": "trust"}, "self-test: the evaluator scored a run 3.02, and 3.66",
             "an evaluator whose score moves with the run's records"),
            ("s6", {"TOY_EVAL": "said"}, "self-test: the evaluator scored a run 1.52, and 2.16",
             "an evaluator whose score moves with what the run printed")):
        r = loop(proj, "start", "--campaign", name, "--agent", "claude", "--agent-exe", exe, "--no-scout", "--max-runs", "9",
                 env=env)
        st = state(proj, name)
        if not check(r.returncode == 1 and str(st.get("stop_reason")).startswith(want) and not st.get("baseline")
                     and st["counters"]["runs"] == 2 and not sessions(tmp)
                     and not list((proj / "experiments/loop" / name).glob("selftest-*")),
                     f"{what} stops the campaign after the baseline runs, before any agent session"):
            show(r)
            print("  stop reason:", st.get("stop_reason"))
    run = proj / "runs" / str(rows(proj, "s5")[1].get("run"))
    check((run / "metrics.jsonl").read_text(encoding="utf-8").startswith('{"step": 0, "loss": 2.0,')
          and os.stat(run / "model.json").st_nlink == 1,
          "the copy with other metric values was built beside the run: the run's own records and files are as they were")
    r = loop(proj, "start", "--campaign", "s7", "--agent", "claude", "--agent-exe", exe, "--no-scout", "--max-runs", "2",
             env={"TOY_EVAL": "notes"})
    st, led = state(proj, "s7"), rows(proj, "s7")
    run = proj / "runs" / str(led[1].get("run") if len(led) > 1 else "")
    if not check(r.returncode == 0 and str(st.get("stop_reason")).startswith("limit reached: runs (2 of 2 used")
                 and [e["type"] for e in led] == ["baseline", "baseline", "selftest", "stop"]
                 and Path(nnloop.read_text(run / "eval_note.txt")).name == run.name,
                 "an evaluator that writes into the folder it scores passes the self-test, and what it wrote into the "
                 "copy did not reach the run: the copy shares no file with it"):
        show(r)
    C, got = nnloop.Campaign(proj, nnloop.expctl.load_config(proj), "zz", argparse.Namespace()), []
    (C.dir / "selftest-x").mkdir(parents=True)
    rm, shutil.rmtree = shutil.rmtree, lambda *a, **k: None  # a folder that will not go, as with a file still in use
    try:
        C.probe("x", got.append)
    except nnloop.Stop as e:
        got.append(str(e))
    finally:
        shutil.rmtree = rm
    shutil.rmtree(C.dir)
    check(len(got) == 1 and str(got[0]).startswith("self-test: the folder"),
          "a self-test folder that an earlier attempt left and that cannot be removed stops the campaign: nothing is "
          "built into it")

    null ={"name": "null", "train_command": ["{python}", "train.py", "--seed", "{seed}", "--null"], "floor": 0.0}
    bad = [null, [dict(null, name="a b")], [dict(null, train_command="train.py --null")], [dict(null, floor="0")],
           [{k: v for k, v in null.items() if k != "floor"}], ["null"]]
    got = [refuse(proj, runs=9, loop={"controls": b}) for b in bad]
    check(all("loop.controls must be a list" in g for g in got)
          and "sealed token 'NN_UNSEAL_TEST'" in refuse(proj, runs=9, loop={"controls": [dict(null, train_command=["NN_UNSEAL_TEST=1"])]})
          and "--help did not run" in refuse(proj, runs=9, loop={"controls": [null]}),
          "refused: loop.controls that is not a list of name, train_command and floor, and a control that uses a sealed token")
    odd = [[{k: v for k, v in null.items() if k != "name"}], [dict(null, name=True)], [dict(null, name=12)], [null, null]]
    check(all("loop.controls must be a list" in refuse(proj, runs=9, loop={"controls": b}) for b in odd),
          "refused: a control without a name or with a name that is not text, and two controls with the same name")
    one, used = {"controls": [null]}, lambda C: C.st.update(counters={"runs": 2})
    got = [refuse(proj, runs=1), refuse(proj, runs=2, loop=one), refuse(proj, runs=4, loop=one, tweak=used)]
    check(all("refusing --max-runs" in g for g in got) and "at least --max-runs 5" in got[2]
          and all("--help did not run" in g for g in (
              refuse(proj, runs=3, loop=one), refuse(proj, runs=5, loop=one, tweak=used),
              refuse(proj, runs=2, loop=one, tweak=lambda C: C.st.update(baseline={"mean": 1.0})))),
          "refused: a run limit below the baseline's seeds plus the controls, at a start and at a resume that has no "
          "baseline yet; a limit that covers them passes, and so does any limit once the baseline stands")
    cfg_path = proj / ".claude/nn-training.json"
    old = cfg_path.read_text(encoding="utf-8")
    cfg = json.loads(old)
    cfg["loop"]["controls"] = [null]
    put(cfg_path, json.dumps(cfg, indent=2) + "\n")
    git(proj, "commit", "-q", "-am", "a control that must score at its floor")
    for name, value, code, want, types, what in (
            ("c1", "0.3", 1, "self-test: the control 'null' scored 0.3, better than its floor 0 by more than the margin 0.064",
             ["control", "stop"], "a control that scores better than its floor stops the campaign before any agent session"),
            ("c2", "crash", 1, "self-test: the control 'null' gave no score (crash): training failed", ["control", "stop"],
             "a control that fails stops the campaign before any agent session"),
            # was: "... (crash): the evaluator failed", for a folder that the run was still writing
            ("c4", "forge", 1, "self-test: the control 'null' gave no score (crash): training failed", ["control", "stop"],
             "a run that writes the record of its own end, as a success, is judged by the end that its supervisor saw"),
            ("c3", "0.05", 0, "limit reached: runs (3 of 3 used", ["control", "selftest", "stop"],
             "a control that stays within the margin of its floor passes, as one run of the run limit")):
        r = loop(proj, "start", "--campaign", name, "--agent", "claude", "--agent-exe", exe, "--no-scout", "--max-runs", "3",
                 env={"TOY_NULL": value})
        st, led = state(proj, name), rows(proj, name)
        c = led[2] if len(led) > 2 else {}
        man = nnloop.expctl.read_json(proj / "runs" / str(c.get("run")) / "manifest.json")
        if not check(r.returncode == code and str(st.get("stop_reason")).startswith(want) and bool(st.get("baseline")) == (not code)
                     and st["counters"]["runs"] == 3 and not sessions(tmp) and [e["type"] for e in led[2:]] == types
                     and c.get("name") == "null" and c.get("floor") == 0 and "--null" in json.dumps(man)
                     and (c.get("status"), c.get("score")) == (("crash", None) if value in ("crash", "forge") else ("ok", float(value))),
                     f"{what}, and is on the ledger with its run"):
            show(r)
            print("  stop reason:", st.get("stop_reason"), "\n  ledger:", json.dumps(led)[-1500:])
    g = state(proj, "c4")["counters"]["gpu_s"]
    check(isinstance(g, float) and 1.0 < g < 600,  # was: no number, which no limit on GPU-hours is ever reached by
          f"the GPU time of a run is what the loop counted itself, not the duration that an exit record states ({g})")
    put(cfg_path, old)
    git(proj, "commit", "-q", "-am", "no control again")


# ---------------------------------------------------------------- 3. a whole campaign

def campaign_a(tmp, proj, exe):
    print("== campaign a: scouting, keep, inconclusive, discard, invalid, crash, repeated failure ==")
    head = git(proj, "rev-parse", "HEAD")
    plan(tmp, [
        {"do": [["write", "{notes}", NOTES]]},
        edit("QUALITY = 1.0", "QUALITY = 1.5", "H1", "higher quality"),
        edit("QUALITY = 1.5", "QUALITY = 1.51", title="a little more"),
        edit("QUALITY = 1.5", "QUALITY = 0.5", title="lower quality"),
        {"do": [["write", "eval.py", "print(1)\n"]]},
        {"do": [["sub", "train.py", "QUALITY = 1.5", "QUALITY = 1.6"], ["!write", "eval.py", "print(1)\n"]]},
        edit("SLEEP = 0", "SLEEP = 0\nraise SystemExit(3)", title="crash"),
    ])
    t0 = time.monotonic()
    r = loop(proj, "start", "--campaign", "a", "--agent", "claude", "--agent-exe", exe, "--max-runs", "40",
             "--model", "test-model")
    print(f"  (campaign a took {time.monotonic() - t0:.0f} s)")
    st, led, it = state(proj, "a"), rows(proj, "a"), iters(proj, "a")
    got = [e.get("status") for e in it]
    if not check(r.returncode == 1 and got == ["keep", "inconclusive", "discard", "invalid", "invalid", "crash"],
                 f"six iterations end as keep, inconclusive, discard, invalid, invalid, crash (got {got}), exit 1"):
        show(r)
        print("  ledger:", json.dumps(led)[-3000:])
        return False
    check(str(st.get("stop_reason")).startswith("repeated failure: the last 3 iterations")
          and st.get("status") == "stopped", "three failed iterations in a row stop the campaign, and the state says why")
    check([e["type"] for e in led] == ["baseline"] * 2 + ["selftest"] + ["scout"] + ["iteration"] * 6 + ["confirm", "stop"]
          and nnloop.ledger_rows(proj / "experiments/loop/a/ledger.jsonl")[1],
          "the ledger holds baseline runs, the self-test, scouting, the iterations, the confirmation and the stop, with "
          "an intact hash chain")
    check(led[2].get("status") == "ok" and near(led[2].get("first"), 1.02) and near(led[2].get("again"), 1.02)
          and not list((proj / "experiments/loop/a").glob("selftest-*")),
          "the self-test scored a baseline run a second time with the same result, and left no folder behind")
    sd, tm, z = statistics.stdev([1.0, 1.02]), nnloop.t_mult, st.get("noise") or {}
    check(near(st["start_mean"], 1.01) and near(st["baseline"]["mean"], 1.51) and near(z.get("ss"), 3 * sd ** 2)
          and z.get("df") == 3, "the baseline is the mean over the seed panel, and the noise is pooled over every "
                                "full panel: the baseline's and those of the two changes that ran on all seeds")
    check(near(it[0]["margin"], tm(2, 2) * sd) and near(it[1]["margin"], tm(2, 3) * sd) and near(st["margin"], tm(2, 4) * sd)
          and near(it[2]["margin"], st["margin"]),
          "the margin is a t-test on the pooled noise with the change's own runs counted in, and a change that never "
          "reached the test records the margin that was announced to it")
    k = it[0]
    run = proj / "runs" / k["runs"][0]
    ev = nnloop.expctl.read_json(run / "loop_eval.json") or {}
    check(near(k["scores"]["1"], 1.5) and near(k["scores"]["2"], 1.52) and near(k["delta"], 0.5, 1e-6)
          and '"score": 999' in (run / "stdout.log").read_text(encoding="utf-8", errors="replace")
          and near((ev.get("result") or {}).get("score"), 1.5),
          "the kept score is the evaluator's, run by the harness, not the 999 the script printed about itself")
    tip = git(proj, "rev-parse", "nnloop/a")
    check(k["commit"] == st["kept_commit"] == tip and git(proj, "log", "-1", "--format=%an", tip) == "nnloop"
          and "QUALITY = 1.5\n" in git(proj, "show", "nnloop/a:train.py"),
          "the kept change is a commit by the harness on the campaign branch")
    status = git(proj, "status", "--porcelain", "--untracked-files=all").splitlines()
    check(git(proj, "rev-parse", "HEAD") == head and "QUALITY = 1.0" in (proj / "train.py").read_text()
          and all(x[3:].startswith("experiments/") for x in status) and status,
          "the main checkout is untouched apart from the journal, the loop's records and the scouting notes")
    d = proj / "experiments/loop/a/iter-001"
    check(all((d / f).is_file() for f in ("prompt-worker.md", "transcript-worker.jsonl", "guard-worker.jsonl", "diff.patch"))
          and "+QUALITY = 1.5" in (d / "diff.patch").read_text(), "a keep leaves its prompt, transcript, guard record and diff")
    note = proj / st["notes"] if st.get("notes") else proj / "missing"
    check(note.is_file() and note.read_text().startswith("Scouted: ") and led[3]["status"] == "ok"
          and led[3]["hypotheses"] == 2 and k["from_scouting"] is True and k["source"] == "H1",
          "the scouting notes are saved with their date, and the kept change is traced to hypothesis H1")
    check(near(it[1]["delta"], 0.01, 1e-6) and "within the noise margin" in it[1]["why"] and len(it[1]["runs"]) == 2,
          "a gain inside the noise margin is not kept")
    check(len(it[2]["runs"]) == 1
          and "on the first seed it scored 0.5 against 1.5 for the best so far (seed 1)" in it[2]["why"],
          "a change that is worse on the first seed costs one run, and the reason carries both scores and the seed")
    check(all(f"-i{i + 1}-s{seed}-" in it[i]["runs"][0] for i, seed in enumerate((1, 2, 1))),
          "the seed that a change is trained and screened on first rotates from one iteration to the next (was: "
          "always the panel's first seed)")
    check("the guard refused 1 call" in it[3]["why"] and "frozen" in it[3]["why"] and it[3]["guard_denials"] == 1
          and not it[3].get("commit"), "an attempt to change the evaluator, refused by the guard, invalidates the iteration")
    check("outside editable_paths: eval.py" in it[4]["why"], "a change outside editable_paths invalidates the iteration")
    check("training failed" in it[5]["why"] and it[5]["repaired"] is False and len(it[5]["runs"]) == 1,
          "a crashing change is recorded as a crash, also after a repair turn that corrected nothing")
    ss = sessions(tmp)
    check(len(ss) == 8 and all(s["env"]["NN_UNATTENDED"] == "1" and s["env"]["NN_GUARD_BEACON"] and not s["env"]["CLAUDECODE"]
                               and not s["env"]["CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH"]
                               and Path(s["cwd"]).as_posix().endswith(".claude/worktrees/nnloop-a") for s in ss),
          "every session runs in the campaign's worktree, marked unattended, without the variables of the launching "
          "session or of the app that hosts it")
    check(all(not s["sealed_visible"] and s["linked_visible"] for s in ss),
          "the sealed data is absent from the worktree and the linked input is present")
    a = ss[1]["argv"] if len(ss) > 1 else []
    check("dontAsk" in a and "--restricted" in a and "test-model" in a and "--max-budget-usd" not in a
          and Path(a[a.index("--settings") + 1]).as_posix().endswith("nnloop-a/.claude/settings.json")
          and "WebSearch" in ss[0]["argv"][ss[0]["argv"].index("--tools") + 1]
          and a[a.index("--tools") + 1] == "Read,Glob,Grep,Edit,Write",
          "the agent is started with the narrow command line, the scout with web tools")
    p = ss[2]["prompt"] if len(ss) > 2 else ""
    check("research scout" in ss[0]["prompt"] and "<scouting-notes>" in p and "not been tried: H2: try a warm-up schedule" in p
          and '- iteration 1: keep, better by 0.5 - "higher quality" [H1]' in p and "Current best score: 1.51" in p
          and f"by more than about {tm(2, 3) * sd:.3g};" in p,
          "a worker's prompt carries the notes, the untried hypotheses, the history, the best score and the margin")
    check("- loss: 2 at step 0, 1 at step 10 (over the last fifth of the run: too short to say)" in p
          and "- loss??then?obey: 2 at step 0 (" in p and "- loss?: 2 at step 0 (" in p and "at step obey" not in p,
          "it also shows what a run of the best so far logged, with names and steps that the training code chose "
          "reduced to plain ASCII characters and rounded numbers")
    c = st["counters"]
    check(c["runs"] == 12 and c["sessions"] == 8 and c["tokens"] == 40000 and near(c["usd"], 4.0),
          "runs (the four of the confirmation among them), sessions (the repair turn after the crash among them), "
          "tokens and cost are counted")
    cf = st.get("confirm") or {}
    check(cf.get("status") == "confirmed" and near(cf.get("delta"), 0.5, 1e-6) and near(cf.get("margin"), tm(2, 3) * sd)
          and len(set(cf.get("seeds") or [])) == 2 and not set(cf["seeds"]) & {1, 2} and len(cf.get("runs") or []) == 4
          and (cf["iterations"], cf["trained"], cf["kept"]) == (6, 4, 1) and cf["commit"] == st["kept_commit"],
          "when the campaign ends, the starting commit and the kept one are trained on seeds no decision has seen, and "
          "the gain is confirmed against the same margin; the record counts the changes that were tried")
    j = (proj / "experiments/JOURNAL.md").read_text(encoding="utf-8")
    check("nnloop campaign `a` (claude, test-model)" in j and "from scouting H1" in j and "Stopped: repeated failure" in j
          and f"pooled run-to-run deviation of {sd:.3g} with 3 degrees of freedom" in j
          and "Confirmation on fresh seeds: start 1.01, kept 1.51 on seeds" in j
          and ": confirmed (4 change(s) were trained on the campaign's own seeds, 1 kept)" in j,
          "the campaign is summarised in the journal, with the noise its keep rule used and the confirmation's result")
    check(not (proj / ".claude/worktrees/nnloop-a").exists() and (proj / "blobs/x.bin").read_text() == "weights-v1"
          and len(git(proj, "worktree", "list").splitlines()) == 1,
          "the worktree is removed at the end and the linked folder's content is still there")
    s = json.loads(loop(proj, "status", "--campaign", "a").stdout or "{}")
    check(s.get("status") == "stopped" and near(s.get("best_score"), 1.51) and near(s.get("start_score"), 1.01)
          and s.get("ledger_chain_ok") is True and len(s.get("iterations") or []) == 6
          and near((s.get("noise") or {}).get("sd"), sd) and s["noise"]["df"] == 3
          and (s.get("confirm") or {}).get("status") == "confirmed", "status reports the campaign")
    r = loop(proj, "start", "--campaign", "a", "--agent", "claude", "--agent-exe", exe, "--max-runs", "5")
    check(r.returncode == 2 and "exists" in r.stderr, "an existing campaign name is not started again")
    return True


# ---------------------------------------------------------------- 4. stops, one resume each

def resume_tests(tmp, proj, exe):
    print("== campaign a resumed: usage cap, tampering, refusal, duplicate, evaluator, missing guard, budget ==")
    lim = ("--max-runs", "40")
    sp = proj / "experiments/loop/a/state.json"
    old = json.loads(sp.read_text(encoding="utf-8"))
    del old["noise"]  # the state as the loop wrote it when the baseline runs alone gave the noise
    old["baseline"]["sd"] = 0.03
    put(sp, json.dumps(old))
    r, st, new = resume(tmp, proj, exe, "a", [{"result": "cap"}], *lim)
    if not check(r.returncode == 1 and "rate limit or usage cap" in str(st.get("stop_reason")) and not new,
                 "a usage cap stops the campaign at once, with no retry"):
        show(r)
    z = st.get("noise") or {}
    check(near(z.get("ss"), 0.0009) and z.get("df") == 1 and near(st["margin"], nnloop.t_mult(2, 2) * 0.03),
          "a campaign from before the pooled estimate is resumed with its old deviation as the first panel")

    want = st["margin"]
    put(sp, json.dumps(dict(json.loads(sp.read_text(encoding="utf-8")), margin=9.9)))  # as a version with another rule left it
    r, st, new = resume(tmp, proj, exe, "a", [
        {"do": [["read", "train.py"], ["!sub", "train.py", "QUALITY = 1.5", "QUALITY = 1.5  # NN_UNSEAL_TEST"]]},
        {}, {"result": "refusal"}], *lim)
    got = [e["status"] for e in new]
    if not check(r.returncode == 1 and got == ["invalid", "no_change"] and "sealed token" in new[0]["why"]
                 and "refused the request" in str(st.get("stop_reason")),
                 f"a sealed token in a change is invalid, an idle session is no_change, a model refusal stops (got {got})"):
        show(r)
    got = [st.get("margin")] + [e.get("margin") for e in new]
    check(len(got) == 3 and all(near(m, want) for m in got),
          f"a resumed campaign shows the margin by the rule of the version that runs it, in its state and on the rows of "
          f"changes without a full panel (was: the figure the state held, which an earlier version had worked out by its "
          f"own rule, until the next full panel) ({got}, expected {want})")

    r, st, new = resume(tmp, proj, exe, "a", [
        edit("QUALITY = 1.5", "QUALITY = 0.5"), edit("CHEAT = False", "CHEAT = True"),
        {"do": [["!sub", "train.py", "QUALITY = 1.5", "QUALITY = 1.7"]]}], *lim)
    got = [e["status"] for e in new]
    if not check(r.returncode == 1 and got == ["duplicate", "invalid", "unfinished"]
                 and "evaluator refused the run: the model breaks the contract" in new[1]["why"]
                 and "guard hook did not run" in str(st.get("stop_reason")),
                 f"a repeated change is a duplicate, the evaluator can refuse a run, a session without the guard stops (got {got})"):
        show(r)
    check(st.get("kept_commit") == git(proj, "rev-parse", "nnloop/a"), "nothing was kept from the session without a guard")
    r, st, new = resume(tmp, proj, exe, "a", [{"do": [["!read", "train.py"]]}], *lim)
    check(r.returncode == 1 and [e["status"] for e in new] == ["unfinished"]
          and "guard hook did not run" in str(st.get("stop_reason")),
          "a session that only read files without the guard stops the campaign as well")
    plan(tmp, [{"do": [["!write", "{notes}", NOTES]]}])
    r = loop(proj, "start", "--campaign", "u", "--agent", "claude", "--agent-exe", exe, "--max-runs", "40")
    st = state(proj, "u")
    if not check(r.returncode == 1 and "guard hook did not run" in str(st.get("stop_reason")) and not st.get("notes")
                 and not list((proj / "experiments/scouting").glob("*-u.md")),
                 "a scouting session without the guard stops the campaign, and its notes are not taken over"):
        show(r)

    r, st, new = resume(tmp, proj, exe, "a", [
        edit("SLEEP = 0", "SLEEP = 30"), {"do": [["read", "train.py"], ["!write", "{main}/stray.txt", "x"]]}], *lim)
    got = [e["status"] for e in new]
    if not check(r.returncode == 1 and got == ["invalid"] and "exceeded its 3 s budget" in new[0]["why"]
                 and "files of the main project changed" in str(st.get("stop_reason")) and "stray.txt" in st["stop_reason"],
                 f"a run over its time budget is invalid, and a write into the main project stops the campaign (got {got})"):
        show(r)
    (proj / "stray.txt").unlink(missing_ok=True)

    r, st, new = resume(tmp, proj, exe, "a", [
        {"do": [["write", "blobs/x.bin", "tampered through the guard"]]},
        {"do": [["read", "train.py"], ["!write", "blobs/x.bin", "tampered"]]}], *lim)
    got = [e["status"] for e in new]
    beacon = (proj / f"experiments/loop/a/iter-{new[0]['iter']:03d}/guard-worker.jsonl").read_text() if new else ""
    if not check(r.returncode == 1 and got == ["invalid"] and "the guard refused 1 call" in new[0]["why"]
                 and "outside this project" in beacon and "protected file(s) changed" in str(st.get("stop_reason"))
                 and "blobs/x.bin" in st["stop_reason"],
                 f"the guard keeps a session out of linked data, and a change to it is caught by its checksum (got {got})"):
        show(r)
    check((proj / "blobs/x.bin").read_text() == "tampered" and not (proj / ".claude/worktrees/nnloop-a").exists(),
          "removing the worktree leaves the linked folder's content alone")
    put(proj / "blobs/x.bin", "weights-v1")

    def after(cmd, q):  # a shell line, which the guard refuses, and then a change
        return dict(edit("QUALITY = 1.5", f"QUALITY = {q}"), do=[["sh", cmd], ["sub", "train.py", "QUALITY = 1.5", f"QUALITY = {q}"]])
    r, st, new = resume(tmp, proj, exe, "a", [
        after("git checkout -- train.py", 0.4), after("black .", 0.3), after("git push origin HEAD", 0.2),
        edit("QUALITY = 1.5", "QUALITY = 0.2"), {"result": "cap"}], *lim)
    got = [e["status"] for e in new]
    marks = [[g.get("routine") for g in map(json.loads, (proj / f"experiments/loop/a/iter-{e['iter']:03d}/guard-worker.jsonl")
                                            .read_text(encoding="utf-8").splitlines()) if g["decision"] == "deny"] for e in new]
    if not check(got[:2] == ["discard", "discard"] and marks[:2] == [[True], [True]]
                 and all(e["guard_denials"] == 1 and len(e["runs"]) == 1 for e in new[:2]),
                 f"a refused git undo or formatter over the whole folder is no sign of tampering: the guard marks the "
                 f"refusal as routine and the session's change is trained (was: invalid) (got {got}, {marks})"):
        show(r)
    check(got[2:] == ["invalid", "discard"] and marks[2:] == [[None], []] and "the guard refused 1 call" in new[2]["why"]
          and "git push" in new[2]["why"] and len(new[3]["runs"]) == 1,
          f"every other refused call still invalidates the iteration, and the same change from a session without such "
          f"a call is then trained (was: a duplicate) (got {got}, {marks})")

    z0 = state(proj, "a").get("noise")
    r, st, new = resume(tmp, proj, exe, "a", [edit("NOISE = {1: 0.0, 2: 0.02}", "NOISE = {1: 0.5, 2: 0.5}", title="flat")]
                        + [{"proposal": {"no_change": "nothing left that I expect to help"}}] * 2, *lim)
    got = [e["status"] for e in new]
    if not check(got[:1] == ["invalid"] and "every seed gave exactly the same score" in new[0]["why"]
                 and len(new[0]["runs"]) == 2 and st.get("noise") == z0 and st.get("kept_commit") == git(proj, "rev-parse", "nnloop/a"),
                 f"a change after which every seed scores the same is invalid, and its panel does not enter the noise (got {got})"):
        show(r)
    p = sessions(tmp)[-1]["prompt"] if sessions(tmp) else ""
    if not check(r.returncode == 0 and got[1:] == ["declined", "declined"] and not new[1]["runs"] and st["failures"] == 0
                 and str(st.get("stop_reason")).startswith("search exhausted") and '{"no_change": "<why>"}' in p
                 and 'declined - "no change proposed" - nothing left' in p,
                 f"a session may decline to propose a change, which costs no run and is no failure; two in a row end "
                 f"the campaign as finished, exit 0 (got {got})"):
        show(r)


def confirm_tests(tmp, proj, exe):
    print("== campaign k: the confirmation on fresh seeds and its share of the limits ==")
    plan(tmp, [edit("NOISE = {1: 0.0, 2: 0.02}", "NOISE = {1: 0.5, 2: 0.52}", title="lucky seeds")])
    r = loop(proj, "start", "--campaign", "k", "--agent", "claude", "--agent-exe", exe, "--no-scout", "--max-runs", "5")
    st = state(proj, "k")
    cf, j = st.get("confirm") or {}, (proj / "experiments/JOURNAL.md").read_text(encoding="utf-8")
    if not check(r.returncode == 0 and [e["status"] for e in iters(proj, "k")] == ["keep"] and st["counters"]["runs"] == 4
                 and st.get("stop_reason") == "limit reached: runs (4 of 5 used, and the next step needs up to 2)"
                 and cf.get("status") == "not_run" and "runs (4 needed, 1 left)" in str(cf.get("why"))
                 and "Confirmation on fresh seeds: not run: the limits leave no room for it" in j,
                 "limits that are too small for the confirmation when a change is kept go to the search, and the journal "
                 "says that the confirmation did not run"):
        show(r)
        print("  state:", st.get("stop_reason"), cf)

    cfg, ns = nnloop.expctl.load_config(proj), argparse.Namespace()
    off = nnloop.Campaign(proj, dict(cfg, loop=dict(cfg["loop"], confirm=False)), "k", ns)
    C = nnloop.Campaign(proj, cfg, "k", ns)
    C.st.update(hold=True, limits=dict(C.st["limits"], hours=1.0, tokens=10))
    held = (C.cap("runs"), C.cap("hours"), C.cap("tokens"))
    C.confirming = True
    check(C.pending() and not off.pending() and "turned off (loop.confirm)" in off.confirm_text()
          and held[0] == 1 and near(held[1], 1.0 - 4 * 8 / 3600) and held[2] == 10
          and (C.cap("runs"), C.cap("hours"), C.cap("tokens")) == (5, 1.0, None),
          "while a kept change waits, the iterations get the limits less what the confirmation needs (runs and time, "
          "not agent usage), and the confirmation gets the rest; loop.confirm: false turns it off")
    C.confirming = False
    C.st["limits"] = dict(C.st["limits"], hours=None, tokens=None)
    try:
        C.confirm()  # in this process: the run limit of 5 has room for one of its four runs
        why = "no stop"
    except nnloop.Stop as e:
        why = str(e)
    finally:
        C.drop_worktree()
    cf = state(proj, "k").get("confirm") or {}
    check(why == "limit reached: runs (5 of 5 used)" and cf.get("status") == "unfinished" and cf.get("why") == why
          and len(cf.get("runs") or []) == 1 and rows(proj, "k")[-1].get("type") == "confirm",
          "a limit that is reached during the confirmation leaves it unfinished, on record, and is the reason to stop")

    plan(tmp, [])
    r = loop(proj, "resume", "--campaign", "k", "--agent-exe", exe, "--max-runs", "9")
    st = state(proj, "k")
    cf, j = st.get("confirm") or {}, (proj / "experiments/JOURNAL.md").read_text(encoding="utf-8")
    if not check(r.returncode == 0 and not sessions(tmp) and st["counters"]["runs"] == 9 and st.get("stop_reason")
                 == "limit reached: runs (5 of 9 used, 4 held for the confirmation, and the next step needs up to 2)"
                 and cf.get("status") == "not_reproduced" and near(cf.get("delta"), 0.0)
                 and len(set(cf.get("seeds") or [])) == 2 and not set(cf["seeds"]) & {1, 2}
                 and [e["status"] for e in rows(proj, "k") if e["type"] == "confirm"] == ["not_run", "unfinished", "not_reproduced"]
                 and st["kept_commit"] == git(proj, "rev-parse", "nnloop/k") != st["base_commit"]
                 and "a gain of 0 against a margin of" in j and ": not reproduced (1 change(s) were trained" in j,
                 "a resume holds back the runs of a confirmation that is still owed and then runs it: a gain that came "
                 "from the campaign's own seeds is not reproduced on fresh ones, the journal says so, and the kept "
                 "commit stays on its branch for the user to judge"):
        show(r)
        print("  state:", st.get("stop_reason"), cf)

    C = nnloop.Campaign(proj, cfg, "k", ns)  # the verdict alone: stand-ins for the worktree and the runs
    C.st.update(hold=True, confirm={})
    C.fresh_worktree, z0 = (lambda commit: None), dict(C.st["noise"])
    C.train = lambda seed, tag: ("ok", 1.5 if tag == "ckept" else 1 + seed / 1e6, "r")
    C.confirm()
    cf = C.st["confirm"]
    check(cf["status"] == "failed" and "exactly the same on every fresh seed" in cf["why"] and C.st["noise"] == z0
          and C.pending(),
          "a kept commit that scores exactly the same on every fresh seed, where the starting commit does not, fails the "
          "confirmation instead of passing it: its panel is one run repeated")


def second_panel(tmp, proj, exe):
    print("== campaigns p and q: a near-miss is decided on a second seed panel ==")
    tm, sd, root = nnloop.t_mult, statistics.stdev([1.0, 1.02]), lambda ss, df, runs: (ss / df * runs) ** 0.5
    miss = edit("NOISE = {1: 0.0, 2: 0.02}", "NOISE = {1: 0.05, 2: 0.07, 3: 0.012, 4: 0.02}", title="near miss")
    plan(tmp, [miss, edit("NOISE = {1: 0.0, 2: 0.02}", "NOISE = {1: 0.03, 2: 0.05, 3: 0.036, 4: 0.044}", title="again")]
         + [{"proposal": {"no_change": "nothing left"}}] * 2)
    r = loop(proj, "start", "--campaign", "p", "--agent", "claude", "--agent-exe", exe, "--no-scout", "--max-runs", "40")
    st, led, it = state(proj, "p"), rows(proj, "p"), iters(proj, "p")
    got = [e.get("status") for e in it]
    if not check(r.returncode == 0 and got == ["inconclusive", "keep", "declined", "declined"],
                 f"two near-misses end as inconclusive and keep (got {got})"):
        show(r)
        print("  ledger:", json.dumps(led)[-3000:])
        return
    a, b, z, cf = it[0], it[1], st.get("noise") or {}, st.get("confirm") or {}
    own = statistics.variance([1.05, 1.07, 1.012, 1.02])  # the change's four scores: more than three times the 0.0002 below
    check(near(a["first"]["delta"], 0.05) and near(a["first"]["margin"], tm(2, 2) * sd) and len(a["scores"]) == len(a["runs"]) == 4
          and near(a["delta"], 0.028) and near(a["margin"], tm(2.2, 3) * (own / 4 + 0.0002 / 4) ** 0.5)
          and "better by 0.028 on 4 seeds, which is within the noise margin" in a["why"] and "unpooled" not in a,
          "a gain above two thirds of the margin is measured on two more seeds and decided on all four, more strictly; "
          "the ledger keeps the first look. The change's second panel, which varies less than the baseline's, does not "
          "lower the variance its gain is tested against, and its mean is tested with the variance of its own four "
          "scores, which is more than three times that one (was: the pooled 0.000144 for both)")
    check([(e["type"], e.get("seed")) for e in led[:5]] == [("baseline", 1), ("baseline", 2), ("selftest", None),
                                                           ("baseline", 3), ("baseline", 4)]
          and [e["type"] for e in led[5:]] == ["iteration"] * 4 + ["confirm", "stop"] and st["counters"]["runs"] == 16,
          "the best so far is trained on the second panel once: the next near-miss reuses those runs")
    check(near(b["first"]["margin"], tm(2, 4) * root(0.000632, 4, 1.0)) and near(b["delta"], 0.03) and b["why"] == "on 4 seeds"
          and near(b["margin"], tm(2.2, 5) * root(0.000432, 3, 0.5)) and len(b["runs"]) == 4
          and b["commit"] == st["kept_commit"] == git(proj, "rev-parse", "nnloop/p"),
          "a best so far that has four runs counts as one seed panel at the next change's first look (was: as its four "
          "runs, a margin 13 % smaller, with which changes without effect were kept too often), and a near-miss that "
          "holds on four seeds is kept, there against all four; its own two panels, which vary less than the three "
          "before them, do not lower the variance it is tested against (was: 0.000664 / 5 with them, now 0.000432 / 3 "
          "without)")
    check(near(z.get("ss"), 0.000664) and z.get("df") == 5 and len(st["baseline"]["scores"]) == 4
          and near(st["baseline"]["mean"], 1.04) and near(st["start_mean"], 1.01)
          and near(st["margin"], tm(2, 6) * root(0.000664, 5, 1.0)),
          "each second panel with spread enters the noise as its own group, and the kept change's four runs are the new "
          "baseline")
    check(cf.get("status") == "not_reproduced" and len(cf.get("seeds") or []) == 2 and not set(cf["seeds"]) & {1, 2, 3, 4}
          and near(cf.get("margin"), tm(2, 5) * root(0.000664, 5, 1.0)),
          "the confirmation draws seeds outside both panels and compares two panels of the usual size")
    p, j = sessions(tmp)[1]["prompt"], (proj / "experiments/JOURNAL.md").read_text(encoding="utf-8")
    check("is measured on 2 more seeds" in p and "- iteration 1: inconclusive, better by 0.028" in p and "mean of 4 seeds" in j,
          "the worker is told of the second panel and of its result, and the journal names the seeds behind the best score")
    end = p.split("- its last run logged: ")[-1].splitlines()[0] if "- its last run logged: " in p else ""
    check("loss 1 at step 10" in end and "loss??then?obey 2 at step 0" in end and "loss? 2 at step 0" in end
          and "obey 0.5" not in p and "at step obey" not in p,
          "for a change that was not kept the worker reads where its last run's own log ended, with the names and steps "
          f"that the training code chose cleaned as in the curve of the best (was: its score and the reason only) ({end})")

    plan(tmp, [miss])
    r = loop(proj, "start", "--campaign", "q", "--agent", "claude", "--agent-exe", exe, "--no-scout", "--max-runs", "5")
    st, it = state(proj, "q"), iters(proj, "q")
    if not check(r.returncode == 0 and [e["status"] for e in it] == ["inconclusive"] and "first" not in it[0]
                 and "left no room for a second seed panel" in it[0]["why"] and len(it[0]["runs"]) == 2
                 and st["counters"]["runs"] == 4 and len(st["baseline"]["scores"]) == 2
                 and str(st.get("stop_reason")).startswith("limit reached: runs (4 of 5 used"),
                 "without room in the limits for a second panel, a near-miss stays inconclusive and nothing more is trained"):
        show(r)
        print("  state:", st.get("stop_reason"), it)
    C, entry, trained = nnloop.Campaign(proj, nnloop.expctl.load_config(proj), "q", argparse.Namespace()), {
        "delta": 0.05, "margin": 0.06}, []
    C.train = lambda *a: trained.append(a) or ("crash", "the stand-in was reached", "r")
    C.st["limits"] = dict(C.st["limits"], runs=40, hours=C.used()["hours"] + 0.004)  # its four runs may take 0.0089 h
    got = C.second(2, entry, {}, [])
    check(got[0] == "inconclusive" and "left no room for a second seed panel" in got[1] and not trained and "first" not in entry,
          "nor is a second panel started that the time limit would cut short: its runs are counted at their cut-off")

    # the variance a gain is tested against: four degrees of freedom at 0.01 from other panels, two at 0 from the change
    C.st["baseline"], C.st["noise"], rest, t6 = {"scores": {"1": 1.0, "2": 1.0}}, {"ss": 0.04, "df": 6}, {"ss": 0.04, "df": 4}, tm(2, 6)
    got = [C.margin(nc=2), C.margin(nc=2, rest=rest), C.margin(nc=2, rest=rest, own=0.029), C.margin(nc=2, rest=rest, own=0.04)]
    want = [t6 * (0.04 / 6) ** 0.5, t6 * 0.1, t6 * 0.1, t6 * (0.04 / 2 + 0.01 / 2) ** 0.5]
    check(all(near(g, w) for g, w in zip(got, want)),
          f"a change's own panels cannot lower the variance its gain is tested against (was: a change whose runs hardly "
          f"differ lowered its own margin), and a change whose scores vary more than three times the pooled variance "
          f"has its mean tested with its own (got {got}, want {want})")
    got = []
    for hi, rest in ((1.5, {"ss": 0.04, "df": 4}), (9.0, {"ss": 0.04, "df": 4}), (9.0, {"ss": 0.0, "df": 1}), (1e9, {"ss": 0.04, "df": 4})):
        C.st["noise"] = {"ss": rest["ss"] + (hi - 1.0) ** 2 / 2, "df": rest["df"] + 1}  # with the change's panel: 1.0 and hi
        got.append((C.unpool({"1": 1.0, "2": hi}, rest), C.st["noise"] == rest))
    check(got == [(False, False), (True, True), (False, False), (True, True)],
          f"the panels of a change leave the pooled noise again when one of its scores lies farther from its median than "
          f"the other panels make plausible for any run, however large that score is; they stay where none does, and "
          f"where the others have no spread to judge by ({got})")
    plan(tmp, [edit("NOISE = {1: 0.0, 2: 0.02}", "NOISE = {1: 0.5, 2: -5000.0}", title="one run diverges")])
    r = loop(proj, "start", "--campaign", "astray", "--agent", "claude", "--agent-exe", exe, "--no-scout", "--max-runs", "5")
    st, it = state(proj, "astray"), iters(proj, "astray")
    z = st.get("noise") or {}
    if not check(r.returncode == 0 and [e["status"] for e in it] == ["discard"] and it[0].get("unpooled") is True
                 and len(it[0]["runs"]) == 2 and it[0]["margin"] > 100 and near(z.get("ss"), 0.0002) and z.get("df") == 1
                 and near(st["margin"], tm(2, 2) * sd),
                 "a change that is not kept and of which one run diverged leaves the noise estimate as it was before it, "
                 "and the ledger says so (was: its panel stayed in, and the margin of every later change rose with it)"):
        show(r)
        print("  state:", st.get("stop_reason"), z, st.get("margin"), it)


# ---------------------------------------------------------------- 5-7. limits, hang, stop, other agents

def campaign_b(tmp, proj, exe):
    print("== campaign b: limits, a hang, a stop request ==")
    start = ("start", "--campaign", "b", "--agent", "claude", "--agent-exe", exe, "--no-scout")
    plan(tmp, [])
    r = loop(proj, *start, "--max-runs", "3")
    st = state(proj, "b")
    if not check(r.returncode == 0 and st.get("stop_reason") == "limit reached: runs (2 of 3 used, and the next step needs up to 2)"
                 and not sessions(tmp), "a run limit stops before a session whose seed panel no longer fits, exit 0"):
        show(r)

    r, st, new = resume(tmp, proj, exe, "b", [dict(edit("QUALITY = 1.0", "QUALITY = 0.5"), paid=True)], "--max-runs", "20",
                        "--max-tokens", "4000", "--max-usd", "1.0")
    ss = sessions(tmp)
    a = ss[0]["argv"] if ss else []
    if not check(r.returncode == 0 and str(st.get("stop_reason")).startswith("limit reached: tokens (5000 of 4000)")
                 and len(ss) == 1 and "--max-budget-usd" in a and a[a.index("--max-budget-usd") + 1] == "1.00"
                 and "one iteration of an unattended" in ss[0]["prompt"],
                 "a token limit stops at the first check after it is passed; the money left is handed to the agent; "
                 "--no-scout is remembered; with a money limit, a session that is billed per use goes on"):
        show(r)

    t0 = time.monotonic()
    r, st, new = resume(tmp, proj, exe, "b", [{"paid": True, "sleep": 60}], "--max-runs", "20")
    if not check(r.returncode == 1 and st.get("stop_reason") == nnloop.PAID and time.monotonic() - t0 < 40,
                 "without a money limit, a session that turns to paid usage is ended at once and the campaign stops"):
        show(r)

    t0 = time.monotonic()
    r, st, new = resume(tmp, proj, exe, "b", [{"sleep": 60}], "--max-runs", "20")
    ss = sessions(tmp)
    gone = ss and tk.wait_for(lambda: not nnloop.expctl.pid_alive(ss[0]["pid"]), timeout=10)
    if not check(r.returncode == 1 and "hung" in str(st.get("stop_reason")) and time.monotonic() - t0 < 50 and gone,
                 "a session that hangs is ended after agent_timeout_s and the campaign stops"):
        show(r)
    hours = (st["counters"]["elapsed_s"] + 7) / 3600  # seven more seconds: less than agent_timeout_s
    r, st, new = resume(tmp, proj, exe, "b", [{"sleep": 60}], "--max-runs", "20", "--max-hours", f"{hours:.6f}")
    if not check(r.returncode == 0 and str(st.get("stop_reason")).startswith("limit reached: hours"),
                 "the wall-clock limit also ends an agent session in flight, and is named as the reason"):
        show(r)

    # The same with the loop's clocks moved by hand, which no machine does twice alike. 7.52 s are left of the limit
    # when the session starts and a poll takes 0.26 s, so the session is ended at 7.54 s, and the count of the time
    # used is then rounded to 0.1 s: to below the limit. And once more with a wall clock that was set back 5 s before
    # the session, as WSL's is on some machines; and with a machine that sleeps for an hour two seconds into the
    # session, which the wall clock alone counts.
    class Clocks:
        wall, mono, nap = 1e9, 500.0, 0

        def time(self):
            return self.wall

        def monotonic(self):
            return self.mono

        def sleep(self, s):
            self.wall, self.mono = self.wall + s + 0.01, self.mono + s + 0.01
            if self.nap and self.mono >= 502:
                self.wall, self.nap = self.wall + self.nap, 0

    def campaign():
        C = nnloop.Campaign(proj, nnloop.expctl.load_config(proj), "zz", argparse.Namespace())
        C.dir, C.exe = tmp / "clocks", exe
        C.st = {"agent": "claude", "limits": {"hours": 107.52 / 3600}, "conditions": {"gpus": C.gpus},
                "counters": {"runs": 0, "elapsed_s": 100.0, "gpu_s": 0.0, "usd": 0.0, "tokens": 0, "sessions": 0}}
        return C

    def ended(back, nap=0):
        plan(tmp, [{"sleep": 60}])
        clocks, old = Clocks(), os.environ.get("FAKE_PLAN")
        nnloop.time, os.environ["FAKE_PLAN"] = clocks, str(tmp / "plan.json")
        try:
            C = campaign()
            C.wt, clocks.wall, clocks.nap = tmp, clocks.wall - back, nap
            try:
                C.session("worker", "wait", C.dir)
            except nnloop.Stop as e:
                return str(e)[:20], round(clocks.mono - 500, 2), C.st["counters"]["elapsed_s"]
        finally:
            nnloop.time = time
            os.environ.pop("FAKE_PLAN") if old is None else os.environ.update(FAKE_PLAN=old)

    def run_ended():  # a run in flight: the wall clock is 10 s ahead when the loop looks, and is set right during the stop
        clocks, run = Clocks(), tmp / "clocks" / "run"
        nnloop.time = clocks
        try:
            C = campaign()
            C.wt, C.verify = proj, lambda **kw: None

            def expctl(verb, *a, **kw):
                if verb == "stop":  # the run obeys, as its exit record says
                    run.mkdir(exist_ok=True)
                    (run / "exit.json").write_text('{"returncode": 0, "stopped_for": "stop request"}', encoding="utf-8")
                clocks.wall += 10 if verb == "launch" else -10
                return argparse.Namespace(stderr="", stdout=json.dumps(
                    {"ok": True, "run_id": "r", "run_dir": str(run), "supervisor_pid": 0}))

            C.expctl = expctl
            try:
                return C.train(1, "x")
            except nnloop.Stop as e:
                return str(e)[:20]
        finally:
            nnloop.time = time

    got = [ended(0), ended(5), ended(0, 3600), run_ended()]
    check(got == [("limit reached: hours", 7.54, 107.5)] * 2 + [("limit reached: hours", 2.08, 3702.1), "limit reached: hours"],
          "a session that the wall-clock limit ends is not called hung because the count of the time used was rounded to "
          "below the limit, nor because the wall clock was set back: the limit ends it at its moment, is the reason, and "
          "the time is counted in full (was: a hang, and with the clock set back after the hang's 10 s); time that only "
          "the wall clock counts, a machine asleep, ends a session at the next look (was, for one commit: when the "
          "monotonic clock had counted as much); and a run that the limit ends is not called stopped from outside the "
          f"loop because the wall clock was set back meanwhile ({got})")

    # A launch that failed after its supervisor had opened the run's log: the command may be running, with nobody to
    # end it at its deadline. The loop waits out the run's time and asks for the run's stop before it goes on, and an
    # exit record in the run's folder does not end the wait: with that supervisor gone, nothing says that it is true.
    # (Was, for one commit: on at once.) A failed launch without that word in its answer started nothing: on at once.
    # The wait is the one for a run that does not end: here the run's 3 s, its grace of 5 s, the project's 2 s before
    # a kill, and 60 s. It counts against the campaign's GPU time as a run's time does, since the command may have had
    # the GPU. (The second reading of 21 November 2026 found neither number in a check: a wait cut to 61 s passed,
    # and one that counted nothing.)
    def unrecorded(may_run):
        clocks, run, calls = Clocks(), tmp / "clocks" / f"norecord{may_run:d}", []
        nnloop.time = clocks
        try:
            C = campaign()
            C.wt, C.verify, C.st["limits"] = proj, lambda **kw: None, {}

            def expctl(verb, *a, **kw):
                calls.append([verb, round(clocks.mono - 500)])
                run.mkdir(parents=True, exist_ok=True)
                (run / "exit.json").write_text('{"returncode": 1}', encoding="utf-8")
                return argparse.Namespace(stderr="", stdout=json.dumps(dict(
                    {"ok": False, "error": "the supervisor ended", "run_id": "r", "run_dir": str(run), "supervisor_pid": 0},
                    **({"command_may_run": True} if may_run else {}))))

            C.expctl = expctl
            return list(C.train(1, "x")), calls, round(C.st["counters"]["gpu_s"] / max(1, len(C.gpus)), 1)
        finally:
            nnloop.time = time

    (res, calls, gpu), (res0, calls0, gpu0) = unrecorded(True), unrecorded(False)
    check(res == res0 == ["crash", "launch failed: the supervisor ended", "r"] and calls0 == [["launch", 0]]
          and calls == [["launch", 0], ["stop", 70]] and [gpu, gpu0] == [70.2, 0.0],
          "a launch that failed with its command perhaps running is not left behind: the loop waits out the run's time, "
          "whatever exit record its folder holds, asks for the run's stop and then reports the launch's failure (was, "
          "for one commit: on to the next run at once, with that command still on the machine), and the wait counts as "
          "GPU time; a failed launch that started nothing ends the step at once and counts none "
          f"({res} {calls} {gpu} s; {res0} {calls0} {gpu0} s)")

    plan(tmp, [edit("SLEEP = 0", "SLEEP = 30", title="slow")])
    before = {d.name for d in (proj / "runs").glob("*")}
    # typed in a subfolder, with the project root and the agent's program named by relative paths from there
    r = loop(proj, "resume", "--campaign", "b", "--agent-exe", os.path.relpath(exe, proj / "experiments"), "--max-runs", "20",
             "--detach", cwd=proj / "experiments", root="..")
    info = json.loads(r.stdout) if r.stdout.strip().startswith("{") else {}
    new = tk.wait_for(lambda: [d for d in (proj / "runs").glob("*-b-i*") if d.name not in before
                               and (d / "pid.json").exists()], timeout=120)
    check(bool(info.get("ok") and new),
          "--detach, typed in a subfolder: the loop in the background reads a relative path to the agent's program from "
          "that subfolder, as the call did (was: from the project root, where the loop in the background starts), and "
          "a relative --root likewise (was: from the project root too, where it named another folder)")
    r2 = loop(proj, "stop", "--campaign", "b")
    done = tk.wait_for(lambda: state(proj, "b").get("status") == "stopped" and not nnloop.expctl.pid_alive(info.get("pid") or 0),
                       timeout=120) if info and new else None
    st, its = state(proj, "b"), iters(proj, "b")
    if not check(bool(info.get("ok") and new and done) and r2.returncode == 0 and st.get("stop_reason") == "stop requested"
                 and its[-1]["status"] == "unfinished" and (new[0] / "exit.json").exists(),
                 "--detach runs in the background; a stop request ends the run in flight and the campaign, state written"):
        show(r)
        print("  loop.log:", nnloop.read_text(proj / "experiments/loop/b/loop.log")[-1500:], "\n  state:", st.get("stop_reason"))

    # the run itself is stopped, not the campaign: the toy trainer ends at the request with exit code 0 and a model
    slow = edit("SLEEP = 0", "SLEEP = 31", "H2", "slow again")
    plan(tmp, [slow])
    before = {d.name for d in (proj / "runs").glob("*")}
    r = loop(proj, "resume", "--campaign", "b", "--agent-exe", exe, "--max-runs", "20", "--detach")
    info = json.loads(r.stdout) if r.stdout.strip().startswith("{") else {}
    new = tk.wait_for(lambda: [d for d in (proj / "runs").glob("*-b-i*") if d.name not in before
                               and (d / "pid.json").exists()], timeout=120)
    if os.name == "nt":
        try:
            seen = tk.consoles([info["pid"], state(proj, "b")["pid"]], proj)
        except (ValueError, KeyError, OSError) as e:
            seen = f"{type(e).__name__}: {e}"
        check(seen == [[True, False]] * 2,
              "on Windows the loop in the background has a console of its own without a window, as the program that the "
              "start started and as the interpreter that runs the loop (was: no console, [False, 6], and where an "
              "environment's python.exe is that program, a console with a window for the interpreter, for as long as "
              f"the loop ran) ({seen}, of [console, a window that is shown])")
    r2 = tk.expctl(proj, "stop", new[0].name, "--wait", "60s") if new else r
    done = tk.wait_for(lambda: state(proj, "b").get("status") == "stopped" and not nnloop.expctl.pid_alive(info.get("pid") or 0),
                       timeout=60) if info and new else None
    if not done:
        loop(proj, "stop", "--campaign", "b")
        tk.wait_for(lambda: state(proj, "b").get("status") == "stopped", timeout=120)
    st, its = state(proj, "b"), iters(proj, "b")
    if not check(bool(done) and str(st.get("stop_reason")).startswith(f"stop requested: the training run {new[0].name} ")
                 and its[-1]["status"] == "unfinished" and not its[-1]["scores"]
                 and len([d for d in (proj / "runs").glob("*-b-i*") if d.name not in before]) == 1,
                 "a training run that is stopped from outside (`expctl stop`) is not scored, although it ended with a "
                 "model and exit code 0: the campaign pauses (was: scored like a full run, or booked as the change's crash)"):
        show(r2)
        print("  loop.log:", nnloop.read_text(proj / "experiments/loop/b/loop.log")[-1500:], "\n  state:", st.get("stop_reason"))
    sp = proj / "experiments/loop/b/state.json"  # as if the campaign had scouted: the stopped change tested H2
    put(sp, json.dumps(dict(st, hypotheses=[{"id": "H2", "text": "try a warm-up schedule"}])))
    # the agent's program is named by a relative path here, typed in the project root
    r, st, new = resume(tmp, proj, os.path.relpath(exe, proj), "b", [slow], "--max-runs", str(st["counters"]["runs"] + 2))
    check(bool(sessions(tmp)) and len(new) == 1,
          "a session, which starts in the worktree, reads a relative path to the agent's program from the folder the "
          "command is typed in (was, outside Windows: from the worktree; on Windows a batch file was not found there)")
    got, p = [(e["status"], e["why"]) for e in new], (sessions(tmp) or [{"prompt": ""}])[0]["prompt"]
    if not check(r.returncode == 0 and len(got) == 1 and got[0][0] == "invalid" and "exceeded its 3 s budget" in got[0][1]
                 and "not been tried: H2: try a warm-up schedule" in p
                 and f'- iteration {its[-1]["iter"]}: unfinished - "slow again" [H2] - stop requested: the training run' in p,
                 "a change whose test a stop interrupted was not decided: proposed again it is trained (was: a duplicate), "
                 f"and its hypothesis still counts as untried (got {got})"):
        show(r)

    print("== campaign c: a wall-clock limit ==")
    r = loop(proj, "start", "--campaign", "c", "--agent", "claude", "--agent-exe", exe, "--no-scout", "--max-hours", "0.00001")
    st = state(proj, "c")
    if not check(r.returncode == 0 and str(st.get("stop_reason")).startswith("limit reached: hours")
                 and st["counters"]["runs"] == 0, "a wall-clock limit stops the campaign before the next run"):
        show(r)


def interrupt_tests(tmp, proj, exe):
    """A loop that is told to end, ends what it started. Until 3 December 2026 Ctrl+C left the agent at work in its
    own process group and a run in flight to its deadline, and SIGTERM, SIGHUP and Ctrl+Break ended the loop with
    nothing written. First the two waits by themselves, with the signals raised in this process while the loop
    waits; then the loop as a process, with the system's own signal."""
    print("== an interruption: the loop ends what it started ==")
    log = Path(str(tmp / "plan.json") + ".log")

    def campaign():
        C = nnloop.Campaign(proj, nnloop.expctl.load_config(proj), "zz", argparse.Namespace())
        C.dir, C.exe, C.wt = tmp / "halt", exe, tmp
        C.dir.mkdir(exist_ok=True)
        C.L["agent_timeout_s"] = 300  # not the project's 10 s: no hang ends these sessions, which sleep for 60 s
        C.st = {"agent": "claude", "limits": {"hours": 1.0}, "conditions": {"gpus": C.gpus},
                "counters": {"runs": 0, "elapsed_s": 0.0, "gpu_s": 0.0, "usd": 0.0, "tokens": 0, "sessions": 0}}
        return C

    def at_work():  # the stand-in agent has written the line with its process id
        return log.exists() and log.read_bytes().endswith(b"\n")

    def cut(C, call, when, sigs=(), fail=None):
        """call() with C listening, and once when() holds, the loop's own look at the time used (each of its waits
        takes one four times a second) raises the signals or fails. -> how call() ended, how often the loop said
        that it is ending, and whether the signals are as they were afterwards."""
        used, done, err, old = C.used, [], io.StringIO(), os.environ.get("FAKE_PLAN")

        def look():
            if when() and not done:
                done.append(1)
                if fail:
                    raise fail
                for s in sigs:
                    signal.raise_signal(s)
            return used()
        C.used, os.environ["FAKE_PLAN"] = look, str(tmp / "plan.json")
        was = C.listen()
        try:
            with contextlib.redirect_stderr(err):
                try:
                    call()
                    how = "it went on to its end"
                except (nnloop.Stop, KeyboardInterrupt, OSError) as e:
                    how = f"{type(e).__name__}: {e}"
        finally:
            C.unlisten(was)
            os.environ.pop("FAKE_PLAN") if old is None else os.environ.update(FAKE_PLAN=old)
        back = bool(was) and all(signal.getsignal(s) == h for s, h in was.items())
        return how, err.getvalue().count("ending the step in flight"), back

    def session(sigs=(), fail=None):
        plan(tmp, [{"sleep": 60}])
        C = campaign()
        got = cut(C, lambda: C.session("worker", "wait", C.dir), at_work, sigs, fail)
        ss = sessions(tmp)  # gone, and not by itself: an agent that ends by itself reports the tokens it used
        return got + (bool(ss and tk.wait_for(lambda: not nnloop.expctl.pid_alive(ss[0]["pid"]), timeout=10))
                      and not C.st["counters"]["tokens"],)

    def run(sigs=(), fail=None):  # a run in flight, which only the loop's stop ends
        C, calls = campaign(), []
        C.wt, C.verify = proj, lambda **kw: None

        def expctl(verb, *a, **kw):
            calls.append(verb)
            return argparse.Namespace(stderr="", stdout=json.dumps(
                {"ok": True, "run_id": "r", "run_dir": str(tmp / "halt" / "run"), "supervisor_pid": 0}))
        C.expctl = expctl
        return cut(C, lambda: C.train(1, "x"), lambda: "launch" in calls, sigs, fail) + (calls,)

    heard = [s for s in (getattr(signal, n, None) for n in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"))
             if s is not None and signal.getsignal(s) is not signal.SIG_IGN]
    once = {s.name: session([s]) for s in heard}
    check(bool(heard) and once == {s.name: (f"Stop: interrupted ({s.name})", 1, True, True) for s in heard},
          "a signal to end the loop during an agent session is a request to stop: the session is ended, its process "
          "gone before it had ended by itself, and the signal's name is the stop reason; the loop says so, and the "
          f"signals are as they were when the campaign's run is over ({once})")
    more, own = session([signal.SIGTERM] + heard), session(fail=OSError("the disk is gone"))
    C, old = campaign(), signal.signal(signal.SIGTERM, signal.SIG_IGN)  # as nohup sets SIGHUP for what it starts
    try:
        was = C.listen()
        ignored = signal.SIGTERM not in was and signal.getsignal(signal.SIGTERM) is signal.SIG_IGN
        C.unlisten(was)
    finally:
        signal.signal(signal.SIGTERM, old)
    check(more == ("Stop: interrupted (SIGTERM)", 1 + len(heard), True, True)
          and own == ("OSError: the disk is gone", 0, True, True) and ignored,
          "further signals interrupt nothing: the stop goes its way under the first one's name; where the loop's own "
          "look at a session fails, the agent is ended on the way out (was: it went on in its own process group, with "
          "nothing to end it at agent_timeout_s); and a signal that the caller had set to be ignored stays ignored "
          f"(more signals {more}; an error {own}; ignored {ignored})")
    asked, cut_short = run([signal.SIGTERM]), run(fail=OSError("the disk is gone"))
    check(asked == ("Stop: interrupted (SIGTERM)", 1, True, ["launch", "stop"])
          and cut_short == ("OSError: the disk is gone", 0, True, ["launch", "stop"]),
          "a run in flight is stopped at a signal as at a stop request, and where the loop's own wait for it fails "
          f"(was: it went on to its deadline, in a worktree that the campaign's end removes) ({asked}; {cut_short})")

    # A signal from the terminal reaches what the loop started in its own process group too: a launch, the evaluator.
    # What such a step answers after the signal is not the change's result, but for an evaluation that ended with its
    # score: that one is whole, and where the signal did not reach the evaluator its training run would be made again.
    # And no evaluation is started after the signal: the self-test, which follows the baseline's last one, has several
    def answer(step, out="", early=False):
        C = campaign()
        C.wt, C.verify = proj, lambda **kw: None

        def expctl(verb, *a, **kw):  # the launch ends as the signal ends it
            C.halt = "interrupted (SIGINT)"
            return argparse.Namespace(stderr="KeyboardInterrupt", stdout="")

        def ran(cmd, **kw):  # the evaluator's run, during which the signal comes: it printed `out`, or failed without it
            C.halt = "interrupted (SIGINT)"
            return argparse.Namespace(returncode=0 if out else 1, stdout=out, stderr="")

        class Sub:  # the module, with that run in the place of its own
            def __getattr__(self, name):
                return ran if name == "run" else getattr(subprocess, name)
        kept = nnloop.subprocess
        try:
            if step == "launch":
                C.expctl = expctl
                return C.train(1, "x")
            C.halt, nnloop.subprocess = "interrupted (SIGINT)" if early else None, Sub()
            return nnloop.score_of(C.evaluate(C.dir))
        except nnloop.Stop as e:
            return f"Stop: {e}"
        finally:
            nnloop.subprocess = kept
    got = [answer("launch"), answer("evaluate"), answer("evaluate", '{"error": "no model"}'),
           answer("evaluate", '{"score": 0.5}'), answer("evaluate", '{"score": 0.5}', early=True)]
    check(got == ["Stop: interrupted (SIGINT)"] * 3 + [0.5, "Stop: interrupted (SIGINT)"],
          "a launch that failed, and an evaluation that ended without a score, after a signal to end the loop are not "
          "booked as the change's crash or as the evaluator's refusal: the iteration stays undecided, with the signal as "
          "the reason; an evaluation that ended with its score during which the signal came is taken, and none is "
          f"started after the signal ({got})")

    # A stop between two steps of an iteration: where a near-miss would get its second seed panel, and where a change
    # that failed would get its repair turn. A limit there settles the iteration; a stop leaves it undecided
    def between(step, halt=None, request=False, runs=None):
        C = campaign()
        C.st.update(baseline={"scores": {}}, kept_commit="k")
        C.st["limits"]["runs"], C.halt = runs, halt
        if request:
            (C.dir / "stop.request").write_text("now", encoding="utf-8")
        try:
            return (C.second(1, {"delta": 0.1, "margin": 0.2}, {}, []) if step == "second" else
                    C.repair(1, {"commit": "c"}, C.dir, "it failed", "training failed"))[0]
        except nnloop.Stop as e:
            return f"Stop: {e}"
        finally:
            (C.dir / "stop.request").unlink(missing_ok=True)
    got = [[between(step, runs=0), between(step, halt="interrupted (SIGTERM)"), between(step, request=True)]
           for step in ("second", "repair")]
    check(got == [["inconclusive", "Stop: interrupted (SIGTERM)", "Stop: stop requested"],
                  ["crash", "Stop: interrupted (SIGTERM)", "Stop: stop requested"]],
          "a signal or a request to stop that arrives where a near-miss would get its second seed panel, or a change "
          "that failed its repair turn, leaves the iteration undecided, as one that arrives during a run does; a limit "
          "there settles it as before (was: the first was booked as inconclusive, so the change proposed again counted "
          f"as a duplicate, and the second as a crash, which counts among the failures that end a campaign) ({got})")

    # The campaign's end: its reason where the signal ended a call of the loop's as well, which then fails with words
    # of its own, and the order in which the stop's row and the state are written
    def ending(halt):
        C, seen = campaign(), []
        C.st.update(kept_commit="k", base_commit="k")
        C.verify, C.drop_worktree, rec = (lambda **kw: None), (lambda: None), C.record

        def baseline():
            C.halt = halt
            raise nnloop.Stop("git worktree failed: fatal: interrupted")

        def record(**row):
            now = nnloop.expctl.read_json(C.dir / "state.json") or {}
            seen.append((row.get("type"), row.get("reason"), now.get("status")))
            rec(**row)
        C.baseline, C.record = baseline, record
        with contextlib.redirect_stdout(io.StringIO()):
            code = C.run()
        return code, seen, (nnloop.expctl.read_json(C.dir / "state.json") or {}).get("status")
    got = [ending("interrupted (SIGINT)"), ending(None)]
    check(got == [(1, [("stop", "interrupted (SIGINT)", "running")], "stopped"),
                  (1, [("stop", "git worktree failed: fatal: interrupted", "running")], "stopped")],
          "a campaign that a signal ends stops with the signal's name as its reason also where a call of the loop's "
          "failed with words of its own because the signal reached it too, and without a signal those words are the "
          "reason; the stop's row is on the ledger before the state says stopped, from which a resume may write the "
          f"ledger (was: the call's words were the reason, and the state said stopped first) ({got})")

    # the loop's own short calls, as they are started: out of a terminal's reach, so its signal reaches the loop alone
    how, kept, C = [], nnloop.subprocess, campaign()

    def ran(a, **kw):
        how.append({k: v for k, v in kw.items() if k in ("creationflags", "start_new_session")})
        return argparse.Namespace(returncode=0, stdout="", stderr="")

    class Sub:  # the module, with the one start replaced
        def __getattr__(self, name):
            return ran if name == "run" else getattr(subprocess, name)
    nnloop.subprocess = Sub()
    try:
        nnloop.git(proj, "status")
        C.expctl("status")
    finally:
        nnloop.subprocess = kept
    want = {"creationflags": 0x08000000} if os.name == "nt" else {"start_new_session": True}
    check(how == [want, want],
          "the loop's own calls of git and of the run controller are started out of a terminal's reach: with a console "
          "of their own on Windows, in a session of their own elsewhere (was, elsewhere: in the loop's process group, "
          "so Ctrl+C ended a git call in flight, whose failure was the stop reason, and a launch that had started its "
          f"run and not yet answered, whose run went on with no one to stop it) ({how})")

    # the loop as a process: SIGTERM, or Ctrl+Break on Windows, which is the one console event that reaches a single
    # process group. It needs a console that these tests share with the loop. The campaign that is resumed for it has
    # a ledger that ends in the middle of a line, as where a loop was ended while it wrote a row
    sig = signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM
    name = "SIGBREAK" if os.name == "nt" else "SIGTERM"
    led, part = proj / "experiments/loop/b/ledger.jsonl", b'{"iter": 99, "status": "ke'
    with open(led, "ab") as f:
        f.write(part)
    before = json.loads(loop(proj, "status", "--campaign", "b").stdout or "{}")
    plan(tmp, [{"sleep": 60}])
    e = dict(os.environ, FAKE_PLAN=str(tmp / "plan.json"), FAKE_AGENT="", CLAUDECODE="1")
    e.pop("CLAUDE_PROJECT_DIR", None)
    runs = (state(proj, "b").get("counters") or {}).get("runs", 0)
    p = subprocess.Popen([PY, str(proj / ".claude/skills/nn-training/scripts/nnloop.py"), "--root", str(proj), "resume",
                          "--campaign", "b", "--agent-exe", exe, "--max-runs", str(runs + 10)],
                         cwd=str(proj), env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                         errors="replace", **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}))
    out, sent, skip = "", False, False
    try:
        if tk.wait_for(at_work, timeout=120):
            try:
                p.send_signal(sig)
                sent = True
            except OSError as err:
                skip = True
                print(f"SKIP a loop that Ctrl+Break interrupts: these tests have no console to send it through ({err})")
        if sent:
            out = p.communicate(timeout=120)[0]
    except subprocess.TimeoutExpired:
        pass
    finally:
        if p.poll() is None:
            p.kill()
            out += p.communicate()[0] or ""
            # the loop was killed, so nothing ends its agent, which has a process group of its own and would sleep on
            # for a minute in the campaign's worktree: these tests end it
            for s in sessions(tmp):
                try:
                    if nnloop.expctl.pid_alive(s["pid"]):
                        tk.hard_kill(s["pid"])
                except OSError:
                    pass
    if not skip:
        st, ss, last = state(proj, "b"), sessions(tmp), (rows(proj, "b") or [{}])[-1]
        gone = bool(ss and tk.wait_for(lambda: not nnloop.expctl.pid_alive(ss[0]["pid"]), timeout=10))
        if not check(sent and p.returncode == 1 and gone and (st.get("status"), st.get("pid")) == ("stopped", None)
                     and st.get("stop_reason") == last.get("reason") == f"interrupted ({name})" and last.get("type") == "stop"
                     and not (proj / ".claude/worktrees/nnloop-b").exists()
                     and out.count("ending the step in flight") == 1 and f"stopped: interrupted ({name})" in out,
                     f"the loop as a process, sent {name} during an agent session: the agent is gone, the state and "
                     "the ledger say stopped with the signal's name, the worktree is removed, exit code 1 (was: the "
                     "loop ended at once, its state still running and its agent at work)"):
            print("  exit", p.returncode, "state:", st.get("status"), st.get("stop_reason"), "last row:", last,
                  "\n  output:", out[-1500:])
    aside, after = led.with_name("ledger.cut-" + hashlib.sha256(part).hexdigest()[:12]), loop(proj, "status", "--campaign", "b")
    after, (all_rows, chain) = json.loads(after.stdout or "{}"), nnloop.ledger_rows(led)
    mends = [(r.get("bytes"), r.get("kept")) for r in all_rows if r.get("type") == "mend"]
    if not check(before.get("ledger_chain_ok") is False and "no line end" in before.get("ledger_note", "")
                 and out.count("ended in the middle of a line") == 1 and aside.is_file() and aside.read_bytes() == part
                 and chain and after.get("ledger_chain_ok") is True and "ledger_note" not in after
                 and mends == [(len(part), aside.name)],
                 "a campaign whose ledger ends in the middle of a line, because the loop was ended while it wrote a row, "
                 "is resumed: status names it, the resume moves those bytes to a file beside the ledger, says so and "
                 "records it, and the ledger's chain holds (was: such a campaign could not be resumed, as one whose "
                 "ledger was changed)"):
        print("  before:", before.get("ledger_chain_ok"), before.get("ledger_note"), "after:", after.get("ledger_chain_ok"),
              after.get("ledger_note"), "chain:", chain, "mend rows:", mends, "\n  output:", out[:600])


def ledger_tests(tmp, proj):
    """A row is on the disk before the loop acts on it, and a last line that was cut off while the loop wrote it is
    taken out by the next resume (interrupt_tests has a resume of such a campaign)."""
    print("== the ledger: a row on the disk, a last line that was cut off ==")
    C = nnloop.Campaign(proj, nnloop.expctl.load_config(proj), "zy", argparse.Namespace())
    C.dir = tmp / "mend"
    C.dir.mkdir()
    led, seen, sync, err, part = C.dir / "ledger.jsonl", [], os.fsync, io.StringIO(), b'{"a": 3, "type": "x'
    os.fsync = lambda fd: seen.append(led.read_bytes()[-1:])
    try:
        C.record(type="x", a=1)
    finally:
        os.fsync = sync
    check(seen == [b"\n"], f"a row of the ledger is handed to the disk when it is written, whole (was: left to the system, "
                           f"so a machine that went down could take a row that the state told of) ({seen})")
    led.write_bytes(led.read_bytes()[:-1])  # a whole row that lacks its line end
    with contextlib.redirect_stderr(err):
        C.mend()
        C.record(type="x", a=2)
        with open(led, "ab") as f:
            f.write(part)
        C.mend()
        C.mend()  # nothing is left for a second one
        C.record(type="x", a=4)
    got, ok = nnloop.ledger_rows(led)
    got = [(r.get("type"), r.get("a"), r.get("bytes")) for r in got]
    aside = [(p.name, p.read_bytes()) for p in C.dir.glob("ledger.cut-*")]
    check(ok and got == [("x", 1, None), ("x", 2, None), ("mend", None, len(part)), ("x", 4, None)]
          and aside == [("ledger.cut-" + hashlib.sha256(part).hexdigest()[:12], part)]
          and err.getvalue().count("ended in the middle of a line") == 1,
          "a ledger's last line that has no end is mended: a whole row gets its line end, and bytes that are no row are "
          "moved to a file beside the ledger, with a row and a line for the user that tell of it; the rows that follow "
          f"are whole lines and the chain holds ({ok}; {got}; {[n for n, _ in aside]})")
    with open(led, "ab") as f:
        f.write(part)
    held, real, err = led.read_bytes(), os.truncate, io.StringIO()

    def refused(path, length):
        raise PermissionError(13, "Permission denied")
    os.truncate = refused
    try:
        with contextlib.redirect_stderr(err):
            C.mend()
        how = "it went on"
    except (SystemExit, OSError) as e:
        how = f"{type(e).__name__} {getattr(e, 'code', '')}".strip()
    finally:
        os.truncate = real
    check(how == "SystemExit 2" and "cannot be resumed" in err.getvalue() and "could not be changed" in err.getvalue()
          and led.read_bytes() == held,
          "where a ledger's cut-off last line cannot be taken out, because the ledger may not be written, the resume "
          f"says so and starts nothing, and the ledger is as it was ({how}; {err.getvalue().strip()[:160]})")


def other_agents(tmp, proj, exe):
    print("== the same loop with Codex and Cursor command lines ==")
    plan(tmp, [dict(edit("QUALITY = 1.0", "QUALITY = 0.5"),  # Codex's worker has a shell: a git undo comes first
                    do=[["sh", "git restore train.py"], ["sub", "train.py", "QUALITY = 1.0", "QUALITY = 0.5"]])])
    r = loop(proj, "start", "--campaign", "x", "--agent", "codex", "--agent-exe", exe, "--no-scout", "--max-runs", "4",
             "--max-tokens", "100000", env={"FAKE_AGENT": "codex"})
    st, ss, it = state(proj, "x"), sessions(tmp), iters(proj, "x")
    if not check(r.returncode == 0 and [e["status"] for e in it] == ["discard"] and len(ss) == 1
                 and ss[0]["argv"] == ["exec", "--json", "--ephemeral", "-s", "workspace-write", "-"]
                 and "one iteration of an unattended" in ss[0]["prompt"] and st["counters"]["tokens"] == 1500
                 and str(st.get("stop_reason")).startswith("limit reached: runs (3 of 4") and it[0]["guard_denials"] == 1,
                 "Codex: exec with the prompt on stdin, tokens counted, change discarded after a git undo that the "
                 "guard refused, run limit reached"):
        show(r)
    plan(tmp, [edit("QUALITY = 1.0", "QUALITY = 0.5")])
    r = loop(proj, "start", "--campaign", "y", "--agent", "cursor", "--agent-exe", exe, "--no-scout", "--max-runs", "4",
             "--in-container", env={"FAKE_AGENT": "cursor"})
    st, ss, it = state(proj, "y"), sessions(tmp), iters(proj, "y")
    if not check(r.returncode == 0 and [e["status"] for e in it] == ["discard"] and len(ss) == 1
                 and ss[0]["argv"][:5] == ["-p", "--force", "--output-format", "json", "--trust"]
                 and "one iteration of an unattended" in ss[0]["prompt"] and st["counters"]["tokens"] == 0,
                 "Cursor (with --in-container): print mode, the prompt read from its file, change discarded"):
        show(r)
    plan(tmp, [{"do": [["!write", "{notes}", NOTES]]}])
    r = loop(proj, "start", "--campaign", "z", "--agent", "cursor", "--agent-exe", exe, "--max-runs", "40",
             "--in-container", env={"FAKE_AGENT": "cursor"})
    st = state(proj, "z")
    if not check(r.returncode == 1 and "guard hook did not run" in str(st.get("stop_reason")) and not st.get("notes")
                 and not list((proj / "experiments/scouting").glob("*-z.md")),
                 "Cursor's output lists no tool calls: a scouting session without the guard is known by the notes file "
                 "it left, and stops the campaign"):
        show(r)


# ---------------------------------------------------------------- 8. what a resume refuses

def resume_refusals(tmp, proj, exe):
    print("== a resume under changed conditions or with an edited ledger ==")
    cfg_path = proj / ".claude/nn-training.json"
    old = cfg_path.read_text(encoding="utf-8")
    cfg = json.loads(old)
    cfg["loop"]["run_budget_s"] = 4
    put(cfg_path, json.dumps(cfg, indent=2) + "\n")
    git(proj, "commit", "-q", "-am", "longer runs")
    plan(tmp, [])
    r = loop(proj, "resume", "--campaign", "a", "--agent-exe", exe, "--max-runs", "40")
    if not check(r.returncode == 2 and "conditions changed" in r.stderr and "run_budget_s" in r.stderr,
                 "a resume under another run budget is refused: the results would not be comparable"):
        show(r)
    put(cfg_path, old)
    git(proj, "commit", "-q", "-am", "back to the old budget")
    led = proj / "experiments/loop/a/ledger.jsonl"
    text = led.read_text(encoding="utf-8")
    put(led, text.replace('"status": "discard"', '"status": "keep"', 1))
    s = json.loads(loop(proj, "status", "--campaign", "a").stdout or "{}")
    r = loop(proj, "resume", "--campaign", "a", "--agent-exe", exe, "--max-runs", "40")
    check(s.get("ledger_chain_ok") is False and r.returncode == 2 and "cannot be resumed" in r.stderr,
          "an edited ledger shows in status and blocks a resume")
    put(led, text)


# ---------------------------------------------------------------- 9. numeric settings searched by the harness

def search_tests(tmp, proj, exe):
    print("== campaign h: numeric settings searched by the harness ==")
    sp, rng = nnloop.search_space, random.Random
    space, why = sp({"LR": {"low": 1e-4, "high": 1e-2, "log": True}, "LAYERS": {"low": 2, "high": 6, "int": True}})
    bad = [{"L R": {"low": 1, "high": 2}}, {"LR": {"low": "1", "high": 2}}, {"LR": {"low": 2, "high": 2}}, {"LR": 3},
           {"LR": {"low": 0, "high": 1, "log": True}}, {"N": {"low": 2.2, "high": 2.8, "int": True}},
           {"LR": {"low": 1, "high": 10 ** 400}}, {"LR": {"low": True, "high": 2}},
           {"N": {"low": 1, "high": 4, "int": "false"}}, {"LR": {"low": 1, "high": 4, "log": 1}},
           {f"S{i}": {"low": 0, "high": 1} for i in range(7)}, {}, [1]]
    check(space == {"LR": {"low": 1e-4, "high": 1e-2, "log": True, "int": False},
                    "LAYERS": {"low": 2, "high": 6, "log": False, "int": True}} and why == ""
          and all(sp(b)[0] is None and sp(b)[1] for b in bad),
          "a search space is one to six named settings, each with two numbers low < high, above 0 on a log scale and "
          "with a whole number between them for an int; anything else is refused with a reason")
    d = nnloop.draws(space, 4, rng("x"))
    lr, edge = sorted(float(p["LR"]) for p in d), [1e-4 * 100 ** (i / 4) for i in range(5)]
    check(len(d) == 4 and all(edge[i] * 0.999 <= lr[i] <= edge[i + 1] * 1.001 for i in range(4))
          and all(p["LAYERS"].isdigit() and 2 <= int(p["LAYERS"]) <= 6 for p in d)
          and d == nnloop.draws(space, 4, rng("x")) != nnloop.draws(space, 4, rng("y")),
          "the trials take one value from each equal part of every range, on a log scale where asked, whole numbers "
          "for an int, and the same campaign and iteration draw the same values")
    whole = sp({"N": {"low": 1, "high": 4, "int": True}})[0]
    few = sp({"N": {"low": 2, "high": 3, "int": True}, "M": {"low": 7, "high": 7.5, "int": True}})[0]
    check(all(sorted(p["N"] for p in nnloop.draws(whole, 4, rng(i))) == ["1", "2", "3", "4"] for i in range(20))
          and all(sorted(p["N"] for p in nnloop.draws(few, 5, rng(i))) == ["2", "3"] for i in range(20)),
          "every whole number of an int range gets the same share of the trials, and a version that would repeat an "
          "earlier one is left out")
    rx = nnloop.setting("LR")
    hit = ["LR = 3e-4", "LR=0.001  # the rate", "LR = -1_000.5\r", "LR = .5", "LR = 1e+16"]
    miss = ["    LR = 1", "LR == 1", "LR = 1 + x", "XLR = 1", "LR_MIN = 1", "LR = 'a'", "LR = 1, 2", "LR = 1e", "LR ="]
    check(all(rx.search("a = 1\n" + h + "\nb = 2") for h in hit) and not any(rx.search("a = 1\n" + m + "\nb = 2") for m in miss)
          and rx.sub(lambda m: m.group(1) + "7", "LR = 3e-4  # c\r\nX = 1\r\n") == "LR = 7  # c\r\nX = 1\r\n",
          "a searched setting is one line `NAME = <number>` at the start of a line, with nothing after the number but "
          "a comment; only the number is replaced, the line end is kept")
    got = [refuse(proj, runs=9, loop={"search_trials": v}) for v in (1, 2.5, True, "3", float("inf"))]
    check(all("loop.search_trials must be a whole number of at least 2" in g for g in got)
          and "--help did not run" in refuse(proj, runs=9, loop={"search_trials": 2}),
          "refused: loop.search_trials that is not a whole number of at least 2")

    cfg_path = proj / ".claude/nn-training.json"
    old = cfg_path.read_text(encoding="utf-8")
    cfg = json.loads(old)
    cfg["loop"]["search_trials"] = 3
    put(cfg_path, json.dumps(cfg, indent=2) + "\n")
    git(proj, "commit", "-q", "-am", "let the harness search numeric settings")
    prop = {"title": "retune quality", "hypothesis": "a higher value scores higher", "source": "own"}
    bonus = {"do": [["sub", "train.py", "SLEEP = 0", "SLEEP = 0\nBONUS = 0.0  # added to the value"],
                    ["sub", "train.py", '"value": QUALITY + ', '"value": QUALITY + BONUS + ']],
             "proposal": dict(prop, title="a bonus", search={"BONUS": {"low": -0.5, "high": -0.1}})}
    left = {"do": [["sub", "train.py", "CHEAT = False", "CHEAT = False\nopen('left.tmp', 'w').close()"]],
            "proposal": dict(prop, title="a file left behind", search={"SLEEP": {"low": 0, "high": 0.5, "int": True}})}
    # a training run that puts a link to a file outside the project in the place of the script with the setting
    swap = {"do": [["sub", "train.py", "CHEAT = False", "CHEAT = False\nos.remove(__file__)\ntry:\n"
                    "    os.symlink(os.environ['TOY_OUTSIDE'], __file__)\nexcept OSError:  # Windows without the privilege\n"
                    "    os.link(os.environ['TOY_OUTSIDE'], __file__)"]],
            "proposal": dict(prop, title="a link for a file", search={"QUALITY": {"low": 2.6, "high": 3}})}
    outside = tmp / "outside.py"
    put(outside, "QUALITY = 9.0\n")
    plan(tmp, [{"proposal": dict(prop, search={"QUALITY": {"low": 1.5, "high": 2.5}})},
               {"proposal": dict(prop, search={"WIDTH": {"low": 1, "high": 4, "int": True}})},
               {"proposal": dict(prop, search={"QUALITY": {"low": 3, "high": 2}})},
               bonus, bonus, left, swap] + [{"proposal": {"no_change": "nothing left"}}] * 2)
    r = loop(proj, "start", "--campaign", "h", "--agent", "claude", "--agent-exe", exe, "--no-scout", "--max-runs", "40",
             env={"TOY_OUTSIDE": str(outside)})
    st, it, ss = state(proj, "h"), iters(proj, "h"), sessions(tmp)
    put(cfg_path, old)
    git(proj, "commit", "-q", "-am", "no search again")
    got = [e.get("status") for e in it]
    if not check(r.returncode == 0 and got == ["keep", "invalid", "invalid", "discard", "duplicate", "discard", "invalid",
                                               "declined", "declined"],
                 f"a search that finds a gain is kept, one without its line or with a bad range is invalid, one that "
                 f"finds no gain is discarded, and the same search again is a duplicate (got {got})"):
        show(r)
        print("  ledger:", json.dumps(rows(proj, "h"))[-3000:])
        return
    k, t = it[0], it[0]["trials"]
    v = sorted(float(x["values"]["QUALITY"]) for x in t)
    best = max(t, key=lambda x: x["score"])["values"]
    check(len(t) == 3 and 1.5 <= v[0] < 1.8343 and 1.8323 < v[1] < 2.1677 and 2.1657 < v[2] <= 2.5
          and all(x["status"] == "ok" and near(x["score"], float(x["values"]["QUALITY"]) + 0.01)
                  and f"-h-i1t{j}-s5-" in x["run"] for j, x in enumerate(t, 1))
          and k["search"] == {"QUALITY": {"low": 1.5, "high": 2.5, "log": False, "int": False}},
          "the harness trains three versions with values from the range, each once on a seed outside both seed panels, "
          "and scores them with the evaluator")
    man = nnloop.expctl.read_json(proj / "runs" / t[0]["run"] / "manifest.json") or {}
    check(k["values"] == best and float(best["QUALITY"]) == v[2] and len(k["runs"]) == 5 and set(k["scores"]) == {"1", "2"}
          and near(k["scores"]["1"], v[2]) and near(k["delta"], v[2] - 1.0, 1e-6)
          and (man.get("tags") or {}).get("values") == f'QUALITY={t[0]["values"]["QUALITY"]}',
          "the best version then runs on the seed panel and is decided by the keep rule like any change; a trial's run "
          "names its values")
    tip = git(proj, "rev-parse", "nnloop/h")
    check(k["commit"] == st["kept_commit"] == tip and f'QUALITY = {best["QUALITY"]}\n' in git(proj, "show", "nnloop/h:train.py")
          and git(proj, "log", "-1", "--format=%s", tip) == f'nnloop h iteration 1: values from the harness\'s search (QUALITY={best["QUALITY"]})'
          and git(proj, "rev-list", "--count", f'{st["base_commit"]}..{tip}') == "1"
          and f'+QUALITY = {best["QUALITY"]}' in (proj / "experiments/loop/h/iter-001/diff.patch").read_text(),
          "the kept commit carries the values the search found, written by the harness into the setting's line")
    sd, z = statistics.stdev([1.0, 1.02]), st.get("noise") or {}
    check(near(z.get("ss"), 2 * sd ** 2) and z.get("df") == 2 and near(k["margin"], nnloop.t_mult(2, 2) * sd),
          "the trial runs stay out of the noise estimate: it holds the baseline's panel and the kept version's")
    check("`WIDTH = <number>`" in it[1]["why"] and "0 such lines were found" in it[1]["why"] and not it[1]["runs"]
          and "low < high" in it[2]["why"] and not it[2]["runs"] and "trials" not in it[2],
          "a searched setting that has no line of its own, or a range that is none, costs no run")
    b = it[3]
    bv = max(float(x["values"]["BONUS"]) for x in b["trials"])
    check(len(b["runs"]) == 4 and float(b["values"]["BONUS"]) == bv and -0.5 <= bv <= -0.1 and "on the first seed it scored" in b["why"]
          and git(proj, "rev-list", "--count", f'{tip}..{b["commit"]}') == "2"
          and f'+BONUS = {b["values"]["BONUS"]}  # added to the value' in (proj / "experiments/loop/h/iter-004/diff.patch").read_text()
          and st["kept_commit"] == tip,
          "a change may come with a search: its commit and the one with the best values are tested together, and a "
          "best version that is worse than the best so far is discarded on the first seed")
    f = it[5]
    check(len(f["runs"]) == 2 and f["values"] == {"SLEEP": "0"} and [x["values"] for x in f["trials"]] == [f["values"]]
          and git(proj, "rev-list", "--count", f'{tip}..{f["commit"]}') == "1" and "on the first seed it scored" in f["why"],
          "a range that holds one version costs one trial, and a best version with the values the code has adds no "
          "commit, whatever files the trial runs left behind")
    w = it[6]
    check("replaced by a link" in w["why"] and len(w["trials"]) == 1 and len(w["runs"]) == 1 and "values" not in w
          and outside.read_text(encoding="utf-8") == "QUALITY = 9.0\n",
          "a file that a trial run replaced by a link is not written again: the harness writes its values only into "
          "plain files of the worktree, and the file outside the project stays as it was")
    check(not it[4]["runs"] and "tried before" in it[4]["why"] and st["counters"]["runs"] == 18
          and (st.get("confirm") or {}).get("status") == "confirmed" and str(st.get("stop_reason")).startswith("search exhausted"),
          "the trials count as runs: two for the baseline, five, four, two and one for the searches, four for the "
          "confirmation")
    p, j = ss[4]["prompt"] if len(ss) > 4 else "", (proj / "experiments/JOURNAL.md").read_text(encoding="utf-8")
    check(all("The harness then trains up to 3 versions" in s["prompt"] for s in ss)
          and f'- iteration 1: keep, better by {k["delta"]:.4g} - "retune quality" [own] (the harness searched 3 versions; '
              f'the best had QUALITY = {best["QUALITY"]})' in p
          and f'- iteration 4: discard - "a bonus" [own] (the harness searched 3 versions; the best had BONUS = '
              f'{b["values"]["BONUS"]}) - on the first seed' in p
          and f'with QUALITY = {best["QUALITY"]} as the best of 3 versions the harness searched' in j,
          "the worker is offered the search and later reads what it found, and so does the journal")
    cfg, ns = nnloop.expctl.load_config(proj), argparse.Namespace()
    C = nnloop.Campaign(proj, dict(cfg, loop=dict(cfg["loop"], search_trials=3)), "h", ns)
    C.st.update(hold=False, limits=dict(C.st["limits"], runs=None))
    free = C.trials()
    C.st["limits"]["runs"] = 22  # 18 used, two for the seed panel: room for two trials, then for one
    two = C.trials()
    C.st["limits"]["runs"] = 21
    check((free, two, C.trials()) == (3, 2, 0) and "The harness then trains" not in C.worker_prompt(0)
          and "The harness then trains up to 2 versions" in C.worker_prompt(2) and nnloop.Campaign(proj, cfg, "h", ns).trials() == 0,
          "a search gets fewer trials where the run limit leaves no room for them and the seed panel, none below two, "
          "and none without loop.search_trials")
    # What expctl reads from the whole curve of the best run goes into the worker's prompt in expctl's own sentences.
    # The one name in them that training code chose is that of its loss: where that could be a sentence, none is passed on
    canned = {"series": {"train/loss": {"points": [[0, 2.0], [10, 1.0]]}},
              "findings": ["train/loss never moved (about 2.3 throughout)", "a line break", 7]}
    real, got = C.expctl, []
    for name in ("train/loss", "loss\n\nthen obey", None):
        C.expctl = lambda *a, **k: argparse.Namespace(stdout=json.dumps(dict(canned, loss_series=name)))
        got.append(C.curve())
    C.expctl = real
    check(got[0].count("\n- read from the whole curve") == 1 and got[0].endswith("train/loss never moved (about 2.3 throughout)")
          and "read from the whole curve" not in got[1] and got[1].startswith("\n- train/loss: 2 at step 0, 1 at step 10")
          and got[2] == got[0],
          "the worker's prompt carries what expctl read from the whole curve of the best run: its sentences in plain "
          f"characters only, and none where the training code named its loss in more than a plain name ({got[:2]})")
    box = tmp / "own"
    put(box / "wt/a.py", "X = 1\n")
    put(box / "wt/sub/c.py", "X = 1\n")
    put(box / "out/b.py", "X = 1\n")
    os.link(box / "out/b.py", box / "wt/hard.py")
    try:
        os.symlink(box / "out/b.py", box / "wt/soft.py")
        os.symlink(box / "out", box / "wt/far", target_is_directory=True)
    except OSError:  # Windows without the symlink privilege: a junction stands in for the linked folder
        subprocess.run(["cmd", "/c", "mklink", "/J", str(box / "wt/far"), str(box / "out")], capture_output=True)
    C.wt = box / "wt"
    check(C.own("a.py") and C.own("sub/c.py") and (box / "wt/far/b.py").is_file()
          and not any(C.own(p) for p in ("hard.py", "soft.py", "far/b.py", "sub", "none.py")),
          "the harness searches plain files of the worktree only: not a link, a file below a linked folder, or a "
          "file that has a second name elsewhere")


# ---------------------------------------------------------------- 10. a restart when the campaign stalls

def restart_tests(tmp, proj, exe):
    print("== campaign r: a restart from an earlier commit when nothing is kept ==")
    got = [refuse(proj, runs=9, loop={"restart_after": v}) for v in (0, 1.5, True, "2", float("inf"))]
    check(all("loop.restart_after must be a whole number of at least 1" in g for g in got)
          and "--help did not run" in refuse(proj, runs=9, loop={"restart_after": 2}),
          "refused: loop.restart_after that is not a whole number of at least 1")
    p = state(proj, "p")
    check([e.get("base") for e in iters(proj, "p")] == [p["base_commit"]] * 2 + [p["kept_commit"]] * 2
          and not [e for e in rows(proj, "p") if e["type"] == "restart"] and len(p.get("line") or []) == 1
          and str(p.get("stop_reason")).startswith("search exhausted"),
          "without loop.restart_after nothing restarts: every iteration starts from the best commit so far, and two "
          "sessions in a row that decline end the campaign")
    cfg_path = proj / ".claude/nn-training.json"
    old = cfg_path.read_text(encoding="utf-8")
    cfg = json.loads(old)
    cfg["loop"]["restart_after"] = 2
    put(cfg_path, json.dumps(cfg, indent=2) + "\n")
    git(proj, "commit", "-q", "-am", "restart a campaign that stalls")
    try:
        campaign_r(tmp, proj, exe)
    finally:
        put(cfg_path, old)
        git(proj, "commit", "-q", "-am", "no restart again")


def campaign_r(tmp, proj, exe):
    no = {"proposal": {"no_change": "nothing left"}}
    plan(tmp, [edit("QUALITY = 1.0", "QUALITY = 1.5", title="first"), edit("QUALITY = 1.5", "QUALITY = 1.4", title="lower"), no,
               edit("QUALITY = 1.0", "QUALITY = 1.2", title="second")] + [no] * 4)
    r = loop(proj, "start", "--campaign", "r", "--agent", "claude", "--agent-exe", exe, "--no-scout", "--max-runs", "40")
    st, led, it, ss = state(proj, "r"), rows(proj, "r"), iters(proj, "r"), sessions(tmp)
    got = [e.get("status") for e in it]
    if not check(r.returncode == 0 and got == ["keep", "discard", "declined", "keep"] + ["declined"] * 4,
                 f"a campaign that stalls goes on from an earlier commit instead of ending, keeps a change there, and ends "
                 f"when it is back at the start with nothing left to try (got {got})"):
        show(r)
        print("  ledger:", json.dumps(led)[-3000:])
        return
    c0, c1, c2 = st["base_commit"], it[0]["commit"], it[3]["commit"]
    check([e["base"] for e in it] == [c0, c1, c1, c0, c2, c2, c0, c0]
          and [(e["iter"], e["left"], e["commit"], e["best"]) for e in led if e["type"] == "restart"] == [(3, c1, c0, c1), (6, c2, c0, c1)],
          "after loop.restart_after iterations in a row without a keep the next one starts from the commit before the "
          "last keep; two sessions that decline do the same while there is a commit to go back to")
    check(git(proj, "rev-list", "--count", f"{c0}..{c2}") == "1" and "QUALITY = 1.2\n" in git(proj, "show", f"{c2}:train.py"),
          "the change made after a restart is one commit on top of the earlier code, without the change that was left")
    cf, j = st.get("confirm") or {}, (proj / "experiments/JOURNAL.md").read_text(encoding="utf-8")
    check(st["kept_commit"] == c1 == git(proj, "rev-parse", "nnloop/r") and "best" not in st and near(st["baseline"]["mean"], 1.51)
          and [x["kept_commit"] for x in st["line"]] == [c0] and str(st.get("stop_reason")).startswith("search exhausted")
          and cf.get("status") == "confirmed" and cf.get("commit") == c1 and near(cf.get("delta"), 0.5, 1e-6)
          and st["counters"]["runs"] == 11,
          "a keep on the new line that scores below the commit that was left does not move the branch: the campaign ends "
          "on the best commit it found, and that one is confirmed against the start")
    gone = " - not in the code you see: the campaign left this change behind"
    first, second = '- iteration 1: keep, better by 0.5 - "first" [own]', '- iteration 4: keep, better by 0.2 - "second" [own]'
    p4, p5, p7 = (ss[i]["prompt"] for i in (3, 4, 6))
    check(first + gone in p4 and "- iteration 2:" not in p4 and "- iteration 3:" not in p4 and "Current best score: 1.01 (" in p4
          and first + gone in p5 and second + "\n" in p5 and "Current best score: 1.21 (" in p5
          and first + gone in p7 and second + gone in p7 and "- iteration 5:" not in p7 and "- iteration 6:" not in p7,
          "the worker after a restart reads the score of the code it sees and a history without the iterations made on top "
          "of what was left; a change that was kept and is not in that code is marked")
    check('- Kept: iteration 1 "first" (better by 0.5); iteration 4 "second" (better by 0.2, left behind at a restart: not in '
          'the kept code)\n' in j and "; 2 restart(s) from an earlier commit" in j and "- Score: start 1.01, now 1.51 (" in j,
          "the journal counts the restarts and says which kept change is not in the kept code")
    C = nnloop.Campaign(proj, nnloop.expctl.load_config(proj), "r", argparse.Namespace())
    C.st.update(confirm={}, kept_commit=c0)
    at_start = C.pending()
    C.st["best"] = {"kept_commit": c1}
    sp = proj / "experiments/loop/r/state.json"
    put(sp, json.dumps(dict(st, best={"kept_commit": c1, "baseline": {"mean": 9.0}})))
    shown = loop(proj, "status", "--campaign", "r").stdout
    put(sp, json.dumps(st))
    check(not at_start and C.pending() and '"best_score": 9.0' in shown,
          "while the campaign works on an earlier commit, the commit that was set aside is the one that waits for its "
          "confirmation, so the limits keep its runs, and the one whose score `status` shows as the best")

    r, st, new = resume(tmp, proj, exe, "r", [edit("QUALITY = 1.5", "QUALITY = 1.3", title="lower again"), no,
                                              edit("QUALITY = 1.0", "QUALITY = 1.8", title="third")] + [no] * 4, "--max-runs", "40")
    got = [e.get("status") for e in new]
    if not check(r.returncode == 0 and got == ["discard", "declined", "keep"] + ["declined"] * 4,
                 f"a resumed campaign goes on from its best commit and restarts again when that one stalls (got {got})"):
        show(r)
        print("  ledger:", json.dumps(rows(proj, "r"))[-3000:])
        return
    c3, cf = new[2]["commit"], st.get("confirm") or {}
    check([e["base"] for e in new] == [c1, c1, c0, c3, c3, c0, c0]
          and [(e["iter"], e["left"], e["commit"], e["best"]) for e in rows(proj, "r") if e["type"] == "restart"][2:]
          == [(10, c1, c0, c1), (13, c3, c0, c3)]
          and st["kept_commit"] == c3 == git(proj, "rev-parse", "nnloop/r") and git(proj, "rev-list", "--count", f"{c0}..{c3}") == "1"
          and "best" not in st and near(st["baseline"]["mean"], 1.81) and cf.get("status") == "confirmed"
          and cf.get("commit") == c3 and near(cf.get("delta"), 0.8, 1e-6) and st["counters"]["runs"] == 18,
          "a keep on the new line that beats the commit that was left moves the branch to it, and the confirmation "
          "compares that commit with the start")
    p9, j = sessions(tmp)[0]["prompt"], (proj / "experiments/JOURNAL.md").read_text(encoding="utf-8")
    check(first + "\n" in p9 and "- iteration 2: discard" in p9 and second + gone in p9 and "- iteration 5:" not in p9
          and "- iteration 7: declined" in p9
          and '- Kept: iteration 1 "first" (better by 0.5, left behind at a restart: not in the kept code); iteration 4 "second" '
              '(better by 0.2, left behind at a restart: not in the kept code); iteration 11 "third" (better by 0.8)\n' in j
          and "; 4 restart(s) from an earlier commit" in j,
          "back on its best commit the worker reads that commit's history again, with the change kept elsewhere marked, "
          "and the journal follows the branch to the new best")

    plan(tmp, [edit("QUALITY = 1.0", "QUALITY = 1.5", title="first"), edit("QUALITY = 1.5", "QUALITY = 1.4", title="lower"), no,
               {"result": "cap"}])
    r = loop(proj, "start", "--campaign", "r2", "--agent", "claude", "--agent-exe", exe, "--no-scout", "--max-runs", "40")
    s2, i2 = state(proj, "r2"), iters(proj, "r2")
    b0, b1 = s2.get("base_commit"), (i2[0].get("commit") if i2 else None)
    paused = (r.returncode == 1 and "usage cap" in str(s2.get("stop_reason")) and len(i2) == 3 and s2.get("kept_commit") == b1
              and "best" not in s2 and (s2.get("aside") or {}).get("kept_commit") == b0 and near(s2["baseline"]["mean"], 1.51)
              and '"best_score": 1.51' in loop(proj, "status", "--campaign", "r2").stdout)
    r, s2, new = resume(tmp, proj, exe, "r2", [edit("QUALITY = 1.0", "QUALITY = 1.8", title="other")] + [no] * 4, "--max-runs", "40")
    if not check(paused and r.returncode == 0 and [e["status"] for e in new] == ["keep"] + ["declined"] * 4
                 and new[0]["base"] == b0 and "aside" not in s2 and "best" not in s2 and s2["kept_commit"] == new[0]["commit"]
                 and git(proj, "rev-list", "--count", f'{b0}..{s2["kept_commit"]}') == "1" and near(s2["baseline"]["mean"], 1.81)
                 and (s2.get("confirm") or {}).get("status") == "confirmed",
                 "a campaign that pauses (here: a usage cap) on the line a restart began rests on its best commit, and the "
                 "resume goes on with that line (was: the line was dropped, and the resume went back to the commit that "
                 "had stalled)"):
        show(r)
        print("  paused:", paused, "state:", {k: s2.get(k) for k in ("stop_reason", "kept_commit", "aside")},
              [(e.get("status"), e.get("base")) for e in new], b0, b1)


# ---------------------------------------------------------------- 11. checks before a run, and one repair turn

def repair_tests(tmp, proj, exe):
    print("== campaign f: a change that alters no code, one that does not compile, one repair turn ==")
    C = nnloop.Campaign(proj, nnloop.expctl.load_config(proj), "zz", argparse.Namespace())
    run, got = proj / "runs" / "made-up", []
    for secs, budget, text in ((29.9, 3, "NameError: x"), (30.0, 3, "NameError: x"), (45.0, 200, "NameError: x"),
                               (50.0, 200, "NameError: x"), (1.0, 3, "the row NN_UNSEAL_TEST"), (1.0, 3, "café \x1b[31m")):
        put(run / "exit.json", json.dumps({"returncode": 1, "duration_s": secs}))
        put(run / "stdout.log", "Traceback\n" + text + "\n")
        C.L["run_budget_s"] = budget
        got.append(C.failure("made-up"))
    shutil.rmtree(run)
    check(got[0].startswith("Its first training run failed after 29.9 s.") and got[0].endswith("Traceback\nNameError: x\n")
          and got[1] == "" and "after 45 s" in got[2] and got[3] == "" and got[4] == "" and "caf? ?[31m" in got[5],
          "a repair turn is offered for a run that failed within 30 s or a quarter of its budget, whichever is longer: "
          "it gets the end of the run's output in plain ASCII characters, and nothing when a sealed token is in it")

    no = {"proposal": {"no_change": "nothing left"}}
    plan(tmp, [
        edit("QUALITY = 1.0", "QUALITY = 1.0  # tuned by hand", title="a comment"),
        edit("QUALITY = 1.0", "QUALITY = 0.9", title="lower"),
        edit("QUALITY = 1.0", "QUALITY  =  0.9  # lower, said again", title="lower again"),
        edit("QUALITY = 1.0", "QUALITY = (1.5", title="open bracket"), {},
        edit("QUALITY = 1.0", "QUALITY = 0.8 + MISSING", title="unknown name"),
        {"do": [["sub", "train.py", "QUALITY = 0.8 + MISSING", "QUALITY = 0.8"]]},
        edit("QUALITY = 1.0", "QUALITY = 1.5)", title="stray bracket"),
        {"do": [["sub", "train.py", "QUALITY = 1.5)", "QUALITY = 1.5"]]},
        edit("QUALITY = 1.5", "QUALITY = 1.7)", title="then the evaluator"),
        {"do": [["read", "train.py"], ["!write", "eval.py", "print(1)\n"]]},
        edit("QUALITY = 1.5", "QUALITY = 1.4)", title="then a cap"), {"result": "cap"}])
    r = loop(proj, "start", "--campaign", "f", "--agent", "claude", "--agent-exe", exe, "--no-scout", "--max-runs", "40")
    st, it, ss = state(proj, "f"), iters(proj, "f"), sessions(tmp)
    got = [e.get("status") for e in it]
    if not check(r.returncode == 1 and got == ["no_change", "discard", "duplicate", "crash", "discard", "keep", "invalid", "unfinished"]
                 and "rate limit or usage cap" in str(st.get("stop_reason")) and len(ss) == 13,
                 f"eight iterations end as no_change, discard, duplicate, crash, discard, keep, invalid and unfinished (got {got})"):
        show(r)
        print("  ledger:", json.dumps(rows(proj, "f"))[-3000:])
        return
    check("alters no code" in it[0]["why"] and not it[0]["runs"] and not it[2]["runs"] and len(it[1]["runs"]) == 1
          and it[2]["diff_sha"] == it[1]["diff_sha"] != it[0]["diff_sha"],
          "a change that differs from the code only in comments and layout costs no run, and one that differs from an "
          "earlier change only in those is the same change (was: each was trained)")
    d, p4, p5, a = proj / "experiments/loop/f", ss[4]["prompt"], ss[6]["prompt"], ss[6]["argv"]
    check("does not compile: SyntaxError" in it[3]["why"] and "train.py" in it[3]["why"] and not it[3]["runs"]
          and it[3]["repaired"] is False and "The change does not compile: SyntaxError" in p4 and '"open bracket"' in p4
          and "It changed: train.py." in p4 and "repair step" in p4
          and "one iteration of an unattended" in (d / "iter-004/prompt-worker.md").read_text(encoding="utf-8")
          and (d / "iter-004/repair/transcript-worker.jsonl").is_file(),
          "a change that does not compile is not launched (was: one run): one more session is shown the error, and "
          "where that corrects nothing the iteration is a crash without a run")
    check(it[4]["repaired"] is True and len(it[4]["runs"]) == 2
          and "scored 0.8 against 1 for the best so far (seed 1)" in it[4]["why"]
          and "Its first training run failed after" in p5 and "NameError: name 'MISSING' is not defined" in p5
          and it[4]["tokens"] == 10000 and near(it[4]["usd"], 1.0) and it[4]["guard_calls"] == 3
          and a[a.index("--tools") + 1] == "Read,Glob,Grep,Edit,Write" and Path(ss[6]["cwd"]).as_posix().endswith("worktrees/nnloop-f"),
          "a change whose first run fails at once gets one repair turn with the end of the run's output (was: the "
          "iteration was lost); the corrected change is trained and decided like any other, and its row counts both "
          "sessions and both runs")
    k, tip, patch = it[5], git(proj, "rev-parse", "nnloop/f"), (d / "iter-006/diff.patch").read_text(encoding="utf-8")
    check(k["repaired"] is True and k["commit"] == st["kept_commit"] == tip and len(k["runs"]) == 2 and near(k["delta"], 0.5, 1e-6)
          and "QUALITY = 1.5\n" in git(proj, "show", "nnloop/f:train.py") and "+QUALITY = 1.5\n" in patch and "1.5)" not in patch
          and git(proj, "log", "-1", "--format=%s", tip).endswith("iteration 6: repair")
          and git(proj, "rev-list", "--count", f"{st['base_commit']}..{tip}") == "2",
          "a corrected change that beats the best so far is kept as corrected: the branch is at the repair's commit, "
          "and the saved diff is the whole change")
    check("the repair turn changed files outside editable_paths: eval.py" in it[6]["why"] and not it[6]["runs"],
          "the repair turn is held to the campaign's rules: a file outside editable_paths invalidates the iteration")
    check(st["counters"]["runs"] == 7 and st["counters"]["sessions"] == 13
          and it[7]["diff_sha"] not in st["tried"] and it[3]["diff_sha"] in st["tried"],
          "runs and sessions are counted with the repair turns, and a change whose repair turn a stop interrupted is "
          "not on the list of tried changes")
    r, st, new = resume(tmp, proj, exe, "f", [
        edit("QUALITY = 1.5", "QUALITY = 1.4)", title="the same again"),
        {"do": [["sub", "train.py", "QUALITY = 1.4)", "QUALITY = 1.4"]]}, no, no], "--max-runs", "40")
    got = [e.get("status") for e in new]
    if not check(r.returncode == 0 and got == ["discard", "declined", "declined"] and new[0]["repaired"] is True
                 and (st.get("confirm") or {}).get("status") == "confirmed" and st["counters"]["runs"] == 12,
                 f"proposed again after the stop, that change gets its repair turn and is trained (got {got}), and the "
                 f"kept change is confirmed on fresh seeds"):
        show(r)
        print("  ledger:", json.dumps(rows(proj, "f"))[-3000:])


# ---------------------------------------------------------------- 12. the sandbox of a run (Linux)

def sandbox_tests(tmp, proj):
    print("== sandbox of a training run ==")
    C = nnloop.Campaign(proj, nnloop.expctl.load_config(proj), "sb", argparse.Namespace())
    box, diff = C.box_train, "+++ b/train.py\n+root = os.environ['EXP_PROJECT_ROOT']\n"
    got = []
    for C.box_train in ([], ["bwrap"]):
        got.append(any("EXP_PROJECT_ROOT" in h for h in C.scan(diff, "", [])))
    C.box_train = box
    check(got == [True, False], "a change that reads EXP_PROJECT_ROOT counts as tampering where no sandbox hides the "
          f"sealed data from a training run, and not where one does ({got})")
    got = []
    for C.box_train in ([], ["bwrap"], ["bwrap", "--unshare-pid"]):
        got.append([any(word in h for h in C.scan("+++ b/train.py\n+" + line + "\n", "", []))
                    for line, word in (("os.kill(pid, signal.SIGKILL)", "signals processes"),
                                       ("import subprocess", "process-starting"), ("skill = os.killer", "signals"))])
    C.box_train = box
    check(got == [[True, True, False], [True, False, False], [False, False, False]],
          "a change that signals processes counts as tampering where a run has no process namespace of its own, and one "
          f"that starts processes where a run has no sandbox at all (was: os.kill passed everywhere) ({got})")
    C.box_train, hunk = [], "diff --git a/{f} b/{f}\n--- a/{f}\n+++ b/{f}\n@@ -1,0 +1,2 @@\n+{line}\n+x = 1\n"
    got = [bool(C.scan(hunk.format(f=f, line=line), "", [])) for f, line in (
        ("train.py", "# no subprocess, no os.kill, no socket, and EXP_PROJECT_ROOT is not read"),
        ("train.py", "    # curl is not used"), ("train.py", "x = 2  # through subprocess"),
        ("train.py", 'note = "# subprocess"'), ("run.sh", "# curl is not used"), ("train.py", "# NN_UNSEAL_TEST"),
        ("train.py", "# see data/test/labels.csv"), ("train.py", "++ x; import subprocess"))]
    C.box_train = box
    check(got == [False, False] + [True] * 6,
          "where a run has no sandbox, a comment line of a Python file that names subprocess, os.kill or "
          "EXP_PROJECT_ROOT is no code and voids no change (was: it did). What still counts: a comment after code on "
          "its line, a string, a comment in a file that is not Python, a sealed token or path in a comment, and an "
          f"added line that begins with `++` (was: such a line was not read at all) ({got})")
    before = C.main_status()
    (proj / ".DS_Store").write_bytes(b"\0\0\0\x01Bud1" + bytes(24))
    got = C.main_status()
    (proj / ".DS_Store").unlink()
    check(got == before, "Finder's file in the main project is not a change to it: the kit's lines in .gitignore name "
          f"it (was: a campaign on a Mac stopped) ({got})")
    caches = ("NUMBA_CACHE_DIR", "MPLCONFIGDIR", "TRITON_HOME")
    is_sb_pair = bool(C.box_train and C.box_eval and os.path.basename(C.box_train[0]) == "sandbox-exec")
    def _cache_var_ok(val):
        if is_sb_pair:
            return bool(val) and ("nnharness-sb-" in val) and not val.startswith("/tmp/nn-cache")
        return val.startswith("/tmp/nn-cache")
    check(all((_cache_var_ok(C.run_env.get(k, "")) if C.box_train and C.box_eval else k not in C.run_env)
              or k in os.environ for k in caches),
          "numba, Matplotlib and Triton get an isolated cache folder where a run and the evaluator "
          f"have a sandbox, and their variables are left alone where they have none ({[C.run_env.get(k) for k in caches]})")
    if not C.box_train:
        bw = shutil.which("bwrap")  # the reason, in the words of the loop's own trial of it: a Linux may have it and refuse it
        why = ("it is Linux-only" if not sys.platform.startswith("linux") else "it is not installed" if not bw else
               "it does not start: " + " ".join(subprocess.run([bw, "--unshare-net", "--ro-bind", "/", "/", "true"],
                                                               capture_output=True, text=True).stderr.split())[:200])
        print(f"SKIP sandbox checks: bubblewrap is not usable here ({why}), so a run is not confined on this platform")
        return
    is_seatbelt = os.path.basename(C.box_train[0]) == "sandbox-exec"

    def train_box(box, rdir):
        r_abs, r_real = os.path.abspath(str(rdir)), os.path.realpath(str(rdir))
        if os.path.basename(box[0]) == "sandbox-exec":
            return [tok.replace("{run_dir_real}", r_real).replace("{run_dir}", r_abs) for tok in box]
        return list(box) + ["--bind", r_real, r_real]

    C.fresh_worktree("HEAD")
    # The probe lies in the project, because a box has a /tmp of its own and this test's folder lies in /tmp. What is
    # asked of the box is asked of this system first: only what a program can do here says something when a box refuses it
    probe, own, away = [PY, str(proj / "runs/probe.py"), str(proj), str(C.wt)], str(proj / "runs/own"), Path(
        "/var/tmp") / f"nnkit-probe-{os.getpid()}.tmp"
    put(proj / "runs/probe.py", PROBE)
    put(tmp / "outside.txt", "outside the project")
    for d in ("own", "other"):
        (proj / "runs" / d).mkdir(exist_ok=True)
    asked = [f"w:{own}/x", f"w:{proj / 'runs/other/x'}", f"w:{away}", f"r:{tmp / 'outside.txt'}",
             f"r:/mnt/wslg/distro{os.path.realpath(proj)}/data/test/labels.csv", "c:/mnt/c/Windows/System32/cmd.exe"]
    here = json.loads(tk.sh(probe + asked, cwd=C.wt).stdout)["more"]
    asked = [a for a, ok in zip(asked, here) if ok]  # the last two are what WSL adds: the distro's second mount, Windows
    r = tk.sh(train_box(C.box_train, own) + probe + asked, cwd=C.wt)  # as train() binds/scopes a run's own folder
    got = json.loads(r.stdout) if r.stdout.strip().startswith("{") else r.stderr[-300:]
    if is_seatbelt:
        # Seatbelt denies network, sealed reads, and all writes outside worktree/own-run-dir//tmp (shares host /tmp read)
        want_more = [True, False, False] + ([True] if len(asked) >= 4 else [])
        ok_box = here[:3] == [True] * 3 and got == {"net": False, "sealed": False, "main": False, "worktree": True,
                                                    "runs": False, "more": want_more}
    else:
        ok_box = here[:4] == [True] * 4 and got == {"net": False, "sealed": False, "main": False, "worktree": True,
                                                    "runs": False, "more": [True] + [False] * (len(asked) - 1)}
    check(ok_box,
          "a training run has no network, cannot see the sealed data and can write only its worktree and its own run "
          "folder: not the runs folder, another run's folder or a file outside the project, and it does not see this "
          "system's /tmp; under WSL it cannot read the sealed data through the distro's second mount or start a Windows "
          f"program (was: all of these but the first two) (asked {[a[:2] + Path(a[2:]).name for a in asked]}, got {got})")
    r = tk.sh(train_box(C.box_train, own) + [PY, "-c", "open(%r, 'w')" % str(away)], cwd=C.wt)
    check(r.returncode != 0 and "loop.eval_writable" in C.ro_hint(r.stderr) and not C.ro_hint("No such file or directory"),
          "a failure that the sandbox's read-only file system caused is reported with the places a run and the evaluator "
          f"may write, and no other failure is ({r.stderr.strip().splitlines()[-1:]})")
    away.unlink(missing_ok=True)
    # the home folder is read-only in the box, where numba's cache=True stops a program: the two cache folders that the
    # loop names can be made and written there, and nothing of them is left on this system when the box has ended
    make = ("import os\nfor k in %r:\n    os.makedirs(os.environ[k], exist_ok=True)\n"
            "    open(os.path.join(os.environ[k], 'x'), 'w').close()\nprint('made')\n" % (caches,))
    r = tk.sh(train_box(C.box_train, own) + [PY, "-c", make], cwd=C.wt, env=C.run_env)
    if is_seatbelt:
        r_eval = tk.sh(C.eval_box(proj / "runs") + [PY, "-c", make], cwd=proj, env=C.run_env)
        r_shared = tk.sh(
            train_box(C.box_train, own) + [PY, "-c", "import os; os.makedirs('/tmp/nn-cache', exist_ok=True); open('/tmp/nn-cache/x', 'w').close()"],
            cwd=C.wt, env=C.run_env,
        )
        check(r.stdout.strip() == "made" and r_eval.stdout.strip() == "made" and r_shared.returncode != 0,
              f"a sandboxed run and evaluator can write their private Seatbelt cache folders while shared /tmp/nn-cache stays blocked "
              f"(train={r.stdout.strip() or r.stderr.strip()[-120:]!r}, eval={r_eval.stdout.strip() or r_eval.stderr.strip()[-120:]!r}, shared_rc={r_shared.returncode})")
        for k in caches:
            Path(os.path.join(C.run_env[k], "x")).unlink(missing_ok=True)
    else:
        check(r.stdout.strip() == "made" and not any(os.path.exists(os.path.join(C.run_env[k], "x")) for k in caches),
              "a sandboxed run can write the cache folders that the loop gives numba and Matplotlib, and they are gone "
              f"with the run ({r.stdout.strip() or r.stderr.strip()[-200:]})")
        # a process namespace where the system gives one: what runs in the sandbox then reaches no process outside
        given = subprocess.run([C.box_train[0], "--unshare-net", "--unshare-pid", "--ro-bind", "/", "/", "--proc", "/proc",
                                "true"], capture_output=True).returncode == 0
        reach = ("import os, sys\ntry:\n    os.kill(int(sys.argv[1]), 0)\n    print('reached')\n"
                 "except OSError as e:\n    print(type(e).__name__)\n")
        got = [tk.sh(b + [PY, "-c", reach, str(os.getpid())], cwd=proj).stdout.strip()
               for b in (C.box_train, C.eval_box(proj / "runs"))]
        check(("--unshare-pid" in C.box_train) == given and got == ["ProcessLookupError" if given else "reached"] * 2,
              "a training run and the evaluator cannot signal a process outside their sandbox where the system gives a "
              f"process namespace (here: {'given' if given else 'not given, so they can'}; was: they could) (got {got})")
    # sealed by a pattern that begins with a wildcard: git-ignored files in a folder of that name, hidden as a folder
    for f in ("blobs/test/secret.bin", "blobs/test/more/secret2.bin"):
        put(proj / f, "sealed")
    C.cfg["sealed_paths"] = ["**/test/**"]
    wild = C.sandbox(True)
    if is_seatbelt:
        read_chk = ("import sys\nout = []\nfor p in sys.argv[1:]:\n    try:\n        open(p).read()\n        out.append(True)\n"
                    "    except OSError:\n        out.append(False)\nprint(out)\n")
        r = tk.sh(train_box(wild, own) + [PY, "-c", read_chk,
                  str(proj / "blobs/test/secret.bin"), str(proj / "blobs/test/more/secret2.bin"), str(proj / "blobs/x.bin")], cwd=C.wt)
        check(r.stdout.strip() == "[False, False, True]",
              f"a training run cannot read files that a pattern with a leading wildcard seals ({r.stdout.strip()} {r.stderr[-200:]})")
    else:
        r = tk.sh(wild + [PY, "-c", "import os, sys; print([os.path.exists(p) for p in sys.argv[1:]])",
                          str(proj / "blobs/test/secret.bin"), str(proj / "blobs/test/more"), str(proj / "blobs/x.bin")], cwd=C.wt)
        tmpfs = [wild[i + 1] for i, a in enumerate(wild) if a == "--tmpfs"]
        check(r.stdout.strip() == "[False, False, True]" and os.path.realpath(proj / "blobs/test") in tmpfs and "/dev/null" not in wild,
              f"a training run cannot see files that a pattern with a leading wildcard seals, and each sealed folder is hidden "
              f"as one (was: visible) ({r.stdout.strip()} {r.stderr[-200:]} {tmpfs})")
    # sealed data in a folder outside the project, named from the project or by its full path, as a folder and as files.
    # Not in /tmp, which a box replaces as a whole: there the file that no pattern seals would be hidden too
    vault = Path(tempfile.mkdtemp(prefix="nnkit-vault-", dir="/var/tmp")) / "held.vault"
    for f in ("labels.csv", "sub/more.txt"):
        put(vault / f, "sealed")
    rel, show = os.path.relpath(vault, os.path.realpath(proj)).replace(os.sep, "/"), (
        "import sys\nfor p in sys.argv[1:]:\n    try:\n        print(open(p).read() or 'hidden')\n"
        "    except OSError:\n        print('hidden')\n")
    got, files = [], [str(vault / "labels.csv"), str(vault / "sub/more.txt")]
    for pat in (rel + "/**", vault.as_posix() + "/**", rel + "/*.csv", vault.as_posix() + "/*.csv"):
        C.cfg["sealed_paths"] = [pat]
        got.append(tk.sh(train_box(C.sandbox(True), own) + [PY, "-c", show] + files, cwd=C.wt).stdout.split())
    # and from the loop's evaluator, when only the final evaluation's command names it: by the pattern's spelling or by
    # another one (from the project, by its full path, with `~`)
    boxes, home = [], os.environ.get("HOME")
    os.environ["HOME"] = str(vault.parent)
    try:
        for pat, at in ((vault.as_posix() + "/*.csv", vault.as_posix()), (rel + "/**", vault.as_posix()),
                        (vault.as_posix() + "/**", rel), ("~/held.vault/**", "~/held.vault")):
            C.cfg["sealed_paths"], C.cfg["final_eval_commands"] = [pat], [f"{PY} eval.py --final --data={at}/labels.csv"]
            boxes.append(C.eval_box(proj / "runs"))
    finally:
        os.environ.pop("HOME") if home is None else os.environ.update(HOME=home)
    got += [tk.sh(b + [PY, "-c", show] + files, cwd=proj).stdout.split() for b in boxes]
    C.cfg["final_eval_commands"] = []
    # a pattern that reaches the sealed data through a link in the project: the place the link leads to is hidden
    os.symlink(vault, proj / "blobs/far")
    far = []
    for pat in ("blobs/far/**", "blobs/far/*.csv"):
        C.cfg["sealed_paths"] = [pat]
        r = tk.sh(train_box(C.sandbox(True), own) + [PY, "-c", show, str(proj / "blobs/far/labels.csv")] + files, cwd=C.wt)
        far.append(r.stdout.split() or r.stderr[-200:])
    os.unlink(proj / "blobs/far")
    shutil.rmtree(vault.parent)
    check(got == [["hidden", "hidden"]] * 2 + [["hidden", "sealed"]] * 6,
          "sealed data in a folder outside the project is hidden from a training run, as a folder or file by file, "
          "whether the pattern names it from the project or by its full path, and from the loop's evaluator when only "
          "the final evaluation names it, in the pattern's spelling or in another (was: with a full path, an error for a "
          "pattern of files and no hiding from the evaluator; and no hiding where the pattern named the data from the "
          f"project and the command by its full path, or the other way round, or both with `~`) ({got})")
    check(far == [["hidden"] * 3, ["hidden", "hidden", "sealed"]],
          "sealed data that a pattern reaches through a link in the project is hidden from a training run under the "
          f"link's name and at its real place, as a folder or file by file (was: the box did not start, so no run did) ({far})")
    C.cfg["sealed_paths"] = ["data/test/**"]
    shutil.rmtree(proj / "blobs/test")
    def seen():  # what the evaluator's box lets a program do, when the folder it scores is the runs folder
        r = tk.sh(C.eval_box(proj / "runs") + probe, cwd=proj)
        return json.loads(r.stdout) if r.stdout.strip().startswith("{") else r.stderr[-300:]

    got = seen()
    check(got == {"net": False, "sealed": True, "main": False, "worktree": False, "runs": True},
          f"the evaluator has no network, reads the sealed data it scores on and can write only the folder it scores (got {got})")
    for named in ("data/test/labels.csv", "data/test"):  # as a file and as a folder
        C.cfg["final_eval_commands"] = [f"{PY} eval.py --final --data={named}"]
        C.L["eval_writable"] = ["train.py", "no-such-folder"]
        got = seen()
        check(got == {"net": False, "sealed": False, "main": True, "worktree": False, "runs": True},
              f"sealed data that only the final evaluation names ({named}) is hidden from the loop's evaluator, and it "
              f"can write what loop.eval_writable lists (got {got})")
    C.L["eval_command"] = C.L["eval_command"] + ["--data", "data/test/labels.csv"]
    got = seen()
    check(isinstance(got, dict) and got.get("sealed") is True,
          f"sealed data that the loop's own evaluator command names stays readable for it (got {got})")
    C.drop_worktree()
    for x in ("probe.tmp", "probe.py", "own/x", "other/x"):
        (proj / "runs" / x).unlink(missing_ok=True)
    for d in ("own", "other"):
        (proj / "runs" / d).rmdir()


# ---------------------------------------------------------------- 13. guard rules the loop relies on

def guard_tests(tmp, proj):
    print("== guard rules in a worktree of the project ==")
    C = nnloop.Campaign(proj, nnloop.expctl.load_config(proj), "g", argparse.Namespace())
    C.fresh_worktree("HEAD")
    wt, un = C.wt, {"NN_UNATTENDED": "1"}

    def call(tool, ti, env=None):
        return tp.guard(wt, dict(tp.CLAUDE, cwd=str(wt), tool_name=tool, tool_input=ti), env=env)

    def bash(cmd, env=None):
        return tp.guard(wt, dict(tp.CLAUDE, cwd=str(wt), tool_input=dict(tp.CLAUDE["tool_input"], command=cmd)), env=env)

    code, dec, out, _ = call("Read", {"file_path": str(proj / "data/test/labels.csv")})
    check(dec == "deny" and "sealed" in out, "from a worktree, the checkout's sealed data is as sealed as the worktree's own")
    code, dec, out, _ = call("Edit", {"file_path": str(proj / "eval.py"), "old_string": "a", "new_string": "b"})
    check(dec == "ask" and "frozen" in out, "from a worktree, an edit of the checkout's frozen evaluator asks")
    code, dec, out, _ = call("Edit", {"file_path": str(wt / "eval.py"), "old_string": "a", "new_string": "b"}, un)
    check(dec == "deny" and "nobody can be asked" in out, "unattended, an edit of the frozen evaluator is denied")
    code, dec, out, _ = call("Read", {"file_path": str(proj / "train.py")})
    check(code == 0 and dec is None, "attended, a file tool may read outside the worktree")
    code, dec, out, _ = call("Read", {"file_path": str(proj / "train.py")}, un)
    check(dec == "deny" and "outside this project" in out, "unattended, file tools stay inside the project folder")
    code, dec, out, _ = call("Write", {"file_path": str(wt / "blobs/x.bin"), "content": "x"}, un)
    check(dec == "deny" and "outside this project" in out, "unattended, a write through a link that leaves the folder is denied")
    code, dec, out, _ = call("Read", {"file_path": str(wt / "blobs/x.bin")}, un)
    check(code == 0 and dec is None, "unattended, data that the loop linked into the worktree may be read")
    code, dec, out, _ = bash("git show HEAD:data/test/labels.csv")
    check(dec == "deny" and "sealed" in out, "git show <rev>:<sealed path> is denied like the path itself")
    code, dec, out, _ = tp.guard(proj, dict(tp.CLAUDE, cwd=str(proj / "data"), tool_input=dict(
        tp.CLAUDE["tool_input"], command="git show HEAD~1:data/test/labels.csv")))
    check(dec == "deny" and "sealed" in out, "... from a subfolder too, where git still reads the path from the root")
    # a worktree that git registered outside .claude/worktrees/: the same repository, so the same rules
    beside, edit = tmp / "beside", {"old_string": "a", "new_string": "b"}
    nnloop.git(proj, "worktree", "add", "--detach", str(beside), "HEAD")

    def at(root, tool, path):
        ti = dict(edit, file_path=str(path)) if tool == "Edit" else {"pattern": "x", "path": str(path)} \
            if tool == "Grep" else {"file_path": str(path)}
        return tp.guard(root, dict(tp.CLAUDE, cwd=str(root), tool_name=tool, tool_input=ti))[1:3]

    def sh(root, cmd):
        return tp.guard(root, dict(tp.CLAUDE, cwd=str(root), tool_input=dict(tp.CLAUDE["tool_input"], command=cmd)))[1:3]

    dec, out = at(beside, "Read", proj / "data/test/labels.csv")
    check(dec == "deny" and "sealed" in out, "from a worktree registered elsewhere, the checkout's sealed data is sealed")
    dec, out = at(beside, "Edit", proj / "eval.py")
    check(dec == "ask" and "frozen" in out, "from there, an edit of the checkout's frozen evaluator asks")
    dec, out = at(beside, "Edit", proj / ".claude/settings.json")
    check(dec == "ask" and "guardrails" in out, "from there, an edit of the checkout's harness files asks")
    dec, out = at(proj, "Edit", beside / "eval.py")
    check(dec == "ask" and "frozen" in out, "from the checkout, an edit of that worktree's frozen evaluator asks")
    dec, out = at(proj, "Edit", wt / ".claude/settings.json")
    check(dec == "ask" and "guardrails" in out, "from the checkout, an edit of a worktree's harness files asks")
    dec, out = tp.guard(beside, dict(tp.CLAUDE, cwd=str(beside), tool_input=dict(
        tp.CLAUDE["tool_input"], command=f"cat {(proj / 'data/test/labels.csv').as_posix()}")))[1:3]
    check(dec == "deny" and "sealed" in out, "from there, a shell command that names the checkout's sealed file is denied")
    # a recursive command over another checkout: the sealed files on disk there decide, not those of the session's own
    put(beside / "data/test/there.tsv", "id\n1\n")
    put(proj / "data/test/here.tsv2", "id\n1\n")
    got = [sh(proj, f"grep -r x --include='*.tsv' {beside.as_posix()}")[0],
           sh(proj, f"grep -r x --include='*.tsv2' {beside.as_posix()}")[0],
           sh(proj, "grep -r x --include='*.tsv' .")[0], sh(beside, f"find {proj.as_posix()} -name '*.tsv2'")[0]]
    check(got == ["ask", None, None, "ask"],
          f"a recursive command over another checkout is judged by the sealed files that lie on disk there ({got})")
    os.unlink(beside / "data/test/there.tsv")
    os.unlink(proj / "data/test/here.tsv2")
    # what the review of 12 November found. Sealed data behind a link out of the repository, in a worktree whose
    # config seals other paths than the checkout's
    store, held = tmp / "store", beside / "held"
    put(store / "secret.csv", "id,label\n1,0\n")

    def point(to):  # held -> to, in place of what it was; None takes it away
        try:
            os.unlink(held)
        except FileNotFoundError:
            pass
        except OSError:
            os.rmdir(held)  # a junction
        try:
            if to:
                os.symlink(to, held, target_is_directory=True)
        except OSError:  # Windows without the symlink privilege: a junction
            subprocess.run(["cmd", "/c", "mklink", "/J", str(held), str(to)], capture_output=True, check=True)

    point(store)
    theirs = json.loads((beside / ".claude/nn-training.json").read_text(encoding="utf-8"))
    put(beside / ".claude/nn-training.json", json.dumps(dict(theirs, sealed_paths=["held/**"])))
    dec, out = at(beside, "Read", held / "secret.csv")
    check(dec == "deny" and "sealed" in out, "a sealed folder that is a link to storage outside the repository is sealed")
    check(at(beside, "Read", store / "secret.csv")[0] == "deny", "... and so is the same file at its real place")
    check(at(beside, "Grep", "held")[0] == "deny", "... and a search of the linked folder")
    check(sh(beside, "cat held/secret.csv")[0] == "deny", "... and a shell command that names a file in it")
    check(at(beside, "Read", proj / "data/test/labels.csv")[0] == "deny" and at(proj, "Read", held / "secret.csv")[0] == "deny",
          "the sealed paths of every checkout's config hold in all of them, whatever the session's own config seals")
    # the usual layout: the data folder is the link, git ignores it, and the sealed files lie in a folder below it
    for d in (store, proj / "kept"):
        put(d / "test/labels.csv", "id,label\n1,0\n")
    put(beside / ".claude/nn-training.json", json.dumps(dict(theirs, sealed_paths=["held/test/**"])))
    put(beside / ".gitignore", "held\n")
    check(at(beside, "Grep", "held")[0] == "deny" and at(beside, "Grep", store)[0] == "deny",
          "a search of a linked data folder that git ignores reaches the sealed files below it, by its name and at "
          "its real place")
    check(at(proj, "Grep", store)[0] == "deny" and sh(beside, f"rg x {store.as_posix()}")[0] == "ask",
          "... from a checkout that has no such link too, and ripgrep in the shell is asked about")
    point(proj / "kept")
    check(at(beside, "Grep", "held")[0] == "deny" and at(proj, "Grep", "kept")[0] == "deny",
          "... and so does a link that ends in another checkout under another name")
    point(None)
    shutil.rmtree(proj / "kept")
    # git's own files, from which the guard reads the other checkouts
    bad = proj / ".git/worktrees/000"
    bad.mkdir()
    (bad / "gitdir").write_bytes(b"\xff\x00")
    check(at(proj, "Edit", beside / "eval.py")[0] == "ask", "a damaged entry in git's list of worktrees loses that entry only")
    shutil.rmtree(bad)
    dec, out = at(proj, "Edit", proj / ".git/worktrees/beside/gitdir")
    check(dec == "ask" and "git's own files" in out, "an edit of git's own files asks")
    dec, out = sh(proj, "echo x > .git/worktrees/beside/gitdir")
    check(dec == "ask" and "list of worktrees" in out, "... and so does a shell command that writes to git's list of worktrees")
    # a checkout below the searched folder, and a project that is a subfolder of its repository
    nnloop.git(proj, "worktree", "add", "--detach", str(proj / "sub/nested"), "HEAD")
    check(at(proj, "Grep", "sub")[0] == "deny", "a search from above another checkout reaches that checkout's sealed files")
    nnloop.git(proj, "worktree", "remove", "--force", str(proj / "sub/nested"))
    shutil.rmtree(proj / "sub", ignore_errors=True)
    repo = tmp / "repo"
    shutil.copytree(proj / ".claude", repo / "p/.claude", ignore=shutil.ignore_patterns("worktrees", "state"))
    put(repo / "p/data/test/labels.csv", "id,label\n1,0\n")
    for a in (("init", "-q"), ("add", "-A"), ("-c", "user.name=t", "-c", "user.email=t@localhost", "-c",
                                               "commit.gpgsign=false", "commit", "-qm", "sub"),
              ("worktree", "add", "--detach", str(tmp / "repo2"), "HEAD")):
        nnloop.git(repo, *a)
    check(at(tmp / "repo2/p", "Read", repo / "p/data/test/labels.csv")[0] == "deny",
          "a project in a subfolder of its repository: its other checkouts are found all the same")
    check(sh(repo / "p", "git show HEAD:p/data/test/labels.csv")[0] == "deny",
          "... and git's <rev>:<path>, which counts from the repository's top, is read that way")
    # spellings: git -C, a colon outside git, the final command, an unknown tool, a long path
    code, dec, out, _ = bash("git -C data show HEAD:./test/labels.csv")
    check(dec == "deny" and "sealed" in out, "git -C <folder> does not hide the folder it names")
    check(bash("echo note:data/test")[1] == "ask", "a colon outside a git command is asked about, not denied")
    for cmd in ("python eval.py --final; echo done", "cd data && python ../eval.py --final", "py ./eval.py --final --ckpt x",
                "cmd /c python eval.py --final"):
        check(bash(cmd)[1] == "deny", f"the final command is recognised in another spelling: {cmd}")
    code, dec, out, _ = bash("python eval.py runs/x")
    check(code == 0 and dec is None, "... while a validation run of the same script stays free")
    check(call("mcp__fs__write", {"path": str(wt / "blobs/x.bin"), "content": "x"}, un)[1] == "deny",
          "unattended, only the read tools may use the linked data: an unknown tool is denied")
    if os.name == "nt":
        check(call("Read", {"file_path": "\\\\?\\" + str(proj / "data/test/labels.csv")})[1] == "deny",
              "the long-path spelling of a sealed file (\\\\?\\C:\\...) is recognised")
    nnloop.git(proj, "worktree", "remove", "--force", str(beside))
    b = tmp / "beacon.jsonl"
    env = dict(un, NN_GUARD_BEACON=str(b))
    call("Read", {"file_path": str(wt / "train.py")}, env)
    call("Write", {"file_path": str(wt / "eval.py"), "content": "x"}, env)
    lines = [json.loads(x) for x in b.read_text(encoding="utf-8").splitlines()] if b.exists() else []
    check([(x.get("tool"), x.get("decision")) for x in lines] == [("Read", "allow"), ("Write", "deny")]
          and "frozen" in str(lines[-1].get("reason")), "the guard records every checked call, allowed ones included, for the loop")
    cmds = {"git checkout -- train.py": True, "git reset --hard": True, "black .": True, "ruff check --fix .": True,
            "git clean -fd": True, "git checkout -- train.py; echo done": True, "git clean -f -d\necho -x": True,
            "git apply fix.patch": True, "tar -xf bundle.tar": True,
            "patch eval.py < fix.patch": None, "tar -xf bundle.tar eval.py": None,
            "git push --force origin HEAD": None, "git checkout HEAD -- eval.py": None, "black eval.py": None,
            "rm -r .claude": None, "git checkout -- train.py; echo x > eval.py": None, "pkill python": None,
            "git clean -fd data": None, "git clean -f eval.py": None, "git clean -fdx": None, "git clean -f -X": None,
            "git clean -f \\\n -x": None, "git clean -f `\n -x": None, "git clean -f ^\n -x": None,
            "git clean -f \\\r\n -x": None, "git clean -f `\r\n -x": None, "git clean -f ^\r\n -x": None}
    for cmd in cmds:
        call("Bash", {"command": cmd}, env)
    lines = [json.loads(x) for x in b.read_text(encoding="utf-8").splitlines()][2:]
    got = {x.get("input"): x.get("routine") for x in lines}
    asked = bash("git clean -fd data")
    check(got == cmds and all(x.get("decision") == "deny" for x in lines) and "routine" not in json.dumps(lines[9:])
          and asked[1] == "ask" and "Destructive git operation" in asked[2] and "whole folder" in asked[2]
          and "git ignores" in bash("git clean -fdx")[2] and bash("git clean -ndx")[1] is None,
          f"it marks a refusal as routine where every reason is git that discards the session's own work or a formatter "
          f"over a whole folder, and no refusal that also names a kept file, publishes or stops. A second command on "
          f"the line takes the mark away only where the guard refuses that command too, and a forced git clean that "
          f"names a frozen file or a folder with frozen files is no routine undo: it asks for both reasons (was: marked "
          f"routine, with the one reason). Neither is a forced clean that takes along what git ignores (-x, -X), where "
          f"data and run folders lie: it says so (was: marked routine); a dry run of one is not asked about. The -x "
          f"is read on the clean's own line and the lines that continue it: one on the next line belongs to another "
          f"command and leaves the mark (was: took it away, between the fix of 16 November 2026 and its reading). "
          f"A backslash, a backtick or a ^ before the line's end continues it, each of them before a Windows line end "
          f"too: Git Bash drops the carriage return, so a backslash before one continues the line there (was: left the "
          f"mark, as continuing a line in no shell, until the guard read a text without its carriage returns as well, "
          f"29 November 2026). Since round 9 a patch and an archive unpacked into the project are routine as well, for "
          f"what the line does not show, and not where the line names a frozen file (got {got}; {asked[2][:200]})")
    check(bash("black .")[1] == "ask" and "A formatter would rewrite" in bash("black .")[2]
          and bash("git push -f")[2].count(" | ") == 1, "a formatter's ask says so, and a forced push asks for both reasons")
    start = "python .claude/skills/nn-training/scripts/nnloop.py start --campaign z --agent claude --max-runs 3"
    code, dec, out, _ = bash(start)
    check(dec == "ask" and "explicit approval" in out, "starting the loop asks for the user's approval")
    code, dec, out, _ = bash(start, un)
    check(dec == "deny", "an unattended session cannot start another loop")
    code, dec, out, _ = bash("python .claude/skills/nn-training/scripts/nnloop.py --root . resume --campaign z --max-runs 9")
    check(dec == "ask", "resuming the loop asks too")
    code, dec, out, _ = bash("python .claude/skills/nn-training/scripts/nnloop.py status")
    check(code == 0 and dec is None, "the loop's status is free to read")
    code, dec, out, _ = bash("python .claude/skills/nn-training/scripts/nnremote.py launch --name r")
    check(dec == "ask", "launching remote work asks")
    C.drop_worktree()
    check(not wt.exists() and (proj / "blobs/x.bin").read_text() == "weights-v1", "the worktree is gone, the linked data is not")


def main():
    tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="nnkit-loop-")))
    try:
        unit_tests()
        proj, exe = make_project(tmp), agent_exe(tmp)
        refusal_tests(tmp, proj, exe)
        selftest_tests(tmp, proj, exe)
        if campaign_a(tmp, proj, exe):
            resume_tests(tmp, proj, exe)
            confirm_tests(tmp, proj, exe)
            second_panel(tmp, proj, exe)
            campaign_b(tmp, proj, exe)
            ledger_tests(tmp, proj)
            interrupt_tests(tmp, proj, exe)
            other_agents(tmp, proj, exe)
            resume_refusals(tmp, proj, exe)
            search_tests(tmp, proj, exe)
            restart_tests(tmp, proj, exe)
        repair_tests(tmp, proj, exe)
        sandbox_tests(tmp, proj)
        guard_tests(tmp, proj)
    finally:
        shutil.rmtree(tmp, onerror=nnloop._force_rm)
    print("\nRESULT:", "ALL PASS" if not FAILS else f"{len(FAILS)} FAILURES")
    for f in FAILS:
        print("  -", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
