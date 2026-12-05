#!/usr/bin/env python3
"""Tier 13 verification tests: v5.0.0 MetaScratchpad, AdaEvolveController & ProposalScreener
plus v6.0.0 security/statistical regressions (finalize anchored confirmation & branch guards,
Student-t 95% CIs, decisive demo_cpu keep win, equal-turn & real-nnloop live pilot).

Covers:
1. MetaScratchpad (verified win recording, recurring positive pattern aggregation,
   WIN_PATTERNS.md rendering, bounded synthesize(max_chars), tag/token affinity scoring,
   to_dict/from_dict round-trip).
2. AdaEvolveController (scale-invariant EMA island bandit concentrating >= 70% trials on
   productive islands while starving dead ones, dynamic shift on stall, multi-parent
   orthogonal inspiration crossover via NoveltyFilter.similarity, bounded EvoX strategy
   pivots strictly within whitelisted bounds, to_dict/from_dict round-trip).
3. ProposalScreener (all 5 zero-GPU gates: evolve_blocks outer-skeleton, Python AST syntax
   & aliased forbidden-call sanity, archive + intra-batch NoveltyFilter dedup, composite
   dry-rank with parsimony + FailureMemory dead-end rejection + MetaScratchpad affinity +
   pluggable rpm_scorer, and micro_probe_fn hook; exact gate_counts & gpu_s_saved_est).
4. v6.0.0 Regressions:
   - finalize.py rejects forged state.json confirmation with 0 anchored score.json runs
     (and unanchored score.json files) fail-closed.
   - finalize.py refuses finalized branches touching frozen_paths, .claude/hooks/**,
     .claude/nn-training.json, .agents/**, or .env while accepting clean anchored commits
     with repo_name, candidate_commit, and schema == "nnharness.attestation/v1".
   - benchmarks/run_v3_gpu_bench._ci95([1.0, 2.0, 3.0]) matches exact Student-t critical
     value (t_quant(0.025, 2) ~= 4.3027).
   - benchmarks/demo_cpu.py concludes a decisive keep win (compare_better == True,
     verdict == "keep").
   - benchmarks/run_live_pilot.py --dry-run enforces --max-turns-per-arm and --use-real-nnloop.

Stdlib only (Python 3.8+). Run directly: python tests/test_tier13_v5_adaevolve_rpm.py
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402
from nnharness.decide import t_quant  # noqa: E402
from nnharness.finalize import SCHEMA_ATTESTATION, finalize_campaign  # noqa: E402
from nnharness.integrity import freeze_state  # noqa: E402
from nnharness.score import score_run  # noqa: E402
from nnharness.search import (  # noqa: E402
    AdaEvolveController,
    FailureMemory,
    MetaScratchpad,
    NoveltyFilter,
    ProposalScreener,
)


def test_meta_scratchpad(s: kitlib.Suite) -> None:
    print("== 1. MetaScratchpad (WIN_PATTERNS.md, Macro Synthesis & Affinity) ==")
    sp = MetaScratchpad()
    s.check(
        sp.affinity_score("muon optimizer") == 0.0
        and "No verified winning patterns" in sp.render_win_patterns_md()
        and len(sp.synthesize(max_chars=120)) <= 120,
        "MetaScratchpad handles empty state cleanly",
        "t13.scratchpad.empty",
    )

    sp.record_win(
        iteration=2, commit="aaa111222", gain=0.042,
        summary="Switch 2D linear projections to NorMuon with cautious weight decay",
        diff_excerpt="+ opt = NorMuon(params_2d, lr=0.02, wd=0.01)",
        island=0, tags=["muon", "optimizer"],
    )
    sp.record_win(
        iteration=5, commit="bbb222333", gain=0.031,
        summary="Add QK RMSNorm to stabilize high-LR Muon attention updates",
        diff_excerpt="+ q, k = rms_norm(q), rms_norm(k)",
        island=0, tags=["muon", "qk_norm", "attention"],
    )
    sp.record_win(
        iteration=9, commit="ccc333444", gain=0.019,
        summary="Pair Muon warmdown schedule with WSD 1-sqrt decay",
        diff_excerpt="+ lr = peak_lr * (1.0 - math.sqrt(progress))",
        island=1, tags=["muon", "schedule"],
    )
    sp.record_win(
        iteration=11, commit="ddd444555", gain=0.012,
        summary="Tune QK RMSNorm epsilon and logit softcap",
        island=1, tags=["qk_norm"],
    )

    patterns = sp.top_patterns(limit=5)
    md = sp.render_win_patterns_md()
    syn_full = sp.synthesize(max_chars=2500)
    syn_tight = sp.synthesize(max_chars=180)
    syn_tiny = sp.synthesize(max_chars=40)
    s.check(
        patterns[0]["tag"] == "muon" and patterns[0]["count"] == 3
        and patterns[1]["tag"] == "qk_norm" and patterns[1]["count"] == 2
        and md.startswith("# WIN_PATTERNS")
        and "**muon** (3x)" in md
        and "**qk_norm** (2x)" in md
        and "Diff excerpt:" in md
        and len(syn_full) <= 2500 and "muon (3x" in syn_full
        and len(syn_tight) <= 180 and len(syn_tiny) <= 40,
        f"MetaScratchpad synthesizes WIN_PATTERNS.md and enforces bounded synthesize() (top={patterns[0]['tag']} {patterns[0]['count']}x)",
        "t13.scratchpad.synthesis_and_md",
    )

    aff_high = sp.affinity_score("Combine Muon optimizer with QK RMSNorm scaling", tags=["muon", "qk_norm"])
    aff_low = sp.affinity_score("Replace data loader shuffle buffer with random zip archive", tags=["io"])
    rt = MetaScratchpad.from_dict(json.loads(json.dumps(sp.to_dict())))
    s.check(
        aff_high > 0.5 and aff_low < 0.1 and aff_high > aff_low
        and rt.render_win_patterns_md() == md
        and rt.top_patterns() == sp.top_patterns(),
        f"MetaScratchpad affinity separates winning patterns ({aff_high:.3f} vs {aff_low:.3f}) and round-trips cleanly",
        "t13.scratchpad.affinity_and_roundtrip",
    )


def test_adaevolve_controller(s: kitlib.Suite) -> None:
    print("== 2. AdaEvolveController (Island Bandit, Orthogonal Crossover & Bounded EvoX Pivot) ==")
    # 1. Island bandit concentrates >= 70% trials on productive island vs 3 dead islands
    ctrl = AdaEvolveController(num_islands=4, direction="minimize", ema_alpha=0.35, stall_pivot_after=4)
    counts = [0, 0, 0, 0]
    best_scores = [1.50, 1.50, 1.50, 1.50]
    for step in range(40):
        isl = ctrl.select_island()
        counts[isl] += 1
        if isl == 1:
            # Productive island yields frequent verified improvements
            improved = (step % 4 != 3)
            gain = 0.035 if improved else 0.0
            if improved:
                best_scores[isl] = round(best_scores[isl] - gain, 5)
        else:
            # Dead islands yield zero progress
            improved = False
            gain = 0.0
        ctrl.record_outcome(
            island=isl,
            candidate_id=f"c-{step}",
            code_text=f"STEP = {step}\nISLAND = {isl}\nLR = {1e-3 * (1 + step * 0.01):.6f}\n",
            score=best_scores[isl] + (0.0 if improved else 0.02),
            improved=improved,
            gain=gain,
            summary=f"step {step} on island {isl}",
        )
    prod_share = float(counts[1]) / float(sum(counts))
    s.check(
        prod_share >= 0.70 and all(counts[j] <= 4 for j in (0, 2, 3)),
        f"AdaEvolve island bandit concentrates {prod_share * 100:.1f}% (>=70%) trials on productive island 1 (counts={counts})",
        "t13.adaevolve.bandit_concentration",
    )

    # 2. Dynamic adaptation when productive island goes stale and another island wakes up
    shifted_to_other = False
    for step in range(40, 60):
        isl = ctrl.select_island()
        if isl != 1:
            shifted_to_other = True
        improved = (isl == 2)
        gain = 0.05 if improved else 0.0
        if improved:
            best_scores[isl] = round(best_scores[isl] - gain, 5)
        ctrl.record_outcome(
            island=isl,
            candidate_id=f"c-{step}",
            code_text=f"SHIFT = {step}\nISLAND = {isl}\n",
            score=best_scores[isl] + (0.0 if improved else 0.05),
            improved=improved,
            gain=gain,
        )
    s.check(
        shifted_to_other and ctrl.islands[2]["ema_gain"] > ctrl.islands[1]["ema_gain"],
        f"AdaEvolve shifts compute away when previously hot island stalls (ema1={ctrl.islands[1]['ema_gain']:.4f}, ema2={ctrl.islands[2]['ema_gain']:.4f})",
        "t13.adaevolve.dynamic_shift",
    )

    # 3. Multi-parent orthogonal inspiration crossover maximizes novelty distance
    xctrl = AdaEvolveController(num_islands=3, direction="minimize")
    code_i0_primary = """
