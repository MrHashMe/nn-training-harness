#!/usr/bin/env python3
"""Tier 13 verification tests: v5.0.0 MetaScratchpad, AdaEvolveController & ProposalScreener.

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

Stdlib only (Python 3.8+). Run directly: python tests/test_tier13_v5_adaevolve_rpm.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402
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


def main() -> int:
    s = kitlib.Suite("tier13_v5_adaevolve_rpm")
    test_meta_scratchpad(s)
    test_adaevolve_controller(s)
    test_proposal_screener(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
