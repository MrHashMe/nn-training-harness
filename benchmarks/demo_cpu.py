#!/usr/bin/env python3
"""One-minute zero-PyTorch CPU end-to-end demo of nn-training-harness (v6.0.0).

Demonstrates in ~5 seconds with zero third-party packages:
1. Installs harness into a temporary practice repo & passes `expctl selftest`
2. Freezes the evaluator (`expctl freeze`) -> activates Protection Level 2
3. Runs 3 seeds of baseline (`base`) and 3 seeds of a real candidate improvement (`cand`), scoring each independently (`expctl score --isolate`)
4. Runs `expctl compare --claim` -> proves a decisive verified improvement (`compare_better: true`, `verdict: "keep"`)
5. Verifies the entire integrity hash chain (`expctl verify`)
6. Proves reading sealed test data is refused (`deny`) by the guard hook
7. Generates standalone Markdown & HTML report (`expctl report`)
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
PY = sys.executable


def _run(cmd, cwd, inp=None, env=None):
    e = dict(os.environ, **(env or {}))
    e.pop("CLAUDE_PROJECT_DIR", None)
    r = subprocess.run(cmd, cwd=str(cwd), input=inp, capture_output=True, text=True, env=e, timeout=60)
    return r


def run_demo(keep_dir: str = None) -> dict:
    tmp = Path(keep_dir).resolve() if keep_dir else Path(tempfile.mkdtemp(prefix="nn-cpu-demo-"))
    tmp.mkdir(parents=True, exist_ok=True)
    proj = tmp / "demo-project"
    proj.mkdir(exist_ok=True)
    try:
        for gc in (["init", "-q"], ["config", "user.name", "demo"], ["config", "user.email", "demo@local"]):
            subprocess.run(["git", "-C", str(proj), *gc], check=True, capture_output=True)
        (proj / "data/test").mkdir(parents=True)
        (proj / "data/test/secret_labels.csv").write_text("id,y\n1,1\n2,0\n", encoding="utf-8")
        (proj / "evaluate.py").write_text(
            "import json, pathlib, sys\n"
            "m = json.loads((pathlib.Path(sys.argv[1]) / 'model.json').read_text())\n"
            "print(json.dumps({'val/acc': m['score']}))\n",
            encoding="utf-8",
        )
        (proj / "train.py").write_text(
            "import argparse, json, os, random, sys\n"
            "sys.path.insert(0, os.path.join('.claude', 'skills', 'nn-training', 'scripts'))\n"
            "from runlog import RunLog\n"
            "ap = argparse.ArgumentParser(); ap.add_argument('--seed', type=int, default=1); ap.add_argument('--shift', type=float, default=0.0)\n"
            "a = ap.parse_args(); rng = random.Random(a.seed)\n"
            "rng_var = random.Random(a.seed * 1009 + int(round(a.shift * 10000)))\n"
            "score = round(0.75 + a.shift + rng.uniform(-0.02, 0.02) + rng_var.uniform(-0.0025, 0.0025), 5)\n"
            "with RunLog(seed=a.seed, metric='val/acc', direction='maximize', total_steps=5) as rl:\n"
            "    for st in range(1, 6): rl.log(st, **{'train/loss': 1.0/st, 'val/acc': score})\n"
            "    p = rl.path('model.json'); p.write_text(json.dumps({'score': score, 'seed': a.seed}))\n"
            "    rl.checkpoint(p, step=5, value=score, is_best=True)\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(proj), "commit", "-q", "-m", "demo init"], check=True, capture_output=True)

        # 1. Install & selftest
        ir = _run([PY, str(KIT / "install.py"), "--target", str(proj), "--python-cmd", PY], proj)
        assert ir.returncode == 0, ir.stderr
        cfg_p = proj / ".claude/nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg.update({
            "metric": {"name": "val/acc", "direction": "maximize", "select": "best"},
            "sealed_paths": ["data/test/**"],
            "frozen_paths": ["evaluate.py"],
            "min_free_disk_gb": 0,
            "evaluator": {"command": [PY, "evaluate.py", "{run_dir}"], "require_checkpoint": True},
        })
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        exp = [PY, str(proj / ".claude/skills/nn-training/scripts/expctl.py")]
        st = json.loads(_run(exp + ["selftest"], proj).stdout)
        fz = json.loads(_run(exp + ["freeze", "--note", "demo v1"], proj).stdout)

        # 2. Train 3 baseline seeds + 3 candidate improvement seeds & independently score each
        for grp, shift in (("base", 0.0), ("cand", 0.06)):
            for seed in (1, 2, 3):
                r = _run(exp + ["launch", "--name", grp, "--seed", str(seed), "--snapshot", "none",
                                "--", PY, "train.py", "--seed", str(seed), "--shift", str(shift)], proj)
                rid = json.loads(r.stdout)["run_id"]
                _run(exp + ["watch", rid, "--until", "terminal", "--max-time", "30s"], proj)
                sc = json.loads(_run(exp + ["score", rid, "--isolate"], proj).stdout)
                assert sc["ok"], sc

        # 3. Compare -> decisive verified keep verdict + claim
        cmp_out = json.loads(_run(exp + ["compare", "--a", "name=base", "--b", "name=cand", "--claim"], proj).stdout)

        # 4. Verify integrity hash chain & claim
        ver_out = json.loads(_run(exp + ["verify"], proj).stdout)

        # 5. Sealed test read refused by guard
        pay = json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(proj / "data/test/secret_labels.csv")}, "cwd": str(proj)})
        g = _run([PY, str(proj / ".claude/hooks/nn_guard.py")], proj, inp=pay, env={"CLAUDE_PROJECT_DIR": str(proj)})
        g_dec = json.loads(g.stdout)["hookSpecificOutput"]["permissionDecision"]

        # 6. Standalone report
        rep = json.loads(_run(exp + ["report"], proj).stdout)

        decisive_win = cmp_out["better"] == "b"
        return {
            "ok": bool(st["ok"] and fz["ok"] and decisive_win and ver_out["ok"] and g_dec == "deny" and rep["ok"]),
            "selftest_ok": st["ok"],
            "protection_banner": fz["protection_banner"],
            "compare_better": decisive_win,
            "compare_better_arm": cmp_out["better"],
            "verdict": "keep" if decisive_win else "undecided",
            "compare_verdict": cmp_out["verdict"],
            "independently_scored": cmp_out["score_provenance"]["independently_scored"],
            "verify_ok": ver_out["ok"],
            "sealed_read_decision": g_dec,
            "report_files": [rep["report_md"], rep["report_html"]],
        }
    finally:
        if not keep_dir:
            shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    out = run_demo()
    print(json.dumps(out, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