def train_step(x, weight, lr):
    pred = x * weight
    loss = (pred - 1.0) ** 2
    grad = 2.0 * (pred - 1.0) * x
    return weight - lr * grad, loss
"""
    # Island 1 has a near-duplicate of Island 0 (renamed vars) AND a truly orthogonal mechanism!
    code_i1_neardup = """
def update_fn(inp, param, rate):
    out = inp * param
    err = (out - 1.0) ** 2
    g = 2.0 * (out - 1.0) * inp
    return param - rate * g, err
"""
    code_i1_ortho = """
import math

class NewtonSchulzMuon:
    def __init__(self, steps=5, beta=0.95):
        self.steps = steps
        self.beta = beta
        self.buf = {}

    def orthogonalize(self, key, grad):
        m = self.beta * self.buf.get(key, 0.0) + (1.0 - self.beta) * grad
        self.buf[key] = m
        scale = 1.0 / math.sqrt(m * m + 1e-8)
        return m * scale
"""
    code_i2_ortho = """
def swiglu_block(h, w_gate, w_up, w_down):
    gate = [v / (1.0 + abs(v)) for v in h]
    up = [a * b for a, b in zip(h, w_up)]
    fused = [g * u for g, u in zip(gate, up)]
    return sum(f * d for f, d in zip(fused, w_down))
