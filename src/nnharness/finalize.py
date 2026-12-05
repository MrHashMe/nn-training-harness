"""Verified delivery & attested PR generation (`nn finalize`).

Fail-closed finalization workflow:
1. Refuses immediately if `.claude/state/tamper.json` exists or integrity verification fails.
2. Collects verified baseline vs. candidate metrics (preferring independent `score.json`
   over trainer-reported `result.json`), runs `decide.py` statistical comparison / CI,
   inspects Stage 4 export parity (`export_check.json`), hash-chain tip SHA, commit
   diffstat, and `FailureMemory` negative results (`DEAD_ENDS`).
3. Renders `PR_SUMMARY.md` + `attestation.json`.
4. In non-dry-run mode, creates a clean branch `nn/final-<name>-<shortsha>` from
   `base_branch` applying only verified commit(s) via an isolated temporary worktree
   without ever mutating `main` or the active working tree.
5. With `create_pr=True` (and `dry_run=False`), calls `gh pr create --draft`
   (NEVER auto-merges).

Python 3.8+, pure standard library only.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ._common import iso_now as _iso
from .alerts import (
    extract_manifest_commit,
    load_config,
    path_is_sealed,
    read_json_safe,
    safe_git,
    unescape_git_path,
    verify_chain_readonly,
)
from .decide import CampaignAlphaLedger, decide_comparison, e_value_test
from .integrity import read_tamper, sha256_file
from .protection import detect_protection_level, protection_banner
from .score import score_run
from .search import FailureMemory
from .version import VERSION

SCHEMA_ATTESTATION = "nnharness.attestation/v1"
BRANCH_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{0,120}$")
_PROTECTED_FINALIZE_PATTERNS: Tuple[str, ...] = (
    ".claude/hooks/**",
    ".claude/nnharness/**",
    ".claude/skills/**",
    ".claude/sandbox/**",
    ".claude/nn-training.json",
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".claude/state/allowed_signers",
    ".claude/state/waivers.json",
    ".claude/state/waivers.json.sig",
    ".claude/state/audit-stack.json",
    ".claude/state/mirror-drift.json",
    ".claude/state/**",
    "experiments/data_manifest.json",
    ".agents/**",
    ".agent/**",
    ".gemini/settings.json",
    ".codex/hooks.json",
    ".codex/config.toml",
    ".cursor/hooks.json",
    ".cursor/mcp.json",
    ".mcp.json",
    ".env",
    ".env.*",
    "**/.env",
    "**/.env.*",
    "**/*_ed25519*",
    "**/*signing_key*",
    "**/*.pem",
    "**/*.key",
)


def _norm_rel_path(path: str) -> str:
    s = str(path or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s


def _match_path_pattern(path: str, pattern: str) -> bool:
    rel = _norm_rel_path(path)
    pat = _norm_rel_path(pattern)
    if not rel or not pat:
        return False
    if os.name == "nt" or sys.platform == "darwin":
        rel_c, pat_c = rel.lower(), pat.lower()
    else:
        rel_c, pat_c = rel, pat
    if pat_c.endswith("/**"):
        prefix = pat_c[:-3].rstrip("/")
        return rel_c == prefix or rel_c.startswith(prefix + "/")
    if "**/" in pat_c:
        head, tail = pat_c.split("**/", 1)
        if head:
            head_clean = head.rstrip("/")
            if not (rel_c == head_clean or rel_c.startswith(head_clean + "/")):
                return False
            sub = rel_c[len(head_clean) + 1 :] if rel_c.startswith(head_clean + "/") else ""
            if fnmatch.fnmatch(sub, tail) or ("/" in sub and fnmatch.fnmatch(sub.rsplit("/", 1)[-1], tail)):
                return True
            return False
        if fnmatch.fnmatch(rel_c, tail) or fnmatch.fnmatch(rel_c.rsplit("/", 1)[-1], tail):
            return True
    return fnmatch.fnmatch(rel_c, pat_c)


def _path_is_protected_for_finalize(path: str, cfg: Dict[str, Any]) -> bool:
    """Return True if `path` touches frozen_paths, harness hooks/config, agent configs, or .env*."""
    rel = _norm_rel_path(path)
    if not rel:
        return False
    base_name = rel.rsplit("/", 1)[-1].lower()
    if base_name == ".env" or base_name.startswith(".env."):
        return True
    for pat in _PROTECTED_FINALIZE_PATTERNS:
        if _match_path_pattern(rel, pat):
            return True
    for pat in (cfg.get("frozen_paths") or []):
        if isinstance(pat, str) and pat.strip() and _match_path_pattern(rel, pat):
            return True
    return False


def _detect_repo_name(root: Path) -> str:
    """Extract canonical `owner/repo` from origin remote when available, else directory name."""
    rc, out, _ = safe_git(root, "remote", "get-url", "origin")
    if rc == 0 and out.strip():
        url = out.strip().rstrip("/")
        if url.endswith(".git"):
            url = url[:-4]
        m = re.search(r"[:/]([^/:]+/[^/:]+)$", url)
        if m:
            return m.group(1)
    return root.name


def _load_anchored_scores(root: Path, runs_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Build a verified map of run_id -> anchored score record from `.claude/state/integrity.jsonl`.

    Only accepts `event == "score"` records whose `score_sha256` matches the live
    `runs/<run_id>/score.json` digest on disk with `ok=True`, finite `value`, and
    `constraints_ok != False`.
    """
    chain_p = root / ".claude" / "state" / "integrity.jsonl"
    if not chain_p.is_file():
        return {}
    anchored: Dict[str, Dict[str, Any]] = {}
    try:
        lines = chain_p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("event") != "score":
            continue
        _row_data = row.get("data")
        data: Dict[str, Any] = _row_data if isinstance(_row_data, dict) else row
        rid = str(data.get("run_id") or "").strip()
        expected_sha = str(data.get("score_sha256") or "").strip()
        if not rid or not expected_sha or data.get("status") != "ok":
            continue
        if data.get("constraints_ok") is False:
            continue
        rdir = runs_dir / rid
        score_p = rdir / "score.json"
        if not score_p.is_file():
            continue
        try:
            actual_sha = sha256_file(score_p)
        except OSError:
            continue
        if actual_sha != expected_sha:
            continue
        sc = read_json_safe(score_p)
        if not isinstance(sc, dict) or not sc.get("ok") or sc.get("constraints_ok") is False:
            continue
        if not _is_finite_num(sc.get("value")):
            continue
        man = read_json_safe(rdir / "manifest.json") or {}
        anchored[rid] = {
            "run_id": rid,
            "value": float(sc["value"]),
            "score_sha256": actual_sha,
            "commit": extract_manifest_commit(man),
            "name": man.get("name"),
            "seed": man.get("seed"),
            "constraints_ok": sc.get("constraints_ok", True),
        }
    return anchored


def _is_finite_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _slugify(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text or "").strip()).strip("-._")
    return (s or "candidate")[:40]


def _validate_branch_name(name: str) -> Optional[str]:
    if not name or not BRANCH_SAFE_RE.match(name):
        return f"invalid branch name: {name!r}"
    if ".." in name or name.endswith("/") or name.endswith(".lock") or "//" in name:
        return f"unsafe git branch name: {name!r}"
    return None


