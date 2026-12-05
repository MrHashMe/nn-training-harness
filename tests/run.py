#!/usr/bin/env python3
"""Pure-stdlib parallel test runner for nn-training-harness (Python 3.8+, zero dependencies).

Usage:
    python tests/run.py                       # run quick tier
    python tests/run.py --tier full           # run every test suite
    python tests/run.py --group tier1         # filter suites by substring
    python tests/run.py -j 4                  # run up to 4 suites in parallel
    python tests/run.py --json-out out.json   # write machine-readable summary
    python tests/run.py --list                # list available suites and tiers
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

TESTS_DIR = Path(__file__).resolve().parent
KIT = TESTS_DIR.parent

# (suite_name, filename, tiers, timeout_s)
SUITES = [
    ("runlog", "test_runlog_units.py", ("quick", "full"), 120),
    ("tier0", "test_tier0_fixes.py", ("quick", "full"), 180),
    ("tier1", "test_tier1_integrity.py", ("quick", "full"), 240),
    ("tier2", "test_tier2_evidence.py", ("quick", "full"), 240),
    ("tier3", "test_tier3_lifecycle.py", ("quick", "full"), 240),
    ("prompt_proof", "test_prompt_proof.py", ("quick", "full"), 120),
    ("tier5", "test_tier5_search_recipes.py", ("quick", "full"), 420),
    ("tier6_v3_integrity", "test_tier6_v3_integrity.py", ("quick", "full"), 240),
    ("tier7_v3_control", "test_tier7_v3_control.py", ("quick", "full"), 240),
    ("tier8_v3_search", "test_tier8_v3_search.py", ("quick", "full"), 240),
    ("tier9_v3_scale", "test_tier9_v3_scale.py", ("quick", "full"), 240),
    ("tier10_v4_epistemic_signing", "test_tier10_v4_epistemic_signing.py", ("quick", "full"), 240),
    ("tier11_v5_vaccine_parsimony", "test_tier11_v5_vaccine_parsimony.py", ("quick", "full"), 240),
    ("tier12_v5_cache_traces_ui", "test_tier12_v5_cache_traces_ui.py", ("quick", "full"), 240),
    ("tier13_v5_adaevolve_rpm", "test_tier13_v5_adaevolve_rpm.py", ("quick", "full"), 240),
    ("tier14_v5_templates_rlexport", "test_tier14_v5_templates_rlexport.py", ("quick", "full"), 240),
    ("tier15_v7_audit_ckpt", "test_tier15_v7_audit_ckpt.py", ("quick", "full"), 240),
    ("tier16_v7_telemetry_mirrors", "test_tier16_v7_telemetry_mirrors.py", ("quick", "full"), 240),
    ("tier17_v7_determinism_eval_scaling", "test_tier17_v7_determinism_eval_scaling.py", ("quick", "full"), 240),
    ("tier18_v7_compliance_recipes", "test_tier18_v7_compliance_recipes.py", ("quick", "full"), 240),
    ("schema_registry", "test_schema_registry.py", ("quick", "full"), 120),
    ("radar", "test_radar.py", ("quick", "full"), 240),
    ("v8_science_diagnostics", "test_v8_science_diagnostics.py", ("quick", "full"), 240),
    ("v8_ux_mcp_cli", "test_v8_ux_mcp_cli.py", ("quick", "full"), 240),
    ("v8_1_competitive_leap", "test_v8_1_competitive_leap.py", ("quick", "full"), 240),
    ("v9_apex", "test_v9_apex_suite.py", ("quick", "full"), 240),
    ("tcb_boundary", "test_tcb_boundary.py", ("quick", "full"), 120),
    ("v9_2_vanguard", "test_v9_2_vanguard_suite.py", ("quick", "full"), 240),
    ("review_fixes", "test_review_fixes.py", ("quick", "full"), 240),
    ("ports", "test_ports.py", ("quick", "full"), 300),
    ("guard_live", "test_guard_live.py", ("full",), 360),
    ("remote", "test_remote.py", ("full",), 360),
    ("benchmarks", "test_benchmarks.py", ("full",), 420),
    ("loop", "test_loop.py", ("full",), 1800),
    ("kit", "test_kit.py", ("full",), 1200),
]


def run_one(name: str, filename: str, timeout_s: int, py: str) -> Dict[str, Any]:
    path = TESTS_DIR / filename
    if not path.is_file():
        return {"suite": name, "file": filename, "status": "missing", "returncode": None, "elapsed_s": 0.0, "output": ""}
    t0 = time.monotonic()
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    try:
        r = subprocess.run([py, str(path)], cwd=str(KIT), capture_output=True, text=True, timeout=timeout_s, env=env)
        elapsed = round(time.monotonic() - t0, 2)
        out = r.stdout[-4000:] + ("\nSTDERR (tail):\n" + r.stderr[-1200:] if r.stderr else "")
        return {
            "suite": name,
            "file": filename,
            "status": "pass" if r.returncode == 0 else "fail",
            "returncode": r.returncode,
            "elapsed_s": elapsed,
            "output": out,
        }
    except subprocess.TimeoutExpired as e:
        elapsed = round(time.monotonic() - t0, 2)
        return {
            "suite": name,
            "file": filename,
            "status": "timeout",
            "returncode": -1,
            "elapsed_s": elapsed,
            "output": f"TIMEOUT after {timeout_s}s\n" + str(e.stdout or "")[-1500:],
        }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Pure-stdlib test runner for nn-training-harness.")
    ap.add_argument("--tier", choices=("quick", "full"), default="quick")
    ap.add_argument("--group", help="comma-separated substring filter on suite names")
    ap.add_argument("-j", "--jobs", type=int, default=1, help="parallel workers (default 1)")
    ap.add_argument("--python", default=sys.executable, help="Python executable to run suites with")
    ap.add_argument("--json-out", help="write machine-readable JSON summary to path")
    ap.add_argument("--list", action="store_true", help="list matching suites and exit")
    ap.add_argument("--verbose", "-v", action="store_true", help="print full output even for passing suites")
    a = ap.parse_args(argv)

    filters = [x.strip().lower() for x in (a.group or "").split(",") if x.strip()]
    selected = []
    for name, fn, tiers, timeout_s in SUITES:
        if not (TESTS_DIR / fn).is_file():
            continue
        if not filters and a.tier not in tiers:
            continue
        if filters and not any(f in name.lower() or f in fn.lower() for f in filters):
            continue
        selected.append((name, fn, timeout_s))

    if a.list:
        for name, fn, timeout_s in selected:
            print(f"{name:16s} {fn:32s} timeout={timeout_s}s")
        return 0

    if not selected:
        print("No matching test suites found.")
        return 2

    t0 = time.monotonic()
    results: List[Dict[str, Any]] = []
    workers = max(1, min(a.jobs, len(selected)))
    print(f"Running {len(selected)} suite(s) [tier={a.tier}, jobs={workers}, python={a.python}]...", flush=True)
    if workers == 1:
        for name, fn, timeout_s in selected:
            res = run_one(name, fn, timeout_s, a.python)
            results.append(res)
            tag = res["status"].upper()
            print(f"  [{tag:7s}] {name:16s} ({res['elapsed_s']:6.2f}s)", flush=True)
            if res["status"] != "pass" or a.verbose:
                print(res["output"][-3000:], flush=True)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(run_one, name, fn, timeout_s, a.python): name for name, fn, timeout_s in selected}
            for fut in concurrent.futures.as_completed(futs):
                res = fut.result()
                results.append(res)
                tag = res["status"].upper()
                print(f"  [{tag:7s}] {res['suite']:16s} ({res['elapsed_s']:6.2f}s)", flush=True)
                if res["status"] != "pass" or a.verbose:
                    print(res["output"][-3000:], flush=True)

    total_s = round(time.monotonic() - t0, 2)
    passed = sum(1 for r in results if r["status"] == "pass")
    failed = [r for r in results if r["status"] != "pass"]
    print(f"\nSUMMARY: {passed}/{len(results)} suites passed in {total_s}s")
    if a.json_out:
        summary = {
            "ok": len(failed) == 0,
            "tier": a.tier,
            "elapsed_s": total_s,
            "passed": passed,
            "total": len(results),
            "suites": [{k: v for k, v in r.items() if k != "output"} for r in results],
        }
        Path(a.json_out).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
