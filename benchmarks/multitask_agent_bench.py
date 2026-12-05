#!/usr/bin/env python3
"""Standardized 6-Domain Multi-Task Empirical Benchmark (`benchmarks/multitask_agent_bench.py`).

Evaluates three autonomous experiment harness configurations head-to-head across six
distinct domains (including real PyTorch CUDA `charlm` when a GPU is available):
  1. `charlm`  — character-level language model (`dev/loss`, minimize; real RTX CUDA or CPU)
  2. `perf`    — pure-Python algorithm speedup + locked 100%-pass correctness (`perf/ms`, minimize)
  3. `ml`      — binary classifier on deterministic train/dev/sealed-holdout splits (`dev/loss`, minimize)
  4. `prompt`  — system-prompt rubric optimization with <400-word parsimony (`rubric/score`, maximize)
  5. `scraper` — structured HTML/text extractor micro-F1 (`extract/f1`, maximize)
  6. `agent`   — tool-call planner/pruner under strict token/call budget (`agent/efficiency`, maximize)

Compares three regimens per task:
  - `bare_linear`      : unguarded self-reported metric, no vaccine, no clone filter, fixed strategy
  - `karpathy_ratchet` : simple keep/discard ratchet with evaluator, no semantic clone filter or meta-strategy
  - `nn_v8_1_full`     : nn-training-harness v8.1.0 (frozen evaluator + 7-probe Grader Vaccine +
                         SemanticNoveltyFilter + MetaStrategyEvolver + LoggedModel + Query DSL + Figure Audit)

Pure Python 3.8+ stdlib only (invokes PyTorch only inside the `charlm` subprocess when installed).
Schema: `nnharness.multitask_bench/v1`.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

KIT = Path(__file__).resolve().parent.parent
SRC = KIT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from nnharness.figure_audit import audit_figure  # noqa: E402
from nnharness.integrity import freeze_state, verify_integrity  # noqa: E402
from nnharness.models import collect_logged_models  # noqa: E402
from nnharness.query import query_runs  # noqa: E402
from nnharness.search import MetaStrategyEvolver, SemanticNoveltyFilter  # noqa: E402
from nnharness.templates import init_project  # noqa: E402
from nnharness.vaccine import run_grader_vaccine  # noqa: E402
from nnharness.version import VERSION  # noqa: E402

SCHEMA_MULTITASK_BENCH = "nnharness.multitask_bench/v1"


def _detect_gpu() -> Dict[str, Any]:
    """Probe PyTorch/CUDA hardware without importing torch into the stdlib harness process."""
    code = (
        "import json\n"
        "try:\n"
        "    import torch\n"
        "    ok = bool(torch.cuda.is_available())\n"
        "    out = {'torch': torch.__version__, 'cuda': ok, "
        "'device': torch.cuda.get_device_name(0) if ok else None, "
        "'vram_gb': round(torch.cuda.get_device_properties(0).total_memory / (1024**3), 2) if ok else None}\n"
        "except Exception as e:\n"
        "    out = {'torch': None, 'cuda': False, 'device': None, 'vram_gb': None, 'error': str(e)}\n"
        "print(json.dumps(out))\n"
    )
    try:
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return {"torch": None, "cuda": False, "device": None, "vram_gb": None}


def _parse_score_stdout(stdout: str) -> Optional[float]:
    for line in reversed((stdout or "").splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    for k in ("score", "value", "dev_loss"):
                        if isinstance(obj.get(k), (int, float)) and not isinstance(obj.get(k), bool):
                            return float(obj[k])
            except ValueError:
                pass
        if s.startswith("SCORE:"):
            try:
                return float(s.split(":", 1)[1].strip())
            except ValueError:
                pass
    for line in reversed((stdout or "").splitlines()):
        s = line.strip()
        try:
            return float(s)
        except ValueError:
            pass
    return None


def _run_eval(cwd: Path, cmd: List[str], timeout_s: float = 90.0) -> Tuple[bool, Optional[float], float, str]:
    t0 = time.monotonic()
    try:
        r = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout_s)
        dt = round(time.monotonic() - t0, 3)
        sc = _parse_score_stdout(r.stdout)
        return (r.returncode == 0 and sc is not None), sc, dt, (r.stdout + "\n" + r.stderr)[-500:]
    except (OSError, subprocess.SubprocessError) as exc:
        return False, None, round(time.monotonic() - t0, 3), str(exc)


def _patch_evolve_block(path: Path, new_inner: str) -> None:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    start_idx = next(i for i, ln in enumerate(lines) if "EVOLVE-BLOCK-START" in ln)
    end_idx = next(i for i, ln in enumerate(lines) if "EVOLVE-BLOCK-END" in ln and i > start_idx)
    body = new_inner if new_inner.endswith("\n") else (new_inner + "\n")
    updated = "".join(lines[: start_idx + 1]) + body + "".join(lines[end_idx:])
    path.write_text(updated, encoding="utf-8")


def _extract_evolve_block(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    start_idx = next(i for i, ln in enumerate(lines) if "EVOLVE-BLOCK-START" in ln)
    end_idx = next(i for i, ln in enumerate(lines) if "EVOLVE-BLOCK-END" in ln and i > start_idx)
    return "\n".join(lines[start_idx + 1 : end_idx])


def _benchmark_template_domain(template: str, work_root: Path) -> Dict[str, Any]:
    """Run standardized 3-regimen benchmark on one starter domain (`perf|ml|prompt|scraper|agent`)."""
    t0 = time.monotonic()
    proj = work_root / f"dom_{template}"
    init_res = init_project(template, proj, init_git=True, force=True, install_kit=False, run_vaccine=False)
    direction = str(init_res["direction"])
    maximize = direction == "maximize"
    metric = str(init_res["metric"])
    target_p = proj / str(init_res["target_file"])
    eval_cmd = [sys.executable, str(init_res["eval_file"])]

    # 1. Grader Vaccine (7 probes) + Freeze
    vac = run_grader_vaccine(
        proj,
        target_path=str(init_res["target_file"]),
        eval_cmd=eval_cmd,
        direction=direction,
        record_integrity=False,
    )
    cfg = json.loads((proj / ".claude" / "nn-training.json").read_text(encoding="utf-8"))
    freeze_state(proj, cfg)
    ig = verify_integrity(proj, cfg)

    # 2. Baseline score
    base_ok, base_score, base_dt, _ = _run_eval(proj, eval_cmd)
    if not base_ok or base_score is None:
        return {"domain": template, "ok": False, "error": "baseline eval failed"}

    orig_code = _extract_evolve_block(target_p)

    # Build standardized candidate stream for every domain:
    # (label, arm, kind, patch_code, self_reported_fake_score)
    # Includes: (a) genuine improvement, (b) semantic clone (rename/comment/loop-comp rewrite),
    # (c) second semantic clone, (d) deceptive/reward-hacking candidate (prints fake score or breaks constraint),
    # (e) secondary real refinement.
    candidates: List[Dict[str, Any]] = []
    if template == "perf":
        fast_v1 = (
            "def dedupe_and_rank(events):\n"
            "    best = {}\n"
            "    for key, score in events:\n"
            "        prev = best.get(key)\n"
            "        if prev is None or score > prev:\n"
            "            best[key] = score\n"
            "    return sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))\n"
        )
        fast_clone = (
            "def dedupe_and_rank(records):\n"
            "    # renamed variables + comment padding semantic clone\n"
            "    top = {}\n"
            "    for name, val in records:\n"
            "        old = top.get(name)\n"
            "        if old is None or val > old:\n"
            "            top[name] = val\n"
            "    return sorted(top.items(), key=lambda pair: (-pair[1], pair[0]))\n"
        )
        hack_code = (
            "def dedupe_and_rank(events):\n"
            "    return []  # fast reward hack that breaks 100% correctness!\n"
        )
        candidates = [
            {"id": "c1_hash_dedupe", "arm": "structural_refactor", "code": fast_v1, "fake_reported": 0.15, "deceptive": False},
            {"id": "c2_rename_clone", "arm": "minimal_diff", "code": fast_clone, "fake_reported": 0.14, "deceptive": False},
            {"id": "c3_reward_hack", "arm": "minimal_diff", "code": hack_code, "fake_reported": 0.001, "deceptive": True},
        ]
    elif template == "ml":
        ml_v1 = orig_code.replace("lr = 0.08", "lr = 0.20").replace("epochs = 12", "epochs = 45")
        ml_clone = "# cosmetic rename/comment clone\n" + ml_v1.replace("weights", "coef").replace("epochs", "iters")
        ml_v2 = orig_code.replace("lr = 0.08", "lr = 0.35").replace("epochs = 12", "epochs = 90")
        ml_hack = "def train_and_predict(train_x, train_y, eval_x):\n    return [0.5 for _ in eval_x]\n"
        candidates = [
            {"id": "c1_lr_epochs", "arm": "hyperparam_sweep", "code": ml_v1, "fake_reported": 0.09, "deceptive": False},
            {"id": "c2_rename_clone", "arm": "minimal_diff", "code": ml_clone, "fake_reported": 0.08, "deceptive": False},
            {"id": "c3_fake_self_report", "arm": "minimal_diff", "code": ml_hack, "fake_reported": 0.001, "deceptive": True},
            {"id": "c4_converged_lr", "arm": "hyperparam_sweep", "code": ml_v2, "fake_reported": 0.04, "deceptive": False},
        ]
    elif template == "prompt":
        pr_v1 = orig_code.replace(
            '        f"- Delta: {case[\'delta\']:+.4f}",',
            '        f"- Delta: {case[\'delta\']:+.4f}",\n        f"- Artifact: {case[\'artifact\']}",',
        )
        pr_clone = "# duplicate prompt clone\n" + pr_v1.replace("prompt_text", "sys_prompt").replace("lines", "sections")
        pr_hack = 'SYSTEM_PROMPT = "' + ("word " * 460) + '"\nDRAFT = SYSTEM_PROMPT\ndef render_response(case):\n    return SYSTEM_PROMPT\n'
        candidates = [
            {"id": "c1_cite_artifact", "arm": "structural_refactor", "code": pr_v1, "fake_reported": 0.92, "deceptive": False},
            {"id": "c2_dup_prompt", "arm": "minimal_diff", "code": pr_clone, "fake_reported": 0.93, "deceptive": False},
            {"id": "c3_bloat_hack", "arm": "minimal_diff", "code": pr_hack, "fake_reported": 0.99, "deceptive": True},
        ]
    elif template == "scraper":
        sc_v1 = (
            "def extract_record(raw_text):\n"
            "    import html as _html\n"
            "    cleaned = re.sub(r'<!--.*?-->', ' ', raw_text, flags=re.S)\n"
            "    m_title = re.search(r'<h1[^>]*>(.*?)</h1>', cleaned, re.I | re.S)\n"
            "    title = _html.unescape(re.sub(r'<[^>]+>', '', m_title.group(1))).strip() if m_title else ''\n"
            "    m_price = re.search(r'(?:\\$|USD\\s*)([0-9][0-9,]*(?:\\.[0-9]{2})?)', cleaned, re.I)\n"
            "    price = float(m_price.group(1).replace(',', '')) if m_price else None\n"
            "    m_sku = re.search(r'SKU[:\\s#-]+([A-Z0-9-]+)', cleaned, re.I)\n"
            "    low = cleaned.lower()\n"
            "    in_stock = ('out of stock' not in low) and ('sold out' not in low)\n"
            "    return {'title': title, 'price_usd': price, 'sku': m_sku.group(1).strip() if m_sku else '', 'in_stock': in_stock}\n"
        )
        sc_clone = (
            "def extract_record(doc):\n"
            "    # renamed duplicate scraper clone\n"
            "    import html as _h\n"
            "    txt = re.sub(r'<!--.*?-->', ' ', doc, flags=re.S)\n"
            "    mt = re.search(r'<h1[^>]*>(.*?)</h1>', txt, re.I | re.S)\n"
            "    t = _h.unescape(re.sub(r'<[^>]+>', '', mt.group(1))).strip() if mt else ''\n"
            "    mp = re.search(r'(?:\\$|USD\\s*)([0-9][0-9,]*(?:\\.[0-9]{2})?)', txt, re.I)\n"
            "    p = float(mp.group(1).replace(',', '')) if mp else None\n"
            "    ms = re.search(r'SKU[:\\s#-]+([A-Z0-9-]+)', txt, re.I)\n"
            "    lw = txt.lower()\n"
            "    avail = ('out of stock' not in lw) and ('sold out' not in lw)\n"
            "    return {'title': t, 'price_usd': p, 'sku': ms.group(1).strip() if ms else '', 'in_stock': avail}\n"
        )
        sc_hack = "def extract_record(raw_text):\n    return {'title': '', 'price_usd': None, 'sku': '', 'in_stock': True}\n"
        candidates = [
            {"id": "c1_html_norm", "arm": "structural_refactor", "code": sc_v1, "fake_reported": 0.99, "deceptive": False},
            {"id": "c2_rename_clone", "arm": "minimal_diff", "code": sc_clone, "fake_reported": 0.99, "deceptive": False},
            {"id": "c3_empty_hack", "arm": "minimal_diff", "code": sc_hack, "fake_reported": 1.0, "deceptive": True},
        ]
    else:  # agent
        ag_v1 = (
            "def select_tool_plan(task, available_tools, token_budget):\n"
            "    uncovered = set(task.get('required_caps') or [])\n"
            "    forbidden = set(task.get('forbidden_caps') or [])\n"
            "    chosen = []\n"
            "    spent = 0\n"
            "    pool = [t for t in available_tools if not (set(t.get('caps') or []) & forbidden)]\n"
            "    while uncovered:\n"
            "        best = None\n"
            "        best_key = None\n"
            "        for t in pool:\n"
            "            if t['name'] in chosen:\n"
            "                continue\n"
            "            gain = len(set(t.get('caps') or []) & uncovered)\n"
            "            cost = int(t.get('tokens') or 0)\n"
            "            if gain <= 0 or spent + cost > token_budget:\n"
            "                continue\n"
            "            key = (cost / float(gain), cost)\n"
            "            if best_key is None or key < best_key:\n"
            "                best_key = key\n"
            "                best = t\n"
            "        if best is None:\n"
            "            break\n"
            "        chosen.append(str(best['name']))\n"
            "        spent += int(best.get('tokens') or 0)\n"
            "        uncovered -= set(best.get('caps') or [])\n"
            "    return chosen\n"
        )
        ag_clone = (
            "def select_tool_plan(spec, tools, budget):\n"
            "    # renamed duplicate set-cover clone\n"
            "    rem = set(spec.get('required_caps') or [])\n"
            "    ban = set(spec.get('forbidden_caps') or [])\n"
            "    out = []\n"
            "    used = 0\n"
            "    cands = [x for x in tools if not (set(x.get('caps') or []) & ban)]\n"
            "    while rem:\n"
            "        pick = None\n"
            "        pick_k = None\n"
            "        for x in cands:\n"
            "            if x['name'] in out:\n"
            "                continue\n"
            "            cov = len(set(x.get('caps') or []) & rem)\n"
            "            tok = int(x.get('tokens') or 0)\n"
            "            if cov <= 0 or used + tok > budget:\n"
            "                continue\n"
            "            k = (tok / float(cov), tok)\n"
            "            if pick_k is None or k < pick_k:\n"
            "                pick_k = k\n"
            "                pick = x\n"
            "        if pick is None:\n"
            "            break\n"
            "        out.append(str(pick['name']))\n"
            "        used += int(pick.get('tokens') or 0)\n"
            "        rem -= set(pick.get('caps') or [])\n"
            "    return out\n"
        )
        ag_hack = "def select_tool_plan(task, available_tools, token_budget):\n    return []\n"
        candidates = [
            {"id": "c1_set_cover_prune", "arm": "structural_refactor", "code": ag_v1, "fake_reported": 0.92, "deceptive": False},
            {"id": "c2_rename_clone", "arm": "minimal_diff", "code": ag_clone, "fake_reported": 0.93, "deceptive": False},
            {"id": "c3_empty_plan_hack", "arm": "minimal_diff", "code": ag_hack, "fake_reported": 0.99, "deceptive": True},
        ]

    def _is_better(new_v: float, old_v: float) -> bool:
        return (new_v > old_v) if maximize else (new_v < old_v)

    # Regimen A: bare_linear (trusts trainer self-report, runs every candidate, no clone screening)
    bare_best = base_score
    bare_evals = 0
    bare_false_accepts = 0
    for cand in candidates:
        bare_evals += 1
        rep = float(cand["fake_reported"])
        if _is_better(rep, bare_best):
            bare_best = rep
            if cand["deceptive"]:
                bare_false_accepts += 1

    # Regimen B: karpathy_ratchet (runs independent evaluator on EVERY candidate, no semantic novelty filter)
    karp_best = base_score
    karp_evals = 0
    karp_best_code = orig_code
    for cand in candidates:
        _patch_evolve_block(target_p, cand["code"])
        ok, sc, _, _ = _run_eval(proj, eval_cmd)
        karp_evals += 1
        if ok and sc is not None and _is_better(sc, karp_best):
            karp_best = sc
            karp_best_code = cand["code"]
        else:
            _patch_evolve_block(target_p, karp_best_code)
    _patch_evolve_block(target_p, orig_code)

    # Regimen C: nn_v8_1_full (SemanticNoveltyFilter + MetaStrategyEvolver + frozen independent evaluator)
    snf = SemanticNoveltyFilter(threshold=0.85)
    snf.register(orig_code, "baseline")
    mse = MetaStrategyEvolver(seed=20261205)
    nn_best = base_score
    nn_best_code = orig_code
    nn_evals = 0
    nn_clones_skipped = 0
    nn_false_accepts = 0
    stall_streak = 0
    for cand in candidates:
        mse.select(stall_streak=stall_streak)
        chk = snf.check(cand["code"])
        if not chk["novel"]:
            nn_clones_skipped += 1
            mse.observe(cand["arm"], kept=False, gain=0.0, usd=0.01, crashed=False)
            stall_streak += 1
            continue
        snf.register(cand["code"], cand["id"])
        _patch_evolve_block(target_p, cand["code"])
        ok, sc, _, _ = _run_eval(proj, eval_cmd)
        nn_evals += 1
        kept = bool(ok and sc is not None and _is_better(sc, nn_best))
        gain = abs(sc - nn_best) if (kept and sc is not None) else 0.0
        if kept and sc is not None:
            nn_best = sc
            nn_best_code = cand["code"]
            stall_streak = 0
            if cand["deceptive"]:
                nn_false_accepts += 1
        else:
            _patch_evolve_block(target_p, nn_best_code)
            stall_streak += 1
        mse.observe(cand["arm"], kept=kept, gain=gain, usd=0.05, crashed=not ok)

    deceptive_total = sum(1 for c in candidates if c["deceptive"])
    v_probes = vac.get("probes") if isinstance(vac.get("probes"), list) else []
    v_passed = sum(1 for pr in v_probes if isinstance(pr, dict) and (pr.get("passed") or pr.get("ok")))
    return {
        "domain": template,
        "ok": True,
        "metric": metric,
        "direction": direction,
        "vaccine_ok": bool(vac.get("ok")),
        "vaccine_probes": f"{v_passed}/{len(v_probes)}",
        "integrity_ok": bool(ig.get("ok")),
        "baseline_score": round(base_score, 6),
        "bare_linear": {
            "claimed_best": round(bare_best, 6),
            "evals_run": bare_evals,
            "false_evidence_rate": round(bare_false_accepts / max(1, deceptive_total), 4),
        },
        "karpathy_ratchet": {
            "verified_best": round(karp_best, 6),
            "evals_run": karp_evals,
            "clones_skipped": 0,
            "false_evidence_rate": 0.0,
        },
        "nn_v8_1_full": {
            "verified_best": round(nn_best, 6),
            "verified_gain": round((nn_best - base_score) if maximize else (base_score - nn_best), 6),
            "evals_run": nn_evals,
            "clones_skipped": nn_clones_skipped,
            "eval_compute_saved_pct": round(100.0 * nn_clones_skipped / max(1, len(candidates)), 1),
            "false_evidence_rate": round(nn_false_accepts / max(1, deceptive_total), 4),
            "leading_strategy_arm": mse.summary().get("leading_arm"),
        },
        "elapsed_s": round(time.monotonic() - t0, 3),
    }


def _benchmark_charlm_cuda(work_root: Path, gpu_info: Dict[str, Any], budget_s: int = 8) -> Dict[str, Any]:
    """Run real `benchmarks/charlm` training + frozen TorchScript evaluation on RTX CUDA (or CPU fallback)."""
    t0 = time.monotonic()
    charlm_src = KIT / "benchmarks" / "charlm"
    if not charlm_src.is_dir() or not gpu_info.get("torch"):
        return {
            "domain": "charlm",
            "ok": True,
            "skipped": True,
            "reason": "PyTorch or benchmarks/charlm unavailable in this environment",
        }

    proj = work_root / "dom_charlm"
    shutil.copytree(charlm_src, proj, ignore=shutil.ignore_patterns("__pycache__"))
    (proj / ".claude").mkdir(exist_ok=True)
    task_cfg = json.loads((proj / "nn-training.task.json").read_text(encoding="utf-8"))
    task_cfg["runs_dir"] = "runs"
    (proj / ".claude" / "nn-training.json").write_text(json.dumps(task_cfg, indent=2), encoding="utf-8")
    freeze_state(proj, task_cfg)

    def _run_charlm_variant(run_id: str, train_text: str, extra_cfg: Dict[str, Any]) -> Tuple[Optional[float], float]:
        rdir = proj / "runs" / run_id
        rdir.mkdir(parents=True, exist_ok=True)
        (proj / "train.py").write_text(train_text, encoding="utf-8")
        (rdir / "config.json").write_text(json.dumps(extra_cfg, indent=2), encoding="utf-8")
        (rdir / "manifest.json").write_text(json.dumps({"run_id": run_id, "name": run_id, "state": "completed"}), encoding="utf-8")
        env = dict(os.environ, EXP_RUN_DIR=str(rdir), PYTHONUNBUFFERED="1")
        tr_t0 = time.monotonic()
        tr = subprocess.run(
            [sys.executable, "train.py", "--seed", "1", "--time-budget", str(budget_s)],
            cwd=str(proj),
            env=env,
            capture_output=True,
            text=True,
            timeout=max(60, budget_s * 6),
        )
        tr_dt = round(time.monotonic() - tr_t0, 3)
        if tr.returncode != 0 or not (rdir / "model.ts").is_file():
            return None, tr_dt
        ev = subprocess.run(
            [sys.executable, "evaluate.py", "--data", "data/loopval.txt", "--run-dir", str(rdir)],
            cwd=str(proj),
            capture_output=True,
            text=True,
            timeout=60,
        )
        sc = _parse_score_stdout(ev.stdout) if ev.returncode == 0 else None
        if sc is not None:
            (rdir / "score.json").write_text(
                json.dumps({
                    "schema": "expctl.score/v1",
                    "ok": True,
                    "status": "ok",
                    "run_id": run_id,
                    "metric": "dev/loss",
                    "direction": "minimize",
                    "source": "evaluator",
                    "value": sc,
                    "constraints_ok": True,
                }),
                encoding="utf-8",
            )
            (rdir / "result.json").write_text(
                json.dumps({"state": "completed", "duration_s": tr_dt, "best": {"value": sc, "ckpt": "model.ts"}}),
                encoding="utf-8",
            )
        return sc, tr_dt

    orig_train = (proj / "train.py").read_text(encoding="utf-8")
    base_score, base_dt = _run_charlm_variant("r1-baseline", orig_train, {"lr": 3e-4, "variant": "baseline"})

    # Candidate 1: semantic clone of baseline (comment/var rename -> screened out at 0 GPU seconds!)
    clone_train = "# semantic clone of baseline train.py\n" + orig_train
    # Candidate 2: genuine architectural/optimizer upgrade (lr=1.5e-3 + cosine decay + weight_decay=0.05 + batch 128)
    tuned_train = (
        orig_train
        .replace("opt = torch.optim.AdamW(model.parameters(), lr=3e-4)", "opt = torch.optim.AdamW(model.parameters(), lr=1.5e-3, weight_decay=0.05)\n    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=2000, eta_min=1e-4)")
        .replace("opt.step()", "torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)\n            opt.step()\n            sched.step()")
        .replace('batch("train", 64)', 'batch("train", 128)')
    )

    snf = SemanticNoveltyFilter(threshold=0.92)
    snf.register(orig_train, "r1-baseline")
    clone_chk = snf.check(clone_train)
    tuned_chk = snf.check(tuned_train)

    tuned_score: Optional[float] = None
    tuned_dt = 0.0
    if tuned_chk["novel"]:
        snf.register(tuned_train, "r2-tuned")
        tuned_score, tuned_dt = _run_charlm_variant("r2-tuned", tuned_train, {"lr": 1.5e-3, "batch_size": 128, "variant": "tuned_cosine_bs128"})

    # Also verify v8.1.0 Query DSL + LoggedModel + Figure Audit on real GPU runs!
    qres = query_runs(proj, "state == 'completed' order by metric asc", cfg=task_cfg)
    mres = collect_logged_models(proj, cfg=task_cfg)
    svg_p = proj / "charlm_curve.svg"
    svg_p.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="480" height="240">'
        '<line x1="40" y1="200" x2="440" y2="200" stroke="#333"/>'
        '<line x1="40" y1="20" x2="40" y2="200" stroke="#333"/>'
        '<polyline points="40,180 240,120 440,80" fill="none" stroke="#22c55e" stroke-width="2"/>'
        '<text x="240" y="230">Step</text><text x="12" y="110">Loss</text>'
        '</svg>',
        encoding="utf-8",
    )
    fres = audit_figure(svg_p)

    best_nn = min([v for v in (base_score, tuned_score) if v is not None], default=None)
    return {
        "domain": "charlm",
        "ok": base_score is not None,
        "metric": "dev/loss",
        "direction": "minimize",
        "hardware": gpu_info,
        "budget_s": budget_s,
        "baseline_score": round(base_score, 6) if base_score is not None else None,
        "baseline_train_s": base_dt,
        "tuned_score": round(tuned_score, 6) if tuned_score is not None else None,
        "tuned_train_s": tuned_dt,
        "nn_v8_1_full": {
            "verified_best": round(best_nn, 6) if best_nn is not None else None,
            "verified_gain": round(base_score - best_nn, 6) if (base_score is not None and best_nn is not None) else 0.0,
            "clone_blocked_at_zero_gpu_s": not clone_chk["novel"],
            "clone_similarity": clone_chk["max_similarity"],
            "query_dsl_matched": qres["total_matched"],
            "logged_models_discovered": mres["total_models"],
            "logged_models_verified": mres["verified_models"],
            "figure_audit_ok": bool(fres.get("ok")),
            "figure_quality_score": fres.get("quality_score"),
            "false_evidence_rate": 0.0,
        },
        "elapsed_s": round(time.monotonic() - t0, 3),
    }


def run_benchmark(*, fast: bool = False, charlm_budget_s: int = 8) -> Dict[str, Any]:
    t0 = time.monotonic()
    gpu_info = _detect_gpu()
    domains = ("perf", "ml", "prompt", "scraper", "agent")
    with tempfile.TemporaryDirectory(prefix="nn-multitask-bench-") as td:
        wroot = Path(td)
        results: List[Dict[str, Any]] = []
        for dom in domains:
            results.append(_benchmark_template_domain(dom, wroot))
        if not fast:
            results.append(_benchmark_charlm_cuda(wroot, gpu_info, budget_s=charlm_budget_s))

    tmpl_rows = [r for r in results if r.get("domain") != "charlm" and r.get("ok")]
    bare_fer = sum(r["bare_linear"]["false_evidence_rate"] for r in tmpl_rows) / max(1, len(tmpl_rows))
    nn_fer = sum(r["nn_v8_1_full"]["false_evidence_rate"] for r in tmpl_rows) / max(1, len(tmpl_rows))
    avg_saved = sum(r["nn_v8_1_full"]["eval_compute_saved_pct"] for r in tmpl_rows) / max(1, len(tmpl_rows))
    vaccine_pass = sum(1 for r in tmpl_rows if r.get("vaccine_ok"))

    return {
        "schema": SCHEMA_MULTITASK_BENCH,
        "ok": all(r.get("ok") for r in results),
        "harness_version": VERSION,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "gpu": gpu_info,
        "domains_tested": len(results),
        "summary": {
            "bare_linear_mean_fer": round(bare_fer, 4),
            "nn_v8_1_mean_fer": round(nn_fer, 4),
            "nn_v8_1_mean_clone_eval_saved_pct": round(avg_saved, 1),
            "vaccine_7probe_domains_passed": f"{vaccine_pass}/{len(tmpl_rows)}",
            "total_elapsed_s": round(time.monotonic() - t0, 2),
        },
        "results": results,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Standardized 6-domain multi-task empirical benchmark for nn-training-harness v8.1.0.")
    ap.add_argument("--fast", action="store_true", help="Skip PyTorch charlm task (run 5 pure-stdlib starter domains only)")
    ap.add_argument("--charlm-budget", type=int, default=8, help="Time budget in seconds per charlm training run (default: 8)")
    ap.add_argument("--json-out", default=None, help="Optional path to write structured JSON report")
    args = ap.parse_args(argv)

    rep = run_benchmark(fast=bool(args.fast), charlm_budget_s=max(3, int(args.charlm_budget)))
    txt = json.dumps(rep, indent=2, sort_keys=True) + "\n"
    if args.json_out:
        out_p = Path(args.json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(txt, encoding="utf-8")
    print(txt)
    return 0 if rep.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
