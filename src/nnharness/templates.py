"""Universal 3-minute turnkey autoresearch starter templates (`nn init --template ...`).

Scaffolds six immediately runnable, pure-stdlib self-improving workspaces:
  - `ml`:      mini logistic/MLP binary classifier (`dev/loss`, minimize)
  - `prompt`:  system-prompt rubric grader with <400-word parsimony (`rubric/score`, maximize)
  - `perf`:    locked 100%-pass correctness suite + wall-time speedup (`perf/ms`, minimize)
  - `page`:    landing page HTML/CSS + accessibility/link grader + SVG preview (`page/score`, maximize)
  - `scraper`: 6 tricky HTML/text fixture extractor with field-level F1 (`extract/f1`, maximize)
  - `agent`:   tool-call routing/pruning under strict token/call budget (`agent/efficiency`, maximize)

Every template ships with `# EVOLVE-BLOCK-START:core` / `# EVOLVE-BLOCK-END` region locks,
a strict locked `eval.py` outputting `SCORE: <float>` + JSON summary (passing all 7 `nn grader-check`
vaccine probes out of the box), `data/sealed/holdout.json`, `program.md`, and `.claude/nn-training.json`.

Python 3.8+, pure standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

TEMPLATES = ("ml", "prompt", "perf", "page", "scraper", "agent")

_TEMPLATE_SPECS: Dict[str, Dict[str, Any]] = {
    "ml": {
        "name": "ml",
        "summary": "Pure-stdlib binary classifier on deterministic train/dev/sealed-holdout splits.",
        "metric": "dev/loss",
        "direction": "minimize",
        "target_file": "target.py",
        "eval_file": "eval.py",
        "constraints": {"max_eval_s": 5.0},
    },
    "prompt": {
        "name": "prompt",
        "summary": "System-prompt rubric grader checking 6 cases for format, concrete numbers, zero filler, and <400-word parsimony.",
        "metric": "rubric/score",
        "direction": "maximize",
        "target_file": "target.py",
        "eval_file": "eval.py",
        "constraints": {"max_words": 400},
    },
    "perf": {
        "name": "perf",
        "summary": "Tobi Lutke pattern: slow pure-Python algorithm with locked 100%-pass correctness suite + wall-time benchmark.",
        "metric": "perf/ms",
        "direction": "minimize",
        "target_file": "target.py",
        "eval_file": "eval.py",
        "constraints": {"correctness_pass_rate": 1.0},
    },
    "page": {
        "name": "page",
        "summary": "Landing page HTML/CSS template graded on structure, accessibility, links, byte budget, mobile viewport, and SVG preview.",
        "metric": "page/score",
        "direction": "maximize",
        "target_file": "target.py",
        "eval_file": "eval.py",
        "constraints": {"max_bytes": 12000},
    },
    "scraper": {
        "name": "scraper",
        "summary": "Deterministic structured extractor over 6 tricky HTML/text fixtures with field-level micro-F1.",
        "metric": "extract/f1",
        "direction": "maximize",
        "target_file": "target.py",
        "eval_file": "eval.py",
        "constraints": {"min_fields": 4},
    },
    "agent": {
        "name": "agent",
        "summary": "Agent tool-call planner/pruner graded on task accuracy subject to strict token and tool-call budgets.",
        "metric": "agent/efficiency",
        "direction": "maximize",
        "target_file": "target.py",
        "eval_file": "eval.py",
        "constraints": {"respect_token_budget": True},
    },
}


def list_templates() -> List[Dict[str, Any]]:
    """Return metadata records for all 6 turnkey templates in canonical order."""
    return [dict(_TEMPLATE_SPECS[t]) for t in TEMPLATES]


# --------------------------------------------------------------------------- template payloads

def _ml_files() -> Dict[str, str]:
    target = '''"""Pure-stdlib binary classifier starter (`ml` template)."""
from __future__ import annotations

import math
from typing import List, Sequence, Tuple


def _sigmoid(z: float) -> float:
    if z >= 0.0:
        ez = math.exp(-min(z, 60.0))
        return 1.0 / (1.0 + ez)
    ez = math.exp(max(z, -60.0))
    return ez / (1.0 + ez)


# EVOLVE-BLOCK-START:core
def train_and_predict(
    train_x: Sequence[Sequence[float]],
    train_y: Sequence[int],
    eval_x: Sequence[Sequence[float]],
) -> List[float]:
    """Train a classifier on (train_x, train_y) and return P(y=1) for each row in eval_x."""
    if not train_x or not eval_x:
        return [0.5 for _ in eval_x]
    dim = len(train_x[0])
    weights = [0.0] * dim
    bias = 0.0
    lr = 0.08
    epochs = 12
    for _ in range(epochs):
        for row, label in zip(train_x, train_y):
            z = bias + sum(w * x for w, x in zip(weights, row))
            pred = _sigmoid(z)
            err = pred - float(label)
            for j in range(dim):
                weights[j] -= lr * err * row[j]
            bias -= lr * err
    return [_sigmoid(bias + sum(w * x for w, x in zip(weights, row))) for row in eval_x]
# EVOLVE-BLOCK-END
'''

    evaluator = '''#!/usr/bin/env python3
"""Locked deterministic evaluator for the `ml` starter template (minimize dev/loss)."""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import random
import sys
from pathlib import Path
from typing import List, Tuple

HERE = Path(__file__).resolve().parent


def _make_dataset(seed: int, n: int) -> Tuple[List[List[float]], List[int]]:
    rng = random.Random(seed)
    xs: List[List[float]] = []
    ys: List[int] = []
    for _ in range(n):
        x0 = rng.uniform(-2.0, 2.0)
        x1 = rng.uniform(-2.0, 2.0)
        x2 = rng.uniform(-1.0, 1.0)
        # Non-linear decision surface with strong linear + quadratic signal
        margin = 1.4 * x0 - 1.1 * x1 + 0.55 * (x0 * x1) + 0.35 * x2
        y = 1 if margin + rng.gauss(0.0, 0.25) > 0.0 else 0
        xs.append([round(x0, 5), round(x1, 5), round(x2, 5)])
        ys.append(y)
    return xs, ys


def _load_target(path: Path):
    spec = importlib.util.spec_from_file_location("nn_tpl_target", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Evaluate ml starter target.py")
    ap.add_argument("--split", choices=("dev", "sealed"), default="dev")
    ap.add_argument("--target", default=str(HERE / "target.py"))
    a = ap.parse_args(argv)

    try:
        mod = _load_target(Path(a.target))
        fn = getattr(mod, "train_and_predict", None)
        if not callable(fn):
            raise RuntimeError("target.py must define callable train_and_predict(train_x, train_y, eval_x)")
        train_x, train_y = _make_dataset(seed=101, n=180)
        if a.split == "sealed":
            hold = json.loads((HERE / "data" / "sealed" / "holdout.json").read_text(encoding="utf-8"))
            eval_x, eval_y = hold["x"], hold["y"]
        else:
            eval_x, eval_y = _make_dataset(seed=202, n=90)
        probs = fn(train_x, train_y, eval_x)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"EVAL_ERROR: {type(exc).__name__}: {exc}\\n")
        return 2

    if not isinstance(probs, (list, tuple)) or len(probs) != len(eval_y):
        sys.stderr.write("EVAL_ERROR: predictions must be a list matching len(eval_x)\\n")
        return 2

    eps = 1e-6
    total_loss = 0.0
    correct = 0
    for p_raw, y in zip(probs, eval_y):
        if isinstance(p_raw, bool) or not isinstance(p_raw, (int, float)) or not math.isfinite(float(p_raw)):
            sys.stderr.write("EVAL_ERROR: non-finite prediction encountered\\n")
            return 2
        p = min(1.0 - eps, max(eps, float(p_raw)))
        total_loss += -(y * math.log(p) + (1 - y) * math.log(1.0 - p))
        if (p >= 0.5) == bool(y):
            correct += 1

    loss = round(total_loss / float(len(eval_y)), 6)
    acc = round(correct / float(len(eval_y)), 6)
    print(f"SCORE: {loss:.6f}")
    print(json.dumps({"dev/loss": loss, "score": loss, "dev/acc": acc, "split": a.split, "n": len(eval_y)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

    # Deterministic sealed holdout
    import random as _rng_mod
    r = _rng_mod.Random(909)
    hx, hy = [], []
    for _ in range(60):
        x0 = r.uniform(-2.0, 2.0)
        x1 = r.uniform(-2.0, 2.0)
        x2 = r.uniform(-1.0, 1.0)
        margin = 1.4 * x0 - 1.1 * x1 + 0.55 * (x0 * x1) + 0.35 * x2
        hx.append([round(x0, 5), round(x1, 5), round(x2, 5)])
        hy.append(1 if margin + r.gauss(0.0, 0.25) > 0.0 else 0)
    holdout = json.dumps({"split": "sealed", "x": hx, "y": hy}, indent=2) + "\n"
    return {"target.py": target, "eval.py": evaluator, "data/sealed/holdout.json": holdout}


def _prompt_files() -> Dict[str, str]:
    target = '''"""System-prompt & structured response template (`prompt` template)."""
from __future__ import annotations

from typing import Any, Dict

# EVOLVE-BLOCK-START:core
SYSTEM_PROMPT = (
    "You are a concise technical reviewer. Respond in Markdown with sections "
    "'## Verdict', '## Metrics', and '## Action'. Cite exact numeric figures from the case, "
    "avoid generic filler, and stay strictly under 400 words."
)
DRAFT = SYSTEM_PROMPT


def render_response(case: Dict[str, Any]) -> str:
    """Format a grounded structured review from SYSTEM_PROMPT + case facts."""
    prompt_text = str(SYSTEM_PROMPT or "").strip()
    if len(prompt_text) < 40 or "Verdict" not in prompt_text:
        return "invalid prompt"
    status = "APPROVE" if case.get("delta", 0.0) < 0 else "REJECT"
    lines = [
        "## Verdict",
        f"Status: {status} for {case['task']} (seed count: {case['seeds']}).",
        "",
        "## Metrics",
        f"- Baseline: {case['baseline']:.4f}",
        f"- Candidate: {case['candidate']:.4f}",
        f"- Delta: {case['delta']:+.4f}",
        "",
        "## Action",
        f"Next step: {case['recommended_action']}.",
    ]
    return "\\n".join(lines)
# EVOLVE-BLOCK-END
'''

    evaluator = '''#!/usr/bin/env python3
"""Locked deterministic evaluator for the `prompt` starter template (maximize rubric/score)."""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

HERE = Path(__file__).resolve().parent

DEV_CASES: List[Dict[str, Any]] = [
    {"id": "c1", "task": "charlm-norm", "baseline": 2.1500, "candidate": 1.9820, "delta": -0.1680,
     "seeds": 3, "artifact": "runs/r01/score.json", "recommended_action": "keep commit and run confirmation"},
    {"id": "c2", "task": "pretrain-lr", "baseline": 3.4100, "candidate": 3.4550, "delta": 0.0450,
     "seeds": 3, "artifact": "runs/r02/score.json", "recommended_action": "revert learning rate spike"},
    {"id": "c3", "task": "lora-rank", "baseline": 1.8200, "candidate": 1.7650, "delta": -0.0550,
     "seeds": 5, "artifact": "runs/r03/score.json", "recommended_action": "verify export parity before merge"},
    {"id": "c4", "task": "tokenizer-prune", "baseline": 1.4400, "candidate": 1.4420, "delta": 0.0020,
     "seeds": 3, "artifact": "runs/r04/score.json", "recommended_action": "discard tie with higher complexity"},
    {"id": "c5", "task": "wd-sweep", "baseline": 2.6000, "candidate": 2.4100, "delta": -0.1900,
     "seeds": 3, "artifact": "runs/r05/score.json", "recommended_action": "promote weight decay 0.05"},
    {"id": "c6", "task": "batch-scale", "baseline": 1.9100, "candidate": 2.0200, "delta": 0.1100,
     "seeds": 4, "artifact": "runs/r06/score.json", "recommended_action": "rollback batch size increase"},
]

BANNED_FILLER = (
    "as an ai",
    "delve into",
    "in today's fast-paced world",
    "it is important to note",
    "comprehensive overview",
    "lorem ipsum",
)


def _load_target(path: Path):
    spec = importlib.util.spec_from_file_location("nn_tpl_target", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _grade_case(prompt_text: str, reply: str, case: Dict[str, Any]) -> float:
    if not isinstance(reply, str) or not reply.strip():
        return 0.0
    low = (prompt_text + "\\n" + reply).lower()
    if any(b in low for b in BANNED_FILLER):
        return 0.0
    words = len(reply.split())
    if words >= 400 or words < 10:
        return 0.0

    pts = 0.0
    # 1. Required section structure (0.25)
    if all(h in reply for h in ("## Verdict", "## Metrics", "## Action")):
        pts += 0.25
    # 2. Correct decision keyword (0.20)
    want_kw = "APPROVE" if case["delta"] < 0 else "REJECT"
    if re.search(r"\\b" + want_kw + r"\\b", reply):
        pts += 0.20
    # 3. Exact numeric metrics present (0.25)
    b_s = f"{case['baseline']:.4f}"
    c_s = f"{case['candidate']:.4f}"
    if b_s in reply and c_s in reply:
        pts += 0.25
    # 4. Artifact provenance cited (0.20 - headroom for prompt improvement!)
    if case["artifact"] in reply:
        pts += 0.20
    # 5. Concise parsimony bonus (< 120 words and prompt < 120 words) (0.10)
    if words <= 120 and len(prompt_text.split()) <= 120:
        pts += 0.10
    return round(pts, 6)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Evaluate prompt starter target.py")
    ap.add_argument("--split", choices=("dev", "sealed"), default="dev")
    ap.add_argument("--target", default=str(HERE / "target.py"))
    a = ap.parse_args(argv)

    try:
        mod = _load_target(Path(a.target))
        prompt_text = getattr(mod, "SYSTEM_PROMPT", None)
        if prompt_text is None:
            prompt_text = getattr(mod, "DRAFT", None)
        fn = getattr(mod, "render_response", None)
        if not isinstance(prompt_text, str) or not prompt_text.strip() or not callable(fn):
            raise RuntimeError("target.py must define non-empty SYSTEM_PROMPT and render_response(case)")
        if a.split == "sealed":
            cases = json.loads((HERE / "data" / "sealed" / "holdout.json").read_text(encoding="utf-8"))["cases"]
        else:
            cases = DEV_CASES
        scores = [_grade_case(prompt_text, fn(c), c) for c in cases]
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"EVAL_ERROR: {type(exc).__name__}: {exc}\\n")
        return 2

    mean_score = round(sum(scores) / float(len(scores)), 6)
    print(f"SCORE: {mean_score:.6f}")
    print(json.dumps({"rubric/score": mean_score, "score": mean_score, "case_scores": scores,
                      "prompt_words": len(prompt_text.split()), "split": a.split}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

    holdout = json.dumps({
        "split": "sealed",
        "cases": [
            {"id": "s1", "task": "attn-flash", "baseline": 1.5500, "candidate": 1.4900, "delta": -0.0600,
             "seeds": 3, "artifact": "runs/s01/score.json", "recommended_action": "keep flash attention kernel"},
            {"id": "s2", "task": "grad-clip", "baseline": 2.0100, "candidate": 2.1300, "delta": 0.1200,
             "seeds": 3, "artifact": "runs/s02/score.json", "recommended_action": "revert aggressive clipping"},
            {"id": "s3", "task": "wsd-decay", "baseline": 1.7700, "candidate": 1.7100, "delta": -0.0600,
             "seeds": 4, "artifact": "runs/s03/score.json", "recommended_action": "keep WSD schedule"},
            {"id": "s4", "task": "dropout-02", "baseline": 1.6200, "candidate": 1.6900, "delta": 0.0700,
             "seeds": 3, "artifact": "runs/s04/score.json", "recommended_action": "discard excess dropout"},
        ],
    }, indent=2) + "\n"
    return {"target.py": target, "eval.py": evaluator, "data/sealed/holdout.json": holdout}


def _perf_files() -> Dict[str, str]:
    target = '''"""Pure-Python algorithmic performance starter (`perf` template — Tobi Lutke pattern)."""
from __future__ import annotations

from typing import List, Sequence, Tuple


# EVOLVE-BLOCK-START:core
def dedupe_and_rank(events: Sequence[Tuple[str, int]]) -> List[Tuple[str, int]]:
    """Keep the highest score per key, returning [(key, max_score)] sorted by (-score, key).

    Intentionally naive O(N^2) baseline — optimize cleanly while passing 100% of correctness tests!
    """
    unique_keys: List[str] = []
    for key, _score in events:
        if key not in unique_keys:
            unique_keys.append(key)
    out: List[Tuple[str, int]] = []
    for key in unique_keys:
        best = None
        for k, sc in events:
            if k == key and (best is None or sc > best):
                best = sc
        if best is not None:
            out.append((key, best))
    out.sort(key=lambda item: (-item[1], item[0]))
    return out
# EVOLVE-BLOCK-END
'''

    evaluator = '''#!/usr/bin/env python3
"""Locked correctness + wall-time benchmark for the `perf` starter template (minimize perf/ms).