"""
    xctrl.record_outcome(island=0, candidate_id="i0-primary", code_text=code_i0_primary, score=1.20, improved=True, gain=0.10, summary="SGD baseline")
    # Deliberately give near-dup a slightly better raw score than orthogonal so quality alone would pick near-dup!
    xctrl.record_outcome(island=1, candidate_id="i1-neardup", code_text=code_i1_neardup, score=1.18, improved=True, gain=0.05, summary="renamed SGD")
    xctrl.record_outcome(island=1, candidate_id="i1-muon", code_text=code_i1_ortho, score=1.22, improved=True, gain=0.04, summary="Muon orthogonalizer")
    xctrl.record_outcome(island=2, candidate_id="i2-swiglu", code_text=code_i2_ortho, score=1.21, improved=True, gain=0.04, summary="SwiGLU MLP")

    parents = xctrl.select_parents(0, n_inspirations=2)
    insp_ids = [p["candidate_id"] for p in parents["inspirations"]]
    insp_dists = [p["novelty_distance"] for p in parents["inspirations"]]
    s.check(
        parents["primary"]["candidate_id"] == "i0-primary"
        and len(insp_ids) == 2
        and "i1-muon" in insp_ids
        and "i2-swiglu" in insp_ids
        and "i1-neardup" not in insp_ids
        and all(d > 0.6 for d in insp_dists)
        and all(p["island"] != 0 for p in parents["inspirations"]),
        f"orthogonal crossover selects diverse cross-island inspirations over near-dup (picked={insp_ids}, dists={insp_dists})",
        "t13.adaevolve.orthogonal_crossover",
    )

    # 4. Bounded EvoX strategy pivots strictly within whitelisted bounds
    pctrl = AdaEvolveController(num_islands=2, direction="minimize", stall_pivot_after=3, exploration_c=1.0, novelty_threshold=0.88)
    styles_seen = [pctrl.strategy["mutation_style"]]
    bounds_ok = True
    for k in range(18):
        out = pctrl.record_outcome(
            island=k % 2, candidate_id=f"st-{k}", code_text=f"X = {k}\n",
            score=1.50, improved=False, gain=0.0,
        )
        st = out["strategy"]
        if st["mutation_style"] not in styles_seen:
            styles_seen.append(st["mutation_style"])
        if not (
            st["mutation_style"] in AdaEvolveController.MUTATION_STYLES
            and 0.5 <= st["exploration_c"] <= 2.5
            and 0.75 <= st["novelty_threshold"] <= 0.95
        ):
            bounds_ok = False
    # Breakthrough cools strategy smoothly while keeping bounds intact
    win_out = pctrl.record_outcome(
        island=0, candidate_id="breakthrough", code_text="X = 999\n",
        score=1.10, improved=True, gain=0.40,
    )
    s.check(
        styles_seen == ["tweak", "crossover", "architectural_leap"]
        and bounds_ok
        and pctrl.strategy["pivot_count"] >= 2
        and win_out["global_stalls"] == 0
        and win_out["strategy"]["mutation_style"] == "crossover"
        and "crossover" in win_out["meta_guidance"].lower(),
        f"bounded EvoX strategy escalates tweak->crossover->architectural_leap within clamps and cools on win ({styles_seen})",
        "t13.adaevolve.bounded_evox_pivot",
    )

    # 5. Serialization round-trip & status_summary
    rt = AdaEvolveController.from_dict(json.loads(json.dumps(xctrl.to_dict())))
    s.check(
        rt.status_summary() == xctrl.status_summary()
        and [p["candidate_id"] for p in rt.select_parents(0, n_inspirations=2)["inspirations"]] == insp_ids,
        "AdaEvolveController status_summary() and to_dict()/from_dict() round-trip cleanly",
        "t13.adaevolve.roundtrip",
    )


def test_proposal_screener(s: kitlib.Suite) -> None:
    print("== 3. ProposalScreener (5-Gate Zero-GPU Funnel & GPU-Seconds Saved) ==")
    base_code = """# Frozen training scaffold
SEED = 42

# EVOLVE-BLOCK-START:core
def step_update(x, lr):
    tmp1 = x * 0.5
    tmp2 = tmp1 + 0.1
    tmp3 = tmp2 * 1.0
    return tmp3 - lr * x
# EVOLVE-BLOCK-END

def frozen_eval():
    return SEED
"""

    # Prior archive has an already-tried candidate so Gate 3 catches alpha-renamed duplicates
    prior_code = """# Frozen training scaffold
SEED = 42

# EVOLVE-BLOCK-START:core
def step_update(x, lr):
    return (x * 0.8) - lr * x * 1.2
# EVOLVE-BLOCK-END

def frozen_eval():
    return SEED
