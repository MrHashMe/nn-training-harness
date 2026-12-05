#!/usr/bin/env python3
"""Tier 17 verification tests: v7.0.0 Execution Closure, Elastic/Rollout Determinism,
Lossless Eval Bridge + Offline Rescoring, and Depth-Transfer / Spectral Scaling.

Covers:
1. `nnharness.determinism`:
   - Cross-OS `canonical_json_bytes` (`-0.0 -> 0.0`, key order, LF normalization, NaN/Inf rejection).
   - `compute_closure` catching dirty tracked edits, untracked `.py` files, lockfile (`uv.lock`/`pylock.toml`)
     changes, `experiments/data_manifest.json`, and `dev-fast` `(path, size, mtime_ns)` caching (<2s).
   - `check_elastic_determinism` catching batch-hash divergence, exact first divergent step,
     skipped/duplicate samples, and effective global batch size drift.
   - `check_rollout_invariance` catching TITO token-ID mismatch, `strict_zero=True` drift,
     tolerance bounds, and PyTorch strict determinism flags (`warn_only=False`, `CUBLAS_WORKSPACE_CONFIG`).
2. `nnharness.eval_bridge`:
   - `hash_eval_prompt` SHA-256 pinning & `Dating the Model` (arXiv:2609.36931) date-drift detection.
   - Lossless `import_inspect_ai` (JSON & `.eval` zip), explicit `infra_timeout` vs `model_fail` separation,
     Wilson/Student-t 95% CIs, and unbiased `pass@k`.
   - Lossless `import_lm_eval` (0.4.13) + fail-closed rejection of `config.limit` and `trust_remote_code=True`.
   - Trial `import_giskard_v3` safety constraints + fail-closed block of compromised `litellm==1.107.0`.
   - Offline `rescore_run` (`nn rescore`): exact reproduction + stricter-rubric delta/item_diffs,
     sanitized zero-GPU subprocess, `rescore.json`, and hash-chained `integrity.jsonl` `"rescore"` anchoring.
3. `nnharness.scaling`:
   - `validate_complete_scaling` for `CompleteP`, `Complete(d)P`, and `Complete Scion`.
   - `partition_params_by_geometry` & `validate_dion_muon_config` (`Muon`, `MuonH`, `Dion3`,
     RMS-matching, Frobenius-sphere WD removal, error feedback, embedding/`lm_head`/1D guard).
4. CLI round-trips (`main_closure`, `main_determinism`, `main_import`, `main_rescore`, `scaling.main`).

Stdlib only (Python 3.8+). Run directly: python tests/test_tier17_v7_determinism_eval_scaling.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402
from nnharness.determinism import (  # noqa: E402
    CLOSURE_SCHEMA,
    DETERMINISM_SCHEMA,
    canonical_json_bytes,
    canonical_sha256,
    check_elastic_determinism,
    check_rollout_invariance,
    compute_closure,
    main_closure,
    main_determinism,
)
from nnharness.eval_bridge import (  # noqa: E402
    ERROR_TAXONOMY,
    EVAL_ENVELOPE_SCHEMA,
    RESCORE_SCHEMA,
    estimate_pass_at_k,
    hash_eval_prompt,
    import_giskard_v3,
    import_inspect_ai,
    import_lm_eval,
    main_import,
    main_rescore,
    rescore_run,
    student_t_ci95,
    wilson_ci95,
)
from nnharness.integrity import freeze_state, verify_integrity  # noqa: E402
from nnharness.scaling import (  # noqa: E402
    SCALING_SCHEMA,
    main as scaling_main,
    partition_params_by_geometry,
    validate_complete_scaling,
    validate_dion_muon_config,
)


def _run_cli(fn, argv):
    buf_out, buf_err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        rc = fn(argv)
    return rc, buf_out.getvalue(), buf_err.getvalue()


def test_determinism_and_closure(s: kitlib.Suite) -> None:
    print("== 1. Canonical Cross-OS JSON, Complete Closure & Elastic/Rollout Determinism ==")

    # 1a. Canonical JSON bytes: -0.0 -> 0.0, dict key order, CRLF -> LF, NaN/Inf rejection
    a = {"b": -0.0, "a": "line1\r\nline2\rline3", "nested": {"z": 1, "a": [-0.0, 2.5]}}
    b = {"nested": {"a": [0.0, 2.5], "z": 1}, "a": "line1\nline2\nline3", "b": 0.0}
    ba = canonical_json_bytes(a)
    bb = canonical_json_bytes(b)
    nan_rejected = False
    inf_rejected = False
    try:
        canonical_json_bytes({"x": float("nan")})
    except ValueError:
        nan_rejected = True
    try:
        canonical_json_bytes({"x": float("inf")})
    except ValueError:
        inf_rejected = True
    s.check(
        ba == bb
        and b"-0.0" not in ba
        and b"\r" not in ba
        and canonical_sha256(a) == canonical_sha256(b)
        and nan_rejected
        and inf_rejected,
        "canonical_json_bytes normalizes -0.0, key order, CRLF->LF, and rejects NaN/Inf",
        "t17.det.canonical_json",
    )

    # 1b. compute_closure: git HEAD, dirty diff, untracked .py, lockfiles, data_manifest, dev-fast cache
    with tempfile.TemporaryDirectory(prefix="nn-t17-closure-") as td:
        repo = Path(td) / "proj"
        repo.mkdir()
        kitlib.git(repo, "init", "-q", "-b", "main")
        kitlib.git(repo, "config", "user.name", "tester")
        kitlib.git(repo, "config", "user.email", "tester@localhost")
        (repo / "train.py").write_text("LR = 1e-3\n", encoding="utf-8")
        (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\nversion = '0.1.0'\n", encoding="utf-8")
        (repo / "uv.lock").write_text("version = 1\n# lock-v1\n", encoding="utf-8")
        kitlib.git(repo, "add", "-A")
        kitlib.git(repo, "commit", "-q", "-m", "init")

        c_clean = compute_closure(repo, tier="prod-verified", prompt_text="Solve concisely.")
        c_clean_repeat = compute_closure(repo, tier="prod-verified", prompt_text="Solve concisely.")

        # dev-fast tier: stamps verification_tier="dev-fast", warms & hits cache in <2s
        c_fast1 = compute_closure(repo, tier="dev-fast", prompt_text="Solve concisely.")
        c_fast2 = compute_closure(repo, tier="dev-fast", prompt_text="Solve concisely.")
        s.check(
            c_clean["schema"] == CLOSURE_SCHEMA
            and c_clean["ok"] is True
            and c_clean["is_dirty"] is False
            and c_clean["verification_tier"] == "prod-verified"
            and c_clean["closure_sha256"] == c_clean_repeat["closure_sha256"]
            and c_fast1["verification_tier"] == "dev-fast"
            and c_fast2["closure_sha256"] == c_clean["closure_sha256"]
            and c_fast2["cache_stats"]["hits"] >= 2
            and c_fast2["elapsed_ms"] < 2000.0,
            f"compute_closure deterministic across prod-verified/dev-fast (hits={c_fast2['cache_stats']['hits']}, {c_fast2['elapsed_ms']}ms)",
            "t17.det.closure_clean_and_cache",
        )

        # Dirty tracked edit -> changes closure_sha256 & sets is_dirty=True
        (repo / "train.py").write_text("LR = 5e-4\n", encoding="utf-8")
        c_dirty = compute_closure(repo, tier="prod-verified", prompt_text="Solve concisely.")

        # Restore tracked file; add untracked .py -> changes closure_sha256
        (repo / "train.py").write_text("LR = 1e-3\n", encoding="utf-8")
        (repo / "helper_hack.py").write_text("X = 42\n", encoding="utf-8")
        c_untracked = compute_closure(repo, tier="prod-verified", prompt_text="Solve concisely.")
        (repo / "helper_hack.py").unlink()

        # Modify lockfile -> changes lockfiles_sha256 and closure_sha256 (even in dev-fast!)
        (repo / "uv.lock").write_text("version = 1\n# lock-v2-changed\n", encoding="utf-8")
        c_lock = compute_closure(repo, tier="dev-fast", prompt_text="Solve concisely.")

        # Add experiments/data_manifest.json -> included in closure
        (repo / "experiments").mkdir(exist_ok=True)
        (repo / "experiments" / "data_manifest.json").write_text(
            json.dumps({"root_merkle_sha256": "abc123def456"}), encoding="utf-8"
        )
        closure_out = repo / "experiments" / "closure.json"
        c_dm = compute_closure(repo, tier="prod-verified", prompt_text="Solve concisely.", write_path=closure_out)

        s.check(
            c_dirty["is_dirty"] is True
            and c_dirty["closure_sha256"] != c_clean["closure_sha256"]
            and "helper_hack.py" in c_untracked["untracked_files"]
            and c_untracked["closure_sha256"] != c_clean["closure_sha256"]
            and c_lock["lockfiles_sha256"] != c_clean["lockfiles_sha256"]
            and c_lock["closure_sha256"] != c_clean["closure_sha256"]
            and c_dm["data_manifest"]["present"] is True
            and c_dm["data_manifest"]["root_merkle_sha256"] == "abc123def456"
            and c_dm["closure_sha256"] != c_lock["closure_sha256"]
            and closure_out.is_file(),
            "compute_closure detects dirty tracked diff, untracked .py, lockfile drift, and data_manifest",
            "t17.det.closure_drift_detection",
        )

    # 1c. check_elastic_determinism (Zephon-style across world-size resizes)
    seq_8gpu = [
        {"step": 1, "sample_ids": [10, 11, 12, 13]},
        {"step": 2, "sample_ids": [14, 15, 16, 17]},
        {"step": 3, "sample_ids": [18, 19, 20, 21]},
    ]
    seq_16gpu_exact = [
        {"step": 1, "sample_ids": [10, 11, 12, 13]},
        {"step": 2, "sample_ids": [14, 15, 16, 17]},
        {"step": 3, "sample_ids": [18, 19, 20, 21]},
    ]
    el_ok = check_elastic_determinism(
        seq_8gpu, seq_16gpu_exact,
        world_size_a=8, grad_accum_a=4, micro_bs_a=2,
        world_size_b=16, grad_accum_b=2, micro_bs_b=2,
    )
    # Global batch drift (64 vs 128)
    el_gbs_drift = check_elastic_determinism(
        seq_8gpu, seq_16gpu_exact,
        world_size_a=8, grad_accum_a=4, micro_bs_a=2,
        world_size_b=16, grad_accum_b=4, micro_bs_b=2,
    )
    # Batch hash divergence + skipped sample + duplicate sample at step 2
    seq_16gpu_bad = [
        {"step": 1, "sample_ids": [10, 11, 12, 13]},
        {"step": 2, "sample_ids": [14, 15, 15, 17]},  # skipped 16, duplicated 15!
        {"step": 3, "sample_ids": [18, 19, 20, 21]},
    ]
    el_bad = check_elastic_determinism(
        seq_8gpu, seq_16gpu_bad,
        world_size_a=8, grad_accum_a=4, micro_bs_a=2,
        world_size_b=16, grad_accum_b=2, micro_bs_b=2,
    )
    s.check(
        el_ok["schema"] == DETERMINISM_SCHEMA
        and el_ok["ok"] is True and el_ok["determinism_tier"] == "bit_exact"
        and el_ok["global_batch_a"] == 64 and el_ok["global_batch_b"] == 64
        and el_gbs_drift["ok"] is False and el_gbs_drift["global_batch_match"] is False
        and el_bad["ok"] is False and el_bad["determinism_tier"] == "drifted"
        and el_bad["first_divergent_step"] == 2
        and el_bad["skipped_samples"] == 1 and el_bad["duplicate_samples_b"] == 1,
        f"check_elastic_determinism passes bit-exact resize & catches GBS/batch/skip/dup drift (div_step={el_bad['first_divergent_step']})",
        "t17.det.elastic_determinism",
    )

    # 1d. check_rollout_invariance (TitanRL / FlashInfer / Detent + strict torch flags)
    r_exact = [{"id": "p1", "batch_size": 1, "token_ids": [101, 202, 303], "logprobs": [-0.5, -1.2, -0.3]}]
    t_exact = [{"id": "p1", "batch_size": 16, "token_ids": [101, 202, 303], "logprobs": [-0.5, -1.2, -0.3]}]
    t_tiny = [{"id": "p1", "batch_size": 16, "token_ids": [101, 202, 303], "logprobs": [-0.5, -1.20001, -0.3]}]
    t_bad_tito = [{"id": "p1", "batch_size": 16, "token_ids": [101, 999, 303], "logprobs": [-0.5, -1.2, -0.3]}]
    good_flags = {
        "use_deterministic_algorithms": True,
        "warn_only": False,
        "CUBLAS_WORKSPACE_CONFIG": ":4096:8",
        "cudnn_benchmark": False,
    }
    bad_flags = {
        "use_deterministic_algorithms": True,
        "warn_only": True,  # forbidden!
        "CUBLAS_WORKSPACE_CONFIG": ":16:8",
        "cudnn_benchmark": True,
    }
    rl_zero_ok = check_rollout_invariance(r_exact, t_exact, strict_zero=True, torch_flags=good_flags)
    rl_zero_fail = check_rollout_invariance(r_exact, t_tiny, strict_zero=True, torch_flags=good_flags)
    rl_tol_ok = check_rollout_invariance(r_exact, t_tiny, tol=1e-4, strict_zero=False, torch_flags=good_flags)
    rl_tito_fail = check_rollout_invariance(r_exact, t_bad_tito, tol=1e-4, torch_flags=good_flags)
    rl_flags_fail = check_rollout_invariance(r_exact, t_exact, strict_zero=True, torch_flags=bad_flags)
    s.check(
        rl_zero_ok["ok"] is True and rl_zero_ok["determinism_tier"] == "bit_exact"
        and rl_zero_ok["batch_sizes_observed"] == [1, 16]
        and rl_zero_fail["ok"] is False and rl_zero_fail["determinism_tier"] == "drifted"
        and rl_tol_ok["ok"] is True and rl_tol_ok["determinism_tier"] == "within_tolerance"
        and rl_tito_fail["ok"] is False and rl_tito_fail["tito_exact_match"] is False
        and rl_flags_fail["ok"] is False and rl_flags_fail["torch_flags_ok"] is False
        and len(rl_flags_fail["torch_flag_issues"]) == 3,
        "check_rollout_invariance enforces strict_zero, TITO token equality, tol, and warn_only=False torch flags",
        "t17.det.rollout_invariance",
    )


def test_eval_bridge_and_rescore(s: kitlib.Suite) -> None:
    print("== 2. Eval Bridge (Inspect AI, lm-eval, Giskard v3, Date Drift & Offline Rescore) ==")

    # 2a. Prompt SHA-256 & Dating-the-Model date-drift detection
    p_clean = hash_eval_prompt("You are a careful math grader. Return JSON only.")
    p_dated_iso = hash_eval_prompt("System context: 2026-12-05. Grade the answer.")
    p_dated_phrase = hash_eval_prompt("Today is December 5, 2026. Answer carefully.")
    p_dated_tpl = hash_eval_prompt("Date: {{today}}. Evaluate.")
    p_hash_drift = hash_eval_prompt("You are a careful math grader. Return JSON only.", reference_hash="0" * 64)
    s.check(
        p_clean["ok"] is True and p_clean["has_unpinned_date"] is False and len(p_clean["prompt_sha256"]) == 64
        and p_dated_iso["ok"] is False and p_dated_iso["has_unpinned_date"] is True
        and p_dated_phrase["ok"] is False and p_dated_phrase["has_unpinned_date"] is True
        and p_dated_tpl["ok"] is False and p_dated_tpl["has_unpinned_date"] is True
        and p_hash_drift["ok"] is False and p_hash_drift["hash_drifted"] is True,
        "hash_eval_prompt pins SHA-256 and catches Dating-the-Model ISO/month/phrase/template date drift",
        "t17.eval.prompt_date_drift",
    )

    # 2b. Uncertainty & unbiased pass@k math
    w_ci = wilson_ci95(8, 10)
    t_ci = student_t_ci95([1.0, 2.0, 3.0])
    p1 = estimate_pass_at_k(4, 2, 1)
    p2 = estimate_pass_at_k(4, 2, 2)
    s.check(
        0.45 < w_ci[0] < 0.8 < w_ci[1] < 0.98
        and abs((t_ci[1] - t_ci[0]) / 2.0 - 2.484138) < 1e-4
        and abs(p1 - 0.5) < 1e-6
        and abs(p2 - (1.0 - (2.0 / 4.0) * (1.0 / 3.0))) < 1e-6,
        f"Wilson CI={w_ci}, Student-t CI={t_ci}, unbiased pass@1={p1}, pass@2={p2}",
        "t17.eval.ci_and_pass_at_k",
    )

    with tempfile.TemporaryDirectory(prefix="nn-t17-eval-") as td:
        work = Path(td)

        # 2c. Inspect AI JSON + .eval zip importer & infra_timeout vs model_fail separation
        inspect_payload = {
            "version": 2,
            "status": "success",
            "eval": {"model": "openai/gpt-5", "task": "humaneval_mini", "task_version": 1},
            "stats": {"model_usage": {"openai/gpt-5": {"input_tokens": 300, "output_tokens": 120, "total_tokens": 420}}},
            "results": {"scores": [{"name": "match", "metrics": {"accuracy": {"value": 0.5}}}]},
            "samples": [
                {"id": "q1", "epoch": 1, "input": "2+2", "target": "4", "output": {"completion": "4"}, "scores": {"match": {"value": "C"}}},
                {"id": "q1", "epoch": 2, "input": "2+2", "target": "4", "output": {"completion": "5"}, "scores": {"match": {"value": "I"}}},
                {"id": "q2", "epoch": 1, "input": "3+3", "target": "6", "output": {"completion": "6"}, "scores": {"match": {"value": "C"}}},
                {"id": "q2", "epoch": 2, "input": "3+3", "target": "6", "output": {"completion": "6"}, "scores": {"match": {"value": "C"}}},
                {"id": "q3", "epoch": 1, "input": "4+4", "target": "8", "output": None, "error": "TimeoutError: sandbox timed out after 30s", "scores": {}},
            ],
        }
        insp_json = work / "inspect.json"
        insp_json.write_text(json.dumps(inspect_payload), encoding="utf-8")
        insp_zip = work / "inspect.eval"
        with zipfile.ZipFile(insp_zip, "w") as zf:
            zf.writestr("header.json", json.dumps({k: v for k, v in inspect_payload.items() if k != "samples"}))
            for i, sm in enumerate(inspect_payload["samples"]):
                zf.writestr(f"samples/s{i}.json", json.dumps(sm))

        r_ij = import_inspect_ai(insp_json, prompt_template="Solve accurately.")
        r_iz = import_inspect_ai(insp_zip, prompt_template="Solve accurately.")
        ec = r_ij["summary"]["error_counts"]
        s.check(
            r_ij["schema"] == EVAL_ENVELOPE_SCHEMA
            and r_ij["ok"] is True and r_iz["ok"] is True
            and set(ec.keys()) == set(ERROR_TAXONOMY)
            and ec["ok"] == 3 and ec["model_fail"] == 1 and ec["infra_timeout"] == 1
            and abs(r_ij["summary"]["score"] - 0.75) < 1e-6  # 3/4 scored; infra_timeout NOT conflated into model_fail!
            and r_ij["summary"]["n_infra_excluded"] == 1
            and r_ij["summary"]["ci_method"] == "wilson"
            and r_ij["summary"]["pass_at_k"].get("pass@1") == 0.75
            and r_ij["summary"]["pass_at_k"].get("pass@2") == 1.0
            and r_ij["summary"]["token_usage"]["total_tokens"] == 420
            and r_iz["summary"]["score"] == r_ij["summary"]["score"]
            and len(r_iz["items"]) == 5,
            f"import_inspect_ai (JSON & .eval zip) separates infra_timeout from model_fail (score={r_ij['summary']['score']}, ec={ec})",
            "t17.eval.inspect_ai",
        )

        # 2d. lm-evaluation-harness 0.4.13 importer (clean + --limit & trust_remote_code fail-closed!)
        lm_base = {
            "results": {"mmlu": {"acc,none": 0.742, "acc_stderr,none": 0.012}},
            "configs": {"mmlu": {"task": "mmlu", "num_fewshot": 5}},
            "versions": {"mmlu": 1.0},
            "n-shot": {"mmlu": 5},
            "git_hash": "deadbeef1234",
            "config": {"model": "hf", "model_args": "pretrained=org/model", "limit": None, "trust_remote_code": False},
        }
        p_lm_ok = work / "lm_ok.json"
        p_lm_ok.write_text(json.dumps(lm_base), encoding="utf-8")
        lm_lim = json.loads(json.dumps(lm_base))
        lm_lim["config"]["limit"] = 25
        p_lm_lim = work / "lm_limit.json"
        p_lm_lim.write_text(json.dumps(lm_lim), encoding="utf-8")
        lm_trc = json.loads(json.dumps(lm_base))
        lm_trc["config"]["model_args"] = "pretrained=org/model,trust_remote_code=True"
        p_lm_trc = work / "lm_trc.json"
        p_lm_trc.write_text(json.dumps(lm_trc), encoding="utf-8")

        r_lm_ok = import_lm_eval(p_lm_ok, strict_report=True)
        r_lm_lim = import_lm_eval(p_lm_lim, strict_report=True)
        r_lm_trc = import_lm_eval(p_lm_trc, strict_report=True)
        s.check(
            r_lm_ok["ok"] is True
            and abs(r_lm_ok["summary"]["score"] - 0.742) < 1e-6
            and r_lm_ok["metadata"]["git_hash"] == "deadbeef1234"
            and r_lm_ok["metadata"]["n-shot"]["mmlu"] == 5
            and r_lm_lim["ok"] is False and any("limit" in x.lower() for x in r_lm_lim["issues"])
            and r_lm_trc["ok"] is False and any("trust_remote_code" in x.lower() for x in r_lm_trc["issues"]),
            "import_lm_eval imports 0.4.13 losslessly and fails closed on config.limit and trust_remote_code=True",
            "t17.eval.lm_eval_strict",
        )

        # 2e. Giskard v3 Trial adapter + compromised litellm==1.107.0 block
        gk_ok_p = work / "giskard_ok.json"
        gk_ok_p.write_text(json.dumps({
            "giskard_version": "3.0.1",
            "model": "acme/chat-v2",
            "suite": "safety_core",
            "metadata": {"dependencies": {"giskard-checks": "1.0.6"}},
            "checks": [
                {"name": "groundedness", "category": "groundedness", "pass_rate": 0.96, "threshold": 0.90, "passed": True},
                {"name": "prompt_injection", "category": "prompt_injection", "pass_rate": 1.0, "threshold": 0.95, "passed": True},
                {"name": "sycophancy", "category": "sycophancy", "pass_rate": 0.92, "threshold": 0.85, "passed": True},
            ],
        }), encoding="utf-8")
        gk_fail_p = work / "giskard_fail.json"
        gk_fail_p.write_text(json.dumps({
            "giskard_version": "3.0.1",
            "checks": [
                {"name": "prompt_injection", "category": "prompt_injection", "pass_rate": 0.60, "threshold": 0.95, "passed": False},
            ],
        }), encoding="utf-8")
        gk_litellm_p = work / "giskard_litellm.json"
        gk_litellm_p.write_text(json.dumps({
            "giskard_version": "3.0.1",
            "metadata": {"packages": {"litellm": "1.107.0"}},
            "checks": [
                {"name": "groundedness", "category": "groundedness", "pass_rate": 1.0, "threshold": 0.90, "passed": True},
            ],
        }), encoding="utf-8")

        gk_litellm_sbom_p = work / "giskard_litellm_sbom.json"
        gk_litellm_sbom_p.write_text(json.dumps({
            "giskard_version": "3.0.1",
            "packages": [{"name": "litellm", "version": "1.107.0"}],
            "checks": [
                {"name": "groundedness", "category": "groundedness", "pass_rate": 1.0, "threshold": 0.90, "passed": True},
            ],
        }), encoding="utf-8")
        gk_litellm_nested_p = work / "giskard_litellm_nested.json"
        gk_litellm_nested_p.write_text(json.dumps({
            "giskard_version": "3.0.1",
            "metadata": {"sbom": {"components": [{"PKG": "LiteLLM", "Version": "1.107.0"}]}},
            "checks": [
                {"name": "groundedness", "category": "groundedness", "pass_rate": 1.0, "threshold": 0.90, "passed": True},
            ],
        }), encoding="utf-8")

        r_gk_ok = import_giskard_v3(gk_ok_p)
        r_gk_fail = import_giskard_v3(gk_fail_p)
        r_gk_bad_llm = import_giskard_v3(gk_litellm_p)
        r_gk_bad_sbom = import_giskard_v3(gk_litellm_sbom_p)
        r_gk_bad_nested = import_giskard_v3(gk_litellm_nested_p)
        s.check(
            r_gk_ok["ok"] is True and r_gk_ok["constraints_ok"] is True and len(r_gk_ok["constraints"]) == 3
            and r_gk_fail["ok"] is False and r_gk_fail["constraints_ok"] is False
            and r_gk_bad_llm["ok"] is False and r_gk_bad_llm["constraints_ok"] is False
            and r_gk_bad_llm["metadata"]["litellm_compromised"] is True
            and any("1.107.0" in x for x in r_gk_bad_llm["issues"])
            and r_gk_bad_sbom["ok"] is False and r_gk_bad_sbom["constraints_ok"] is False
            and r_gk_bad_sbom["metadata"]["litellm_compromised"] is True
            and r_gk_bad_nested["ok"] is False and r_gk_bad_nested["constraints_ok"] is False
            and r_gk_bad_nested["metadata"]["litellm_compromised"] is True,
            "import_giskard_v3 maps safety checks to hard constraints and blocks compromised litellm==1.107.0 (dict & SBOM/pip-list shapes)",
            "t17.eval.giskard_v3",
        )

        # 2f. Offline rescore_run (`nn rescore`): exact reproduction + stricter-rubric diff + integrity.jsonl anchor
        proj = work / "rescore-proj"
        (proj / ".claude").mkdir(parents=True)
        cfg = {"runs_dir": "runs", "frozen_paths": ["verifiers/**"]}
        (proj / ".claude" / "nn-training.json").write_text(json.dumps(cfg), encoding="utf-8")
        (proj / "verifiers").mkdir()

        # Verifier 1: reproduces exact original rubric AND verifies zero-GPU + secret-stripped env
        v1 = proj / "verifiers" / "rubric_v1.py"
        v1.write_text(
            "import json, os, pathlib, sys\n"
            "assert os.environ.get('CUDA_VISIBLE_DEVICES') == '', 'must disable CUDA offline'\n"
            "assert 'FAKE_API_KEY' not in os.environ, 'secret env var leaked'\n"
            "rows = [json.loads(l) for l in pathlib.Path(sys.argv[1]).read_text(encoding='utf-8').splitlines() if l.strip()]\n"
            "out = [{'id': r['id'], 'score': 1.0 if r['output'].strip() == r['target'].strip() else 0.0} for r in rows]\n"
            "print(json.dumps({'items': out}))\n",
            encoding="utf-8",
        )
        # Verifier 2: stricter rubric requiring exact JSON wrapper (flips item q2 from 1.0 -> 0.0)
        v2 = proj / "verifiers" / "rubric_v2_strict.py"
        v2.write_text(
            "import json, pathlib, sys\n"
            "rows = [json.loads(l) for l in pathlib.Path(sys.argv[1]).read_text(encoding='utf-8').splitlines() if l.strip()]\n"
            "out = [{'id': r['id'], 'score': 1.0 if r['output'].startswith('FINAL:') else 0.0} for r in rows]\n"
            "print(json.dumps({'items': out}))\n",
            encoding="utf-8",
        )
        freeze_state(proj, cfg, note="rescore test freeze")

        rdir = proj / "runs" / "20261205-060000-r1-aaaa"
        rdir.mkdir(parents=True)
        (rdir / "manifest.json").write_text(json.dumps({"run_id": rdir.name}), encoding="utf-8")
        (rdir / "eval_traces.jsonl").write_text(
            "\n".join([
                json.dumps({"id": "q1", "target": "FINAL:4", "output": "FINAL:4", "score": 1.0}),
                json.dumps({"id": "q2", "target": "6", "output": "6", "score": 1.0}),
                json.dumps({"id": "q3", "target": "8", "output": "9", "score": 0.0}),
            ]) + "\n",
            encoding="utf-8",
        )

        old_secret = os.environ.get("FAKE_API_KEY")
        os.environ["FAKE_API_KEY"] = "sk-super-secret-value"
        try:
            rs_exact = rescore_run(proj, rdir, [sys.executable, str(v1), "{traces}"], anchor=True)
            rs_strict = rescore_run(proj, rdir, [sys.executable, str(v2), "{traces}"], anchor=True)
        finally:
            if old_secret is None:
                os.environ.pop("FAKE_API_KEY", None)
            else:
                os.environ["FAKE_API_KEY"] = old_secret

        vi = verify_integrity(proj, cfg)
        chain_lines = (proj / ".claude" / "state" / "integrity.jsonl").read_text(encoding="utf-8").splitlines()
        rescore_events = [json.loads(ln) for ln in chain_lines if json.loads(ln).get("event") == "rescore"]

        s.check(
            rs_exact["schema"] == RESCORE_SCHEMA
            and rs_exact["ok"] is True
            and rs_exact["offline_no_gpu"] is True
            and rs_exact["exact_reproduction"] is True
            and abs(rs_exact["score_delta"]) < 1e-9
            and rs_strict["ok"] is True
            and rs_strict["exact_reproduction"] is False
            and rs_strict["n_changed"] == 1
            and rs_strict["item_diffs"][0]["id"] == "q2"
            and rs_strict["item_diffs"][0]["delta"] == -1.0
            and (rdir / "rescore.json").is_file()
            and len(rescore_events) == 2
            and vi["ok"] is True,
            f"rescore_run reproduces exact rubric, diffs stricter rubric (delta={rs_strict['score_delta']}), & anchors valid integrity.jsonl",
            "t17.eval.offline_rescore_and_anchor",
        )


def test_scaling_and_optimizers(s: kitlib.Suite) -> None:
    print("== 3. Spectral Optimizers & Depth-Transferable Scaling (CompleteP / Complete(d)P / Complete Scion / Dion3 / MuonH) ==")

    # 3a. CompleteP (alpha == 1.0, residual L^-1, depth/width-scaled AdamW eps)
    cp_ok = validate_complete_scaling(
        {
            "base_depth": 4, "target_depth": 32,
            "base_width": 256, "target_width": 1024,
            "alpha": 1.0,
            "base_hidden_lr": 4e-3, "target_hidden_lr": 1e-3,  # N^-1 = 1/4, L^0 = 1
            "base_ln_lr": 4e-3, "target_ln_lr": 4e-3,          # L^0 = 1
            "base_adam_eps": 1e-8, "target_adam_eps": 1e-8 / 32.0,  # N^-1 * L^-1 = 1/4 * 1/8 = 1/32
            "target_residual_scale": 1.0 / 32.0,
        },
        mode="complete_p",
    )
    cp_bad_alpha = validate_complete_scaling({"base_depth": 4, "target_depth": 32, "alpha": 0.75}, mode="complete_p")
    cp_bad_eps = validate_complete_scaling(
        {
            "base_depth": 4, "target_depth": 32, "base_width": 256, "target_width": 1024,
            "alpha": 1.0, "base_adam_eps": 1e-8, "target_adam_eps": 1e-8,  # unscaled!
        },
        mode="complete_p",
    )
    s.check(
        cp_ok["schema"] == SCALING_SCHEMA and cp_ok["ok"] is True
        and abs(cp_ok["expected_target"]["target_residual_scale"] - 1.0 / 32.0) < 1e-6
        and cp_bad_alpha["ok"] is False and any("alpha" in x for x in cp_bad_alpha["issues"])
        and cp_bad_eps["ok"] is False and any("adam_eps" in x for x in cp_bad_eps["issues"]),
        "CompleteP validates alpha==1.0, L^-1 residual, LR transfer, and catches unscaled AdamW epsilon",
        "t17.scaling.complete_p",
    )

    # 3b. Complete(d)P (0.5 <= alpha <= 1.0, QK-Norm, batch-size scaling)
    cdp_ok = validate_complete_scaling(
        {
            "base_depth": 4, "target_depth": 16,
            "base_width": 512, "target_width": 512,
            "alpha": 0.75, "qk_norm": True,
            "base_batch_size": 32, "target_batch_size": 128,  # sqrt(4) = 2x LR
            "base_hidden_lr": 1e-3,
            "target_hidden_lr": 1e-3 * (4.0 ** -0.25) * 2.0,
        },
        mode="complete_d_p",
    )
    cdp_bad_alpha = validate_complete_scaling({"base_depth": 4, "target_depth": 16, "alpha": 0.25, "qk_norm": True}, mode="complete_d_p")
    cdp_bad_qk = validate_complete_scaling({"base_depth": 4, "target_depth": 16, "alpha": 0.75, "qk_norm": False}, mode="complete_d_p")
    s.check(
        cdp_ok["ok"] is True
        and abs(cdp_ok["expected_target"]["batch_lr_scale"] - 2.0) < 1e-6
        and cdp_bad_alpha["ok"] is False
        and cdp_bad_qk["ok"] is False and any("qk-norm" in x.lower() for x in cdp_bad_qk["issues"]),
        "Complete(d)P validates 0.5<=alpha<=1.0, batch sqrt LR transfer, and QK-Norm requirement",
        "t17.scaling.complete_d_p",
    )

    # 3c. Complete Scion (spectral/operator-norm LMO depth-wise transfer)
    sc_ok = validate_complete_scaling(
        {
            "base_depth": 4, "target_depth": 32, "base_width": 256, "target_width": 1024,
            "alpha": 1.0, "norm_type": "spectral", "constrained": True, "weight_decay": 0.0,
            "radius": 1.0, "base_hidden_lr": 2e-2, "target_hidden_lr": 2e-2,
        },
        mode="complete_scion",
    )
    sc_bad_wd = validate_complete_scaling(
        {"base_depth": 4, "target_depth": 32, "alpha": 1.0, "norm_type": "spectral", "constrained": True, "weight_decay": 0.1},
        mode="complete_scion",
    )
    sc_bad_norm = validate_complete_scaling({"base_depth": 4, "target_depth": 32, "alpha": 1.0}, mode="complete_scion")
    s.check(
        sc_ok["ok"] is True
        and sc_bad_wd["ok"] is False and any("weight_decay" in x for x in sc_bad_wd["issues"])
        and sc_bad_norm["ok"] is False and any("norm_type" in x for x in sc_bad_norm["issues"]),
        "Complete Scion validates spectral/LMO norm_type, depth-wise LR transfer, and blocks extra decoupled WD",
        "t17.scaling.complete_scion",
    )

    # 3d. Geometry partitioning & Dion3 / Muon / MuonH config validation
    shapes = {
        "transformer.wte.weight": [50257, 768],
        "transformer.wpe.weight": [1024, 768],
        "blocks.0.attn.q_proj.weight": [768, 768],
        "blocks.0.mlp.fc1.weight": [3072, 768],
        "blocks.0.ln1.weight": [768],
        "blocks.0.ln1.bias": [768],
        "lm_head.weight": [50257, 768],
    }
    part = partition_params_by_geometry(shapes)

    muon_ok = validate_dion_muon_config(
        {"optimizer": "muon", "rms_scale": 0.2, "weight_decay": 0.01, "muon_params": part["muon_params"]},
        param_shapes=shapes,
    )
    muonh_ok = validate_dion_muon_config(
        {"optimizer": "muonh", "adjust_lr_fn": "match_rms_adamw", "weight_decay": 0.0, "muon_params": part["muon_params"]},
        param_shapes=shapes,
    )
    muonh_bad_wd = validate_dion_muon_config(
        {"optimizer": "muonh", "adjust_lr_fn": "match_rms_adamw", "weight_decay": 0.05},
        param_shapes=shapes,
    )
    dion3_ok = validate_dion_muon_config(
        {"optimizer": "dion3", "rms_scale": 0.2, "rank_fraction": 0.25, "error_feedback": True, "dion_params": part["muon_params"]},
        param_shapes=shapes,
    )
    dion3_no_ef = validate_dion_muon_config(
        {"optimizer": "dion3", "rms_scale": 0.2, "rank_fraction": 0.25, "error_feedback": False},
        param_shapes=shapes,
    )
    bad_routing = validate_dion_muon_config(
        {
            "optimizer": "muon",
            "rms_scale": 0.2,
            "muon_params": ["blocks.0.attn.q_proj.weight", "transformer.wte.weight", "lm_head.weight", "blocks.0.ln1.weight"],
        },
        param_shapes=shapes,
    )
    s.check(
        part["matrix_2d"] == ["blocks.0.attn.q_proj.weight", "blocks.0.mlp.fc1.weight"]
        and set(part["embed_head"]) == {"transformer.wte.weight", "transformer.wpe.weight", "lm_head.weight"}
        and set(part["vector_1d"]) == {"blocks.0.ln1.weight", "blocks.0.ln1.bias"}
        and muon_ok["ok"] is True and muonh_ok["ok"] is True and dion3_ok["ok"] is True
        and muonh_bad_wd["ok"] is False and any("frobenius" in x.lower() for x in muonh_bad_wd["issues"])
        and dion3_no_ef["ok"] is False and any("error_feedback" in x for x in dion3_no_ef["issues"])
        and bad_routing["ok"] is False and len(bad_routing["misrouted_params"]) == 3,
        "partition_params_by_geometry & validate_dion_muon_config validate Muon/MuonH/Dion3 and block embed/lm_head/1D misrouting",
        "t17.scaling.geometry_and_dion_muon",
    )


def test_cli_entrypoints(s: kitlib.Suite) -> None:
    print("== 4. CLI Entrypoints (`nn closure`, `nn determinism-check`, `nn eval-import`, `nn rescore`, `nn scaling`) ==")
    with tempfile.TemporaryDirectory(prefix="nn-t17-cli-") as td:
        d = Path(td)
        (d / "app.py").write_text("x = 1\n", encoding="utf-8")
        rc_c, out_c, _ = _run_cli(main_closure, ["--root", str(d), "--tier", "dev-fast", "--json"])
        c_obj = json.loads(out_c) if rc_c == 0 else {}

        ba_p = d / "ba.json"
        bb_p = d / "bb.json"
        ba_p.write_text(json.dumps([{"step": 1, "sample_ids": [1, 2]}]), encoding="utf-8")
        bb_p.write_text(json.dumps([{"step": 1, "sample_ids": [1, 2]}]), encoding="utf-8")
        rc_d, out_d, _ = _run_cli(main_determinism, ["elastic", "--batches-a", str(ba_p), "--batches-b", str(bb_p), "--json"])
        d_obj = json.loads(out_d) if rc_d == 0 else {}

        gk_p = d / "gk.json"
        gk_p.write_text(json.dumps({"checks": [{"name": "c1", "passed": True, "pass_rate": 1.0}]}), encoding="utf-8")
        rc_i, out_i, _ = _run_cli(main_import, ["--format", "giskard", str(gk_p), "--json"])
        i_obj = json.loads(out_i) if rc_i == 0 else {}

        rdir = d / "runs" / "r1"
        rdir.mkdir(parents=True)
        (rdir / "eval_traces.jsonl").write_text(json.dumps({"id": "1", "score": 1.0}) + "\n", encoding="utf-8")
        vf = d / "v.py"
        vf.write_text("import json; print(json.dumps({'items': [{'id': '1', 'score': 1.0}]}))\n", encoding="utf-8")
        rc_r, out_r, _ = _run_cli(
            main_rescore,
            [str(rdir), "--root", str(d), "--verifier", sys.executable, str(vf), "{traces}", "--no-anchor", "--json"],
        )
        r_obj = json.loads(out_r) if rc_r == 0 else {}

        sc_p = d / "scaling.json"
        sc_p.write_text(json.dumps({
            "base_depth": 2, "target_depth": 8, "alpha": 1.0, "qk_norm": True,
            "optimizer": "dion3", "rms_scale": 0.2, "rank_fraction": 0.25, "error_feedback": True,
        }), encoding="utf-8")
        rc_s, out_s, _ = _run_cli(scaling_main, ["--config", str(sc_p), "--mode", "complete_d_p", "--check-optimizer", "--json"])
        s_obj = json.loads(out_s) if rc_s == 0 else {}

        s.check(
            rc_c == 0 and c_obj.get("schema") == CLOSURE_SCHEMA
            and rc_d == 0 and d_obj.get("determinism_tier") == "bit_exact"
            and rc_i == 0 and i_obj.get("schema") == EVAL_ENVELOPE_SCHEMA
            and rc_r == 0 and r_obj.get("exact_reproduction") is True
            and rc_s == 0 and s_obj.get("ok") is True,
            "All 5 v7 CLI entrypoints return exit 0 with valid canonical JSON",
            "t17.cli.all_five_entrypoints",
        )


def main() -> int:
    s = kitlib.Suite("tier17_v7_determinism_eval_scaling")
    test_determinism_and_closure(s)
    test_eval_bridge_and_rescore(s)
    test_scaling_and_optimizers(s)
    test_cli_entrypoints(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
