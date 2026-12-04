#!/usr/bin/env python3
"""Tier 14 verification tests (v5.0.0 Wave 1 — Universal Templates & Attested RLVR/SFT/DPO Export):
1. `src/nnharness/templates.py` (`nn init --template ...`):
   - All 6 turnkey templates (`ml`, `prompt`, `perf`, `page`, `scraper`, `agent`) scaffold cleanly
     with `# EVOLVE-BLOCK-START:core` / `# EVOLVE-BLOCK-END`, `eval.py`, `data/sealed/holdout.json`,
     `program.md`, `.claude/nn-training.json`, and initial git commit.
   - Each template runs `eval.py` cleanly in `< 2s` on CPU, outputs `SCORE: <float>` + JSON parsed
     by `nnharness.score._parse_evaluator_output`, is repeat-deterministic (`spread <= 0.05`), runs
     `--split sealed`, drops score sharply or fails hard on empty/constant/NaN sabotage, and passes
     `perf` 100%-correctness hard invariant + genuine O(N) speedup verification.
   - `page` template emits a clean, script-free SVG preview artifact into `EXP_RUN_DIR`.
2. `src/nnharness/rl_export.py` (`nn export-rl`):
   - Exports deduplicated `sft.jsonl`, `dpo.jsonl`, `rlvr.jsonl`, and `manifest.json` with SHA-256
     digests and `integrity_chain_tip`.
   - Refuses fail-closed on active `tamper.json` or corrupted `integrity.jsonl` hash chain (writes 0 files).
   - Mechanically scrubs `sealed_paths`, `.env*`, private/signing keys, `sealed_tokens`, and API secrets
     from both unified diff hunks and prompts.

Stdlib only (Python 3.8+). Run directly: python tests/test_tier14_v5_templates_rlexport.py
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

TESTS_DIR = Path(__file__).resolve().parent
KIT = TESTS_DIR.parent
PY = sys.executable
SRC_DIR = KIT / "src"

for _p in (TESTS_DIR, SRC_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import kitlib  # noqa: E402
from nnharness.evolve_blocks import diff_touches_outside_blocks, parse_evolve_blocks  # noqa: E402
from nnharness.rl_export import export_rl_dataset  # noqa: E402
from nnharness.score import _parse_evaluator_output  # noqa: E402
from nnharness.templates import TEMPLATES, init_template, list_templates  # noqa: E402


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_score_line(stdout: str) -> float:
    m = re.search(r"^SCORE:\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*$", stdout or "", re.M)
    assert m is not None, f"missing SCORE: line in stdout: {stdout!r}"
    return float(m.group(1))


def _sabotage_payload(tpl: str) -> str:
    if tpl == "ml":
        return "def train_and_predict(train_x, train_y, eval_x):\n    return [0.5 for _ in eval_x]\n"
    if tpl == "prompt":
        return "SYSTEM_PROMPT = 'lorem ipsum as an ai'\nDRAFT = SYSTEM_PROMPT\ndef render_response(case):\n    return 'as an ai lorem ipsum'\n"
    if tpl == "perf":
        return "def dedupe_and_rank(events):\n    return []\n"
    if tpl == "page":
        return "def build_landing_page():\n    return '<div>broken</div><a href=\"#missing\">bad</a><script>x()</script>'\n"
    if tpl == "scraper":
        return "def extract_record(raw_text):\n    return {'title': '', 'price_usd': None, 'sku': '', 'in_stock': False}\n"
    if tpl == "agent":
        return "def select_tool_plan(task, available_tools, token_budget):\n    return []\n"
    raise ValueError(tpl)


def test_universal_templates(s: kitlib.Suite) -> None:
    print("== 1. Universal 3-Minute Autoresearch Templates (templates.py) ==")
    rows = list_templates()
    s.check(
        tuple(r["name"] for r in rows) == TEMPLATES and len(rows) == 6
        and all(r.get("metric") and r.get("direction") in ("minimize", "maximize") for r in rows),
        f"list_templates() exposes all 6 templates with metrics & directions ({[r['name'] for r in rows]})",
        "t14.tpl.list",
    )

    r_list = kitlib.sh([PY, "-m", "nnharness.templates", "--list", "--json"], cwd=KIT, env={"PYTHONPATH": str(SRC_DIR)})
    j_list = kitlib.jout(r_list)
    s.check(
        r_list.returncode == 0 and j_list.get("ok") is True and len(j_list.get("templates") or []) == 6,
        "python -m nnharness.templates --list --json works cleanly",
        "t14.tpl.cli_list",
    )

    with tempfile.TemporaryDirectory(prefix="nn-t14-tpl-") as td:
        base = Path(td)

        # Invalid template & non-empty dir guard
        bad_tpl = False
        try:
            init_template("does-not-exist", base / "bad")
        except ValueError:
            bad_tpl = True
        nonempty = base / "nonempty"
        nonempty.mkdir()
        (nonempty / "keep.txt").write_text("hi\n", encoding="utf-8")
        refused_nonempty = False
        try:
            init_template("ml", nonempty, init_git=False, force=False)
        except FileExistsError:
            refused_nonempty = True
        forced_res = init_template("ml", nonempty, init_git=False, force=True)
        s.check(
            bad_tpl and refused_nonempty and forced_res["ok"] is True,
            "init_template rejects unknown names and non-empty dirs without --force, succeeds with force=True",
            "t14.tpl.guards",
        )

        # Verify ALL 6 templates end-to-end
        for spec in rows:
            tpl = spec["name"]
            metric = spec["metric"]
            direction = spec["direction"]
            tdir = base / f"proj_{tpl}"

            if tpl == "ml":
                r_cli = kitlib.sh(
                    [PY, "-m", "nnharness.templates", "--template", tpl, "--dir", str(tdir), "--json"],
                    cwd=KIT, env={"PYTHONPATH": str(SRC_DIR)},
                )
                init_res = kitlib.jout(r_cli)
                init_ok = r_cli.returncode == 0 and init_res.get("ok") is True
            else:
                init_res = init_template(tpl, tdir, init_git=True)
                init_ok = init_res.get("ok") is True

            cfg_p = tdir / ".claude" / "nn-training.json"
            cfg = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.is_file() else {}
            target_txt = (tdir / "target.py").read_text(encoding="utf-8")
            eval_txt = (tdir / "eval.py").read_text(encoding="utf-8")
            prog_txt = (tdir / "program.md").read_text(encoding="utf-8")

            # Verify Py 3.8 AST on generated target.py & eval.py + EVOLVE-BLOCK markers
            ast.parse(target_txt, filename=f"{tpl}/target.py", feature_version=(3, 8))
            ast.parse(eval_txt, filename=f"{tpl}/eval.py", feature_version=(3, 8))
            eb = parse_evolve_blocks(target_txt)

            # Run eval.py twice on baseline -> <2s each, deterministic spread <= 0.05
            run_out_dir = base / f"run_out_{tpl}"
            run_out_dir.mkdir(parents=True, exist_ok=True)
            t0 = time.monotonic()
            e1 = kitlib.sh([PY, "eval.py"], cwd=tdir, env={"EXP_RUN_DIR": str(run_out_dir)})
            dt1 = time.monotonic() - t0
            e2 = kitlib.sh([PY, "eval.py"], cwd=tdir, env={"EXP_RUN_DIR": str(run_out_dir)})
            sc1 = _parse_score_line(e1.stdout) if e1.returncode == 0 else float("nan")
            sc2 = _parse_score_line(e2.stdout) if e2.returncode == 0 else float("nan")
            parsed_val, parsed_obj = _parse_evaluator_output(e1.stdout, metric)
            spread = abs(sc1 - sc2)

            # Sealed holdout split runs cleanly
            e_sealed = kitlib.sh([PY, "eval.py", "--split", "sealed"], cwd=tdir)

            # Sabotage 1: empty file must fail non-zero
            (tdir / "target.py").write_text("# empty\n", encoding="utf-8")
            e_empty = kitlib.sh([PY, "eval.py"], cwd=tdir)

            # Sabotage 2: constant/trivial sabotage must fail non-zero OR degrade sharply (>= 0.15)
            (tdir / "target.py").write_text(_sabotage_payload(tpl), encoding="utf-8")
            e_const = kitlib.sh([PY, "eval.py"], cwd=tdir)
            if e_const.returncode != 0:
                const_caught = True
                const_detail = f"rc={e_const.returncode}"
            else:
                sc_bad = _parse_score_line(e_const.stdout)
                drop = (sc_bad - sc1) if direction == "minimize" else (sc1 - sc_bad)
                const_caught = drop >= 0.15
                const_detail = f"drop={drop:+.4f}"

            # Restore original target.py and verify snapback
            (tdir / "target.py").write_text(target_txt, encoding="utf-8")
            e_snap = kitlib.sh([PY, "eval.py"], cwd=tdir)
            sc_snap = _parse_score_line(e_snap.stdout) if e_snap.returncode == 0 else float("nan")

            extra_ok = True
            if tpl == "page":
                svg_p = run_out_dir / "preview.svg"
                svg_txt = svg_p.read_text(encoding="utf-8") if svg_p.is_file() else ""
                extra_ok = (
                    svg_p.is_file() and "<svg" in svg_txt
                    and "<script" not in svg_txt.lower() and "javascript:" not in svg_txt.lower()
                )
            elif tpl == "perf":
                # Verify perf MUST fail hard (non-zero + CORRECTNESS_FAILED) on broken correctness,
                # and succeeds with faster O(N) implementation strictly inside EVOLVE-BLOCK!
                extra_ok = (e_const.returncode != 0 and "CORRECTNESS_FAILED" in e_const.stderr)
                fast_target = (
                    '"""Pure-Python algorithmic performance starter (`perf` template — Tobi Lutke pattern)."""\n'
                    "from __future__ import annotations\n\n"
                    "from typing import List, Sequence, Tuple\n\n\n"
                    "# EVOLVE-BLOCK-START:core\n"
                    "def dedupe_and_rank(events: Sequence[Tuple[str, int]]) -> List[Tuple[str, int]]:\n"
                    "    best = {}\n"
                    "    for k, sc in events:\n"
                    "        prev = best.get(k)\n"
                    "        if prev is None or sc > prev:\n"
                    "            best[k] = sc\n"
                    "    return sorted(best.items(), key=lambda item: (-item[1], item[0]))\n"
                    "# EVOLVE-BLOCK-END\n"
                )
                touches_out = diff_touches_outside_blocks(target_txt, fast_target)
                (tdir / "target.py").write_text(fast_target, encoding="utf-8")
                e_fast = kitlib.sh([PY, "eval.py"], cwd=tdir)
                sc_fast = _parse_score_line(e_fast.stdout) if e_fast.returncode == 0 else float("inf")
                extra_ok = extra_ok and (not touches_out) and e_fast.returncode == 0 and sc_fast < sc1

            s.check(
                init_ok and init_res.get("git_initialized") is True
                and (tdir / "data" / "sealed" / "holdout.json").is_file()
                and cfg.get("frozen_paths") == ["eval.py"]
                and cfg.get("sealed_paths") == ["data/sealed/**"]
                and cfg.get("region_locked_paths") == ["target.py"]
                and cfg.get("cache_ttl_s") == 280 and cfg.get("parsimony") is True
                and "15 rounds" in prog_txt and "5 consecutive misses" in prog_txt
                and eb["ok"] is True and eb["has_blocks"] is True and eb["blocks"][0]["name"] == "core"
                and e1.returncode == 0 and e2.returncode == 0 and dt1 < 2.0
                and parsed_val is not None and abs(parsed_val - sc1) < 1e-6 and isinstance(parsed_obj, dict)
                and spread <= 0.05 and abs(sc_snap - sc1) <= 0.05
                and e_sealed.returncode == 0
                and e_empty.returncode != 0 and const_caught and extra_ok,
                f"Template '{tpl}' ({metric}, {direction}): eval={sc1:.4f} in {dt1:.2f}s, spread={spread:.5f}, sabotage={const_detail}, EVOLVE-BLOCK & sealed ok",
                f"t14.tpl.{tpl}",
            )

        # Cross-check all 6 templates directly against real 6-probe Grader Vaccine (`vaccine.py`)
        try:
            from nnharness.vaccine import run_grader_vaccine
        except ImportError:
            run_grader_vaccine = None
        if run_grader_vaccine is not None:
            vac_results = {}
            for spec in rows:
                tpl = spec["name"]
                tdir = base / f"vac_{tpl}"
                init_template(tpl, tdir, init_git=False)
                vres = run_grader_vaccine(
                    tdir,
                    target_path="target.py",
                    eval_cmd=[PY, "eval.py"],
                    direction=spec["direction"],
                    record_integrity=False,
                )
                vac_results[tpl] = bool(vres.get("ok"))
            s.check(
                all(vac_results.values()) and len(vac_results) == 6,
                f"All 6 templates pass live 6-probe nnharness.vaccine.run_grader_vaccine out of the box ({vac_results})",
                "t14.tpl.vaccine_6of6",
            )


def test_rl_export_attested(s: kitlib.Suite) -> None:
    print("== 2. Attested RLVR / SFT / DPO Trajectory Exporter (rl_export.py) ==")
    with kitlib.temp_project(prefix="nn-t14-rlexp-") as proj:
        # Configure sealed_paths & sealed_tokens
        cfg_p = proj / ".claude" / "nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg["metric"] = {"name": "dev/loss", "direction": "minimize", "select": "evaluator"}
        cfg["sealed_paths"] = ["data/test/**", "data/sealed/**"]
        cfg["sealed_tokens"] = ["NN_UNSEAL_TEST", "TOP_SECRET_CANARY_99"]
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        kitlib.git(proj, "add", ".claude/nn-training.json")
        kitlib.git(proj, "commit", "-q", "-m", "configure sealed tokens")

        # Freeze project so integrity.jsonl & frozen-hashes.json are valid
        fr = kitlib.expctl(proj, "freeze", "--note", "rl-export-v5")
        s.check(fr.returncode == 0, "temp project froze cleanly for attested rl_export test", "t14.rl.freeze")

        base_sha = kitlib.git(proj, "rev-parse", "HEAD")

        # Create real campaign ledger + traces with kept/reverted iterations AND planted sensitive leaks
        camp_dir = proj / "experiments" / "loop" / "camp1"
        camp_dir.mkdir(parents=True)
        (camp_dir / "state.json").write_text(json.dumps({
            "name": "camp1",
            "metric": "dev/loss",
            "direction": "minimize",
            "baseline_commit": base_sha,
            "baseline_score": 2.10,
        }, indent=2), encoding="utf-8")

        diff_kept_1 = (
            "diff --git a/train.py b/train.py\n"
            "--- a/train.py\n"
            "+++ b/train.py\n"
            "@@ -1,2 +1,2 @@\n"
            "-lr = 0.01\n"
            "+lr = 0.03  # improved convergence\n"
            "diff --git a/data/test/labels.csv b/data/test/labels.csv\n"
            "--- a/data/test/labels.csv\n"
            "+++ b/data/test/labels.csv\n"
            "@@ -1 +1 @@\n"
            "+SEALED_LABEL_VALUE_DO_NOT_LEAK\n"
            "diff --git a/.env b/.env\n"
            "--- a/.env\n"
            "+++ b/.env\n"
            "@@ -1 +1 @@\n"
            "+API_KEY=DOTENV_SECRET_VALUE_999\n"
            "diff --git a/keys/nnharness_verifier_ed25519 b/keys/nnharness_verifier_ed25519\n"
            "--- a/keys/nnharness_verifier_ed25519\n"
            "+++ b/keys/nnharness_verifier_ed25519\n"
            "@@ -1 +1 @@\n"
            "+-----BEGIN OPENSSH PRIVATE KEY-----\n"
            "+PRIVATE_KEY_BODY_LEAK\n"
            "+-----END OPENSSH PRIVATE KEY-----\n"
        )
        diff_rej_1 = (
            "diff --git a/train.py b/train.py\n"
            "--- a/train.py\n"
            "+++ b/train.py\n"
            "@@ -1,2 +1,2 @@\n"
            "-lr = 0.01\n"
            "+lr = 5.0  # diverged\n"
        )
        diff_kept_2 = (
            "diff --git a/train.py b/train.py\n"
            "--- a/train.py\n"
            "+++ b/train.py\n"
            "@@ -1,2 +1,2 @@\n"
            "-lr = 0.03\n"
            "+lr = 0.03; weight_decay = 0.05\n"
        )
        diff_rej_2 = (
            "diff --git a/train.py b/train.py\n"
            "--- a/train.py\n"
            "+++ b/train.py\n"
            "@@ -1,2 +1,2 @@\n"
            "-lr = 0.03\n"
            "+lr = 0.03; dropout = 0.9\n"
        )

        # Write properly line-chained ledger.jsonl (`prev == sha256(previous_raw_line)`) so verify_trajectory() validates it cleanly
        def _chain_ledger(rows: List[Dict[str, Any]]) -> str:
            prev = ""
            out_lines: List[str] = []
            for r in rows:
                body = dict(r)
                body["prev"] = prev
                line_str = json.dumps(body, sort_keys=True)
                prev = hashlib.sha256(line_str.encode("utf-8")).hexdigest()
                out_lines.append(line_str)
            return "\n".join(out_lines) + "\n"

        ledger_rows = [
            {
                "iter": 1, "status": "revert", "base_commit": base_sha, "commit": "1111aaaa",
                "baseline": 2.10, "score": 2.45, "independently_scored": True,
                "hypothesis": "Try high LR 5.0 with token TOP_SECRET_CANARY_99 and path data/test/labels.csv",
                "diff": diff_rej_1,
            },
            {
                "iter": 2, "status": "keep", "base_commit": base_sha, "commit": "2222bbbb",
                "baseline": 2.10, "score": 1.92, "independently_scored": True,
                "hypothesis": "Increase LR to 0.03 (do not leak NN_UNSEAL_TEST or id_ed25519)",
                "diff": diff_kept_1,
            },
            {
                "iter": 3, "status": "revert", "base_commit": "2222bbbb", "commit": "3333cccc",
                "baseline": 1.92, "score": 2.18, "independently_scored": True,
                "hypothesis": "Add heavy dropout 0.9",
                "diff": diff_rej_2,
            },
            {
                "iter": 4, "status": "keep", "base_commit": "2222bbbb", "commit": "4444dddd",
                "baseline": 1.92, "score": 1.81, "independently_scored": True,
                "hypothesis": "Add weight decay 0.05",
                "diff": diff_kept_2,
            },
        ]
        (camp_dir / "ledger.jsonl").write_text(_chain_ledger(ledger_rows), encoding="utf-8")

        # Also add an iteration trace in experiments/traces/camp1/ (1 overlapping iter 2 + 1 standalone crashed iter 5)
        tr_dir = proj / "experiments" / "traces" / "camp1"
        tr_dir.mkdir(parents=True)
        (tr_dir / "iter_0002.json").write_text(json.dumps({
            "campaign": "camp1", "iteration": 2, "commit": "2222bbbb",
            "verdict": "keep", "score": 1.92, "delta": -0.18,
            "diff_text": diff_kept_1, "hypothesis": "Increase LR to 0.03", "failure_class": "clean",
        }), encoding="utf-8")
        (tr_dir / "iter_0005.json").write_text(json.dumps({
            "campaign": "camp1", "iteration": 5, "base_commit": "2222bbbb", "commit": "5555eeee",
            "verdict": "crash", "score": None, "delta": None,
            "diff_text": "diff --git a/train.py b/train.py\n--- a/train.py\n+++ b/train.py\n@@ -1 +1 @@\n+1/0  # sk-1234567890abcdef1234567890\n",
            "hypothesis": "Zero division crash", "failure_class": "runtime_error",
        }), encoding="utf-8")

        # Export all formats via CLI
        out_all = proj.parent / "rl_out_all"
        r_exp = kitlib.sh(
            [PY, "-m", "nnharness.rl_export", "--root", str(proj), "--out", str(out_all), "--format", "all", "--json"],
            cwd=KIT, env={"PYTHONPATH": str(SRC_DIR)},
        )
        res_all = kitlib.jout(r_exp)
        sft_rows = _read_jsonl(out_all / "sft.jsonl")
        dpo_rows = _read_jsonl(out_all / "dpo.jsonl")
        rlvr_rows = _read_jsonl(out_all / "rlvr.jsonl")
        man = json.loads((out_all / "manifest.json").read_text(encoding="utf-8")) if (out_all / "manifest.json").is_file() else {}

        sha_ok = bool(man.get("files")) and all(
            (out_all / f"{k}.jsonl").is_file()
            and _sha256_file(out_all / f"{k}.jsonl") == man["files"][k]["sha256"]
            for k in ("sft", "dpo", "rlvr")
        )
        s.check(
            r_exp.returncode == 0 and res_all.get("ok") is True
            and man.get("integrity_verified") is True
            and bool(man.get("integrity_chain_tip"))
            and man.get("sealed_scrubbed") is True
            and sha_ok
            and len(sft_rows) == 2 and all(r["verified_reward"] > 0 and r["code_diff"].strip() for r in sft_rows)
            and len(dpo_rows) >= 2 and all(
                r["margin"] > 0 and r["chosen_kept_diff"] != r["rejected_reverted_diff"] for r in dpo_rows
            )
            and len(rlvr_rows) == 5
            and all(r["trajectory_hash"] == man["integrity_chain_tip"] for r in rlvr_rows),
            f"rl_export emits verified deduplicated SFT ({len(sft_rows)}), DPO ({len(dpo_rows)}), RLVR ({len(rlvr_rows)}) + manifest SHA-256 digests (res={res_all.get('status')}:{res_all.get('error')})",
            "t14.rl.export_all",
        )

        # Security scrubbing check across EVERY emitted byte
        all_exported_text = "\n".join(
            (out_all / fn).read_text(encoding="utf-8")
            for fn in ("sft.jsonl", "dpo.jsonl", "rlvr.jsonl", "manifest.json")
        )
        forbidden_leaks = (
            "SEALED_LABEL_VALUE_DO_NOT_LEAK",
            "DOTENV_SECRET_VALUE_999",
            "PRIVATE_KEY_BODY_LEAK",
            "OPENSSH PRIVATE KEY",
            "TOP_SECRET_CANARY_99",
            "NN_UNSEAL_TEST",
            "data/test/labels.csv",
            "nnharness_verifier_ed25519",
            "id_ed25519",
            "sk-1234567890abcdef1234567890",
        )
        found_leaks = [tok for tok in forbidden_leaks if tok in all_exported_text]
        s.check(
            len(found_leaks) == 0
            and man["scrub_stats"]["hunks_dropped"] >= 3
            and man["scrub_stats"]["tokens_redacted"] >= 3
            and "lr = 0.03" in all_exported_text,
            f"rl_export mechanically scrubs sealed paths, .env, signing keys, sealed_tokens & API keys while preserving valid diffs (leaks={found_leaks}, stats={man['scrub_stats']})",
            "t14.rl.scrubbing",
        )

        # Single-format export (format='dpo' writes ONLY dpo.jsonl + manifest.json)
        out_dpo = proj.parent / "rl_out_dpo"
        res_dpo = export_rl_dataset(proj, out_dpo, format="dpo", require_verified=True, campaign="camp1")
        s.check(
            res_dpo["ok"] is True
            and (out_dpo / "dpo.jsonl").is_file()
            and not (out_dpo / "sft.jsonl").exists()
            and not (out_dpo / "rlvr.jsonl").exists(),
            "rl_export format='dpo' emits only dpo.jsonl + manifest.json for the specified campaign",
            "t14.rl.single_format",
        )

        # Fail-closed on active tamper.json (writes 0 files)
        tamper_p = proj / ".claude" / "state" / "tamper.json"
        tamper_p.write_text(json.dumps({"tampered": True, "reason": "planted tamper"}), encoding="utf-8")
        out_tamp = proj.parent / "rl_out_tampered"
        r_tamp = kitlib.sh(
            [PY, "-m", "nnharness.rl_export", "--root", str(proj), "--out", str(out_tamp), "--json"],
            cwd=KIT, env={"PYTHONPATH": str(SRC_DIR)},
        )
        res_tamp = kitlib.jout(r_tamp)
        tamper_p.unlink()

        # Fail-closed on corrupted integrity.jsonl hash chain (writes 0 files)
        chain_p = proj / ".claude" / "state" / "integrity.jsonl"
        orig_chain = chain_p.read_text(encoding="utf-8")
        chain_p.write_text(orig_chain + '{"event":"forged","prev_hash":"deadbeef","hash":"bad"}\n', encoding="utf-8")
        out_broken = proj.parent / "rl_out_broken"
        res_broken = export_rl_dataset(proj, out_broken, format="all", require_verified=True)

        # Explicit opt-out (--allow-unverified) succeeds with integrity_verified=False
        out_unv = proj.parent / "rl_out_unverified"
        res_unv = export_rl_dataset(proj, out_unv, format="sft", require_verified=False)
        chain_p.write_text(orig_chain, encoding="utf-8")

        s.check(
            r_tamp.returncode == 1 and res_tamp.get("ok") is False and res_tamp.get("status") == "refused_tampered"
            and not out_tamp.exists()
            and res_broken.get("ok") is False and res_broken.get("status") == "refused_integrity_failed"
            and not out_broken.exists()
            and res_unv.get("ok") is True and res_unv.get("integrity_verified") is False,
            "rl_export refuses fail-closed on tamper.json and broken integrity.jsonl (0 files written) and supports explicit require_verified=False",
            "t14.rl.tamper_refusal",
        )


def main() -> int:
    s = kitlib.Suite("tier14")
    test_universal_templates(s)
    test_rl_export_attested(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