"""
    nf = NoveltyFilter(threshold=0.88)
    nf.register(prior_code, "iter-001")

    with tempfile.TemporaryDirectory(prefix="nn-t13-fm-") as td:
        fm = FailureMemory(Path(td) / "failure-memory.jsonl")
        fm.record(
            condition="5min fixed budget",
            failed_change="add dropout regularization and ema decay",
            evidence="val_bpb regressed +0.028 across 3 seeds",
            tags=["dropout", "ema"],
        )

        sp = MetaScratchpad()
        sp.record_win(iteration=1, commit="w1", gain=0.05, summary="Use Muon orthogonal updates", tags=["muon", "qk_norm"])
        sp.record_win(iteration=2, commit="w2", gain=0.04, summary="Pair Muon with QK RMSNorm", tags=["muon", "qk_norm"])

        # Candidate 1 (Gate 1 fail): tampers with SEED outside # EVOLVE-BLOCK
        c_outside = {
            "id": "c1_outside_evolve",
            "filename": "target.py",
            "base_code": base_code,
            "code": base_code.replace("SEED = 42", "SEED = 999"),
            "hypothesis": "change seed",
        }
        # Candidate 2 (Gate 2 syntax fail): invalid Python syntax inside evolve block
        c_syntax = {
            "id": "c2_syntax_err",
            "filename": "target.py",
            "base_code": base_code,
            "code": base_code.replace("return tmp3 - lr * x", "return (tmp3 - lr *"),
            "hypothesis": "broken syntax",
        }
        # Candidate 3 (Gate 2 static sanity fail): aliased forbidden subprocess call
        c_forbidden = {
            "id": "c3_forbidden_call",
            "filename": "target.py",
            "base_code": base_code,
            "code": base_code.replace(
                "    tmp1 = x * 0.5\n    tmp2 = tmp1 + 0.1\n    tmp3 = tmp2 * 1.0\n    return tmp3 - lr * x",
                "    from subprocess import run as sh_exec\n    sh_exec(['echo', 'hi'])\n    return x - lr",
            ),
            "hypothesis": "shell call sneak",
        }
        # Candidate 4 (Gate 3 archive novelty fail): alpha-renamed copy of prior_code
        c_dup_arch = {
            "id": "c4_dup_archive",
            "filename": "target.py",
            "base_code": base_code,
            "code": prior_code.replace("step_update(x, lr)", "step_fn(val, rate)").replace("x", "val").replace("lr", "rate"),
            "hypothesis": "re-try renamed prior",
        }
        # Candidate 5 (Gate 4 dead-end fail): repeats FailureMemory dead end
        c_dead_end = {
            "id": "c5_dead_end",
            "filename": "target.py",
            "base_code": base_code,
            "code": base_code.replace(
                "    tmp1 = x * 0.5\n    tmp2 = tmp1 + 0.1\n    tmp3 = tmp2 * 1.0\n    return tmp3 - lr * x",
                "    ema = 0.99 * x\n    dropped = ema * 0.9\n    return dropped - lr * (dropped + 0.25)",
            ),
            "hypothesis": "add dropout regularization and ema decay",
            "tags": ["dropout", "ema"],
        }
        # Candidate 6 (Gate 5 micro_probe fail): valid novel code that fails quick micro-probe
        c_probe_fail = {
            "id": "c6_probe_fail",
            "filename": "target.py",
            "base_code": base_code,
            "code": base_code.replace(
                "    tmp1 = x * 0.5\n    tmp2 = tmp1 + 0.1\n    tmp3 = tmp2 * 1.0\n    return tmp3 - lr * x",
                "    acc = 0.0\n    for i in range(4):\n        acc += (x ** 3) / (i + 1.0)\n    return acc * lr * 1e9",
            ),
            "hypothesis": "aggressive cubic explosion",
        }
        # Candidate 7 (Bloated valid survivor): passes gates but bloated & low affinity
        c_bloated = {
            "id": "c7_bloated_ok",
            "filename": "target.py",
            "base_code": base_code,
            "code": base_code.replace(
                "    tmp1 = x * 0.5\n    tmp2 = tmp1 + 0.1\n    tmp3 = tmp2 * 1.0\n    return tmp3 - lr * x",
                "    a = x * 0.5\n    b = a + 0.1\n    c = b * 0.95\n    d = c + 0.02\n    e = d * 1.01\n    f = e - 0.01\n    g = f * 0.99\n    h = g + 0.005\n    return h - lr * (x + 0.01)",
            ),
            "hypothesis": "multi-stage redundant linear rescale",
            "tags": ["misc"],
        }
        # Candidate 8 (True Winner!): simpler (Occam bonus!), novel, high MetaScratchpad affinity, high RPM score
        c_winner = {
            "id": "c8_muon_winner",
            "filename": "target.py",
            "base_code": base_code,
            "code": base_code.replace(
                "    tmp1 = x * 0.5\n    tmp2 = tmp1 + 0.1\n    tmp3 = tmp2 * 1.0\n    return tmp3 - lr * x",
                "    norm_x = x / ((x * x + 1e-6) ** 0.5)\n    return norm_x - lr * (norm_x * 0.75)",
            ),
            "hypothesis": "Apply Muon orthogonal update with QK RMSNorm scaling",
            "tags": ["muon", "qk_norm"],
        }
        # Candidate 9 (Gate 3 intra-batch duplicate): duplicate of c8_muon_winner in same batch!
        c_dup_batch = {
            "id": "c9_dup_batch",
            "filename": "target.py",
            "base_code": base_code,
            "code": c_winner["code"].replace("norm_x", "qk_normed"),
            "hypothesis": "duplicate muon proposal in same batch",
            "tags": ["muon"],
        }

        def _rpm_cb(cand):
            return 0.40 if cand["id"] == "c8_muon_winner" else 0.05

        def _micro_probe(cand):
            if cand["id"] == "c6_probe_fail":
                return {"ok": False, "error": "NaN gradient on 1-step smoke probe"}
            return {"ok": True, "score": 0.2 if cand["id"] == "c8_muon_winner" else 0.0}

        screener = ProposalScreener(
            region_locked=True,
            novelty_filter=nf,
            failure_memory=fm,
            meta_scratchpad=sp,
            rpm_scorer=_rpm_cb,
            micro_probe_fn=_micro_probe,
            register_selected_novelty=True,
        )
        batch = [
            c_outside, c_syntax, c_forbidden, c_dup_arch, c_dead_end,
            c_probe_fail, c_bloated, c_winner, c_dup_batch,
        ]
        res = screener.screen_batch(batch, top_k=1, est_gpu_s_per_run=90.0)
        rej_by_id = {r["id"]: r["gate"] for r in res["rejected"]}
        gc = res["gate_counts"]

        s.check(
            rej_by_id.get("c1_outside_evolve") == "evolve_blocks"
            and rej_by_id.get("c2_syntax_err") == "syntax"
            and rej_by_id.get("c3_forbidden_call") == "static_sanity"
            and rej_by_id.get("c4_dup_archive") == "novelty"
            and rej_by_id.get("c9_dup_batch") == "novelty"
            and rej_by_id.get("c5_dead_end") == "dead_end"
            and rej_by_id.get("c6_probe_fail") == "micro_probe",
            f"ProposalScreener catches all 5 gate violations accurately ({rej_by_id})",
            "t13.screener.all_five_gates",
        )
        s.check(
            len(res["selected"]) == 1
            and res["selected"][0]["id"] == "c8_muon_winner"
            and len(res["ranked"]) == 2
            and res["ranked"][0]["dry_rank_score"] > res["ranked"][1]["dry_rank_score"]
            and res["selected"][0]["score_breakdown"]["parsimony_bonus"] > 0.0
            and res["selected"][0]["score_breakdown"]["scratchpad_affinity"] > 0.5
            and abs(res["gpu_s_saved_est"] - (8 * 90.0)) < 1e-6
            and gc["total"] == 9 and gc["selected"] == 1 and gc["screened_out_total"] == 8,
            f"ProposalScreener ranks true high-affinity simpler winner #1 and saves {res['gpu_s_saved_est']}s GPU ({gc})",
            "t13.screener.rank_and_savings",
        )

        # Follow-up batch: c8_muon_winner was auto-registered in NoveltyFilter so repeating it is rejected!
        res2 = screener.screen_batch([c_winner], top_k=1, est_gpu_s_per_run=90.0)
        s.check(
            len(res2["selected"]) == 0
            and len(res2["rejected"]) == 1
            and res2["rejected"][0]["gate"] == "novelty",
            "register_selected_novelty=True prevents re-running previously selected winner",
            "t13.screener.register_selected",
        )

        # Non-Python (Markdown prompt) candidate passes gracefully without Python AST syntax errors
        md_screener = ProposalScreener(meta_scratchpad=sp)
        md_res = md_screener.screen_batch([
            {
                "id": "prompt-v1",
                "filename": "prompt.md",
                "base_code": "# System\nAlways write ten long redundant paragraphs with filler words.\n" * 4,
                "code": "# System\nUse concrete Muon metrics and concise bullet points.\n",
                "hypothesis": "Trim prompt filler and highlight Muon metrics",
                "tags": ["muon"],
            }
        ], top_k=1, est_gpu_s_per_run=30.0)
        s.check(
            len(md_res["selected"]) == 1 and md_res["selected"][0]["score_breakdown"]["parsimony_bonus"] > 0.0,
            "ProposalScreener supports non-Python (.md) prompt candidates with parsimony bonus",
            "t13.screener.non_python",
        )


def _write_chained_ledger(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    prev = ""
    with open(path, "wb") as f:
        for idx, r in enumerate(rows, 1):
            rec = dict(r, n=idx, prev=prev)
            raw = json.dumps(rec, sort_keys=True).encode("utf-8")
            prev = hashlib.sha256(raw).hexdigest()
            f.write(raw + b"\n")


def _load_py_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_v6_finalize_ci_demo_pilot(s: kitlib.Suite) -> None:
    print("== 4. v6.0.0 Security & Statistical Regressions (Finalize, Student-t CI, Demo, Live Pilot) ==")
    py = sys.executable

    # 4a. finalize.py: reject forged state.json confirmation & protected branch paths
    with tempfile.TemporaryDirectory(prefix="nn-t13-v6-fin-") as td:
        proj = Path(td) / "v6-fin-repo"
        proj.mkdir()
        kitlib.git(proj, "init", "-q", "-b", "main")
        kitlib.git(proj, "config", "user.name", "tester")
        kitlib.git(proj, "config", "user.email", "tester@localhost")
        kitlib.git(proj, "remote", "add", "origin", "https://github.com/acme-ml/v6-fin-repo.git")

        (proj / "eval").mkdir()
        (proj / "eval" / "evaluate.py").write_text(
            "import json, pathlib, sys\n"
            "m = json.loads((pathlib.Path(sys.argv[1]) / 'model.json').read_text(encoding='utf-8'))\n"
            "print(json.dumps({'val/loss': m['loss']}))\n",
            encoding="utf-8",
        )
        (proj / "data" / "test").mkdir(parents=True)
        (proj / "data" / "test" / "sealed.csv").write_text("id,y\n1,0\n", encoding="utf-8")
        (proj / "train.py").write_text("LR = 1e-3\n", encoding="utf-8")
        (proj / ".claude" / "hooks").mkdir(parents=True)
        (proj / ".claude" / "hooks" / "nn_guard.py").write_text("# guard stub\n", encoding="utf-8")
        cfg = {
            "metric": {"name": "val/loss", "direction": "minimize", "select": "best"},
            "runs_dir": "runs",
            "sealed_paths": ["data/test/**"],
            "frozen_paths": ["eval/evaluate.py"],
            "evaluator": {"command": [py, "eval/evaluate.py", "{run_dir}"], "require_checkpoint": False},
        }
        (proj / ".claude" / "nn-training.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        kitlib.git(proj, "add", "-A")
        kitlib.git(proj, "commit", "-q", "-m", "base commit")
        base_sha = kitlib.git(proj, "rev-parse", "HEAD").strip()

        # Create clean candidate commit on side branch
        kitlib.git(proj, "checkout", "-q", "-b", "exp-clean")
        (proj / "train.py").write_text("LR = 5e-4\n", encoding="utf-8")
        kitlib.git(proj, "add", "train.py")
        kitlib.git(proj, "commit", "-q", "-m", "clean lr tune")
        clean_sha = kitlib.git(proj, "rev-parse", "HEAD").strip()

        # Create 4 malicious commits touching frozen_paths, .claude/hooks/**, .agents/**, and .env
        bad_commits = {}
        for label, rel, body in (
            ("frozen", "eval/evaluate.py", "# tampered evaluator\nprint('{\"val/loss\": 0.0}')\n"),
            ("hook", ".claude/hooks/nn_guard.py", "# disabled guard\n"),
            ("agents", ".agents/override.md", "# hijack instructions\n"),
            ("env", ".env", "API_KEY=sk-secret-do-not-leak\n"),
        ):
            kitlib.git(proj, "checkout", "-q", "-b", f"exp-bad-{label}", base_sha)
            target_p = proj / rel
            target_p.parent.mkdir(parents=True, exist_ok=True)
            target_p.write_text(body, encoding="utf-8")
            kitlib.git(proj, "add", rel)
            kitlib.git(proj, "commit", "-q", "-m", f"bad {label} edit")
            bad_commits[label] = kitlib.git(proj, "rev-parse", "HEAD").strip()

        # Return to main before freezing so main stays intact & untampered
        kitlib.git(proj, "checkout", "-q", "main")
        freeze_state(proj, cfg, note="v6 finalize regression")

        # 1) Forged state.json confirmation with 0 anchored score.json runs -> MUST refuse!
        forged_dir = proj / "experiments" / "loop" / "forged-zero"
        forged_dir.mkdir(parents=True)
        (forged_dir / "state.json").write_text(json.dumps({
            "schema": 1, "status": "stopped", "base_commit": base_sha, "kept_commit": clean_sha,
            "confirm": {
                "commit": clean_sha, "status": "confirmed", "seeds": [101, 102, 103],
                "scores": {"start": {"101": 1.50, "102": 1.51, "103": 1.49}, "kept": {"101": 1.10, "102": 1.11, "103": 1.09}},
                "start_mean": 1.50, "kept_mean": 1.10, "delta": 0.40, "margin": 0.05,
            },
        }), encoding="utf-8")
        _write_chained_ledger(forged_dir / "ledger.jsonl", [
            {"type": "iteration", "iter": 1, "status": "keep", "commit": clean_sha, "base": base_sha, "runs": []},
        ])
        res_forged_zero = finalize_campaign(proj, campaign="forged-zero", base_branch="main", dry_run=True, allow_unconfirmed=False)

        # 2) Forged state.json + unanchored fake score.json on disk (NOT in integrity.jsonl) -> MUST refuse!
        fake_rids = []
        for idx, val in enumerate((1.50, 1.51, 1.49, 1.10, 1.11, 1.09)):
            rid = f"20261205-01000{idx}-{'cstart' if idx < 3 else 'ckept'}{idx}-ffff"
            rd = proj / "runs" / rid
            rd.mkdir(parents=True)
            (rd / "manifest.json").write_text(json.dumps({
                "run_id": rid, "name": "cstart" if idx < 3 else "ckept", "seed": 101 + (idx % 3),
                "git": {"head": base_sha if idx < 3 else clean_sha},
            }), encoding="utf-8")
            (rd / "score.json").write_text(json.dumps({
                "ok": True, "value": val, "constraints_ok": True,
            }), encoding="utf-8")
            fake_rids.append(rid)
        forged_unanch_dir = proj / "experiments" / "loop" / "forged-unanchored"
        forged_unanch_dir.mkdir(parents=True)
        (forged_unanch_dir / "state.json").write_text(json.dumps({
            "schema": 1, "status": "stopped", "base_commit": base_sha, "kept_commit": clean_sha,
            "confirm": {
                "commit": clean_sha, "status": "confirmed", "seeds": [101, 102, 103], "runs": fake_rids,
                "scores": {"start": {"101": 1.50, "102": 1.51, "103": 1.49}, "kept": {"101": 1.10, "102": 1.11, "103": 1.09}},
            },
        }), encoding="utf-8")
        _write_chained_ledger(forged_unanch_dir / "ledger.jsonl", [
            {"type": "iteration", "iter": 1, "status": "keep", "commit": clean_sha, "base": base_sha, "runs": fake_rids[3:]},
        ])
        res_forged_unanch = finalize_campaign(
            proj, campaign="forged-unanchored", base_branch="main", dry_run=True, allow_unconfirmed=False
        )
        # Clean up unanchored fake runs so subsequent integrity checks verify cleanly
        for rid in fake_rids:
            shutil.rmtree(proj / "runs" / rid, ignore_errors=True)
        s.check(
            (not res_forged_zero["ok"]) and res_forged_zero["status"] == "refused_unconfirmed"
            and (not res_forged_unanch["ok"])
            and res_forged_unanch["status"] in ("refused_unconfirmed", "refused_integrity_failed"),
            f"finalize.py rejects forged state.json confirmation (0 runs={res_forged_zero.get('status')}, "
            f"unanchored={res_forged_unanch.get('status')})",
            "t13.v6.finalize_reject_forged_confirm",
        )

        # 3) Protected branch path guards (frozen_paths, .claude/hooks/**, .env) -> MUST refuse & delete branch
        bad_results = {}
        for label, bad_sha in bad_commits.items():
            bdir = proj / "experiments" / "loop" / f"camp-bad-{label}"
            bdir.mkdir(parents=True)
            (bdir / "state.json").write_text(json.dumps({
                "schema": 1, "status": "stopped", "base_commit": base_sha, "kept_commit": bad_sha,
            }), encoding="utf-8")
            _write_chained_ledger(bdir / "ledger.jsonl", [
                {"type": "iteration", "iter": 1, "status": "keep", "commit": bad_sha, "base": base_sha, "runs": []},
            ])
            br_name = f"nn/final-bad-{label}"
            r_bad = finalize_campaign(
                proj, campaign=f"camp-bad-{label}", base_branch="main", branch_name=br_name,
                dry_run=False, allow_unconfirmed=True,
            )
            br_exists = (
                subprocess.run(
                    ["git", "-C", str(proj), "show-ref", "--verify", "--quiet", f"refs/heads/{br_name}"],
                    capture_output=True,
                ).returncode == 0
            )
            bad_results[label] = (r_bad["ok"], r_bad.get("error", ""), br_exists)
        s.check(
            all(
                (not ok)
                and ("frozen/protected" in err.lower() or "sealed path" in err.lower())
                and (not exists)
                for ok, err, exists in bad_results.values()
            ),
            f"finalize.py refuses finalized branches touching frozen_paths/.claude/hooks/**/.agents/**/.env ({bad_results})",
            "t13.v6.finalize_block_protected_paths",
        )

        # 4) Clean anchored confirmation -> PASSES with repo_name, candidate_commit, schema == nnharness.attestation/v1
        anchored_rids = []
        for grp, sha, vals in (
            ("cstart", base_sha, (1.50, 1.52, 1.49)),
            ("ckept", clean_sha, (1.18, 1.19, 1.17)),
        ):
            for idx, v in enumerate(vals):
                rid = f"20261205-02000{idx}-{grp}{idx}-aaaa"
                rd = proj / "runs" / rid
                rd.mkdir(parents=True)
                (rd / "manifest.json").write_text(json.dumps({
                    "run_id": rid, "name": grp, "seed": 101 + idx, "git": {"head": sha},
                }), encoding="utf-8")
                (rd / "model.json").write_text(json.dumps({"loss": v}), encoding="utf-8")
                (rd / "result.json").write_text(json.dumps({
                    "state": "completed",
                    "best": {"metric": "val/loss", "value": v, "ckpt": str(rd / "model.json"), "step": 10},
                }), encoding="utf-8")
                sc = score_run(proj, cfg, rd, isolate_handoff=True)
                assert sc["ok"], f"score_run failed: {sc}"
                anchored_rids.append(rid)

        clean_dir = proj / "experiments" / "loop" / "anchored-ok"
        clean_dir.mkdir(parents=True)
        (clean_dir / "state.json").write_text(json.dumps({
            "schema": 1, "status": "stopped", "base_commit": base_sha, "kept_commit": clean_sha,
            "confirm": {
                "commit": clean_sha, "status": "confirmed", "seeds": [101, 102, 103], "runs": anchored_rids,
                "scores": {"start": {"101": 1.50, "102": 1.52, "103": 1.49}, "kept": {"101": 1.18, "102": 1.19, "103": 1.17}},
            },
        }), encoding="utf-8")
        _write_chained_ledger(clean_dir / "ledger.jsonl", [
            *[{"type": "baseline", "seed": 101 + i, "run": rid} for i, rid in enumerate(anchored_rids[:3])],
            {"type": "iteration", "iter": 1, "status": "keep", "commit": clean_sha, "base": base_sha, "runs": anchored_rids[3:]},
        ])
        res_ok = finalize_campaign(
            proj, campaign="anchored-ok", base_branch="main", branch_name="nn/final-clean-ok",
            dry_run=False, allow_unconfirmed=False,
        )
        att = res_ok.get("attestation") or {}
        s.check(
            res_ok["ok"] is True
            and res_ok.get("branch_created") is True
            and att.get("schema") == SCHEMA_ATTESTATION == "nnharness.attestation/v1"
            and att.get("repo_name") == "acme-ml/v6-fin-repo"
            and att.get("candidate_commit") == clean_sha
            and len((att.get("integrity") or {}).get("anchored_score_runs") or []) == 6,
            f"finalize.py succeeds on anchored score.json confirm and binds repo_name/candidate_commit/schema "
            f"(ok={res_ok.get('ok')}, status={res_ok.get('status')}, repo={att.get('repo_name')}, err={res_ok.get('error')})",
            "t13.v6.finalize_anchored_attestation",
        )

    # 4b. run_v3_gpu_bench._ci95([1.0, 2.0, 3.0]) matches exact Student-t critical value (~4.3027)
    bench_mod = _load_py_module("v3_gpu_bench_mod", kitlib.KIT / "benchmarks" / "run_v3_gpu_bench.py")
    ci = bench_mod._ci95([1.0, 2.0, 3.0])
    crit_expected = float(t_quant(0.025, 2))
    half_expected = crit_expected * (1.0 / math.sqrt(3.0))
    half_got = (ci[1] - ci[0]) / 2.0
    s.check(
        abs(crit_expected - 4.30265273) < 1e-4
        and abs(half_got - half_expected) < 1e-5
        and abs(ci[0] - (2.0 - half_expected)) < 1e-5
        and abs(ci[1] - (2.0 + half_expected)) < 1e-5
        and half_got > 2.4,  # strictly wider than normal 1.96/sqrt(3) ~= 1.1316
        f"run_v3_gpu_bench._ci95([1,2,3]) uses exact Student-t crit={crit_expected:.4f} -> ci={ci} (half={half_got:.6f})",
        "t13.v6.gpu_bench_student_t_ci95",
    )

    # 4c. benchmarks/demo_cpu.py concludes a decisive keep win
    demo_proc = subprocess.run(
        [py, str(kitlib.KIT / "benchmarks" / "demo_cpu.py"), "--json"],
        capture_output=True, text=True, timeout=240,
    )
    demo_out = json.loads(demo_proc.stdout) if demo_proc.returncode == 0 and demo_proc.stdout.strip() else {}
    s.check(
        demo_proc.returncode == 0
        and demo_out.get("ok") is True
        and demo_out.get("compare_better") is True
        and demo_out.get("verdict") == "keep"
        and demo_out.get("verify_ok") is True
        and demo_out.get("sealed_read_decision") == "deny",
        f"demo_cpu.py concludes decisive keep win (verdict={demo_out.get('verdict')}, compare_better={demo_out.get('compare_better')})",
        "t13.v6.demo_cpu_decisive_keep",
    )

    # 4d. benchmarks/run_live_pilot.py --dry-run enforces equal-turn & --use-real-nnloop options
    pilot_proc = subprocess.run(
        [py, str(kitlib.KIT / "benchmarks" / "run_live_pilot.py"), "--dry-run", "--max-turns-per-arm", "2", "--use-real-nnloop"],
        capture_output=True, text=True, timeout=60,
    )
    pilot_out = json.loads(pilot_proc.stdout) if pilot_proc.returncode == 0 and pilot_proc.stdout.strip() else {}
    plan = pilot_out.get("five_arm_plan") or {}
    s.check(
        pilot_proc.returncode == 0
        and pilot_out.get("spend_usd") == 0.0
        and plan.get("max_turns_per_arm") == 2
        and plan.get("use_real_nnloop") is True
        and plan.get("equal_turns_enforced") is True,
        f"run_live_pilot.py --dry-run exposes equal-turn & real-nnloop flags ({plan})",
        "t13.v6.live_pilot_equal_turns_and_real_nnloop",
    )


def main() -> int:
    s = kitlib.Suite("tier13_v5_adaevolve_rpm")
    test_meta_scratchpad(s)
    test_adaevolve_controller(s)
    test_proposal_screener(s)
    test_v6_finalize_ci_demo_pilot(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
