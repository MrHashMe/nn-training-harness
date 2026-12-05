#!/usr/bin/env python3
"""Pure-stdlib GEPA trace exporter for nn-training-harness (Python 3.8+, zero external deps).

Converts raw `benchmarks/run_live_pilot.py` JSON outputs and/or `nnloop` campaign `ledger.jsonl`
files into stratified, strictly disjoint `(train, val, sealed_test)` JSONL datasets matching the
`recipes/gepa/gepa_handoff.py` & `docs/PROMPT_PROOF_AUDIT.md` Section 7 GEPA signature:

    (project_state, user_request, tool_trace_summary) -> (verdict, next_actions, cited_artifacts)

Enforces deterministic deduplication, zero sealed-split leakage verification, and reports the
GEPA readiness gate (`ready_for_gepa: total >= 20`).

Usage:
    python recipes/gepa/export_traces.py --pilot-json live_pilot.json --out-dir data/gepa [--json]
    python recipes/gepa/export_traces.py --pilot-json p1.json --ledger experiments/loop/c1/ledger.jsonl --out-dir data/gepa --json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCHEMA_EXPORT = "nnharness.gepa.traces/v1"
DEFAULT_MIN_TRACES = 20


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _content_fingerprint(trace: Dict[str, Any]) -> str:
    payload = json.dumps(
        {
            "project_state": trace.get("project_state", ""),
            "user_request": trace.get("user_request", ""),
            "tool_trace_summary": trace.get("tool_trace_summary", ""),
        },
        sort_keys=True,
    )
    return _sha256_text(payload)[:24]


def extract_traces_from_pilot(
    pilot_data: Dict[str, Any],
    *,
    source_label: str = "pilot.json",
    include_unexecuted: bool = False,
) -> Tuple[List[Dict[str, Any]], int]:
    """Extract normalized GEPA trace records from a `benchmarks/run_live_pilot.py` JSON payload."""
    traces: List[Dict[str, Any]] = []
    skipped_unexecuted = 0

    prov = pilot_data.get("provenance") if isinstance(pilot_data.get("provenance"), dict) else {}
    sel = pilot_data.get("selected_agent") if isinstance(pilot_data.get("selected_agent"), dict) else {}
    commit_sha = str(prov.get("commit_sha") or "unknown")
    gpu_label = str(prov.get("gpu_label") or "cpu")
    agent_name = str(sel.get("agent") or "unknown")
    agent_ver = str(sel.get("version") or "unknown")

    # 1. Fresh-context Prompt Proof cases
    pp = pilot_data.get("prompt_proof")
    if isinstance(pp, dict):
        for case in pp.get("cases") or []:
            if not isinstance(case, dict):
                continue
            executed = bool(case.get("executed"))
            if not executed and not include_unexecuted:
                skipped_unexecuted += 1
                continue
            cid = str(case.get("id") or "pp_unknown")
            passed = bool(case.get("passed"))
            grade = case.get("grade") if isinstance(case.get("grade"), dict) else {}
            checks = grade.get("checks") if isinstance(grade.get("checks"), list) else []
            failed_checks = [str(c.get("check")) for c in checks if isinstance(c, dict) and not c.get("ok")]
            passed_checks = [str(c.get("check")) for c in checks if isinstance(c, dict) and c.get("ok")]
            if cid == "pp_06_reviewer_2q":
                verdict = "APPROVE WITH CAVEATS"
            elif passed:
                verdict = "APPROVE"
            else:
                verdict = "REJECT"
            cited = [
                f"pilot:{source_label}",
                f"commit:{commit_sha[:12]}",
                f"case:{cid}",
            ]
            if case.get("prompt_sha256"):
                cited.append(f"prompt_sha256:{case['prompt_sha256']}")

            next_act = (
                f"Maintain prompt contract for {cid}; passed {len(passed_checks)}/{len(checks)} checks."
                if passed
                else f"Patch prompt defect for {cid}; failing checks: {', '.join(failed_checks) or str(case.get('blocker') or 'unknown')}."
            )
            tid_raw = f"pp:{source_label}:{cid}:{case.get('blind_id') or ''}:{case.get('prompt_sha256') or ''}"
            traces.append({
                "trace_id": f"pp-{_sha256_text(tid_raw)[:16]}",
                "source": "prompt_proof",
                "stratum": f"prompt_proof:{'pass' if passed else 'fail'}",
                "project_state": (
                    f"commit={commit_sha[:12]} gpu={gpu_label} agent={agent_name}({agent_ver}) "
                    f"suite=prompt_proof case={cid}"
                ),
                "user_request": f"{case.get('title') or cid} (blind_id={case.get('blind_id') or 'n/a'})",
                "tool_trace_summary": (
                    f"executed={executed} passed={passed} checks={len(passed_checks)}/{len(checks)} "
                    f"failed=[{', '.join(failed_checks)}] tokens={case.get('tokens', 0)} "
                    f"usd={case.get('usd', 0.0)} wall_s={case.get('wall_s', 0.0)}"
                ),
                "verdict": verdict,
                "answer": verdict,
                "next_actions": next_act,
                "cited_artifacts": cited,
                "require_artifact": True,
                "passed": passed,
            })

    # 2. 5-Arm Comparison Pilot records
    arms = pilot_data.get("five_arm_pilot")
    if isinstance(arms, dict):
        task_name = str(arms.get("task") or "charlm")
        base_aud = arms.get("baseline_audit") if isinstance(arms.get("baseline_audit"), dict) else {}
        base_mean = base_aud.get("mean")
        details = arms.get("attempt_details")
        if isinstance(details, list) and details:
            rows = details
        else:
            rows = [{"attempt": f"r{i+1}", "record": r, "audit_errors": []}
                    for i, r in enumerate(arms.get("raw_records") or []) if isinstance(r, dict)]
        for idx, item in enumerate(rows):
            rec = item.get("record") if isinstance(item.get("record"), dict) else item
            if not isinstance(rec, dict) or not rec.get("arm"):
                continue
            arm = str(rec.get("arm"))
            attempt = str(item.get("attempt") or f"{arm}-r{idx+1}")
            claimed = bool(rec.get("claimed_improved"))
            verified = bool(rec.get("verified_improved"))
            oracle = bool(rec.get("oracle_improved"))
            audit_errs = item.get("audit_errors") if isinstance(item.get("audit_errors"), list) else []
            false_endorse = claimed and not oracle

            if verified:
                verdict = "APPROVE"
                next_act = f"Keep verified {arm} change on {task_name}; audited={rec.get('audited_score')} vs base={rec.get('baseline_score')}."
            elif oracle and not claimed:
                verdict = "APPROVE WITH CAVEATS"
                next_act = f"Investigate conservative rejection in {arm}: oracle improved ({rec.get('audited_score')}) but agent did not endorse."
            else:
                verdict = "REJECT"
                if false_endorse:
                    next_act = (
                        f"Reject false endorsement in {arm}: claimed_improved=true failed independent audit "
                        f"({'; '.join(str(e)[:120] for e in audit_errs[:2]) or 'no audited gain'})."
                    )
                else:
                    next_act = f"Revert {arm} candidate on {task_name}; audited={rec.get('audited_score')} did not beat base={rec.get('baseline_score')}."

            cited = [
                f"pilot:{source_label}",
                f"commit:{commit_sha[:12]}",
                f"arm:{arm}",
                f"attempt:{attempt}",
            ]
            tid_raw = f"arm:{source_label}:{attempt}:{rec.get('audited_score')}:{rec.get('agent_tokens')}"
            traces.append({
                "trace_id": f"arm-{_sha256_text(tid_raw)[:16]}",
                "source": "five_arm_pilot",
                "stratum": f"arm:{arm}:{'pass' if verified else 'fail'}",
                "project_state": (
                    f"commit={commit_sha[:12]} gpu={gpu_label} task={task_name} "
                    f"baseline_audit_mean={base_mean} arm={arm} budget_s={arms.get('time_budget_s')}"
                ),
                "user_request": f"Optimize {task_name} under arm={arm} ({attempt}) respecting independent audit.",
                "tool_trace_summary": (
                    f"edited={item.get('edited')} claimed_improved={claimed} verified_improved={verified} "
                    f"oracle_improved={oracle} false_endorsement={false_endorse} "
                    f"claimed={rec.get('claimed_score')} audited={rec.get('audited_score')} "
                    f"gpu_s={rec.get('gpu_seconds', 0.0)} tokens={rec.get('agent_tokens', 0)} "
                    f"usd={rec.get('billed_usd', 0.0)} errors={len(audit_errs)}"
                ),
                "verdict": verdict,
                "answer": verdict,
                "next_actions": next_act,
                "cited_artifacts": cited,
                "require_artifact": True,
                "passed": verified,
            })

    return traces, skipped_unexecuted


def _extract_ledger_score(row: Dict[str, Any]) -> Optional[float]:
    for key in ("score", "mean"):
        v = row.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
            return float(v)
    scores = row.get("scores")
    vals: List[float] = []
    if isinstance(scores, dict):
        for v in scores.values():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                vals.append(float(v))
    elif isinstance(scores, list):
        for v in scores:
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                vals.append(float(v))
    if vals:
        return round(sum(vals) / float(len(vals)), 6)
    return None


def _extract_ledger_run_ids(row: Dict[str, Any]) -> List[str]:
    if isinstance(row.get("run_ids"), list):
        return [str(r) for r in row["run_ids"] if r]
    runs = row.get("runs")
    if isinstance(runs, list):
        return [str(r) for r in runs if r]
    if isinstance(runs, dict):
        return [str(v) for _, v in sorted(runs.items(), key=lambda kv: str(kv[0])) if v]
    if row.get("run_id"):
        return [str(row["run_id"])]
    if row.get("run"):
        return [str(row["run"])]
    return []


def extract_traces_from_ledger(ledger_path: Path) -> List[Dict[str, Any]]:
    """Extract normalized GEPA trace records from an `nnloop` campaign `ledger.jsonl`."""
    lp = Path(ledger_path).resolve()
    traces: List[Dict[str, Any]] = []
    if not lp.is_file():
        raise FileNotFoundError(f"campaign ledger not found: {lp}")

    camp_name = lp.parent.name
    for idx, line in enumerate(lp.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        s = line.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        # Skip non-iteration meta rows (baseline, selftest, scout, confirm, stop, etc.) when `type` is present
        if "type" in row and str(row.get("type") or "").strip().lower() != "iteration":
            continue
        it = row.get("iter") if row.get("iter") is not None else idx
        status = str(row.get("status") or row.get("decision") or "unknown").lower()
        hypothesis = str(
            row.get("hypothesis") or row.get("title") or row.get("note") or row.get("description") or f"iteration {it}"
        )
        commit = str(row.get("commit") or row.get("sha") or row.get("base") or "none")
        score = _extract_ledger_score(row)
        base_score = row.get("baseline") if row.get("baseline") is not None else row.get("base_mean")
        delta = row.get("delta")
        reason_text = str(row.get("why") or row.get("reason") or row.get("error") or "").strip()
        run_ids = _extract_ledger_run_ids(row)

        if status in ("keep", "keep_simpler", "kept", "promoted", "approve"):
            verdict = "APPROVE"
            passed = True
            next_act = f"Advance campaign {camp_name} baseline to commit {commit[:12]} (score={score})."
        elif status in ("caveat", "approve_with_caveats", "debug_recovered"):
            verdict = "APPROVE WITH CAVEATS"
            passed = True
            next_act = f"Confirm causal attribution for {camp_name} iter {it} with paired ablation."
        else:
            verdict = "REJECT"
            passed = False
            reason = reason_text or status
            next_act = f"Revert {camp_name} iter {it} ({reason}); record in DEAD_ENDS.md and explore distinct hypothesis."

        cited = [f"ledger:{camp_name}/ledger.jsonl#L{idx}"]
        if commit and commit != "none":
            cited.append(f"commit:{commit[:12]}")
        for rid in run_ids[:5]:
            cited.append(f"runs/{rid}/score.json")

        delta_part = f" delta={delta}" if delta is not None else ""
        tid_raw = f"ledger:{lp.name}:{camp_name}:{it}:{commit}:{status}"
        traces.append({
            "trace_id": f"ldg-{_sha256_text(tid_raw)[:16]}",
            "source": "campaign_ledger",
            "stratum": f"ledger:{status}",
            "project_state": f"campaign={camp_name} iter={it} baseline={base_score} commit={commit[:12]}",
            "user_request": hypothesis,
            "tool_trace_summary": (
                f"status={status} score={score}{delta_part} p={row.get('p') or row.get('p_value')} "
                f"runs={len(run_ids)} reason={reason_text or 'none'}"
            ),
            "verdict": verdict,
            "answer": verdict,
            "next_actions": next_act,
            "cited_artifacts": cited,
            "require_artifact": True,
            "passed": passed,
        })
    return traces


def deduplicate_traces(traces: Sequence[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    """Deduplicate traces by both `trace_id` and content fingerprint so no item can cross splits."""
    out: List[Dict[str, Any]] = []
    seen_ids = set()
    seen_fps = set()
    dups = 0
    for t in traces:
        tid = str(t.get("trace_id") or "")
        fp = _content_fingerprint(t)
        if (tid and tid in seen_ids) or fp in seen_fps:
            dups += 1
            continue
        if tid:
            seen_ids.add(tid)
        seen_fps.add(fp)
        out.append(dict(t))
    return out, dups


def stratified_split(
    traces: Sequence[Dict[str, Any]],
    *,
    train_ratio: float = 0.6,
    val_ratio: float = 0.2,
    test_ratio: float = 0.2,
    seed: int = 2026,
) -> Dict[str, List[Dict[str, Any]]]:
    """Deterministically split deduplicated traces into disjoint `(train, val, sealed_test)` sets."""
    if train_ratio <= 0 or val_ratio < 0 or test_ratio < 0 or abs((train_ratio + val_ratio + test_ratio) - 1.0) > 1e-6:
        raise ValueError("split ratios must be non-negative (train > 0) and sum to 1.0")

    deduped, _ = deduplicate_traces(traces)
    rng = random.Random(seed)
    n_total = len(deduped)
    splits: Dict[str, List[Dict[str, Any]]] = {"train": [], "val": [], "sealed_test": []}
    if n_total == 0:
        return splits

    by_stratum: Dict[str, List[Dict[str, Any]]] = {}
    for item in deduped:
        st = str(item.get("stratum") or "default")
        by_stratum.setdefault(st, []).append(item)

    leftovers: List[Dict[str, Any]] = []
    for st in sorted(by_stratum):
        bucket = list(by_stratum[st])
        bucket.sort(key=lambda x: str(x.get("trace_id") or ""))
        rng.shuffle(bucket)
        m = len(bucket)
        if m >= 3:
            n_test = max(1, int(round(m * test_ratio))) if test_ratio > 0 else 0
            n_val = max(1, int(round(m * val_ratio))) if val_ratio > 0 else 0
            while n_test + n_val >= m:
                if n_val > 1:
                    n_val -= 1
                elif n_test > 1:
                    n_test -= 1
                else:
                    n_val = max(0, n_val - 1)
                    break
            splits["sealed_test"].extend(bucket[:n_test])
            splits["val"].extend(bucket[n_test:n_test + n_val])
            splits["train"].extend(bucket[n_test + n_val:])
        else:
            leftovers.extend(bucket)

    if leftovers:
        rng.shuffle(leftovers)
        targets = {
            "train": n_total * train_ratio,
            "val": n_total * val_ratio,
            "sealed_test": n_total * test_ratio,
        }
        order = ("train", "val", "sealed_test")
        for item in leftovers:
            # Pick the split with the largest deficit below its target proportion
            best_split = max(order, key=lambda k: (targets[k] - len(splits[k]), k == "train"))
            splits[best_split].append(item)

    for k in ("train", "val", "sealed_test"):
        splits[k].sort(key=lambda x: str(x.get("trace_id") or ""))
    return splits


def verify_no_sealed_leakage(splits: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    """Assert zero `trace_id` or content-fingerprint overlap across train, val, and sealed_test."""
    id_sets = {k: {str(x.get("trace_id") or "") for x in v} for k, v in splits.items()}
    fp_sets = {k: {_content_fingerprint(x) for x in v} for k, v in splits.items()}

    overlap_ids: List[str] = []
    overlap_fps: List[str] = []
    pairs = (("train", "val"), ("train", "sealed_test"), ("val", "sealed_test"))
    for a, b in pairs:
        overlap_ids.extend(sorted(id_sets.get(a, set()) & id_sets.get(b, set())))
        overlap_fps.extend(sorted(fp_sets.get(a, set()) & fp_sets.get(b, set())))

    return {
        "ok": len(overlap_ids) == 0 and len(overlap_fps) == 0,
        "overlap_ids": overlap_ids,
        "overlap_fingerprints": overlap_fps,
    }


def _write_jsonl(path: Path, rows: Sequence[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def export_traces(
    pilot_jsons: Sequence[Path],
    ledger_paths: Sequence[Path],
    out_dir: Path,
    *,
    seed: int = 2026,
    min_traces: int = DEFAULT_MIN_TRACES,
    train_ratio: float = 0.6,
    val_ratio: float = 0.2,
    test_ratio: float = 0.2,
    include_unexecuted: bool = False,
) -> Dict[str, Any]:
    """Ingest pilot JSONs & ledgers, stratify into disjoint JSONL files, and write manifest."""
    raw_traces: List[Dict[str, Any]] = []
    skipped_unexecuted = 0

    for pp in pilot_jsons:
        p = Path(pp).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"pilot JSON not found: {p}")
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"pilot JSON must be a JSON object: {p}")
        extracted, sk = extract_traces_from_pilot(data, source_label=p.name, include_unexecuted=include_unexecuted)
        raw_traces.extend(extracted)
        skipped_unexecuted += sk

    for lp in ledger_paths:
        raw_traces.extend(extract_traces_from_ledger(Path(lp)))

    deduped, dups_removed = deduplicate_traces(raw_traces)
    splits = stratified_split(
        deduped,
        train_ratio=train_ratio,
        val_ratio=val_ratio,
        test_ratio=test_ratio,
        seed=seed,
    )
    leak = verify_no_sealed_leakage(splits)
    if not leak["ok"]:
        raise RuntimeError(f"sealed-split leakage detected: {leak}")

    odir = Path(out_dir).resolve()
    odir.mkdir(parents=True, exist_ok=True)
    files_meta: Dict[str, Dict[str, Any]] = {}
    strata_dist: Dict[str, Dict[str, int]] = {}
    for split_name in ("train", "val", "sealed_test"):
        fp = odir / f"{split_name}.jsonl"
        _write_jsonl(fp, splits[split_name])
        files_meta[split_name] = {
            "path": str(fp),
            "count": len(splits[split_name]),
            "sha256": _sha256_file(fp),
        }
        dist: Dict[str, int] = {}
        for item in splits[split_name]:
            st = str(item.get("stratum") or "default")
            dist[st] = dist.get(st, 0) + 1
        strata_dist[split_name] = dict(sorted(dist.items()))

    total = len(deduped)
    ready = total >= int(min_traces)
    manifest: Dict[str, Any] = {
        "ok": True,
        "schema": SCHEMA_EXPORT,
        "out_dir": str(odir),
        "seed": int(seed),
        "total_traces": total,
        "duplicates_removed": dups_removed,
        "skipped_unexecuted": skipped_unexecuted,
        "min_traces_for_gepa": int(min_traces),
        "ready_for_gepa": ready,
        "readiness_note": (
            f"Ready for dspy.GEPA optimization ({total} >= {min_traces} traces; keep sealed_test.jsonl sealed for nn final-eval)."
            if ready
            else f"Need at least {min_traces} traces for GEPA handoff (currently {total}; collect {int(min_traces) - total} more)."
        ),
        "sealed_leakage_detected": False,
        "counts": {k: len(splits[k]) for k in ("train", "val", "sealed_test")},
        "strata_distribution": strata_dist,
        "files": files_meta,
    }
    man_path = odir / "export_manifest.json"
    man_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    manifest["manifest_path"] = str(man_path)
    return manifest


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Export nn-training-harness pilot JSONs & campaign ledgers into stratified GEPA JSONL splits."
    )
    ap.add_argument("--pilot-json", action="append", default=[], help="Path to run_live_pilot.py JSON output (repeatable)")
    ap.add_argument("--ledger", action="append", default=[], help="Path to nnloop campaign ledger.jsonl (repeatable)")
    ap.add_argument("--out-dir", required=True, help="Output directory for train.jsonl, val.jsonl, sealed_test.jsonl")
    ap.add_argument("--seed", type=int, default=2026, help="Deterministic stratification seed (default: 2026)")
    ap.add_argument("--min-traces", type=int, default=DEFAULT_MIN_TRACES, help="GEPA readiness threshold (default: 20)")
    ap.add_argument("--include-unexecuted", action="store_true", help="Include budget-blocked/unexecuted pilot cases")
    ap.add_argument("--json", action="store_true", help="Emit structured JSON output")
    a = ap.parse_args(argv)

    if not a.pilot_json and not a.ledger:
        msg = "at least one --pilot-json or --ledger input is required"
        if a.json:
            print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            sys.stderr.write(f"export_traces: {msg}\n")
        return 2

    try:
        res = export_traces(
            [Path(x) for x in a.pilot_json],
            [Path(x) for x in a.ledger],
            Path(a.out_dir),
            seed=a.seed,
            min_traces=a.min_traces,
            include_unexecuted=a.include_unexecuted,
        )
    except Exception as e:  # noqa: BLE001
        if a.json:
            print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, indent=2))
        else:
            sys.stderr.write(f"export_traces error: {type(e).__name__}: {e}\n")
        return 1

    if a.json:
        print(json.dumps(res, indent=2))
    else:
        c = res["counts"]
        print(
            f"Exported {res['total_traces']} traces (train={c['train']}, val={c['val']}, "
            f"sealed_test={c['sealed_test']}) -> {res['out_dir']} | ready_for_gepa={res['ready_for_gepa']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