def _git_ident(cwd: Path, *args: str, timeout: float = 30.0) -> Tuple[int, str, str]:
    cmd = [
        "git",
        "-c", "core.fsmonitor=",
        "-c", "core.hooksPath=" + os.devnull,
        "-c", "core.quotepath=false",
        "-c", "diff.noprefix=false",
        "-c", "diff.mnemonicPrefix=false",
        "-c", "user.name=nnharness",
        "-c", "user.email=nnharness@localhost",
        "-C", str(cwd),
        *args,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except (OSError, subprocess.SubprocessError) as e:
        return 127, "", str(e)


def _resolve_base_ref(root: Path, base_branch: str, fallback_commit: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """Return `(resolved_branch_label, commit_sha)` or `(None, None)`."""
    candidates: List[str] = [base_branch]
    if base_branch == "main":
        candidates.append("master")
    for br in candidates:
        if not br or br.startswith("-"):
            continue
        rc, out, _ = safe_git(root, "rev-parse", "--verify", "--quiet", f"{br}^{{commit}}")
        if rc == 0 and out.strip():
            return br, out.strip()
    if fallback_commit and not str(fallback_commit).startswith("-"):
        rc, out, _ = safe_git(root, "rev-parse", "--verify", "--quiet", f"{fallback_commit}^{{commit}}")
        if rc == 0 and out.strip():
            return base_branch, out.strip()
    return None, None


def _extract_run_metric(rdir: Path, metric_name: Optional[str]) -> Dict[str, Any]:
    """Read a run's verified metric, strictly preferring `score.json` over `result.json`."""
    sc = read_json_safe(rdir / "score.json")
    res = read_json_safe(rdir / "result.json") or {}
    man = read_json_safe(rdir / "manifest.json") or {}
    exp_chk = read_json_safe(rdir / "export_check.json")

    trainer_val = None
    if isinstance(res.get("best"), dict) and _is_finite_num(res["best"].get("value")):
        trainer_val = float(res["best"]["value"])
    elif metric_name and isinstance(res.get("metrics"), dict) and _is_finite_num(res["metrics"].get(metric_name)):
        trainer_val = float(res["metrics"][metric_name])

    value = None
    source = None
    independently_scored = False
    constraints_ok: Optional[bool] = None
    discrepancy = None
    score_ok: Optional[bool] = None

    if isinstance(sc, dict) and _is_finite_num(sc.get("value")):
        value = float(sc["value"])
        source = "evaluator"
        score_ok = bool(sc.get("ok", True))
        independently_scored = bool(score_ok)
        if "constraints_ok" in sc:
            constraints_ok = bool(sc["constraints_ok"])
        if _is_finite_num(sc.get("discrepancy")):
            discrepancy = float(sc["discrepancy"])
        elif trainer_val is not None:
            discrepancy = round(value - trainer_val, 8)
    elif trainer_val is not None:
        value = trainer_val
        source = "trainer"

    commit = extract_manifest_commit(man)
    return {
        "run_id": man.get("run_id") or rdir.name,
        "name": man.get("name"),
        "seed": man.get("seed"),
        "state": res.get("state") or ("completed" if value is not None else "unknown"),
        "value": value,
        "source": source,
        "independently_scored": independently_scored,
        "score_ok": score_ok,
        "trainer_reported_value": trainer_val,
        "discrepancy": discrepancy,
        "constraints_ok": constraints_ok,
        "commit": commit,
        "export_check": exp_chk,
    }


def _collect_failure_memory(root: Path, campaign_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    seen = set()
    paths: List[Path] = []
    if campaign_dir is not None:
        paths.append(campaign_dir / "failure-memory.jsonl")
    loop_root = root / "experiments" / "loop"
    if loop_root.is_dir():
        for p in sorted(loop_root.glob("*/failure-memory.jsonl")):
            if p not in paths:
                paths.append(p)
    global_fm = root / ".nnharness" / "failure-memory.jsonl"
    if global_fm not in paths:
        paths.append(global_fm)
    for fp in paths:
        if not fp.is_file():
            continue
        for r in FailureMemory(fp).all_rows():
            key = (r.get("condition"), r.get("failed_change"), r.get("commit"), r.get("iteration"))
            if key not in seen:
                seen.add(key)
                rows.append(r)
    rows.sort(key=lambda r: float(r.get("ts") or 0.0), reverse=True)
    return rows


def _read_ledger_rows(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    out: List[Dict[str, Any]] = []
    try:
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    out.append(obj)
            except ValueError:
                pass
    except OSError:
        return []
    return out


def _load_campaign_val_queries(root: Path, camp_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Load campaign validation query count from `val_budget.json` (`CampaignAlphaLedger`) if present."""
    candidates: List[Path] = []
    if camp_dir is not None:
        candidates.append(camp_dir / "val_budget.json")
    candidates.append(root / "experiments" / "val_budget.json")
    for p in candidates:
        if not p.is_file():
            continue
        doc = read_json_safe(p)
        if not isinstance(doc, dict):
            continue
        q = 1
        try:
            ledger = CampaignAlphaLedger.load(p)
            q = max(1, int(ledger.total_queries()))
        except Exception:  # noqa: BLE001
            q = 1
        for k in ("total_queries", "queries_used", "queries", "used", "count"):
            v = doc.get(k)
            if isinstance(v, int) and not isinstance(v, bool) and v >= 1:
                q = max(q, v)
        return {
            "path": str(p),
            "queries": q,
            "method": str(doc.get("method") or "holm"),
            "alpha": float(doc["alpha"]) if _is_finite_num(doc.get("alpha")) else 0.05,
        }
    return {"path": None, "queries": 1, "method": "holm", "alpha": 0.05}


def _load_ablation_doc(root: Path, camp_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Load optional `ablation.json` causal attribution report if present."""
    candidates: List[Path] = []
    if camp_dir is not None:
        candidates.append(camp_dir / "ablation.json")
    candidates.append(root / "experiments" / "ablation.json")
    for p in candidates:
        if p.is_file():
            doc = read_json_safe(p)
            if isinstance(doc, dict):
                return doc
    return None


def _align_seed_pairs(
    base_vals: Sequence[float],
    cand_vals: Sequence[float],
    base_seeds: Optional[Sequence[Any]],
    cand_seeds: Optional[Sequence[Any]],
) -> Tuple[List[float], List[float], bool, List[str]]:
    """Align baseline & candidate scores strictly by matching seed key when seeds are provided."""
    a_all = [float(x) for x in base_vals if _is_finite_num(x)]
    b_all = [float(x) for x in cand_vals if _is_finite_num(x)]
    if base_seeds is None or cand_seeds is None:
        use_paired = (len(a_all) == len(b_all) and len(a_all) >= 2)
        return a_all, b_all, use_paired, []
    has_any_seed = any(sd is not None and str(sd).strip() != "" for sd in base_seeds) or any(
        sd is not None and str(sd).strip() != "" for sd in cand_seeds
    )
    if not has_any_seed:
        use_paired = (len(a_all) == len(b_all) and len(a_all) >= 2)
        return a_all, b_all, use_paired, []
    if len(base_seeds) != len(base_vals) or len(cand_seeds) != len(cand_vals):
        return a_all, b_all, False, []

    base_map: Dict[str, List[float]] = {}
    base_order: List[str] = []
    for val, sd in zip(base_vals, base_seeds):
        if not _is_finite_num(val) or sd is None or str(sd).strip() == "":
            continue
        key = str(sd).strip()
        if key not in base_map:
            base_order.append(key)
        base_map.setdefault(key, []).append(float(val))

    cand_map: Dict[str, List[float]] = {}
    for val, sd in zip(cand_vals, cand_seeds):
        if not _is_finite_num(val) or sd is None or str(sd).strip() == "":
            continue
        key = str(sd).strip()
        cand_map.setdefault(key, []).append(float(val))

    shared = [k for k in base_order if k in cand_map and len(base_map[k]) == 1 and len(cand_map[k]) == 1]
    if len(shared) >= 2 and len(shared) == len(a_all) == len(b_all):
        paired_a = [base_map[k][0] for k in shared]
        paired_b = [cand_map[k][0] for k in shared]
        return paired_a, paired_b, True, shared
    return a_all, b_all, False, shared


def _compute_decide_summary(
    base_vals: Sequence[float],
    cand_vals: Sequence[float],
    *,
    direction: str,
    base_feasible: Optional[Sequence[bool]] = None,
    cand_feasible: Optional[Sequence[bool]] = None,
    base_seeds: Optional[Sequence[Any]] = None,
    cand_seeds: Optional[Sequence[Any]] = None,
    queries: int = 1,
    multiplicity_method: str = "holm",
) -> Dict[str, Any]:
    a, b, use_paired, shared_seeds = _align_seed_pairs(base_vals, cand_vals, base_seeds, cand_seeds)
    if not a or not b:
        return {
            "ok": True,
            "decision": "undecided",
            "better": None,
            "reason": "missing baseline or candidate scores for statistical test",
            "a": {"n": len(a), "mean": round(statistics.fmean(a), 8) if a else None},
            "b": {"n": len(b), "mean": round(statistics.fmean(b), 8) if b else None},
        }
    eff_dir = direction if direction in ("maximize", "minimize") else "minimize"
    eff_q = max(1, int(queries or 1))
    # Align feasibility flags if reordered by shared seed keys
    eff_base_feas = base_feasible
    eff_cand_feas = cand_feasible
    if use_paired and shared_seeds and base_seeds is not None and cand_seeds is not None:
        if base_feasible is not None and len(base_feasible) == len(base_seeds):
            bf_map = {str(sd).strip(): bool(f) for sd, f in zip(base_seeds, base_feasible) if sd is not None}
            eff_base_feas = [bf_map.get(k, True) for k in shared_seeds]
        if cand_feasible is not None and len(cand_feasible) == len(cand_seeds):
            cf_map = {str(sd).strip(): bool(f) for sd, f in zip(cand_seeds, cand_feasible) if sd is not None}
            eff_cand_feas = [cf_map.get(k, True) for k in shared_seeds]

    raw_res = decide_comparison(
        a,
        b,
        direction=eff_dir,
        paired=use_paired,
        a_feasible=eff_base_feas,
        b_feasible=eff_cand_feas,
        queries=1,
        use_evalue=False,
    )
    res = decide_comparison(
        a,
        b,
        direction=eff_dir,
        paired=use_paired,
        a_feasible=eff_base_feas,
        b_feasible=eff_cand_feas,
        queries=eff_q,
        multiplicity_method=multiplicity_method,
        use_evalue=False,
    )
    # If paired differences have zero spread (perfectly uniform shift across seeds) while both
    # groups exhibit genuine seed-to-seed variance, evaluate via conservative Welch two-sample t-test
    # rather than falling back to the underpowered n=3 sign test floor (p=0.25).
    if (
        use_paired
        and res.get("decision") in ("undecided", "inconclusive")
        and res.get("se") == 0
        and (max(a) - min(a)) > 1e-9
        and (max(b) - min(b)) > 1e-9
    ):
        raw_res = decide_comparison(
            a,
            b,
            direction=eff_dir,
            paired=False,
            a_feasible=eff_base_feas,
            b_feasible=eff_cand_feas,
            queries=1,
            use_evalue=False,
        )
        res = decide_comparison(
            a,
            b,
            direction=eff_dir,
            paired=False,
            a_feasible=eff_base_feas,
            b_feasible=eff_cand_feas,
            queries=eff_q,
            multiplicity_method=multiplicity_method,
            use_evalue=False,
        )
    raw_p = raw_res.get("p")
    res["raw_p"] = raw_p
    if _is_finite_num(res.get("p_adjusted")):
        res["adjusted_p"] = float(res["p_adjusted"])
    elif raw_p is not None and _is_finite_num(raw_p):
        res["adjusted_p"] = round(min(1.0, float(raw_p) * float(eff_q)), 8)
    else:
        res["adjusted_p"] = res.get("p")
    try:
        res["e_value"] = e_value_test(a, b, direction=eff_dir)
    except Exception:  # noqa: BLE001
        res["e_value"] = None
    res["queries"] = eff_q
    res["multiplicity_method"] = multiplicity_method
    res["seed_paired"] = bool(use_paired)
    res["shared_seeds"] = list(shared_seeds)
    return res


def _summarize_export_parity(root: Path, run_records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []
    for r in run_records:
        ec = r.get("export_check")
        if isinstance(ec, dict):
            checks.append({
                "run_id": r["run_id"],
                "ok": bool(ec.get("ok")),
                "status": ec.get("status"),
                "parity_measured": bool(ec.get("parity_measured")),
                "parity_ok": ec.get("parity_ok"),
                "max_abs_diff": (ec.get("measured") or {}).get("max_abs_diff"),
                "artifact_sha256": ec.get("artifact_sha256"),
                "constraints_ok": ec.get("constraints_ok"),
            })
    if not checks:
        return {
            "checked": False,
            "ok": None,
            "status": "not_run",
            "records": [],
        }
    all_ok = all(c["ok"] for c in checks)
    return {
        "checked": True,
        "ok": all_ok,
        "status": "ok" if all_ok else "failed",
        "records": checks,
    }


def _render_pr_summary(
    att: Dict[str, Any],
    failure_rows: Sequence[Dict[str, Any]],
    signature_info: Optional[Dict[str, Any]] = None,
) -> str:
    prot = att.get("protection") or {}
    integ = att.get("integrity") or {}
    met = att.get("metrics") or {}
    dec = att.get("decide") or {}
    conf = att.get("confirmation")
    exp = att.get("export_parity") or {}

    mname = met.get("name") or "metric"
    mdir = met.get("direction") or "minimize"
    b_mean = met.get("baseline_mean")
    c_mean = met.get("candidate_mean")
    b_s = f"{b_mean:.6g}" if _is_finite_num(b_mean) else "-"
    c_s = f"{c_mean:.6g}" if _is_finite_num(c_mean) else "-"
    diff_v = dec.get("diff")
    diff_s = f"{diff_v:+.6g}" if _is_finite_num(diff_v) else (
        f"{(float(c_mean) - float(b_mean)):+.6g}"
        if (b_mean is not None and c_mean is not None and _is_finite_num(b_mean) and _is_finite_num(c_mean))
        else "-"
    )
    ci = dec.get("interval")
    ci_s = f"[{ci[0]:+.5g}, {ci[1]:+.5g}]" if isinstance(ci, list) and len(ci) == 2 else "-"
    pval = dec.get("raw_p") if _is_finite_num(dec.get("raw_p")) else dec.get("p")
    adj_p = dec.get("adjusted_p") if _is_finite_num(dec.get("adjusted_p")) else dec.get("p")
    eval_obj = dec.get("e_value")
    eval_num = eval_obj.get("e_value") if isinstance(eval_obj, dict) else eval_obj
    p_s = f"{pval:.4g}" if _is_finite_num(pval) else "-"
    adj_p_s = f"{adj_p:.4g}" if _is_finite_num(adj_p) else "-"
    e_s = f"{float(eval_num):.4g}" if (eval_num is not None and _is_finite_num(eval_num)) else "-"
    q_cnt = int(dec.get("queries") or 1)

    lines = [
        f"# Verified Finalization: `{att.get('target_branch')}`",
        "",
        f"> **Protection:** {protection_banner(prot)}  ",
        f"> **Integrity Chain:** `{'PASS' if integ.get('ok') else 'FAIL'}` "
        f"(tip `{str(integ.get('chain_tip') or '')[:16]}`, events: {integ.get('events', 0)})  ",
        f"> **Generated:** {att.get('generated_at')} (`nn-training-harness` v{att.get('harness_version')})",
        "",
        "## Verified Metrics & Statistical Decision",
        "",
        "| Metric | Direction | Baseline | Candidate | Diff (cand - base) | 95% CI | Raw p | Adj p (Q) | e-value | Verdict | Provenance |",
        "|---|---|---:|---:|---:|---|---:|---:|---:|---|---|",
        f"| `{mname}` | `{mdir}` | {b_s} (n={met.get('baseline_n', 0)}) | {c_s} (n={met.get('candidate_n', 0)}) "
        f"| {diff_s} | {ci_s} | {p_s} | {adj_p_s} (Q={q_cnt}) | {e_s} | `{dec.get('decision', 'undecided')}` | "
        f"`{'independent score.json' if met.get('independently_scored') else 'trainer/unverified'}` |",
        "",
    ]

    if isinstance(conf, dict) and conf:
        lines += [
            "## Confirmation Panel (Fresh Seeds)",
            "",
            f"- **Status:** `{conf.get('status')}`",
            f"- **Start mean:** `{conf.get('start_mean')}` | **Kept mean:** `{conf.get('kept_mean')}` | "
            f"**Delta:** `{conf.get('delta')}` vs margin `{conf.get('margin')}`",
            f"- **Seeds:** `{conf.get('seeds')}`",
            "",
        ]

    # Export parity & constraints
    lines += [
        "## Export Parity & Feasibility Constraints",
        "",
        f"- **Export Check:** `{exp.get('status', 'not_run')}` (checked={exp.get('checked', False)})",
    ]
    for rec in exp.get("records") or []:
        lines.append(
            f"  - `{rec['run_id']}`: ok=`{rec['ok']}`, parity_ok=`{rec['parity_ok']}`, "
            f"max_abs_diff=`{rec['max_abs_diff']}`, artifact_sha256=`{str(rec.get('artifact_sha256') or '')[:16]}`"
        )
    if met.get("discrepancies"):
        lines.append(f"- **Trainer vs. Evaluator Discrepancies:** `{json.dumps(met['discrepancies'])}`")
    if att.get("warnings"):
        lines += ["", "## Warnings", ""]
        for w in att["warnings"]:
            lines.append(f"- {w}")

    # Provenance & diffstat
    lines += [
        "",
        "## Cryptographic Provenance & Diffstat",
        "",
        f"- **Base:** `{att.get('base_branch')}` (`{str(att.get('base_commit') or '')[:12]}`)",
        f"- **Candidate:** `{str(att.get('candidate_commit') or '')[:12]}` ({len(att.get('commits') or [])} verified commit(s))",
        f"- **Hash-Chain Tip SHA-256:** `{integ.get('chain_tip') or 'none'}`",
        f"- **Frozen Bundle SHA-256:** `{integ.get('freeze_hash') or 'none'}`",
        f"- **Attestation SHA-256:** `{att.get('attestation_sha256') or ''}`",
    ]
    if isinstance(signature_info, dict) and signature_info:
        sig_ver = signature_info.get("verified")
        ver_tag = "VERIFIED" if sig_ver is True else ("UNVERIFIED" if sig_ver is None else "FAILED")
        lines += [
            f"- **OpenSSH Attestation Signature:** `{signature_info.get('signature')}` (`{ver_tag}`)",
            f"  - Identity: `{signature_info.get('identity')}` | Namespace: `{signature_info.get('namespace')}` "
            f"| Sig SHA-256: `{str(signature_info.get('sig_sha256') or '')[:16]}`",
        ]
    lines += [
        "",
        "```text",
        (att.get("diffstat") or "(no diffstat available)").rstrip(),
        "```",
        "",
    ]

    # Optional Causal Attribution / LOO Ablation table (from ablation.json)
    abl = att.get("ablation")
    if isinstance(abl, dict) and abl:
        lines += ["## Causal Attribution (LOO Ablation)", ""]
        if isinstance(abl.get("markdown"), str) and abl["markdown"].strip():
            lines.append(abl["markdown"].strip())
        elif isinstance(abl.get("hunks") or abl.get("results"), list):
            rows_abl = abl.get("hunks") or abl.get("results") or []
            lines += [
                "| Hunk / Symbol | Delta Without Hunk | Classification |",
                "|---|---:|---|",
            ]
            for h in rows_abl[:30]:
                if not isinstance(h, dict):
                    continue
                lbl = str(h.get("symbol") or h.get("id") or h.get("file") or "hunk")
                dv = h.get("delta")
                ds = f"{float(dv):+.5g}" if (dv is not None and _is_finite_num(dv)) else "-"
                cls = str(h.get("classification") or h.get("verdict") or "UNKNOWN")
                lines.append(f"| `{lbl}` | {ds} | `{cls}` |")
        lines.append("")

    # Collapsed Negative Results / DEAD_ENDS appendix
    lines += [
        "<details>",
        f"<summary>Negative Results / DEAD_ENDS ({len(failure_rows)})</summary>",
        "",
    ]
    if not failure_rows:
        lines.append("_No negative results recorded in `FailureMemory`._")
    else:
        for row in failure_rows[:40]:
            fc = row.get("failed_change") or "unnamed"
            ev = row.get("evidence") or ""
            cond = row.get("condition") or ""
            lim = row.get("transfer_limits") or ""
            tags = ", ".join(row.get("tags") or [])
            lines.append(
                f"- **{fc}**: {ev}"
                + (f" _(regime: {cond})_" if cond else "")
                + (f" `[tags: {tags}]`" if tags else "")
                + (f" — transfer limits: {lim}" if lim else "")
            )
    lines += ["", "</details>", ""]
    return "\n".join(lines)


def _create_clean_branch(
    root: Path,
    cfg: Dict[str, Any],
    *,
    base_commit: str,
    target_branch: str,
    commits: Sequence[str],
) -> Dict[str, Any]:
    """Create `target_branch` at `base_commit` and cherry-pick verified `commits` in an isolated worktree.

    Never checks out or modifies `main` or the active working tree.
    """
    rc_ex, _, _ = safe_git(root, "show-ref", "--verify", "--quiet", f"refs/heads/{target_branch}")
    if rc_ex == 0:
        return {"ok": False, "status": "branch_exists", "error": f"Branch '{target_branch}' already exists"}

    wt_parent = Path(tempfile.mkdtemp(prefix="nn-finalize-wt-"))
    wt_dir = wt_parent / "wt"
    created_branch = False
    try:
        rc, _, err = _git_ident(root, "worktree", "add", "-b", target_branch, str(wt_dir), base_commit)
        if rc != 0:
            return {"ok": False, "status": "worktree_failed", "error": f"git worktree add failed: {err.strip()}"}
        created_branch = True

        applied = 0
        for sha in commits:
            rc_cp, _, err_cp = _git_ident(wt_dir, "cherry-pick", "--no-edit", sha)
            if rc_cp != 0:
                _git_ident(wt_dir, "cherry-pick", "--abort")
                raise RuntimeError(f"cherry-pick failed on commit {sha[:12]}: {err_cp.strip()}")
            applied += 1

        # Verify no sealed, frozen, harness, agent-config, or .env* path leaked in ANY commit or net branch diff
        changed_paths: List[str] = []
        seen_paths = set()
        for sha in commits:
            rc_dt, dt_out, err_dt = safe_git(
                wt_dir, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha
            )
            if rc_dt != 0:
                raise RuntimeError(f"refusing finalized branch: failed to inspect commit {sha[:12]}: {err_dt.strip()}")
            for raw_p in dt_out.splitlines():
                p = unescape_git_path(raw_p.strip())
                if p and p not in seen_paths:
                    seen_paths.add(p)
                    changed_paths.append(p)
        rc_fn, fn_out, err_fn = safe_git(wt_dir, "diff", "--no-ext-diff", "--name-only", f"{base_commit}..HEAD", "--")
        if rc_fn != 0:
            raise RuntimeError(f"refusing finalized branch: failed to inspect branch diff: {err_fn.strip()}")
        for raw_p in fn_out.splitlines():
            p = unescape_git_path(raw_p.strip())
            if p and p not in seen_paths:
                seen_paths.add(p)
                changed_paths.append(p)

        leaked_sealed = []
        leaked_protected = []
        for p in changed_paths:
            if path_is_sealed(p, cfg):
                leaked_sealed.append(p)
            elif _path_is_protected_for_finalize(p, cfg):
                leaked_protected.append(p)
        if leaked_sealed:
            raise RuntimeError(f"refusing finalized branch: sealed path(s) modified ({', '.join(leaked_sealed[:5])})")
        if leaked_protected:
            raise RuntimeError(
                f"refusing finalized branch: frozen/protected path(s) modified ({', '.join(leaked_protected[:5])})"
            )

        rc_hd, hd_out, _ = safe_git(wt_dir, "rev-parse", "HEAD")
        branch_head = hd_out.strip() if rc_hd == 0 else base_commit
        return {"ok": True, "branch": target_branch, "branch_head": branch_head, "commits_applied": applied}
    except Exception as e:  # noqa: BLE001
        if created_branch:
            _git_ident(root, "worktree", "remove", "--force", str(wt_dir))
            _git_ident(root, "worktree", "prune")
            _git_ident(root, "branch", "-D", target_branch)
        return {"ok": False, "status": "branch_creation_failed", "error": str(e)}
    finally:
        _git_ident(root, "worktree", "remove", "--force", str(wt_dir))
        _git_ident(root, "worktree", "prune")
        shutil.rmtree(wt_parent, ignore_errors=True)


def finalize_campaign(
    root: Path,
    *,
    campaign: Optional[str] = None,
    run_id: Optional[str] = None,
    base_branch: str = "main",
    branch_name: Optional[str] = None,
    reverify: bool = False,
    create_pr: bool = False,
    dry_run: bool = True,
    allow_unconfirmed: bool = False,
    sign_key: Optional[Path] = None,
    allowed_signers: Optional[Path] = None,
    signer_identity: str = "verifier@nnharness",
) -> Dict[str, Any]:
    """Verify integrity, collect independent metrics/attestation, and optionally create a clean branch & draft PR."""
    root = Path(root).resolve()
    cfg = load_config(root)
    runs_dir = root / (cfg.get("runs_dir") or "runs")

    # 1. Fail-closed Tamper & Integrity Gate
    tamper = read_tamper(root)
    if tamper is not None:
        return {
            "ok": False,
            "status": "refused_tampered",
            "error": "Refusing to finalize: active tamper marker (.claude/state/tamper.json) detected. Inspect changes and run `expctl freeze` first.",
            "tamper": tamper,
        }

    camp_dir: Optional[Path] = None
    if campaign:
        camp_dir = root / "experiments" / "loop" / campaign
        if not (camp_dir / "state.json").is_file():
            return {
                "ok": False,
                "status": "campaign_not_found",
                "error": f"Campaign '{campaign}' not found at experiments/loop/{campaign}/state.json",
            }
    elif run_id is None:
        loop_root = root / "experiments" / "loop"
        if loop_root.is_dir():
            cands = sorted(
                [d for d in loop_root.iterdir() if d.is_dir() and (d / "state.json").is_file()],
                key=lambda d: (d / "state.json").stat().st_mtime,
                reverse=True,
            )
            if cands:
                camp_dir = cands[0]
                campaign = camp_dir.name

    vinfo = verify_chain_readonly(root, cfg, campaign_dir=camp_dir, run_id=run_id)
    if not vinfo.get("ok") or vinfo.get("tampered"):
        return {
            "ok": False,
            "status": "refused_integrity_failed",
            "error": "Refusing to finalize: integrity verification failed: " + "; ".join((vinfo.get("issues") or [])[:5]),
            "verification": vinfo,
        }

    # 1b. Fail-closed OSPO / Stack CVE & Live Waiver Gate
    # ALWAYS re-validate live `.claude/state/waivers.json` (never trust stale audit-stack.json over expired/tampered waivers!)
    from . import audit_stack as _audit_stack_mod

    live_waivers = _audit_stack_mod._load_and_validate_waivers(root, allowed_signers=allowed_signers)
    if live_waivers.get("exists"):
        if not live_waivers.get("signature_ok"):
            return {
                "ok": False,
                "status": "invalid_waiver_signature",
                "error": (
                    "Refusing to finalize: live .claude/state/waivers.json failed signature/schema validation "
                    f"({live_waivers.get('signature_error')})."
                ),
                "waivers": live_waivers,
            }
        live_expired = live_waivers.get("expired") or []
        if live_expired:
            exp_ids = [
                str(w.get("rule_id") or w.get("id") or w) if isinstance(w, dict) else str(w)
                for w in live_expired[:5]
            ]
            return {
                "ok": False,
                "status": "expired_waiver_blocked",
                "error": (
                    "Refusing to finalize: live .claude/state/waivers.json contains expired OSPO/CVE waiver(s) "
                    f"({', '.join(exp_ids)}). Remediate or renew signed waivers and re-run `nn audit-stack --tier prod-verified`."
                ),
                "waivers": live_waivers,
            }

    audit_state_p = root / ".claude" / "state" / "audit-stack.json"
    if audit_state_p.is_file():
        ast_doc = read_json_safe(audit_state_p)
        if not isinstance(ast_doc, dict):
            return {
                "ok": False,
                "status": "audit_stack_failed",
                "error": "Refusing to finalize: .claude/state/audit-stack.json is unreadable or malformed; run `nn audit-stack --tier prod-verified`.",
            }
        _waivers_blk = ast_doc.get("waivers")
        waivers_blk: Dict[str, Any] = _waivers_blk if isinstance(_waivers_blk, dict) else {}
        raw_exp = waivers_blk.get("expired") if isinstance(waivers_blk.get("expired"), list) and waivers_blk.get("expired") else ast_doc.get("expired_waivers")
        exp_waivers = raw_exp if isinstance(raw_exp, list) else []
        if len(exp_waivers) > 0:
            exp_ids = [
                str(w.get("rule_id") or w.get("id") or w) if isinstance(w, dict) else str(w)
                for w in exp_waivers[:5]
            ]
            return {
                "ok": False,
                "status": "expired_waiver_blocked",
                "error": (
                    "Refusing to finalize: expired OSPO/CVE waiver(s) in .claude/state/audit-stack.json "
                    f"({', '.join(exp_ids)}). Remediate or renew signed waivers and re-run `nn audit-stack --tier prod-verified`."
                ),
                "audit_stack": ast_doc,
            }
        # Cross-check waived findings in audit-stack.json against live active waivers (prevents stale audit bypass!)
        _active_live = live_waivers.get("active")
        active_live_map: Dict[str, Any] = _active_live if isinstance(_active_live, dict) else {}
        stale_waived = [
            str(f.get("rule_id") or "")
            for f in (ast_doc.get("findings") or [])
            if isinstance(f, dict) and f.get("waived") is True
            and str(f.get("rule_id") or "").upper() not in active_live_map
        ]
        if stale_waived:
            return {
                "ok": False,
                "status": "expired_waiver_blocked",
                "error": (
                    "Refusing to finalize: audit-stack.json relies on waiver(s) no longer active in live waivers.json "
                    f"({', '.join(stale_waived[:5])}). Re-run `nn audit-stack --tier prod-verified`."
                ),
                "audit_stack": ast_doc,
            }
        ver_tier = str(ast_doc.get("verification_tier") or "").strip().lower()
        if ver_tier == "dev-fast":
            return {
                "ok": False,
                "status": "dev_fast_tier_blocked",
                "error": (
                    "Refusing to finalize: .claude/state/audit-stack.json was produced with verification_tier='dev-fast'. "
                    "Run `nn audit-stack --tier prod-verified` before finalizing."
                ),
                "audit_stack": ast_doc,
            }
        if ast_doc.get("ok") is not True:
            blocking = [
                str(f.get("rule_id") or f.get("summary") or "finding")
                for f in (ast_doc.get("findings") or [])
                if isinstance(f, dict) and not f.get("waived")
            ][:5]
            detail = f" ({', '.join(blocking)})" if blocking else ""
            return {
                "ok": False,
                "status": "audit_stack_failed",
                "error": (
                    f"Refusing to finalize: .claude/state/audit-stack.json reports ok=False{detail}. "
                    "Remediate blocking CVE/OSPO findings and re-run `nn audit-stack --tier prod-verified`."
                ),
                "audit_stack": ast_doc,
            }

    _mcfg = cfg.get("metric")
    mcfg: Dict[str, Any] = _mcfg if isinstance(_mcfg, dict) else {}
    _lcfg = cfg.get("loop")
    lcfg: Dict[str, Any] = _lcfg if isinstance(_lcfg, dict) else {}
    metric_name = mcfg.get("name") or lcfg.get("metric") or "score"
    direction = mcfg.get("direction") or lcfg.get("direction") or "minimize"

    base_records: List[Dict[str, Any]] = []
    cand_records: List[Dict[str, Any]] = []
    base_scores: List[float] = []
    cand_scores: List[float] = []
    base_seeds_list: Optional[List[Any]] = None
    cand_seeds_list: Optional[List[Any]] = None
    base_commit: Optional[str] = None
    candidate_commit: Optional[str] = None
    confirm_obj: Optional[Dict[str, Any]] = None
    independently_scored = False
    confirm_anchor_error: Optional[str] = None
    anchored_run_ids_used: List[str] = []
    warnings: List[str] = []

    # 2. Collect Campaign or Run Metrics & Commits (strictly anchored in integrity.jsonl!)
    if camp_dir is not None:
        st = read_json_safe(camp_dir / "state.json") or {}
        led = _read_ledger_rows(camp_dir / "ledger.jsonl")
        base_commit = st.get("base_commit")
        _best_blk = st.get("best")
        best_blk: Dict[str, Any] = _best_blk if isinstance(_best_blk, dict) else st
        candidate_commit = best_blk.get("kept_commit") or st.get("kept_commit")
        confirm_obj = st.get("confirm") if isinstance(st.get("confirm"), dict) else None

        # Collect run records referenced by baseline and kept candidate
        iter_rows = [r for r in led if r.get("type") == "iteration"]
        kept_row = None
        for r in reversed(iter_rows):
            if r.get("status") == "keep" and (not candidate_commit or r.get("commit") == candidate_commit):
                kept_row = r
                break

        base_run_ids = [str(r.get("run")) for r in led if r.get("type") == "baseline" and r.get("run")]
        cand_run_ids = list((kept_row or {}).get("runs") or [])
        confirm_run_ids = [
            str(r) for r in ((confirm_obj or {}).get("runs") or []) if isinstance(r, str) and r.strip()
        ]

        if reverify:
            for rid in (confirm_run_ids or cand_run_ids):
                rdir = runs_dir / rid
                if rdir.is_dir():
                    srec = score_run(root, cfg, rdir, isolate_handoff=True)
                    if not srec.get("ok"):
                        return {
                            "ok": False,
                            "status": "reverify_failed",
                            "error": f"Re-verification failed for run {rid}: {srec.get('error') or srec.get('status')}",
                            "score_result": srec,
                        }

        anchored_scores = _load_anchored_scores(root, runs_dir)

        for rid in base_run_ids:
            rdir = runs_dir / rid
            if rdir.is_dir():
                base_records.append(_extract_run_metric(rdir, metric_name))
        for rid in cand_run_ids:
            rdir = runs_dir / rid
            if rdir.is_dir():
                cand_records.append(_extract_run_metric(rdir, metric_name))

        # NEVER trust raw unverified state.json["confirm"] scores!
        # Scores MUST come from runs/*/score.json anchored in .claude/state/integrity.jsonl.
        if confirm_run_ids:
            unanchored_conf = [rid for rid in confirm_run_ids if rid not in anchored_scores]
            if unanchored_conf:
                confirm_anchor_error = (
                    f"confirm runs lack anchored score.json in integrity.jsonl: {', '.join(unanchored_conf[:4])}"
                )
            else:
                start_rids: List[str] = []
                kept_rids: List[str] = []
                for rid in confirm_run_ids:
                    a = anchored_scores[rid]
                    rname = str(a.get("name") or "").lower()
                    rcommit = a.get("commit")
                    if "cstart" in rname or (base_commit and rcommit == base_commit and rcommit != candidate_commit):
                        start_rids.append(rid)
                    elif "ckept" in rname or (candidate_commit and rcommit == candidate_commit):
                        kept_rids.append(rid)
                if not start_rids and not kept_rids and len(confirm_run_ids) >= 2 and len(confirm_run_ids) % 2 == 0:
                    half = len(confirm_run_ids) // 2
                    start_rids = confirm_run_ids[:half]
                    kept_rids = confirm_run_ids[half:]
                if start_rids and kept_rids:
                    base_scores = [anchored_scores[rid]["value"] for rid in start_rids]
                    cand_scores = [anchored_scores[rid]["value"] for rid in kept_rids]
                    base_seeds_list = [anchored_scores[rid].get("seed") for rid in start_rids]
                    cand_seeds_list = [anchored_scores[rid].get("seed") for rid in kept_rids]
                    anchored_run_ids_used = list(start_rids) + list(kept_rids)
                    # Cross-check claimed state.json confirm scores against anchored score.json values
                    _conf_scores = confirm_obj.get("scores") if isinstance(confirm_obj, dict) else None
                    if isinstance(_conf_scores, dict):
                        cs_start = [float(v) for v in (_conf_scores.get("start") or {}).values() if _is_finite_num(v)]
                        cs_kept = [float(v) for v in (_conf_scores.get("kept") or {}).values() if _is_finite_num(v)]
                        if (cs_start and abs(statistics.fmean(cs_start) - statistics.fmean(base_scores)) > 1e-4) or (
                            cs_kept and abs(statistics.fmean(cs_kept) - statistics.fmean(cand_scores)) > 1e-4
                        ):
                            confirm_anchor_error = (
                                "state.json confirm scores do not match anchored runs/*/score.json values"
                            )
                        else:
                            independently_scored = True
                    else:
                        independently_scored = True
                else:
                    confirm_anchor_error = "could not pair anchored confirm start/kept runs from score.json"

        if not cand_scores:
            anchored_cand = [anchored_scores[r["run_id"]] for r in cand_records if r["run_id"] in anchored_scores]
            anchored_base = [anchored_scores[r["run_id"]] for r in base_records if r["run_id"] in anchored_scores]
            if anchored_cand and len(anchored_cand) == len(cand_records):
                cand_scores = [a["value"] for a in anchored_cand]
                cand_seeds_list = [a.get("seed") for a in anchored_cand]
                anchored_run_ids_used.extend(a["run_id"] for a in anchored_cand)
                if anchored_base and len(anchored_base) == len(base_records):
                    base_scores = [a["value"] for a in anchored_base]
                    base_seeds_list = [a.get("seed") for a in anchored_base]
                    anchored_run_ids_used.extend(a["run_id"] for a in anchored_base)
                    independently_scored = True
                else:
                    # Baseline lacks anchored score.json
                    base_valid_recs = [r for r in base_records if _is_finite_num(r.get("value"))]
                    base_scores = [float(r["value"]) for r in base_valid_recs]
                    base_seeds_list = [r.get("seed") for r in base_valid_recs]
                    independently_scored = False
                    if not confirm_anchor_error:
                        confirm_anchor_error = "baseline runs lack anchored score.json records in integrity.jsonl"
            else:
                # Fall back to non-anchored scores strictly for diagnostic output (independently_scored stays False!)
                cand_valid_recs = [r for r in cand_records if _is_finite_num(r.get("value"))]
                base_valid_recs = [r for r in base_records if _is_finite_num(r.get("value"))]
                cand_scores = [float(r["value"]) for r in cand_valid_recs]
                base_scores = [float(r["value"]) for r in base_valid_recs]
                cand_seeds_list = [r.get("seed") for r in cand_valid_recs]
                base_seeds_list = [r.get("seed") for r in base_valid_recs]
                independently_scored = False
                if isinstance(confirm_obj, dict) and confirm_obj.get("status") == "confirmed" and not confirm_anchor_error:
                    confirm_anchor_error = (
                        "state.json claims confirm.status='confirmed' without matching anchored "
                        "runs/*/score.json records in integrity.jsonl"
                    )
    else:
        # Run mode (explicit run_id or auto-pick best scored run)
        if run_id is None:
            if not runs_dir.is_dir():
                return {"ok": False, "status": "no_target", "error": "No campaigns or runs found to finalize"}
            all_rdirs = [d for d in sorted(runs_dir.iterdir()) if d.is_dir() and not d.name.startswith((".", "_"))]
            scored_rdirs = [d for d in all_rdirs if (d / "score.json").is_file()]
            if not scored_rdirs:
                return {"ok": False, "status": "no_target", "error": "No campaigns or independently scored runs found"}
            recs = [_extract_run_metric(d, metric_name) for d in scored_rdirs]
            recs = [r for r in recs if _is_finite_num(r.get("value"))]
            if not recs:
                return {"ok": False, "status": "no_target", "error": "No valid scored runs found"}
            recs.sort(key=lambda r: float(r["value"]), reverse=(direction == "maximize"))
            run_id = recs[0]["run_id"]

        target_dir = runs_dir / run_id
        if not target_dir.is_dir():
            return {"ok": False, "status": "run_not_found", "error": f"Run '{run_id}' not found under {runs_dir}"}

        if reverify:
            srec = score_run(root, cfg, target_dir, isolate_handoff=True)
            if not srec.get("ok"):
                return {
                    "ok": False,
                    "status": "reverify_failed",
                    "error": f"Re-verification failed for run {run_id}: {srec.get('error') or srec.get('status')}",
                    "score_result": srec,
                }

        anchored_scores = _load_anchored_scores(root, runs_dir)
        target_rec = _extract_run_metric(target_dir, metric_name)
        candidate_commit = target_rec.get("commit")

        # Group sibling candidate runs (same name & commit) and baseline runs
        all_rdirs = [d for d in sorted(runs_dir.iterdir()) if d.is_dir() and not d.name.startswith((".", "_"))]
        for d in all_rdirs:
            rec = _extract_run_metric(d, metric_name)
            if d.name == run_id or (
                target_rec.get("name")
                and rec.get("name") == target_rec.get("name")
                and (not candidate_commit or rec.get("commit") == candidate_commit)
            ):
                cand_records.append(rec)
            elif (rec.get("name") or "").lower() in ("base", "baseline"):
                base_records.append(rec)

        cand_valid_recs = [r for r in cand_records if _is_finite_num(r.get("value"))]
        base_valid_recs = [r for r in base_records if _is_finite_num(r.get("value"))]
        cand_scores = [float(r["value"]) for r in cand_valid_recs]
        base_scores = [float(r["value"]) for r in base_valid_recs]
        cand_seeds_list = [r.get("seed") for r in cand_valid_recs]
        base_seeds_list = [r.get("seed") for r in base_valid_recs]
        cand_anchored = bool(cand_records) and all(
            r.get("independently_scored") and r["run_id"] in anchored_scores for r in cand_records
        )
        base_anchored = (not base_records) or all(
            r.get("independently_scored") and r["run_id"] in anchored_scores for r in base_records
        )
        independently_scored = cand_anchored and base_anchored
        if cand_anchored:
            anchored_run_ids_used = [r["run_id"] for r in cand_records] + [
                r["run_id"] for r in base_records if r["run_id"] in anchored_scores
            ]
        if base_records and base_records[0].get("commit"):
            base_commit = base_records[0]["commit"]

    # Check hard constraint failures on candidate runs
    cand_feasible = [r["constraints_ok"] is not False for r in cand_records] if cand_records else None
    base_feasible = [r["constraints_ok"] is not False for r in base_records] if base_records else None
    if cand_feasible is not None and not all(cand_feasible):
        return {
            "ok": False,
            "status": "refused_constraints_failed",
            "error": "Refusing to finalize: candidate run(s) violated hard feasibility constraints",
            "candidate_runs": cand_records,
        }

    # 3. Compute decide.py comparison & Anchored Confirmation Gate (seed-aligned + multiplicity ledger)
    val_budget_info = _load_campaign_val_queries(root, camp_dir)
    decide_summary = _compute_decide_summary(
        base_scores,
        cand_scores,
        direction=direction,
        base_feasible=base_feasible,
        cand_feasible=cand_feasible,
        base_seeds=base_seeds_list,
        cand_seeds=cand_seeds_list,
        queries=int(val_budget_info.get("queries") or 1),
        multiplicity_method=str(val_budget_info.get("method") or "holm"),
    )

    confirmed = False
    unconfirmed_reason = ""
    if confirm_anchor_error:
        confirmed = False
        unconfirmed_reason = confirm_anchor_error
    elif isinstance(confirm_obj, dict) and confirm_obj.get("status"):
        cstatus = confirm_obj.get("status")
        if cstatus != "confirmed":
            confirmed = False
            unconfirmed_reason = f"campaign confirmation status is '{cstatus}' (expected 'confirmed')"
        elif not independently_scored:
            confirmed = False
            unconfirmed_reason = (
                "state.json claims confirm.status='confirmed' without matching anchored "
                "runs/*/score.json records in integrity.jsonl"
            )
        elif decide_summary.get("decision") != "keep":
            confirmed = False
            unconfirmed_reason = (
                f"anchored score.json records yield decision '{decide_summary.get('decision')}' "
                "(not 'keep') despite state.json confirm.status='confirmed'"
            )
        else:
            confirmed = True
    elif independently_scored and decide_summary.get("decision") == "keep":
        confirmed = True
    else:
        if not independently_scored:
            unconfirmed_reason = "candidate lacks anchored independent score.json verification in integrity.jsonl"
        else:
            unconfirmed_reason = f"statistical decision is '{decide_summary.get('decision')}' (not 'keep')"

    if not confirmed:
        if not allow_unconfirmed:
            return {
                "ok": False,
                "status": "refused_unconfirmed",
                "error": f"Refusing to finalize unconfirmed candidate: {unconfirmed_reason}. "
                         f"Run independent scoring / confirmation panel or pass allow_unconfirmed=True.",
                "decide": decide_summary,
                "confirmation": confirm_obj,
                "independently_scored": independently_scored,
            }
        warnings.append(f"Finalized with allow_unconfirmed=True ({unconfirmed_reason})")

    # 4. Resolve git commits, diffstat, and target branch name
    in_git = (safe_git(root, "rev-parse", "--is-inside-work-tree")[0] == 0)
    resolved_base_branch = base_branch
    resolved_base_sha: Optional[str] = None
    verified_commits: List[str] = []
    diffstat = ""

    if in_git:
        r_br, r_sha = _resolve_base_ref(root, base_branch, fallback_commit=base_commit)
        if not r_sha:
            return {
                "ok": False,
                "status": "invalid_base_branch",
                "error": f"Could not resolve base branch '{base_branch}' in git repository",
            }
        resolved_base_branch = r_br or base_branch
        resolved_base_sha = r_sha
        if not candidate_commit:
            rc_h, h_out, _ = safe_git(root, "rev-parse", "HEAD")
            candidate_commit = h_out.strip() if rc_h == 0 else resolved_base_sha
        else:
            rc_c, c_out, _ = safe_git(root, "rev-parse", "--verify", "--quiet", f"{candidate_commit}^{{commit}}")
            if rc_c != 0 or not c_out.strip():
                return {
                    "ok": False,
                    "status": "invalid_candidate_commit",
                    "error": f"Candidate commit '{candidate_commit}' not found in git repository",
                }
            candidate_commit = c_out.strip()

        rc_mb, mb_out, _ = safe_git(root, "merge-base", resolved_base_sha, candidate_commit)
        range_start = mb_out.strip() if (rc_mb == 0 and mb_out.strip()) else resolved_base_sha
        rc_rl, rl_out, _ = safe_git(root, "rev-list", "--reverse", f"{range_start}..{candidate_commit}")
        if rc_rl == 0:
            verified_commits = [ln.strip() for ln in rl_out.splitlines() if ln.strip()]
        rc_ds, ds_out, _ = safe_git(root, "diff", "--stat", f"{range_start}..{candidate_commit}")
        if rc_ds == 0:
            diffstat = ds_out.strip()

    label_slug = _slugify(campaign or run_id or "candidate")
    shortsha = (candidate_commit or "00000000")[:8]
    target_branch = branch_name or f"nn/final-{label_slug}-{shortsha}"
    br_err = _validate_branch_name(target_branch)
    if br_err:
        return {"ok": False, "status": "invalid_branch_name", "error": br_err}

    # 5. Collect Export Parity, FailureMemory & Build Attestation
    export_parity = _summarize_export_parity(root, cand_records)
    failure_rows = _collect_failure_memory(root, camp_dir)
    pinfo = detect_protection_level(root, cfg)

    discrepancies = [
        {"run_id": r["run_id"], "discrepancy": r["discrepancy"], "evaluator": r["value"], "trainer": r["trainer_reported_value"]}
        for r in cand_records
        if _is_finite_num(r.get("discrepancy")) and abs(float(r["discrepancy"])) > 1e-6
    ]

    ablation_doc = _load_ablation_doc(root, camp_dir)

    attestation: Dict[str, Any] = {
        "schema": SCHEMA_ATTESTATION,
        "harness_version": VERSION,
        "repo_name": _detect_repo_name(root),
        "generated_at": _iso(),
        "generated_ts": round(time.time(), 3),
        "campaign": campaign,
        "run_id": run_id,
        "dry_run": bool(dry_run),
        "confirmed": confirmed,
        "base_branch": resolved_base_branch,
        "base_commit": resolved_base_sha or base_commit,
        "candidate_commit": candidate_commit,
        "target_branch": target_branch,
        "commits": verified_commits,
        "diffstat": diffstat,
        "protection": pinfo,
        "integrity": {
            "ok": True,
            "chain_tip": vinfo.get("chain_tip") or "",
            "freeze_hash": vinfo.get("freeze_hash") or "",
            "events": vinfo.get("events", 0),
            "anchored_score_runs": sorted(set(anchored_run_ids_used)),
        },
        "metrics": {
            "name": metric_name,
            "direction": direction,
            "independently_scored": independently_scored,
            "baseline_n": len(base_scores),
            "baseline_mean": round(statistics.fmean(base_scores), 8) if base_scores else None,
            "baseline_scores": base_scores,
            "candidate_n": len(cand_scores),
            "candidate_mean": round(statistics.fmean(cand_scores), 8) if cand_scores else None,
            "candidate_scores": cand_scores,
            "discrepancies": discrepancies,
        },
        "decide": decide_summary,
        "val_budget": val_budget_info,
        "ablation": ablation_doc,
        "confirmation": confirm_obj,
        "export_parity": export_parity,
        "dead_ends_count": len(failure_rows),
        "warnings": warnings,
    }
    canon = json.dumps(attestation, sort_keys=True, separators=(",", ":")).encode("utf-8")
    attestation["attestation_sha256"] = hashlib.sha256(canon).hexdigest()

    # Write attestation.json FIRST so any OpenSSH signature covers its exact on-disk bytes!
    out_dir = root / "experiments" / "finalize" / f"{label_slug}-{shortsha}"
    out_dir.mkdir(parents=True, exist_ok=True)
    pr_summary_path = out_dir / "PR_SUMMARY.md"
    attestation_path = out_dir / "attestation.json"
    attestation_path.write_text(json.dumps(attestation, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    # 5b. Optional OpenSSH Ed25519 Attestation Signing & Verification (`nnharness.signing`)
    signature_info: Optional[Dict[str, Any]] = None
    signature_path: Optional[str] = None
    if sign_key is not None:
        try:
            from . import signing as _signing_mod  # type: ignore
        except Exception as e:  # noqa: BLE001
            return {
                "ok": False,
                "status": "signing_unavailable",
                "error": f"OpenSSH signing module unavailable: {e}",
                "attestation_path": str(attestation_path),
                "attestation": attestation,
            }
        key_p = Path(sign_key)
        if not key_p.is_absolute():
            key_p = (root / key_p) if (root / key_p).exists() else key_p.resolve()
        sig_res = _signing_mod.sign_file(attestation_path, key_p, identity=signer_identity)
        if not sig_res.get("ok"):
            return {
                "ok": False,
                "status": "signing_failed",
                "error": sig_res.get("error") or "Failed to sign attestation.json",
                "signature_result": sig_res,
                "attestation_path": str(attestation_path),
                "attestation": attestation,
            }
        signature_path = str(sig_res.get("signature") or "")
        verified_flag: Optional[bool] = None
        verify_res: Optional[Dict[str, Any]] = None
        if allowed_signers is not None:
            as_p = Path(allowed_signers)
            if not as_p.is_absolute():
                as_p = (root / as_p) if (root / as_p).exists() else as_p.resolve()
            verify_res = _signing_mod.verify_signature(
                attestation_path,
                Path(signature_path),
                as_p,
                identity=signer_identity,
            )
            verified_flag = bool(verify_res.get("ok") and verify_res.get("verified"))
            if not verified_flag:
                return {
                    "ok": False,
                    "status": "signature_verify_failed",
                    "error": (verify_res.get("error") if isinstance(verify_res, dict) else None)
                    or "Attestation signature failed verification against allowed_signers",
                    "signature_result": sig_res,
                    "signature_verification": verify_res,
                    "attestation_path": str(attestation_path),
                    "attestation": attestation,
                }
        signature_info = {
            "signature": signature_path,
            "namespace": sig_res.get("namespace"),
            "identity": sig_res.get("identity") or signer_identity,
            "file_sha256": sig_res.get("file_sha256"),
            "sig_sha256": sig_res.get("sig_sha256"),
            "verified": verified_flag,
            "verification": verify_res,
        }

    pr_summary_md = _render_pr_summary(attestation, failure_rows, signature_info=signature_info)
    pr_summary_path.write_text(pr_summary_md, encoding="utf-8")

    # 6. Branch Creation & Draft PR (only when dry_run=False)
    branch_created = False
    branch_head: Optional[str] = None
    commits_applied = 0
    pushed = False
    pr_created = False
    pr_url: Optional[str] = None
    pr_error: Optional[str] = None

    pr_title = f"nn: verified {label_slug} ({metric_name}: {attestation['metrics']['candidate_mean']})"
    planned_push_cmd = ["git", "push", "-u", "origin", target_branch]
    planned_pr_cmd = [
        "gh", "pr", "create", "--draft",
        "--base", resolved_base_branch,
        "--head", target_branch,
        "--title", pr_title,
        "--body-file", str(pr_summary_path),
    ]

    if not dry_run:
        if not in_git or not resolved_base_sha:
            return {
                "ok": False,
                "status": "not_a_git_repo",
                "error": "Cannot create clean branch outside a git repository",
                "pr_summary_path": str(pr_summary_path),
                "attestation_path": str(attestation_path),
                "attestation": attestation,
            }
        bres = _create_clean_branch(
            root,
            cfg,
            base_commit=resolved_base_sha,
            target_branch=target_branch,
            commits=verified_commits,
        )
        if not bres.get("ok"):
            return {
                "ok": False,
                "status": bres.get("status", "branch_creation_failed"),
                "error": bres.get("error"),
                "pr_summary_path": str(pr_summary_path),
                "attestation_path": str(attestation_path),
                "attestation": attestation,
            }
        branch_created = True
        branch_head = bres.get("branch_head")
        commits_applied = int(bres.get("commits_applied", 0))

        if create_pr:
            # Verify `origin` remote exists and push target_branch BEFORE invoking `gh pr create --draft`
            rc_rem, rem_url, _ = safe_git(root, "remote", "get-url", "origin")
            if rc_rem != 0 or not rem_url.strip():
                manual_cmd = f"git remote add origin <url> && git push -u origin {target_branch}"
                pr_error = (
                    f"No 'origin' git remote configured; clean branch '{target_branch}' created locally "
                    f"but cannot push or open draft PR. Run manually: {manual_cmd}"
                )
                return {
                    "ok": False,
                    "status": "pr_push_failed",
                    "error": pr_error,
                    "branch": target_branch,
                    "branch_created": True,
                    "branch_head": branch_head,
                    "commits_applied": commits_applied,
                    "pushed": False,
                    "pr_created": False,
                    "pr_error": pr_error,
                    "planned_push_cmd": planned_push_cmd,
                    "planned_pr_cmd": planned_pr_cmd,
                    "pr_summary_path": str(pr_summary_path),
                    "attestation_path": str(attestation_path),
                    "pr_summary_md": pr_summary_md,
                    "attestation": attestation,
                }

            rc_push, _, err_push = safe_git(root, "push", "-u", "origin", target_branch, timeout=60.0)
            if rc_push != 0:
                pr_error = (
                    f"git push -u origin {target_branch} failed ({err_push.strip()[:250]}); "
                    f"branch created locally. Push manually with: git push -u origin {target_branch}"
                )
                return {
                    "ok": False,
                    "status": "pr_push_failed",
                    "error": pr_error,
                    "branch": target_branch,
                    "branch_created": True,
                    "branch_head": branch_head,
                    "commits_applied": commits_applied,
                    "pushed": False,
                    "pr_created": False,
                    "pr_error": pr_error,
                    "planned_push_cmd": planned_push_cmd,
                    "planned_pr_cmd": planned_pr_cmd,
                    "pr_summary_path": str(pr_summary_path),
                    "attestation_path": str(attestation_path),
                    "pr_summary_md": pr_summary_md,
                    "attestation": attestation,
                }
            pushed = True

            gh_exe = shutil.which("gh")
            if not gh_exe:
                pr_error = "gh CLI not found in PATH; branch pushed to origin but draft PR was not opened"
                return {
                    "ok": False,
                    "status": "pr_create_failed",
                    "error": pr_error,
                    "branch": target_branch,
                    "branch_created": True,
                    "branch_head": branch_head,
                    "commits_applied": commits_applied,
                    "pushed": True,
                    "pr_created": False,
                    "pr_error": pr_error,
                    "planned_push_cmd": planned_push_cmd,
                    "planned_pr_cmd": planned_pr_cmd,
                    "pr_summary_path": str(pr_summary_path),
                    "attestation_path": str(attestation_path),
                    "pr_summary_md": pr_summary_md,
                    "attestation": attestation,
                }
            try:
                proc = subprocess.run(
                    [gh_exe, *planned_pr_cmd[1:]],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                )
                if proc.returncode == 0:
                    pr_created = True
                    pr_url = (proc.stdout or "").strip().splitlines()[-1] if (proc.stdout or "").strip() else None
                else:
                    pr_error = (proc.stderr or proc.stdout or f"gh exited {proc.returncode}").strip()[:400]
                    return {
                        "ok": False,
                        "status": "pr_create_failed",
                        "error": pr_error,
                        "branch": target_branch,
                        "branch_created": True,
                        "branch_head": branch_head,
                        "commits_applied": commits_applied,
                        "pushed": True,
                        "pr_created": False,
                        "pr_error": pr_error,
                        "planned_push_cmd": planned_push_cmd,
                        "planned_pr_cmd": planned_pr_cmd,
                        "pr_summary_path": str(pr_summary_path),
                        "attestation_path": str(attestation_path),
                        "pr_summary_md": pr_summary_md,
                        "attestation": attestation,
                    }
            except (OSError, subprocess.SubprocessError) as e:
                pr_error = f"{type(e).__name__}: {e}"
                return {
                    "ok": False,
                    "status": "pr_create_failed",
                    "error": pr_error,
                    "branch": target_branch,
                    "branch_created": True,
                    "branch_head": branch_head,
                    "commits_applied": commits_applied,
                    "pushed": True,
                    "pr_created": False,
                    "pr_error": pr_error,
                    "planned_push_cmd": planned_push_cmd,
                    "planned_pr_cmd": planned_pr_cmd,
                    "pr_summary_path": str(pr_summary_path),
                    "attestation_path": str(attestation_path),
                    "pr_summary_md": pr_summary_md,
                    "attestation": attestation,
                }

    return {
        "ok": True,
        "status": "dry_run" if dry_run else ("pr_created" if pr_created else "branch_created"),
        "dry_run": bool(dry_run),
        "branch": target_branch,
        "base_branch": resolved_base_branch,
        "branch_created": branch_created,
        "branch_head": branch_head,
        "commits_applied": commits_applied,
        "commits": verified_commits,
        "pushed": pushed,
        "pr_created": pr_created,
        "pr_url": pr_url,
        "pr_error": pr_error,
        "planned_push_cmd": planned_push_cmd if create_pr else None,
        "planned_pr_cmd": planned_pr_cmd if create_pr else None,
        "pr_summary_path": str(pr_summary_path),
        "attestation_path": str(attestation_path),
        "signature_path": signature_path,
        "signature": signature_info,
        "pr_summary_md": pr_summary_md,
        "attestation": attestation,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn finalize",
        description="Verify integrity & statistical decision, render PR_SUMMARY.md + attestation.json, and build a clean branch.",
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--campaign", default=None, help="nnloop campaign name under experiments/loop/")
    ap.add_argument("--run", dest="run_id", default=None, help="Standalone run ID under runs/")
    ap.add_argument("--base", dest="base_branch", default="main", help="Base git branch (default: main)")
    ap.add_argument("--branch", dest="branch_name", default=None, help="Override clean target branch name")
    ap.add_argument("--reverify", action="store_true", help="Re-run independent frozen evaluator (`nn score --isolate`)")
    ap.add_argument("--create-pr", action="store_true", help="Open a draft PR via `gh pr create --draft` (never auto-merges)")
    ap.add_argument("--dry-run", action="store_true", help="Generate attestation & PR_SUMMARY.md without creating branch or PR")
    ap.add_argument("--allow-unconfirmed", action="store_true", help="Allow finalizing without full confirmation panel")
    ap.add_argument("--sign-key", dest="sign_key", default=None, help="Optional OpenSSH Ed25519 private key to sign attestation.json")
    ap.add_argument("--allowed-signers", dest="allowed_signers", default=None, help="Optional allowed_signers file to verify signature")
    ap.add_argument("--signer-identity", dest="signer_identity", default="verifier@nnharness", help="OpenSSH signer identity (default: verifier@nnharness)")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = ap.parse_args(argv)

    res = finalize_campaign(
        Path(args.root),
        campaign=args.campaign,
        run_id=args.run_id,
        base_branch=args.base_branch,
        branch_name=args.branch_name,
        reverify=args.reverify,
        create_pr=args.create_pr,
        dry_run=args.dry_run,
        allow_unconfirmed=args.allow_unconfirmed,
        sign_key=Path(args.sign_key) if args.sign_key else None,
        allowed_signers=Path(args.allowed_signers) if args.allowed_signers else None,
        signer_identity=args.signer_identity,
    )
    if args.as_json:
        out = {k: v for k, v in res.items() if k != "pr_summary_md"}
        print(json.dumps(out, indent=2, sort_keys=True))
    else:
        if res.get("ok"):
            print(f"OK [{res['status']}]: branch={res['branch']} (created={res['branch_created']})")
            print(f"  PR summary : {res['pr_summary_path']}")
            print(f"  Attestation: {res['attestation_path']}")
            if res.get("pr_url"):
                print(f"  Draft PR   : {res['pr_url']}")
        else:
            sys.stderr.write(f"finalize refused [{res.get('status')}]: {res.get('error')}\n")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