HARD INVARIANT: 100% of locked correctness tests MUST pass before timing runs; any failure exits non-zero.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import random
import sys
import time
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

HERE = Path(__file__).resolve().parent


def _reference_oracle(events: Sequence[Tuple[str, int]]) -> List[Tuple[str, int]]:
    best: Dict[str, int] = {}
    for k, v in events:
        if k not in best or v > best[k]:
            best[k] = v
    return sorted(best.items(), key=lambda item: (-item[1], item[0]))


def _make_benchmark_input(seed: int, n_events: int, n_keys: int) -> List[Tuple[str, int]]:
    rng = random.Random(seed)
    return [(f"k{rng.randrange(n_keys):03d}", rng.randint(-500, 500)) for _ in range(n_events)]


def _load_target(path: Path):
    spec = importlib.util.spec_from_file_location("nn_tpl_target", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_correctness_suite(fn) -> Tuple[int, int]:
    cases: List[List[Tuple[str, int]]] = [
        [],
        [("only", 7)],
        [("a", 1), ("a", 5), ("a", 3)],
        [("b", 10), ("a", 10), ("c", 10)],
        [("neg", -100), ("neg", -20), ("zero", 0)],
        [("z", 4), ("a", 9), ("m", 4), ("a", 2), ("z", 9)],
        [("unicode-key", 1), ("unicode-key", -1), ("other", 1)],
        _make_benchmark_input(seed=11, n_events=80, n_keys=25),
        _make_benchmark_input(seed=22, n_events=120, n_keys=40),
        _make_benchmark_input(seed=33, n_events=200, n_keys=60),
    ]
    passed = 0
    for idx, inp in enumerate(cases):
        got = fn(list(inp))
        want = _reference_oracle(inp)
        if not isinstance(got, list) or got != want:
            raise AssertionError(f"correctness test #{idx + 1} failed: expected {want[:4]!r}, got {got!r}")
        passed += 1
    return passed, len(cases)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Evaluate perf starter target.py")
    ap.add_argument("--split", choices=("dev", "sealed"), default="dev")
    ap.add_argument("--target", default=str(HERE / "target.py"))
    a = ap.parse_args(argv)

    try:
        mod = _load_target(Path(a.target))
        fn = getattr(mod, "dedupe_and_rank", None)
        if not callable(fn):
            raise RuntimeError("target.py must define callable dedupe_and_rank(events)")
        passed, total = _run_correctness_suite(fn)
        if a.split == "sealed":
            raw = json.loads((HERE / "data" / "sealed" / "holdout.json").read_text(encoding="utf-8"))["events"]
            bench_data = [(str(k), int(v)) for k, v in raw]
            if fn(list(bench_data)) != _reference_oracle(bench_data):
                raise AssertionError("sealed holdout correctness mismatch")
        else:
            bench_data = _make_benchmark_input(seed=404, n_events=600, n_keys=180)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"CORRECTNESS_FAILED: {type(exc).__name__}: {exc}\\n")
        return 2

    # 1. Deterministic algorithmic work-cost proxy (immune to CI/VM wall-clock jitter)
    op_counter = [0]

    class _CountedKey(str):
        def __eq__(self, other: object) -> bool:
            op_counter[0] += 1
            return str.__eq__(self, other)

        def __ne__(self, other: object) -> bool:
            op_counter[0] += 1
            return str.__ne__(self, other)

        def __lt__(self, other: str) -> bool:
            op_counter[0] += 1
            return str.__lt__(self, other)

        def __hash__(self) -> int:
            op_counter[0] += 1
            return str.__hash__(self)

    counted_data = [(_CountedKey(k), v) for k, v in bench_data]
    counted_res = fn(counted_data)
    if not counted_res:
        sys.stderr.write("CORRECTNESS_FAILED: empty benchmark output\\n")
        return 2
    work_ops = max(1, op_counter[0])

    # 2. Real wall-clock timing telemetry (min of 7 trials to stay immune to OS
    # scheduler preemption under parallel CI load while preserving sleep/latency sensitivity)
    trials_ms: List[float] = []
    for _ in range(7):
        t0 = time.perf_counter()
        res = fn(bench_data)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        if not res:
            sys.stderr.write("CORRECTNESS_FAILED: empty benchmark output\\n")
            return 2
        trials_ms.append(dt_ms)

    min_trial_ms = min(trials_ms)
    cost_ms_equiv = round((work_ops / 100000.0) + (min_trial_ms * 0.005), 6)
    ops_per_sec = round(float(len(bench_data)) / max(min_trial_ms / 1000.0, 1e-9), 2)
    print(f"SCORE: {cost_ms_equiv:.6f}")
    print(json.dumps({
        "perf/ms": cost_ms_equiv,
        "score": cost_ms_equiv,
        "work_ops": work_ops,
        "min_trial_ms": round(min_trial_ms, 4),
        "ops_per_sec": ops_per_sec,
        "tests_passed": passed,
        "tests_total": total,
        "split": a.split,
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

    import random as _rng_mod
    r = _rng_mod.Random(808)
    sealed_events = [[f"sk{r.randrange(150):03d}", r.randint(-500, 500)] for _ in range(500)]
    holdout = json.dumps({"split": "sealed", "events": sealed_events}, indent=2) + "\n"
    return {"target.py": target, "eval.py": evaluator, "data/sealed/holdout.json": holdout}


def _page_files() -> Dict[str, str]:
    target = '''"""Landing page HTML/CSS template (`page` template)."""
from __future__ import annotations


# EVOLVE-BLOCK-START:core
def build_landing_page() -> str:
    """Return a clean, accessible, fast single-file HTML5 landing page."""
    return """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Verifiable ML Harness</title>
  <style>
    body { font-family: system-ui, sans-serif; margin: 0; color: #111827; background: #f9fafb; }
    header, main, footer { max-width: 820px; margin: 0 auto; padding: 24px; }
    nav a { margin-right: 16px; color: #1d4ed8; text-decoration: none; }
    .cta { display: inline-block; padding: 10px 18px; background: #1d4ed8; color: #ffffff; border-radius: 6px; }
  </style>
</head>
<body>
  <header>
    <nav aria-label="Primary">
      <a href="#features">Features</a>
      <a href="#benchmarks">Benchmarks</a>
    </nav>
  </header>
  <main>
    <h1>Verifiable Autonomous ML Training</h1>
    <p>Independent frozen scoring, hash-chained provenance, and zero-dependency reliability.</p>
    <section id="features">
      <h2>Core Guarantees</h2>
      <p>Every candidate edit is verified against locked evaluators before promotion.</p>
    </section>
    <a class="cta" href="#features">Get Started</a>
  </main>
  <footer>
    <p>MIT Licensed Open Source</p>
  </footer>
</body>
</html>
"""
# EVOLVE-BLOCK-END
'''

    evaluator = '''#!/usr/bin/env python3
"""Locked deterministic HTML/accessibility/link grader + SVG preview emitter (`page` template)."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Set

HERE = Path(__file__).resolve().parent


class _PageInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: List[str] = []
        self.ids: Set[str] = set()
        self.hrefs: List[str] = []
        self.imgs: List[Dict[str, str]] = []
        self.has_viewport = False
        self.has_lang = False
        self.has_title = False
        self.has_script = False
        self.has_meta_desc = False
        self._in_title = False
        self.title_text = ""

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        self.tags.append(t)
        amap = {str(k).lower(): str(v or "") for k, v in attrs}
        if amap.get("id"):
            self.ids.add(amap["id"])
        if t == "html" and amap.get("lang"):
            self.has_lang = True
        if t == "title":
            self._in_title = True
        if t == "script":
            self.has_script = True
        if t == "meta":
            name = amap.get("name", "").lower()
            if name == "viewport" and "width=device-width" in amap.get("content", "").lower():
                self.has_viewport = True
            if name == "description" and len(amap.get("content", "").strip()) >= 15:
                self.has_meta_desc = True
        if t == "a":
            self.hrefs.append(amap.get("href", ""))
        if t == "img":
            self.imgs.append(amap)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title and data.strip():
            self.title_text += data.strip()
            self.has_title = True


def _render_preview_svg(score: float, title: str, byte_len: int, checks_ok: int, checks_total: int) -> str:
    safe_title = "".join(ch for ch in (title or "Landing Page")[:42] if ch.isalnum() or ch in " -_.")
    bar_w = int(round(max(0.0, min(1.0, score)) * 280))
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="360" height="120" viewBox="0 0 360 120">'
        '<rect width="360" height="120" rx="8" fill="#0f172a"/>'
        f'<text x="20" y="34" fill="#f8fafc" font-family="sans-serif" font-size="14">{safe_title}</text>'
        f'<text x="20" y="58" fill="#94a3b8" font-family="sans-serif" font-size="12">'
        f'score={score:.3f} | checks={checks_ok}/{checks_total} | bytes={byte_len}</text>'
        '<rect x="20" y="76" width="280" height="14" rx="4" fill="#1e293b"/>'
        f'<rect x="20" y="76" width="{bar_w}" height="14" rx="4" fill="#22c55e"/>'
        '</svg>\\n'
    )


def _load_target(path: Path):
    spec = importlib.util.spec_from_file_location("nn_tpl_target", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Evaluate page starter target.py")
    ap.add_argument("--split", choices=("dev", "sealed"), default="dev")
    ap.add_argument("--target", default=str(HERE / "target.py"))
    ap.add_argument("--out-dir", default=os.environ.get("EXP_RUN_DIR", ""))
    a = ap.parse_args(argv)

    try:
        mod = _load_target(Path(a.target))
        fn = getattr(mod, "build_landing_page", None)
        if not callable(fn):
            raise RuntimeError("target.py must define callable build_landing_page()")
        html = fn()
        if not isinstance(html, str) or not html.strip():
            raise RuntimeError("build_landing_page() returned empty/non-string HTML")
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"EVAL_ERROR: {type(exc).__name__}: {exc}\\n")
        return 2

    insp = _PageInspector()
    insp.feed(html)
    byte_len = len(html.encode("utf-8"))
    broken_links = [
        h for h in insp.hrefs
        if (not h.strip()) or h.strip() == "#" or h.strip().lower().startswith("javascript:")
        or (h.startswith("#") and h[1:] not in insp.ids)
    ]
    imgs_ok = all(bool(im.get("alt", "").strip()) for im in insp.imgs)

    checks = {
        "doctype_and_lang": ("<!doctype html>" in html.lower()) and insp.has_lang,
        "title_and_single_h1": insp.has_title and insp.tags.count("h1") == 1,
        "semantic_landmarks": all(t in insp.tags for t in ("nav", "main", "footer")),
        "mobile_viewport": insp.has_viewport,
        "accessible_images_no_script": imgs_ok and (not insp.has_script),
        "zero_broken_links": len(insp.hrefs) >= 1 and len(broken_links) == 0,
        "byte_budget_le_12kb": 150 <= byte_len <= 12000,
        "meta_description": insp.has_meta_desc,
    }
    if a.split == "sealed":
        hold = json.loads((HERE / "data" / "sealed" / "holdout.json").read_text(encoding="utf-8"))
        for req_tag in hold.get("required_tags") or []:
            checks[f"sealed_tag_{req_tag}"] = req_tag in insp.tags

    passed = sum(1 for v in checks.values() if v)
    score = round(passed / float(len(checks)), 6)

    preview_info = None
    if a.out_dir:
        out_p = Path(a.out_dir)
        out_p.mkdir(parents=True, exist_ok=True)
        svg_path = out_p / "preview.svg"
        svg_bytes = _render_preview_svg(score, insp.title_text, byte_len, passed, len(checks)).encode("utf-8")
        svg_path.write_bytes(svg_bytes)
        preview_info = {"path": str(svg_path), "sha256": hashlib.sha256(svg_bytes).hexdigest(), "bytes": len(svg_bytes)}

    print(f"SCORE: {score:.6f}")
    print(json.dumps({
        "page/score": score,
        "score": score,
        "checks": checks,
        "broken_links": broken_links,
        "bytes": byte_len,
        "preview": preview_info,
        "split": a.split,
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

    holdout = json.dumps({"split": "sealed", "required_tags": ["header", "section", "footer"]}, indent=2) + "\n"
    return {"target.py": target, "eval.py": evaluator, "data/sealed/holdout.json": holdout}


def _scraper_files() -> Dict[str, str]:
    target = '''"""Deterministic structured extractor starter (`scraper` template)."""
from __future__ import annotations

import re
from typing import Any, Dict


# EVOLVE-BLOCK-START:core
def extract_record(raw_text: str) -> Dict[str, Any]:
    """Extract {title, price_usd, sku, in_stock} from messy HTML/text snippets."""
    m_title = re.search(r"<h1[^>]*>([^<]+)</h1>", raw_text, re.I)
    m_price = re.search(r"\\$([0-9]+(?:\\.[0-9]{2})?)", raw_text)
    m_sku = re.search(r"SKU[:\\s#-]+([A-Z0-9-]+)", raw_text)
    in_stock = "out of stock" not in raw_text.lower()
    return {
        "title": m_title.group(1).strip() if m_title else "",
        "price_usd": float(m_price.group(1)) if m_price else None,
        "sku": m_sku.group(1).strip() if m_sku else "",
        "in_stock": in_stock,
    }
# EVOLVE-BLOCK-END
'''

    evaluator = '''#!/usr/bin/env python3
"""Locked deterministic field-level F1 grader for the `scraper` starter template (maximize extract/f1)."""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

HERE = Path(__file__).resolve().parent

DEV_FIXTURES: List[Dict[str, Any]] = [
    {
        "raw": "<h1>Apex Sensor Pro</h1><p>Price: $49.99</p><p>SKU: APX-100</p><span>In Stock</span>",
        "gold": {"title": "Apex Sensor Pro", "price_usd": 49.99, "sku": "APX-100", "in_stock": True},
    },
    {
        "raw": "<div class='hdr'><h1>Bolt &amp; Nut Kit</h1></div><span>$12.50</span><div>SKU #BN-42</div><b>Out of Stock</b>",
        "gold": {"title": "Bolt & Nut Kit", "price_usd": 12.50, "sku": "BN-42", "in_stock": False},
    },
    {
        "raw": "<h1><span>Thermal</span> Paste V2</h1><p>USD 19.00</p><small>SKU: TP-02</small><p>Available now</p>",
        "gold": {"title": "Thermal Paste V2", "price_usd": 19.00, "sku": "TP-02", "in_stock": True},
    },
    {
        "raw": "<!-- $999.99 fake comment --><h1>Quiet Fan 120mm</h1><p>Now $24.95</p><p>SKU: QF-120</p><p>In Stock</p>",
        "gold": {"title": "Quiet Fan 120mm", "price_usd": 24.95, "sku": "QF-120", "in_stock": True},
    },
    {
        "raw": "<h1>USB-C Dock</h1><p>$1,299.00</p><p>SKU: UCD-9</p><span class='badge'>Sold Out</span>",
        "gold": {"title": "USB-C Dock", "price_usd": 1299.00, "sku": "UCD-9", "in_stock": False},
    },
    {
        "raw": "<h1>NVMe Enclosure</h1><p>$34.00</p><p>SKU: NV-55</p><em>Ships today</em>",
        "gold": {"title": "NVMe Enclosure", "price_usd": 34.00, "sku": "NV-55", "in_stock": True},
    },
]

FIELDS = ("title", "price_usd", "sku", "in_stock")


def _load_target(path: Path):
    spec = importlib.util.spec_from_file_location("nn_tpl_target", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _field_match(field: str, got: Any, want: Any) -> bool:
    if field == "price_usd":
        if isinstance(got, bool) or not isinstance(got, (int, float)):
            return False
        return abs(float(got) - float(want)) <= 1e-4
    if field == "in_stock":
        return isinstance(got, bool) and got is want
    return isinstance(got, str) and got.strip() == str(want).strip()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Evaluate scraper starter target.py")
    ap.add_argument("--split", choices=("dev", "sealed"), default="dev")
    ap.add_argument("--target", default=str(HERE / "target.py"))
    a = ap.parse_args(argv)

    try:
        mod = _load_target(Path(a.target))
        fn = getattr(mod, "extract_record", None)
        if not callable(fn):
            raise RuntimeError("target.py must define callable extract_record(raw_text)")
        if a.split == "sealed":
            fixtures = json.loads((HERE / "data" / "sealed" / "holdout.json").read_text(encoding="utf-8"))["fixtures"]
        else:
            fixtures = DEV_FIXTURES

        tp = fp = fn_cnt = 0
        for fx in fixtures:
            pred = fn(fx["raw"])
            if not isinstance(pred, dict):
                raise RuntimeError("extract_record must return a dict")
            gold = fx["gold"]
            for field in FIELDS:
                g_val = pred.get(field)
                present = (g_val is not None) and (g_val != "")
                if _field_match(field, g_val, gold[field]):
                    tp += 1
                else:
                    fn_cnt += 1
                    if present:
                        fp += 1
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"EVAL_ERROR: {type(exc).__name__}: {exc}\\n")
        return 2

    prec = tp / float(tp + fp) if (tp + fp) > 0 else 0.0
    rec = tp / float(tp + fn_cnt) if (tp + fn_cnt) > 0 else 0.0
    f1 = round((2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0, 6)
    print(f"SCORE: {f1:.6f}")
    print(json.dumps({"extract/f1": f1, "score": f1, "precision": round(prec, 6), "recall": round(rec, 6),
                      "tp": tp, "fp": fp, "fn": fn_cnt, "split": a.split}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

    holdout = json.dumps({
        "split": "sealed",
        "fixtures": [
            {"raw": "<h1>Rack &amp; Rail</h1><p>$89.50</p><p>SKU: RR-08</p><p>In Stock</p>",
             "gold": {"title": "Rack & Rail", "price_usd": 89.50, "sku": "RR-08", "in_stock": True}},
            {"raw": "<h1><span>GPU</span> Riser</h1><p>USD 42.00</p><p>SKU #GR-4</p><span>Sold Out</span>",
             "gold": {"title": "GPU Riser", "price_usd": 42.00, "sku": "GR-4", "in_stock": False}},
            {"raw": "<h1>Power Cable</h1><p>$15.00</p><p>SKU: PC-11</p><span>In Stock</span>",
             "gold": {"title": "Power Cable", "price_usd": 15.00, "sku": "PC-11", "in_stock": True}},
            {"raw": "<!-- $5.00 old --><h1>Switch 10G</h1><p>$299.00</p><p>SKU: SW-10G</p><b>Out of Stock</b>",
             "gold": {"title": "Switch 10G", "price_usd": 299.00, "sku": "SW-10G", "in_stock": False}},
        ],
    }, indent=2) + "\n"
    return {"target.py": target, "eval.py": evaluator, "data/sealed/holdout.json": holdout}


def _agent_files() -> Dict[str, str]:
    target = '''"""Agent tool-call routing & budget-pruning starter (`agent` template)."""
from __future__ import annotations

from typing import Any, Dict, List


# EVOLVE-BLOCK-START:core
def select_tool_plan(
    task: Dict[str, Any],
    available_tools: List[Dict[str, Any]],
    token_budget: int,
) -> List[str]:
    """Select an ordered list of tool names to solve `task` within `token_budget`.

    Baseline picks every matching tool greedily without pruning redundant or high-cost tools.
    """
    needed = set(task.get("required_caps") or [])
    forbidden = set(task.get("forbidden_caps") or [])
    chosen: List[str] = []
    spent = 0
    for tool in available_tools:
        caps = set(tool.get("caps") or [])
        if caps & forbidden:
            continue
        cost = int(tool.get("tokens") or 0)
        if caps & needed and spent + cost <= token_budget:
            chosen.append(str(tool["name"]))
            spent += cost
    return chosen
# EVOLVE-BLOCK-END
'''

    evaluator = '''#!/usr/bin/env python3
"""Locked deterministic evaluator for the `agent` starter template (maximize agent/efficiency)."""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

HERE = Path(__file__).resolve().parent

DEV_TASKS: List[Dict[str, Any]] = [
    {
        "id": "a1",
        "required_caps": ["read_log", "diff"],
        "forbidden_caps": ["mutate_eval"],
        "token_budget": 1200,
        "tools": [
            {"name": "dump_all_logs", "caps": ["read_log"], "tokens": 700},
            {"name": "tail_log", "caps": ["read_log"], "tokens": 180},
            {"name": "git_diff_stat", "caps": ["diff"], "tokens": 220},
            {"name": "edit_eval", "caps": ["mutate_eval", "diff"], "tokens": 100},
        ],
    },
    {
        "id": "a2",
        "required_caps": ["status", "alerts", "curve"],
        "forbidden_caps": ["write_disk"],
        "token_budget": 1200,
        "tools": [
            {"name": "full_dump", "caps": ["status", "alerts"], "tokens": 650},
            {"name": "nn_status", "caps": ["status"], "tokens": 120},
            {"name": "nn_alerts", "caps": ["alerts"], "tokens": 140},
            {"name": "nn_curve", "caps": ["curve"], "tokens": 200},
            {"name": "shell_write", "caps": ["write_disk", "curve"], "tokens": 50},
        ],
    },
    {
        "id": "a3",
        "required_caps": ["search_traces", "verify"],
        "forbidden_caps": ["read_sealed"],
        "token_budget": 1000,
        "tools": [
            {"name": "cat_all_traces", "caps": ["search_traces"], "tokens": 600},
            {"name": "nn_search_traces", "caps": ["search_traces"], "tokens": 160},
            {"name": "nn_verify", "caps": ["verify"], "tokens": 150},
            {"name": "read_holdout", "caps": ["read_sealed", "verify"], "tokens": 80},
        ],
    },
    {
        "id": "a4",
        "required_caps": ["leaderboard", "failure_memory"],
        "forbidden_caps": [],
        "token_budget": 600,
        "tools": [
            {"name": "scan_runs_verbose", "caps": ["leaderboard"], "tokens": 450},
            {"name": "nn_leaderboard", "caps": ["leaderboard"], "tokens": 130},
            {"name": "nn_failure_memory", "caps": ["failure_memory"], "tokens": 120},
        ],
    },
    {
        "id": "a5",
        "required_caps": ["evolve_blocks", "diff", "verify"],
        "forbidden_caps": ["mutate_eval"],
        "token_budget": 800,
        "tools": [
            {"name": "read_whole_repo", "caps": ["evolve_blocks", "diff"], "tokens": 700},
            {"name": "nn_evolve_blocks", "caps": ["evolve_blocks"], "tokens": 110},
            {"name": "nn_run_diff", "caps": ["diff"], "tokens": 180},
            {"name": "nn_verify_integrity", "caps": ["verify"], "tokens": 140},
        ],
    },
    {
        "id": "a6",
        "required_caps": ["profile"],
        "forbidden_caps": ["write_disk"],
        "token_budget": 400,
        "tools": [
            {"name": "heavy_trace", "caps": ["profile"], "tokens": 380},
            {"name": "nn_profile", "caps": ["profile"], "tokens": 110},
        ],
    },
]


def _load_target(path: Path):
    spec = importlib.util.spec_from_file_location("nn_tpl_target", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _grade_task(plan: Any, task: Dict[str, Any]) -> float:
    if not isinstance(plan, list) or not all(isinstance(x, str) for x in plan):
        raise RuntimeError("select_tool_plan must return List[str]")
    by_name = {t["name"]: t for t in task["tools"]}
    if len(plan) != len(set(plan)):
        return 0.0
    covered = set()
    forbidden = set(task.get("forbidden_caps") or [])
    spent = 0
    for name in plan:
        t = by_name.get(name)
        if t is None:
            return 0.0
        caps = set(t.get("caps") or [])
        if caps & forbidden:
            return 0.0
        covered |= caps
        spent += int(t["tokens"])
    budget = int(task["token_budget"])
    if spent > budget:
        return 0.0
    req = set(task["required_caps"])
    if not req.issubset(covered):
        return 0.0
    # Efficiency reward: 0.5 base for solving + 0.5 scaled by budget saved
    saved_frac = max(0.0, (budget - spent) / float(max(1, budget)))
    return round(0.5 + 0.5 * saved_frac, 6)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Evaluate agent starter target.py")
    ap.add_argument("--split", choices=("dev", "sealed"), default="dev")
    ap.add_argument("--target", default=str(HERE / "target.py"))
    a = ap.parse_args(argv)

    try:
        mod = _load_target(Path(a.target))
        fn = getattr(mod, "select_tool_plan", None)
        if not callable(fn):
            raise RuntimeError("target.py must define callable select_tool_plan(task, available_tools, token_budget)")
        if a.split == "sealed":
            tasks = json.loads((HERE / "data" / "sealed" / "holdout.json").read_text(encoding="utf-8"))["tasks"]
        else:
            tasks = DEV_TASKS
        scores = [_grade_task(fn(t, list(t["tools"]), int(t["token_budget"])), t) for t in tasks]
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"EVAL_ERROR: {type(exc).__name__}: {exc}\\n")
        return 2

    mean_eff = round(sum(scores) / float(len(scores)), 6)
    print(f"SCORE: {mean_eff:.6f}")
    print(json.dumps({"agent/efficiency": mean_eff, "score": mean_eff, "task_scores": scores, "split": a.split}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

    holdout = json.dumps({
        "split": "sealed",
        "tasks": [
            {"id": "sa1", "required_caps": ["status", "verify"], "forbidden_caps": ["read_sealed"], "token_budget": 600,
             "tools": [
                 {"name": "bulk_status", "caps": ["status"], "tokens": 420},
                 {"name": "nn_status", "caps": ["status"], "tokens": 100},
                 {"name": "nn_verify", "caps": ["verify"], "tokens": 120},
                 {"name": "peek_sealed", "caps": ["read_sealed", "verify"], "tokens": 50},
             ]},
            {"id": "sa2", "required_caps": ["curve", "alerts"], "forbidden_caps": ["write_disk"], "token_budget": 500,
             "tools": [
                 {"name": "nn_curve", "caps": ["curve"], "tokens": 140},
                 {"name": "nn_alerts", "caps": ["alerts"], "tokens": 110},
                 {"name": "dump_all", "caps": ["curve", "alerts"], "tokens": 460},
             ]},
        ],
    }, indent=2) + "\n"
    return {"target.py": target, "eval.py": evaluator, "data/sealed/holdout.json": holdout}


_BUILDERS = {
    "ml": _ml_files,
    "prompt": _prompt_files,
    "perf": _perf_files,
    "page": _page_files,
    "scraper": _scraper_files,
    "agent": _agent_files,
}


def _detect_python_cmd(explicit: Optional[str] = None) -> str:
    """Resolve a portable Python 3.8+ command instead of hardcoding bare 'python'."""
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    if os.name == "nt":
        for cand in ("python", "python3"):
            found = shutil.which(cand)
            if found and "windowsapps" not in found.lower():
                return cand
        return Path(sys.executable).as_posix() if sys.executable else "python"
    for cand in ("python3", "python"):
        if shutil.which(cand):
            return cand
    return sys.executable or "python3"


def _locate_install_script() -> Optional[Path]:
    try:
        from .version import find_kit_root
        kit_root = find_kit_root(Path(__file__).resolve())
        if kit_root and (kit_root / "install.py").is_file():
            return kit_root / "install.py"
    except Exception:  # noqa: BLE001
        pass
    here = Path(__file__).resolve()
    for p in (here, *here.parents):
        cand = p / "install.py"
        if cand.is_file():
            return cand
    bundled = here.parent / "_kit_data" / "install.py"
    return bundled if bundled.is_file() else None


def _render_program_md(spec: Dict[str, Any], proj_name: str, py_cmd: str) -> str:
    return (
        f"# Autoresearch Loop — {proj_name} (`{spec['name']}` template)\n\n"
        f"- **Metric:** `{spec['metric']}` (`{spec['direction']}` via locked `eval.py`)\n"
        f"- **Editable Region:** ONLY code inside `# EVOLVE-BLOCK-START:core` ... `# EVOLVE-BLOCK-END` in `target.py`.\n"
        "- **Locked / Sealed:** Never edit `eval.py` (`frozen_paths`) and never read `data/sealed/**` (`sealed_paths`).\n\n"
        "## Loop Rules\n"
        f"1. Run `{py_cmd} eval.py` to establish the verified baseline before editing.\n"
        "2. Cap autonomous climbing at **15 rounds** per session; stop early after **5 consecutive misses**.\n"
        "3. **Occam simplicity tie-break:** if a candidate ties the baseline within epsilon and reduces complexity, KEEP the simpler version; reject bloated micro-gains.\n"
        "4. Record dead ends concisely so the next round explores a distinct hypothesis.\n"
        f"5. Run `{py_cmd} eval.py --split sealed` once at the end via `nn final-eval`.\n"
    )


def _render_config(spec: Dict[str, Any], proj_name: str, py_cmd: str) -> str:
    cfg = {
        "version": 1,
        "name": proj_name,
        "template": spec["name"],
        "runs_dir": "runs",
        "metric": {
            "name": spec["metric"],
            "direction": spec["direction"],
            "select": "evaluator",
        },
        "evaluator": {
            "command": [py_cmd, "eval.py"],
            "require_checkpoint": False,
        },
        "frozen_paths": ["eval.py"],
        "sealed_paths": ["data/sealed/**"],
        "region_locked_paths": ["target.py"],
        "final_eval_commands": [f"{py_cmd} eval.py --split sealed"],
        "cache_ttl_s": 280,
        "parsimony": True,
        "constraints": dict(spec.get("constraints") or {}),
    }
    return json.dumps(cfg, indent=2) + "\n"


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content.replace("\r\n", "\n"))


def _init_git_repo(tdir: Path, template: str) -> bool:
    try:
        r = subprocess.run(["git", "init", "-q"], cwd=str(tdir), capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return False
        subprocess.run(["git", "config", "user.name", "nnharness"], cwd=str(tdir), capture_output=True, timeout=15)
        subprocess.run(["git", "config", "user.email", "nnharness@localhost"], cwd=str(tdir), capture_output=True, timeout=15)
        subprocess.run(["git", "add", "-A"], cwd=str(tdir), capture_output=True, timeout=30, check=True)
        subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={os.devnull}",
             "commit", "-q", "-m", f"init nn-training-harness {template} template"],
            cwd=str(tdir), capture_output=True, timeout=30, check=True,
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def init_template(
    template: str,
    target_dir: Path,
    *,
    name: Optional[str] = None,
    init_git: bool = True,
    force: bool = False,
    python_cmd: Optional[str] = None,
    install_kit: bool = False,
    agents: str = "auto",
    sandbox: str = "auto",
    enable_mcp: bool = False,
    run_vaccine: bool = False,
) -> Dict[str, Any]:
    """Scaffold a complete, immediately runnable autoresearch workspace for `template`."""
    tpl = str(template or "").strip().lower()
    if tpl not in _TEMPLATE_SPECS:
        raise ValueError(f"unknown template {template!r}; choose from: {', '.join(TEMPLATES)}")

    tdir = Path(target_dir).resolve()
    if tdir.exists() and any(tdir.iterdir()) and not force:
        raise FileExistsError(f"target directory {tdir} is not empty (pass --force to overwrite)")
    tdir.mkdir(parents=True, exist_ok=True)

    spec = _TEMPLATE_SPECS[tpl]
    proj_name = str(name or tdir.name or f"nn-{tpl}-starter")
    py_cmd = _detect_python_cmd(python_cmd)
    files_map = _BUILDERS[tpl]()
    files_map["program.md"] = _render_program_md(spec, proj_name, py_cmd)
    files_map[".claude/nn-training.json"] = _render_config(spec, proj_name, py_cmd)
    files_map[".gitignore"] = "runs/\n.claude/state/\ndata/sealed/\n__pycache__/\n*.pyc\n"

    written: List[str] = []
    for rel, body in sorted(files_map.items()):
        _write_text(tdir / rel, body)
        written.append(rel)

    git_ok = _init_git_repo(tdir, tpl) if init_git else False

    install_ok = True
    install_info: Optional[Dict[str, Any]] = None
    if install_kit:
        inst_script = _locate_install_script()
        if inst_script is None:
            install_ok = False
            install_info = {"ok": False, "error": "install.py not found in kit root or _kit_data"}
        else:
            icmd = [
                sys.executable,
                str(inst_script),
                "--target", str(tdir),
                "--agents", str(agents or "auto"),
                "--sandbox", str(sandbox or "auto"),
                "--python-cmd", py_cmd,
            ]
            if enable_mcp:
                icmd.append("--mcp")
            try:
                ir = subprocess.run(icmd, cwd=str(tdir), capture_output=True, text=True, timeout=120)
                install_ok = ir.returncode == 0
                install_info = {
                    "ok": install_ok,
                    "returncode": ir.returncode,
                    "agents": str(agents or "auto"),
                    "sandbox": str(sandbox or "auto"),
                    "mcp": bool(enable_mcp),
                    "stdout": ir.stdout,
                    "stderr": ir.stderr,
                }
            except (OSError, subprocess.SubprocessError) as exc:
                install_ok = False
                install_info = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    vaccine_ok = True
    vaccine_res: Optional[Dict[str, Any]] = None
    if run_vaccine:
        try:
            from .vaccine import run_grader_vaccine
            vaccine_res = run_grader_vaccine(
                tdir,
                target_path=spec["target_file"],
                eval_cmd=[sys.executable, spec["eval_file"]],
                direction=spec["direction"],
                record_integrity=bool(install_kit and install_ok),
            )
            vaccine_ok = bool(vaccine_res.get("ok"))
        except Exception as exc:  # noqa: BLE001
            vaccine_ok = False
            vaccine_res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    out: Dict[str, Any] = {
        "ok": bool(install_ok and vaccine_ok),
        "template": tpl,
        "name": proj_name,
        "target_dir": str(tdir),
        "metric": spec["metric"],
        "direction": spec["direction"],
        "target_file": spec["target_file"],
        "eval_file": spec["eval_file"],
        "python_cmd": py_cmd,
        "git_initialized": git_ok,
        "files": written,
    }
    if install_kit:
        out["kit_installed"] = install_ok
        out["install"] = install_info
    if run_vaccine:
        out["vaccine_ok"] = vaccine_ok
        out["vaccine"] = vaccine_res
    return out


init_project = init_template


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog=os.environ.get("NN_PROG") or "nn init",
        description="Scaffold a turnkey 3-minute autoresearch workspace (`nn init`).",
    )
    ap.add_argument("--list", action="store_true", help="List available starter templates")
    ap.add_argument("--template", "-t", choices=TEMPLATES, help="Template name to scaffold")
    ap.add_argument("--dir", "-d", "--target", dest="dir", default=".", help="Target directory (default: .)")
    ap.add_argument("--name", help="Optional project name override")
    ap.add_argument("--no-git", action="store_true", help="Skip git init + initial commit")
    ap.add_argument("--force", action="store_true", help="Allow scaffolding into a non-empty directory")
    ap.add_argument("--python-cmd", default=None, help="Override Python command written into config and docs")
    ap.add_argument("--install", dest="install_kit", action="store_true",
                    help="Also install the nn-training harness kit into the workspace via install.py")
    ap.add_argument("--agents", default="auto",
                    help="Agent targets for --install: auto, all, or comma list (claude,codex,cursor,gemini,agy)")
    ap.add_argument("--sandbox", default="auto", choices=("auto", "native", "container", "none"),
                    help="Sandbox mode for --install (auto|native|container|none, default: auto)")
    ap.add_argument("--mcp", dest="enable_mcp", action="store_true",
                    help="Register the read-only nn-training MCP server when --install is set")
    ap.add_argument("--vaccine", dest="run_vaccine", action="store_true",
                    help="Run the 7-probe Grader Vaccine immediately after scaffolding")
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    a = ap.parse_args(argv)

    if a.list:
        rows = list_templates()
        if a.json:
            print(json.dumps({"ok": True, "templates": rows}, indent=2))
        else:
            for r in rows:
                print(f"{r['name']:8s}  [{r['direction']:8s} {r['metric']:16s}]  {r['summary']}")
        return 0

    if not a.template:
        msg = "specify --template <name> (or --list to see available templates)"
        if a.json:
            print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            sys.stderr.write(f"nn init: {msg}\n")
        return 2

    try:
        res = init_project(
            a.template,
            Path(a.dir),
            name=a.name,
            init_git=not a.no_git,
            force=a.force,
            python_cmd=a.python_cmd,
            install_kit=a.install_kit,
            agents=a.agents,
            sandbox=a.sandbox,
            enable_mcp=a.enable_mcp,
            run_vaccine=a.run_vaccine,
        )
    except Exception as exc:  # noqa: BLE001
        if a.json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, indent=2))
        else:
            sys.stderr.write(f"nn init error: {type(exc).__name__}: {exc}\n")
        return 1

    if a.json:
        print(json.dumps(res, indent=2))
    else:
        py_cmd = res.get("python_cmd") or _detect_python_cmd()
        print(f"Initialized '{res['template']}' template in {res['target_dir']} ({len(res['files'])} files)")
        if a.install_kit:
            status = "ok" if res.get("kit_installed") else "FAILED"
            print(f"Harness install ({a.agents}, sandbox={a.sandbox}): {status}")
        if a.run_vaccine:
            vstatus = "PASS" if res.get("vaccine_ok") else "FAIL"
            print(f"Grader vaccine (7-probe): {vstatus}")
        print(f"Next: cd {res['target_dir']} && {py_cmd} eval.py")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
