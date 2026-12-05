"""Publication-Ready Anti-Slop Reproducibility & Model Cards (`nn card`, Python 3.8+ pure stdlib).

Synthesizes live harness provenance artifacts (`attestation.json`, `closure.json`,
`data_manifest.json`, `val_budget.json`, `FailureMemory`, `eval_bridge` imports,
`ablation.json`, `nnremote` cost ledger, and `integrity.jsonl`) into:
  - `md`:                Anti-Slop Disclosure Banner + Reproducibility Card (Markdown)
  - `hf-model-card`:     Valid HuggingFace Model Card YAML frontmatter (`model-index`) + body
  - `latex`:             Publication-ready `booktabs` LaTeX comparison table
  - `neurips-checklist`: Auto-filled NeurIPS / ICML Reproducibility Checklist with evidence
"""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import _scrub, compliance
from ._common import is_finite_real, iso_now, load_config_fast, read_json_dict, safe_git
from .decide import CampaignAlphaLedger, mde_power
from .plugins import plugin_closure_manifest
from .search import FailureMemory
from .version import VERSION

SCHEMA_CARD = "nnharness.card/v1"
VALID_FORMATS: Tuple[str, ...] = ("md", "hf-model-card", "latex", "neurips-checklist")


def _read_jsonl_dicts(path: Path) -> List[Dict[str, Any]]:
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
            except (ValueError, RecursionError):
                continue
    except OSError:
        return []
    return out


def _pearson_r(xs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    if len(xs) != len(ys) or len(xs) < 2:
        return None
    mx = statistics.fmean(xs)
    my = statistics.fmean(ys)
    dx = [x - mx for x in xs]
    dy = [y - my for y in ys]
    vx = sum(v * v for v in dx)
    vy = sum(v * v for v in dy)
    if vx <= 1e-18 or vy <= 1e-18:
        return None
    r = sum(a * b for a, b in zip(dx, dy)) / math.sqrt(vx * vy)
    return round(max(-1.0, min(1.0, r)), 4) if math.isfinite(r) else None


def _fmt_num(v: Any, digits: int = 4, signed: bool = False) -> str:
    if not is_finite_real(v):
        return "-"
    fv = float(v)
    return f"{fv:+.{digits}g}" if signed else f"{fv:.{digits}g}"


def _yaml_scalar(val: Any) -> str:
    s = str(val or "").replace("\r", " ").replace("\n", " ").strip()
    if not s:
        return '""'
    if any(ch in s for ch in (":", "#", "[", "]", "{", "}", ",", "&", "*", "?", "|", ">", "'", '"', "%", "@", "`")) or s.lower() in ("true", "false", "null", "yes", "no", "on", "off"):
        return json.dumps(s)
    return s


def _latex_escape(val: Any) -> str:
    s = str(val if val is not None else "-")
    repl = (
        ("\\", r"\textbackslash{}"),
        ("&", r"\&"),
        ("%", r"\%"),
        ("$", r"\$"),
        ("#", r"\#"),
        ("_", r"\_"),
        ("{", r"\{"),
        ("}", r"\}"),
        ("~", r"\textasciitilde{}"),
        ("^", r"\textasciicircum{}"),
    )
    for k, v in repl:
        s = s.replace(k, v)
    return s.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


def _md_cell(val: Any) -> str:
    return str(val if val is not None else "-").replace("|", "\\|").replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


def _resolve_campaign_dir(root: Path, campaign: Optional[str]) -> Tuple[Optional[str], Optional[Path]]:
    loop_root = root / "experiments" / "loop"
    if campaign:
        cdir = loop_root / campaign
        return campaign, (cdir if cdir.is_dir() else None)
    if loop_root.is_dir():
        cands = sorted(
            [d for d in loop_root.iterdir() if d.is_dir() and ((d / "state.json").is_file() or (d / "ledger.jsonl").is_file())],
            key=lambda d: (d / "state.json").stat().st_mtime if (d / "state.json").is_file() else d.stat().st_mtime,
            reverse=True,
        )
        if cands:
            return cands[0].name, cands[0]
    return None, None


def _find_latest_attestation(root: Path, campaign: Optional[str]) -> Optional[Dict[str, Any]]:
    candidates: List[Path] = []
    fin_dir = root / "experiments" / "finalize"
    if fin_dir.is_dir():
        for p in fin_dir.glob("*/attestation.json"):
            candidates.append(p)
    for extra in (root / "experiments" / "attestation.json", root / "attestation.json"):
        if extra.is_file():
            candidates.append(extra)
    runs_dir = root / "runs"
    if runs_dir.is_dir():
        for p in runs_dir.glob("*/attestation.json"):
            candidates.append(p)
    candidates.sort(key=lambda p: p.stat().st_mtime if p.is_file() else 0.0, reverse=True)
    if campaign:
        for p in candidates:
            doc = read_json_dict(p)
            if doc and doc.get("campaign") == campaign:
                return doc
    for p in candidates:
        doc = read_json_dict(p)
        if doc:
            return doc
    return None


def _find_closure_doc(root: Path) -> Optional[Dict[str, Any]]:
    for cand in (
        root / ".claude" / "state" / "closure.json",
        root / "experiments" / "closure.json",
        root / "closure.json",
    ):
        doc = read_json_dict(cand)
        if doc:
            return doc
    runs_dir = root / "runs"
    if runs_dir.is_dir():
        for p in sorted(runs_dir.glob("*/closure.json"), key=lambda x: x.stat().st_mtime, reverse=True):
            doc = read_json_dict(p)
            if doc:
                return doc
    return None


def _collect_remote_and_compute_costs(root: Path, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Aggregate total campaign GPU-hours and USD across `nnremote` ledgers (including failed/discarded runs)."""
    ledger_paths: List[Path] = []
    rc, gcommon, _ = safe_git(root, "rev-parse", "--git-common-dir")
    if rc == 0 and gcommon.strip():
        gc_p = Path(gcommon.strip())
        if not gc_p.is_absolute():
            gc_p = (root / gc_p).resolve()
        shared = gc_p / "nn-training-remote-ledger.jsonl"
        if shared.is_file():
            ledger_paths.append(shared)
    legacy = root / ".claude" / "state" / "remote-ledger.jsonl"
    if legacy.is_file() and legacy not in ledger_paths:
        ledger_paths.append(legacy)

    by_job: Dict[str, Dict[str, Any]] = {}
    anon_usd = 0.0
    anon_gpu_h = 0.0
    for lp in ledger_paths:
        for row in _read_jsonl_dicts(lp):
            ev = str(row.get("event") or row.get("type") or "").lower()
            jid = str(row.get("reservation_id") or row.get("run_id") or row.get("job_id") or "").strip()
            usd_val: Optional[float] = None
            for uk in ("actual_usd", "usd", "cost_usd", "reserved_usd", "amount_usd", "delta_usd"):
                if is_finite_real(row.get(uk)):
                    usd_val = float(row[uk])
                    break
            hrs_val: Optional[float] = None
            for hk in ("gpu_hours", "actual_gpu_hours", "hours", "actual_hours"):
                if is_finite_real(row.get(hk)):
                    hrs_val = float(row[hk])
                    break
            if hrs_val is None and is_finite_real(row.get("duration_s")):
                gpus = int(row.get("gpus") or row.get("num_gpus") or 1)
                hrs_val = (float(row["duration_s"]) / 3600.0) * max(1, gpus)
            status = str(row.get("state") or row.get("status") or ev or "").lower()
            failed = status in ("failed", "error", "timeout", "crashed", "killed", "interrupted")

            if jid:
                rec = by_job.setdefault(jid, {"usd": 0.0, "gpu_hours": 0.0, "failed": False, "settled": False})
                if ev in ("settle", "settled", "charge", "complete", "completed"):
                    if usd_val is not None:
                        rec["usd"] = max(0.0, usd_val)
                    if hrs_val is not None:
                        rec["gpu_hours"] = max(0.0, hrs_val)
                    rec["settled"] = True
                elif ev in ("release", "cancel", "cancelled"):
                    if not rec["settled"]:
                        rec["usd"] = 0.0
                else:
                    if not rec["settled"] and usd_val is not None:
                        rec["usd"] = max(rec["usd"], max(0.0, usd_val))
                    if hrs_val is not None:
                        rec["gpu_hours"] = max(rec["gpu_hours"], max(0.0, hrs_val))
                if failed:
                    rec["failed"] = True
            else:
                if usd_val is not None and usd_val > 0:
                    anon_usd += usd_val
                if hrs_val is not None and hrs_val > 0:
                    anon_gpu_h += hrs_val

    remote_usd = round(sum(r["usd"] for r in by_job.values()) + anon_usd, 4)
    remote_gpu_h = round(sum(r["gpu_hours"] for r in by_job.values()) + anon_gpu_h, 4)
    failed_jobs = sum(1 for r in by_job.values() if r["failed"])
    failed_usd = round(sum(r["usd"] for r in by_job.values() if r["failed"]), 4)

    # Also compute local run wall-time hours across runs/*/result.json (including failed runs)
    local_wall_s = 0.0
    local_runs = 0
    local_failed_runs = 0
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    if runs_dir.is_dir():
        for rdir in sorted(runs_dir.iterdir()):
            if not rdir.is_dir() or rdir.name.startswith((".", "_")):
                continue
            res = read_json_dict(rdir / "result.json")
            if not res:
                continue
            local_runs += 1
            if str(res.get("state") or "").lower() in ("failed", "timeout", "crashed", "interrupted"):
                local_failed_runs += 1
            if is_finite_real(res.get("duration_s")) and float(res["duration_s"]) > 0:
                local_wall_s += float(res["duration_s"])

    local_hours = round(local_wall_s / 3600.0, 4)
    total_gpu_hours = remote_gpu_h if remote_gpu_h > 0 else local_hours

    return {
        "total_usd": remote_usd,
        "failed_usd": failed_usd,
        "total_gpu_hours": total_gpu_hours,
        "remote_gpu_hours": remote_gpu_h,
        "local_wall_hours": local_hours,
        "remote_jobs": len(by_job),
        "failed_remote_jobs": failed_jobs,
        "local_runs": local_runs,
        "local_failed_runs": local_failed_runs,
        "includes_failed_runs": True,
    }


def _collect_eval_bridge_imports(root: Path) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    seen = set()
    scan_paths: List[Path] = []
    for pat in ("experiments/evals/*.json", "experiments/eval_import*.json", "runs/*/eval_import*.json"):
        scan_paths.extend(sorted(root.glob(pat)))
    for p in scan_paths:
        if p in seen or not p.is_file():
            continue
        seen.add(p)
        doc = read_json_dict(p)
        if not doc:
            continue
        if doc.get("schema") in ("nnharness.eval_import/v1", "nnharness.eval_result/v1") or "benchmark" in doc or "tasks" in doc:
            found.append({
                "path": p.relative_to(root).as_posix(),
                "source": doc.get("source") or doc.get("framework") or "eval_bridge",
                "benchmark": doc.get("benchmark") or doc.get("task") or p.stem,
                "score": doc.get("score") if is_finite_real(doc.get("score")) else doc.get("overall_score"),
                "items": doc.get("total_items") or doc.get("n_items") or len(doc.get("items") or []),
                "date_pinned": bool(doc.get("date_pinned") or doc.get("prompt_hash")),
            })
    return found


def _collect_failure_memory(root: Path, camp_dir: Optional[Path]) -> List[Dict[str, Any]]:
    paths: List[Path] = []
    if camp_dir is not None:
        paths.append(camp_dir / "failure-memory.jsonl")
    loop_root = root / "experiments" / "loop"
    if loop_root.is_dir():
        for p in sorted(loop_root.glob("*/failure-memory.jsonl")):
            if p not in paths:
                paths.append(p)
    gfm = root / ".nnharness" / "failure-memory.jsonl"
    if gfm not in paths:
        paths.append(gfm)
    rows: List[Dict[str, Any]] = []
    seen = set()
    for fp in paths:
        if not fp.is_file():
            continue
        for r in FailureMemory(fp).all_rows():
            key = (r.get("condition"), r.get("failed_change"), r.get("commit"), r.get("iteration"))
            if key not in seen:
                seen.add(key)
                rows.append(r)
    return rows


def _scrub_card_text(text: str, cfg: Optional[Dict[str, Any]], *, redact_paths: bool = True) -> str:
    """Scrub BOTH secrets/sealed paths and raw PII from rendered card text."""
    out = _scrub.scrub_text(str(text or ""), cfg, redact_paths=redact_paths)
    pii_fn = getattr(compliance, "scrub_pii_text", None)
    if callable(pii_fn):
        out = str(pii_fn(out))
    return out


def _scrub_card_obj(obj: Any, cfg: Optional[Dict[str, Any]], *, redact_paths: bool = True) -> Any:
    """Recursively scrub BOTH secrets/sealed paths and raw PII from nested evidence objects."""
    comp_fn = getattr(compliance, "scrub_pii_and_secrets_obj", None)
    base = comp_fn(obj, cfg, redact_paths=redact_paths) if callable(comp_fn) else obj
    cleaned = _scrub.scrub_obj(base, cfg, redact_paths=redact_paths)
    pii_fn = getattr(compliance, "scrub_pii_text", None)
    if callable(pii_fn) and isinstance(cleaned, dict):
        return {str(pii_fn(str(k))): v for k, v in cleaned.items()}
    return cleaned


def _build_assurance_vector(
    *,
    cfg: Dict[str, Any],
    disclosure: Dict[str, Any],
    base_scores: Sequence[float],
    cand_scores: Sequence[float],
    independently_scored: bool,
    vaccine_state: Optional[Dict[str, Any]],
    audit_state: Optional[Dict[str, Any]],
    ablation: Optional[Dict[str, Any]],
    mde_info: Optional[Dict[str, Any]],
    eval_imports: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Compute a concise 3-Axis Assurance Vector separating procedural, statistical, and unfrozen risk."""
    proc_signals = {
        "integrity_chain_anchored": bool(disclosure.get("integrity_chain_tip")),
        "frozen_evaluator_hash": bool(disclosure.get("freeze_hash")),
        "closure_recorded": bool(disclosure.get("closure_sha256")),
        "independently_scored": bool(independently_scored),
        "grader_vaccine_passed": bool(isinstance(vaccine_state, dict) and vaccine_state.get("ok")),
    }
    proc_score = sum(1 for v in proc_signals.values() if v)
    proc_level = "STRONG" if proc_score >= 4 else ("PARTIAL" if proc_score >= 2 else "WEAK")
    proc_summary = (
        f"{proc_level} ({proc_score}/5: chain={'yes' if proc_signals['integrity_chain_anchored'] else 'no'}, "
        f"freeze={'yes' if proc_signals['frozen_evaluator_hash'] else 'no'}, "
        f"independent_score={'yes' if proc_signals['independently_scored'] else 'no'}, "
        f"vaccine={'PASS' if proc_signals['grader_vaccine_passed'] else 'no'})"
    )

    total_q = int(disclosure.get("total_candidates_tried_Q") or 1)
    mult_method = str(disclosure.get("multiplicity_method") or "holm")
    stat_signals = {
        "multi_seed_panel": len(base_scores) >= 2 and len(cand_scores) >= 2,
        "significance_reported": (
            is_finite_real(disclosure.get("adjusted_p")) or is_finite_real(disclosure.get("e_value"))
        ),
        "multiplicity_accounted": total_q >= 1 and bool(mult_method),
        "power_or_mde_reported": isinstance(mde_info, dict) and bool(mde_info),
        "causal_ablation_present": isinstance(ablation, dict) and bool(ablation),
    }
    stat_score = sum(1 for v in stat_signals.values() if v)
    stat_level = "STRONG" if stat_score >= 4 else ("PARTIAL" if stat_score >= 2 else "WEAK")
    stat_summary = (
        f"{stat_level} ({stat_score}/5: n={len(base_scores)}v{len(cand_scores)}, Q={total_q} [{mult_method}], "
        f"p_adj={_fmt_num(disclosure.get('adjusted_p'))}, e={_fmt_num(disclosure.get('e_value'))}, "
        f"ablation={'yes' if stat_signals['causal_ablation_present'] else 'no'})"
    )

    unfrozen_items: List[str] = []
    loop_cfg = cfg.get("loop") if isinstance(cfg.get("loop"), dict) else {}
    ed_paths = list(loop_cfg.get("editable_paths") or []) if isinstance(loop_cfg, dict) else []
    if ed_paths:
        unfrozen_items.append(f"editable_paths={len(ed_paths)}")
    else:
        unfrozen_items.append("training_code_unfrozen")
    if not disclosure.get("data_merkle_sha256"):
        unfrozen_items.append("data_manifest_unpinned")
    if not (isinstance(audit_state, dict) and audit_state.get("ok")):
        unfrozen_items.append("supply_chain_unaudited")
    if not proc_signals["independently_scored"]:
        unfrozen_items.append("trainer_self_reported_metric")
    if not cfg.get("sealed_paths"):
        unfrozen_items.append("no_sealed_holdout_paths")
    if any(not bool(imp.get("date_pinned")) for imp in eval_imports):
        unfrozen_items.append("unpinned_external_evals")
    unfrozen_summary = ", ".join(unfrozen_items) if unfrozen_items else "minimal (editable code/hyperparameters only)"

    return {
        "procedural_integrity": {
            "level": proc_level,
            "score": proc_score,
            "max_score": 5,
            "summary": proc_summary,
            "signals": proc_signals,
        },
        "statistical_epistemic_health": {
            "level": stat_level,
            "score": stat_score,
            "max_score": 5,
            "summary": stat_summary,
            "signals": stat_signals,
        },
        "unfrozen_surface": {
            "items": unfrozen_items,
            "summary": unfrozen_summary,
        },
    }


def _render_assurance_vector_md(ev: Dict[str, Any]) -> List[str]:
    av = ev.get("assurance_vector") or {}
    proc_s = str((av.get("procedural_integrity") or {}).get("summary") or "UNAVAILABLE")
    stat_s = str((av.get("statistical_epistemic_health") or {}).get("summary") or "UNAVAILABLE")
    unfr_s = str((av.get("unfrozen_surface") or {}).get("summary") or "UNAVAILABLE")
    return [
        "## 3-Axis Assurance Vector",
        "",
        "| Procedural Integrity | Statistical / Epistemic Health | Unfrozen Surface |",
        "|---|---|---|",
        f"| {_md_cell(proc_s)} | {_md_cell(stat_s)} | {_md_cell(unfr_s)} |",
        "",
    ]


def collect_card_evidence(root: Path, *, campaign: Optional[str] = None) -> Dict[str, Any]:
    """Collect and synthesize all provenance artifacts under `root` for card rendering."""
    root_p = Path(root).resolve()
    cfg = load_config_fast(root_p)
    camp_name, camp_dir = _resolve_campaign_dir(root_p, campaign)

    att = _find_latest_attestation(root_p, camp_name)
    closure = _find_closure_doc(root_p)
    data_manifest = read_json_dict(root_p / "experiments" / "data_manifest.json")
    audit_state = read_json_dict(root_p / ".claude" / "state" / "audit-stack.json")
    vaccine_state = read_json_dict(root_p / ".claude" / "state" / "grader-vaccine.json")
    freeze_state = read_json_dict(root_p / ".claude" / "state" / "frozen-hashes.json")
    plan_doc = read_json_dict(root_p / "experiments" / "PLAN.json")

    ablation: Optional[Dict[str, Any]] = None
    for ab_p in ([camp_dir / "ablation.json"] if camp_dir else []) + [root_p / "experiments" / "ablation.json"]:
        if ab_p.is_file():
            ablation = read_json_dict(ab_p)
            if ablation:
                break
    if ablation is None and isinstance(att, dict) and isinstance(att.get("ablation"), dict):
        ablation = att["ablation"]

    # Campaign ledger counts (kept / discarded / crashed)
    kept_cnt = 0
    discarded_cnt = 0
    crashed_cnt = 0
    iter_cnt = 0
    if camp_dir is not None and (camp_dir / "ledger.jsonl").is_file():
        for row in _read_jsonl_dicts(camp_dir / "ledger.jsonl"):
            if row.get("type") != "iteration":
                continue
            iter_cnt += 1
            st = str(row.get("status") or "").lower()
            if st in ("keep", "kept", "keep_simpler"):
                kept_cnt += 1
            elif st in ("crash", "crashed", "failed", "error", "timeout"):
                crashed_cnt += 1
            else:
                discarded_cnt += 1

    # Validation query budget (`val_budget.json`)
    val_q = 1
    mult_method = "holm"
    val_alpha = 0.05
    for vb_p in ([camp_dir / "val_budget.json"] if camp_dir else []) + [root_p / "experiments" / "val_budget.json"]:
        if not vb_p.is_file():
            continue
        vb_doc = read_json_dict(vb_p)
        if not vb_doc:
            continue
        try:
            ledger = CampaignAlphaLedger.load(vb_p)
            val_q = max(val_q, int(ledger.total_queries()))
        except Exception:  # noqa: BLE001
            pass
        for k in ("total_queries", "queries_used", "queries", "used", "count"):
            if isinstance(vb_doc.get(k), int) and not isinstance(vb_doc.get(k), bool) and vb_doc[k] >= 1:
                val_q = max(val_q, vb_doc[k])
        if vb_doc.get("method"):
            mult_method = str(vb_doc["method"])
        if is_finite_real(vb_doc.get("alpha")):
            val_alpha = float(vb_doc["alpha"])
        break

    # Integrity chain tip
    chain_rows = _read_jsonl_dicts(root_p / ".claude" / "state" / "integrity.jsonl")
    chain_tip = ""
    if chain_rows:
        chain_tip = str(chain_rows[-1].get("hash") or "")
    if not chain_tip and isinstance(att, dict):
        chain_tip = str((att.get("integrity") or {}).get("chain_tip") or "")

    # Extract metrics, decide stats, seed correlation & MDE/power
    _mcfg = cfg.get("metric")
    mcfg: Dict[str, Any] = _mcfg if isinstance(_mcfg, dict) else {}
    att_met = (att.get("metrics") or {}) if isinstance(att, dict) else {}
    att_dec = (att.get("decide") or {}) if isinstance(att, dict) else {}

    metric_name = str(att_met.get("name") or mcfg.get("name") or "metric")
    direction = str(att_met.get("direction") or mcfg.get("direction") or "minimize")
    base_scores = [float(x) for x in (att_met.get("baseline_scores") or []) if is_finite_real(x)]
    cand_scores = [float(x) for x in (att_met.get("candidate_scores") or []) if is_finite_real(x)]
    base_mean = att_met.get("baseline_mean") if is_finite_real(att_met.get("baseline_mean")) else (statistics.fmean(base_scores) if base_scores else None)
    cand_mean = att_met.get("candidate_mean") if is_finite_real(att_met.get("candidate_mean")) else (statistics.fmean(cand_scores) if cand_scores else None)
    base_sd = statistics.stdev(base_scores) if len(base_scores) >= 2 else None
    cand_sd = statistics.stdev(cand_scores) if len(cand_scores) >= 2 else None
    seed_r = _pearson_r(base_scores, cand_scores)

    mde_info: Optional[Dict[str, Any]] = None
    if isinstance(plan_doc, dict) and isinstance(plan_doc.get("power_analysis"), dict):
        mde_info = plan_doc["power_analysis"]
    elif base_sd is not None and base_sd > 0 and len(base_scores) >= 2:
        try:
            mde_info = mde_power(base_sd, len(base_scores), alpha=val_alpha, power=0.80, paired=(seed_r is not None))
        except (ValueError, ZeroDivisionError):
            mde_info = None

    dec_q = int(att_dec.get("queries") or 1) if isinstance(att_dec, dict) else 1
    total_q = max(1, iter_cnt, val_q, dec_q)
    if isinstance(att_dec, dict) and att_dec.get("multiplicity_method"):
        mult_method = str(att_dec["multiplicity_method"])

    raw_p = att_dec.get("raw_p") if is_finite_real(att_dec.get("raw_p")) else att_dec.get("p")
    adj_p = att_dec.get("adjusted_p") if is_finite_real(att_dec.get("adjusted_p")) else (att_dec.get("p_adjusted") if is_finite_real(att_dec.get("p_adjusted")) else att_dec.get("p"))
    ev_field = att_dec.get("e_value")
    e_val = ev_field.get("e_value") if isinstance(ev_field, dict) else ev_field
    _raw_ci = att_dec.get("interval")
    ci = _raw_ci if isinstance(_raw_ci, list) and len(_raw_ci) == 2 else None
    diff_v = att_dec.get("diff") if is_finite_real(att_dec.get("diff")) else (
        (float(cand_mean) - float(base_mean))
        if (base_mean is not None and cand_mean is not None and is_finite_real(base_mean) and is_finite_real(cand_mean))
        else None
    )

    costs = _collect_remote_and_compute_costs(root_p, cfg)
    dead_ends = _collect_failure_memory(root_p, camp_dir)
    eval_imports = _collect_eval_bridge_imports(root_p)
    plug_manifest = plugin_closure_manifest(root_p)
    figure_audits: List[Dict[str, Any]] = []
    runs_dir = root_p / (cfg.get("runs_dir") or "runs")
    if runs_dir.is_dir():
        for rdir in sorted(runs_dir.iterdir()):
            if not rdir.is_dir() or rdir.name.startswith((".", "_")):
                continue
            sdoc = read_json_dict(rdir / "score.json")
            if isinstance(sdoc, dict) and isinstance(sdoc.get("figure_audits"), list):
                for fa in sdoc["figure_audits"]:
                    if isinstance(fa, dict):
                        figure_audits.append({"run_id": rdir.name, **fa})

    disclosure = {
        "total_candidates_tried_Q": total_q,
        "kept": kept_cnt,
        "discarded": discarded_cnt,
        "crashed": crashed_cnt,
        "multiplicity_method": mult_method,
        "raw_p": float(raw_p) if (raw_p is not None and is_finite_real(raw_p)) else None,
        "adjusted_p": float(adj_p) if (adj_p is not None and is_finite_real(adj_p)) else None,
        "e_value": float(e_val) if (e_val is not None and is_finite_real(e_val)) else None,
        "seed_correlation_r": seed_r,
        "mde": mde_info.get("mde") if isinstance(mde_info, dict) else None,
        "power_target": 0.80,
        "alpha": val_alpha,
        "total_gpu_hours": costs["total_gpu_hours"],
        "total_usd": costs["total_usd"],
        "failed_usd": costs["failed_usd"],
        "includes_failed_runs": True,
        "integrity_chain_tip": chain_tip,
        "closure_sha256": str((closure or {}).get("closure_sha256") or ""),
        "data_merkle_sha256": str((data_manifest or {}).get("root_merkle_sha256") or ""),
        "freeze_hash": str((freeze_state or {}).get("bundle_hash") or (att or {}).get("integrity", {}).get("freeze_hash") or ""),
    }

    assurance_vector = _build_assurance_vector(
        cfg=cfg,
        disclosure=disclosure,
        base_scores=base_scores,
        cand_scores=cand_scores,
        independently_scored=bool(att_met.get("independently_scored")),
        vaccine_state=vaccine_state,
        audit_state=audit_state,
        ablation=ablation,
        mde_info=mde_info,
        eval_imports=eval_imports,
    )

    raw_evidence: Dict[str, Any] = {
        "project_name": str(cfg.get("name") or (att or {}).get("repo_name") or root_p.name),
        "campaign": camp_name or (att.get("campaign") if isinstance(att, dict) else None),
        "generated_at": iso_now(),
        "harness_version": VERSION,
        "metric": {
            "name": metric_name,
            "direction": direction,
            "baseline_n": len(base_scores),
            "baseline_mean": float(base_mean) if (base_mean is not None and is_finite_real(base_mean)) else None,
            "baseline_sd": float(base_sd) if (base_sd is not None and is_finite_real(base_sd)) else None,
            "candidate_n": len(cand_scores),
            "candidate_mean": float(cand_mean) if (cand_mean is not None and is_finite_real(cand_mean)) else None,
            "candidate_sd": float(cand_sd) if (cand_sd is not None and is_finite_real(cand_sd)) else None,
            "diff": float(diff_v) if (diff_v is not None and is_finite_real(diff_v)) else None,
            "ci_95": ci,
            "verdict": str(att_dec.get("decision") or "undecided"),
            "independently_scored": bool(att_met.get("independently_scored")),
        },
        "disclosure": disclosure,
        "assurance_vector": assurance_vector,
        "costs": costs,
        "attestation": att,
        "closure": closure,
        "data_manifest": data_manifest,
        "audit_stack": audit_state,
        "grader_vaccine": vaccine_state,
        "ablation": ablation,
        "eval_imports": eval_imports,
        "dead_ends": dead_ends,
        "figure_audits": figure_audits,
        "plugins": plug_manifest,
    }
    scrubbed_ev = _scrub_card_obj(raw_evidence, cfg, redact_paths=True)
    scrubbed_ev["cfg"] = cfg
    return scrubbed_ev


def _render_anti_slop_banner_md(ev: Dict[str, Any]) -> List[str]:
    d = ev["disclosure"]
    tip = d["integrity_chain_tip"][:16] if d["integrity_chain_tip"] else "unanchored"
    cl_sha = d["closure_sha256"][:16] if d["closure_sha256"] else "not-recorded"
    dm_sha = d["data_merkle_sha256"][:16] if d["data_merkle_sha256"] else "not-recorded"
    return [
        "> ### Anti-Slop Reproducibility Disclosure Banner",
        f"> - **Total Candidates Tried (`Q`):** `{d['total_candidates_tried_Q']}` "
        f"(kept: `{d['kept']}`, discarded: `{d['discarded']}`, crashed: `{d['crashed']}`)",
        f"> - **Multiplicity & Significance:** method=`{d['multiplicity_method']}`, "
        f"raw `p`=`{_fmt_num(d['raw_p'])}`, adjusted `p`=`{_fmt_num(d['adjusted_p'])}`, "
        f"`e`-value=`{_fmt_num(d['e_value'])}`",
        f"> - **Seed Power & Correlation:** seed correlation `r`=`{_fmt_num(d['seed_correlation_r'])}`, "
        f"MDE (80% power @ alpha={d['alpha']})=`{_fmt_num(d['mde'])}`",
        f"> - **Total Campaign Compute (incl. failed runs):** `{d['total_gpu_hours']:.4g}` GPU-hours | "
        f"`${d['total_usd']:.2f}` USD (failed runs: `${d['failed_usd']:.2f}`)",
        f"> - **Cryptographic Anchors:** integrity tip=`{tip}` | closure=`{cl_sha}` | data Merkle=`{dm_sha}`",
    ]


def _render_md_card(ev: Dict[str, Any]) -> str:
    m = ev["metric"]
    ci = m["ci_95"]
    ci_s = f"[{_fmt_num(ci[0], signed=True)}, {_fmt_num(ci[1], signed=True)}]" if ci else "-"
    lines = [
        f"# Reproducibility Card: {ev['project_name']}" + (f" (`{ev['campaign']}`)" if ev["campaign"] else ""),
        "",
        f"_Generated {ev['generated_at']} by `nn-training-harness` v{ev['harness_version']}._",
        "",
    ]
    lines.extend(_render_anti_slop_banner_md(ev))
    lines.append("")
    lines.extend(_render_assurance_vector_md(ev))
    lines += [
        "## Primary Metric Comparison",
        "",
        "| Metric | Direction | Baseline (mean +/- SD, n) | Candidate (mean +/- SD, n) | Delta | 95% CI | Verdict | Provenance |",
        "|---|---|---:|---:|---:|---|---|---|",
        f"| `{_md_cell(m['name'])}` | `{_md_cell(m['direction'])}` "
        f"| {_fmt_num(m['baseline_mean'])} +/- {_fmt_num(m['baseline_sd'])} (n={m['baseline_n']}) "
        f"| {_fmt_num(m['candidate_mean'])} +/- {_fmt_num(m['candidate_sd'])} (n={m['candidate_n']}) "
        f"| {_fmt_num(m['diff'], signed=True)} | {ci_s} | `{_md_cell(m['verdict'])}` "
        f"| `{'independent score.json' if m['independently_scored'] else 'trainer/unverified'}` |",
        "",
    ]

    dm = ev.get("data_manifest")
    if isinstance(dm, dict):
        _lics = dm.get("licenses")
        lics: Dict[str, Any] = _lics if isinstance(_lics, dict) else {}
        _syn = dm.get("synthetic_data")
        syn: Dict[str, Any] = _syn if isinstance(_syn, dict) else {}
        lines += [
            "## Data & License Provenance",
            "",
            f"- **Root Merkle SHA-256:** `{dm.get('root_merkle_sha256') or 'none'}` (`pii_mode={dm.get('pii_mode', 'unknown')}`)",
            f"- **Licenses:** code=`{lics.get('code_license', 'unknown')}`, "
            f"data=`{dm.get('data_license', lics.get('data_license', 'unknown'))}`, "
            f"weights=`{dm.get('model_weight_license', lics.get('model_weight_license', 'unknown'))}`",
            f"- **Synthetic Data:** enabled=`{bool(syn.get('enabled'))}`, share=`{syn.get('share', 0.0)}`",
            "",
        ]

    if ev["eval_imports"]:
        lines += ["## External Benchmark Evaluations (`eval_bridge`)", "", "| Benchmark | Source | Score | Items | Date-Pinned |", "|---|---|---:|---:|---|"]
        for imp in ev["eval_imports"][:20]:
            lines.append(
                f"| `{_md_cell(imp['benchmark'])}` | `{_md_cell(imp['source'])}` | {_fmt_num(imp['score'])} "
                f"| {imp['items']} | `{imp['date_pinned']}` |"
            )
        lines.append("")

    abl = ev.get("ablation")
    if isinstance(abl, dict) and abl:
        lines += ["## Causal Hunk Attribution (LOO Ablation)", ""]
        if isinstance(abl.get("markdown"), str) and abl["markdown"].strip():
            lines.append(abl["markdown"].strip())
        else:
            rows = abl.get("hunks") or abl.get("results") or []
            lines += ["| Symbol / Hunk | Delta Without | Classification |", "|---|---:|---|"]
            for h in rows[:25]:
                if isinstance(h, dict):
                    lines.append(
                        f"| `{_md_cell(h.get('symbol') or h.get('id') or 'hunk')}` | {_fmt_num(h.get('delta'), signed=True)} "
                        f"| `{_md_cell(h.get('classification') or h.get('verdict') or 'UNKNOWN')}` |"
                    )
        lines.append("")

    fa_rows = ev.get("figure_audits") or []
    if fa_rows:
        lines += [
            "## Figure & Plot Quality Audits (`figure_audit`)",
            "",
            "| Run ID | Artifact | Format | Quality Score | Issues | Verdict |",
            "|---|---|---|---:|---:|---|",
        ]
        for fa in fa_rows[:25]:
            lines.append(
                f"| `{_md_cell(fa.get('run_id'))}` | `{_md_cell(fa.get('filename'))}` | `{_md_cell(fa.get('format'))}` "
                f"| {_fmt_num(fa.get('quality_score'))} | {int(fa.get('issue_count') or 0)} "
                f"| `{'PASS' if fa.get('ok') else 'WARN'}` |"
            )
        lines.append("")

    lines += [f"## Negative Results & Dead Ends ({len(ev['dead_ends'])})", ""]
    if not ev["dead_ends"]:
        lines.append("_No dead ends recorded in `FailureMemory`._")
    else:
        for row in ev["dead_ends"][:25]:
            fc = _scrub_card_text(str(row.get("failed_change") or "unnamed"), ev["cfg"], redact_paths=True)
            ev_s = _scrub_card_text(str(row.get("evidence") or ""), ev["cfg"], redact_paths=True)
            lines.append(f"- **{fc}**: {ev_s}")
    lines.append("")
    return _scrub_card_text("\n".join(lines), ev["cfg"], redact_paths=True)


def _render_hf_model_card(ev: Dict[str, Any]) -> str:
    _dm = ev.get("data_manifest")
    dm: Dict[str, Any] = _dm if isinstance(_dm, dict) else {}
    _lics = dm.get("licenses")
    lics: Dict[str, Any] = _lics if isinstance(_lics, dict) else {}
    weight_lic = str(dm.get("model_weight_license") or lics.get("model_weight_license") or lics.get("code_license") or "other")
    if weight_lic.lower() in ("", "unknown", "none"):
        weight_lic = "other"
    splits = list((dm.get("splits") or {}).keys()) if isinstance(dm.get("splits"), dict) else []
    m = ev["metric"]

    yaml_lines = [
        "---",
        f"license: {_yaml_scalar(weight_lic)}",
        "tags:",
        "  - nn-training-harness",
        "  - reproducible-ml",
        "  - anti-slop-verified",
    ]
    if splits:
        yaml_lines.append("datasets:")
        for sp in splits[:10]:
            yaml_lines.append(f"  - {_yaml_scalar(sp)}")
    yaml_lines += [
        "model-index:",
        f"  - name: {_yaml_scalar(ev['project_name'])}",
        "    results:",
        "      - task:",
        f"          type: {_yaml_scalar(ev['campaign'] or 'ml-training')}",
        "        dataset:",
        f"          name: {_yaml_scalar(splits[0] if splits else 'project-eval')}",
        f"          type: {_yaml_scalar(splits[0] if splits else 'custom')}",
        "        metrics:",
        f"          - name: {_yaml_scalar(m['name'])}",
        f"            type: {_yaml_scalar(m['name'])}",
        f"            value: {m['candidate_mean'] if is_finite_real(m['candidate_mean']) else 0.0}",
        f"            verified: {'true' if m['independently_scored'] else 'false'}",
    ]
    for imp in ev["eval_imports"][:10]:
        if is_finite_real(imp.get("score")):
            yaml_lines += [
                f"          - name: {_yaml_scalar(imp['benchmark'])}",
                f"            type: {_yaml_scalar(imp['benchmark'])}",
                f"            value: {float(imp['score'])}",
                f"            verified: {'true' if imp.get('date_pinned') else 'false'}",
            ]
    yaml_lines.append("---")
    yaml_lines.append("")
    return _scrub_card_text("\n".join(yaml_lines) + _render_md_card(ev), ev["cfg"], redact_paths=True)


def _render_latex_card(ev: Dict[str, Any]) -> str:
    m = ev["metric"]
    d = ev["disclosure"]
    ci = m["ci_95"]
    ci_s = f"[{_fmt_num(ci[0], signed=True)}, {_fmt_num(ci[1], signed=True)}]" if ci else "--"
    tip = d["integrity_chain_tip"][:12] if d["integrity_chain_tip"] else "unanchored"
    av = ev.get("assurance_vector") or {}
    av_proc = _latex_escape((av.get("procedural_integrity") or {}).get("summary") or "-")
    av_stat = _latex_escape((av.get("statistical_epistemic_health") or {}).get("summary") or "-")
    av_unfr = _latex_escape((av.get("unfrozen_surface") or {}).get("summary") or "-")
    lines = [
        "% Requires \\usepackage{booktabs}",
        "\\begin{table}[t]",
        "  \\centering",
        f"  \\caption{{Verified comparison for {_latex_escape(ev['project_name'])} "
        f"($Q={d['total_candidates_tried_Q']}$ candidates tried: {d['kept']} kept, {d['discarded']} discarded, "
        f"{d['crashed']} crashed; multiplicity: {_latex_escape(d['multiplicity_method'])}; "
        f"compute: {d['total_gpu_hours']:.4g}\\,GPU-h, \\${d['total_usd']:.2f} incl.\\ failed runs; "
        f"integrity tip \\texttt{{{_latex_escape(tip)}}}).}}",
        f"  \\label{{tab:nn-{_latex_escape((ev['campaign'] or ev['project_name']).replace(' ', '-'))}}}",
        "  \\begin{tabular}{lcccc}",
        "    \\toprule",
        f"    Arm & {_latex_escape(m['name'])} (Mean $\\pm$ SD) & $n$ & $\\Delta$ (95\\% CI) & $p_{{\\text{{raw}}}}$ / $p_{{\\text{{adj}}}}$ / $e$-val \\\\",
        "    \\midrule",
        f"    Baseline & {_fmt_num(m['baseline_mean'])} $\\pm$ {_fmt_num(m['baseline_sd'])} & {m['baseline_n']} & -- & -- \\\\",
        f"    Candidate & {_fmt_num(m['candidate_mean'])} $\\pm$ {_fmt_num(m['candidate_sd'])} & {m['candidate_n']} "
        f"& {_fmt_num(m['diff'], signed=True)} ({_latex_escape(ci_s)}) "
        f"& {_fmt_num(d['raw_p'])} / {_fmt_num(d['adjusted_p'])} / {_fmt_num(d['e_value'])} \\\\",
        "    \\midrule",
        f"    \\multicolumn{{5}}{{l}}{{\\footnotesize Verdict: \\texttt{{{_latex_escape(m['verdict'])}}}; "
        f"seed $r={_fmt_num(d['seed_correlation_r'])}$; MDE$_{{80\\%}}={_fmt_num(d['mde'])}$; "
        f"independent eval: {'yes' if m['independently_scored'] else 'no'}.}} \\\\",
        f"    \\multicolumn{{5}}{{l}}{{\\footnotesize 3-Axis Assurance Vector — Procedural Integrity: {av_proc} | "
        f"Statistical / Epistemic Health: {av_stat} | Unfrozen Surface: {av_unfr}.}} \\\\",
        "    \\bottomrule",
        "  \\end{tabular}",
        "\\end{table}",
        "",
    ]
    return _scrub_card_text("\n".join(lines), ev["cfg"], redact_paths=True)


def _render_neurips_checklist(ev: Dict[str, Any]) -> str:
    m = ev["metric"]
    d = ev["disclosure"]
    _dm = ev.get("data_manifest")
    dm: Dict[str, Any] = _dm if isinstance(_dm, dict) else {}
    _ast_doc = ev.get("audit_stack")
    ast_doc: Dict[str, Any] = _ast_doc if isinstance(_ast_doc, dict) else {}
    _vac = ev.get("grader_vaccine")
    vac: Dict[str, Any] = _vac if isinstance(_vac, dict) else {}
    _cfg = ev.get("cfg")
    cfg: Dict[str, Any] = _cfg if isinstance(_cfg, dict) else {}

    def _box(ok: bool, partial: bool = False) -> str:
        return "[x] **Yes**" if ok else ("[~] **Partial**" if partial else "[ ] **No**")

    has_stats = is_finite_real(d["raw_p"]) and m["candidate_n"] >= 2 and m["baseline_n"] >= 2
    has_closure = bool(d["closure_sha256"]) and bool(d["integrity_chain_tip"])
    has_data = bool(d["data_merkle_sha256"])
    has_vaccine = bool(vac.get("ok"))
    has_audit = bool(ast_doc.get("ok"))
    has_sealed = bool(cfg.get("sealed_paths")) and bool(cfg.get("frozen_paths"))
    has_compute = d["total_gpu_hours"] > 0 or d["total_usd"] > 0 or ev["costs"]["local_runs"] > 0
    has_neg = len(ev["dead_ends"]) > 0 or (isinstance(ev.get("ablation"), dict) and bool(ev["ablation"]))

    lines = [
        f"# NeurIPS / ICML Reproducibility Checklist — {ev['project_name']}",
        "",
        f"_Auto-populated {ev['generated_at']} from verified `nn-training-harness` v{ev['harness_version']} artifacts._",
        "",
    ]
    lines.extend(_render_anti_slop_banner_md(ev))
    lines.append("")
    lines.extend(_render_assurance_vector_md(ev))
    lines += [
        "## Checklist Items",
        "",
        f"1. **Claims & Multiplicity Control:** {_box(has_stats and m['independently_scored'], partial=has_stats)}",
        f"   - Total candidates tried `Q={d['total_candidates_tried_Q']}` ({d['kept']} kept / {d['discarded']} discarded / {d['crashed']} crashed), "
        f"method=`{d['multiplicity_method']}`, raw `p={_fmt_num(d['raw_p'])}`, adjusted `p={_fmt_num(d['adjusted_p'])}`, `e`-value=`{_fmt_num(d['e_value'])}`.",
        f"2. **Error Bars, Seed Panel & Power Analysis:** {_box(has_stats, partial=(m['candidate_n'] >= 1))}",
        f"   - Baseline n={m['baseline_n']} ({_fmt_num(m['baseline_mean'])} +/- {_fmt_num(m['baseline_sd'])}), "
        f"Candidate n={m['candidate_n']} ({_fmt_num(m['candidate_mean'])} +/- {_fmt_num(m['candidate_sd'])}), "
        f"seed correlation `r={_fmt_num(d['seed_correlation_r'])}`, MDE=`{_fmt_num(d['mde'])}`.",
        f"3. **Code, Execution Closure & Cryptographic Audit Trail:** {_box(has_closure, partial=bool(d['integrity_chain_tip']))}",
        f"   - Integrity tip=`{d['integrity_chain_tip'][:16] or 'missing'}`, closure=`{d['closure_sha256'][:16] or 'missing'}`, "
        f"frozen evaluator hash=`{d['freeze_hash'][:16] or 'missing'}`, verified plugins=`{ev['plugins']['verified_count']}/{ev['plugins']['plugin_count']}`.",
        f"4. **Data Provenance, Splits & Licensing:** {_box(has_data and has_sealed, partial=(has_data or has_sealed))}",
        f"   - Data Merkle root=`{d['data_merkle_sha256'][:16] or 'missing'}`, "
        f"data_license=`{dm.get('data_license', 'unknown')}`, weight_license=`{dm.get('model_weight_license', 'unknown')}`, "
        f"sealed_paths=`{len(cfg.get('sealed_paths') or [])}`, frozen_paths=`{len(cfg.get('frozen_paths') or [])}`.",
        f"5. **Anti-Reward-Hacking & Independent Evaluation:** {_box(m['independently_scored'] and has_vaccine, partial=(m['independently_scored'] or has_vaccine))}",
        f"   - Independently scored=`{m['independently_scored']}`, 7-probe Grader Vaccine=`{'PASS' if has_vaccine else 'not recorded'}`.",
        f"6. **Compute Resources & Full Cost Disclosure (incl. Failed Runs):** {_box(has_compute)}",
        f"   - Total GPU-hours=`{d['total_gpu_hours']:.4g}`, total USD=`${d['total_usd']:.2f}` (failed USD=`${d['failed_usd']:.2f}`), "
        f"local runs=`{ev['costs']['local_runs']}` (failed=`{ev['costs']['local_failed_runs']}`).",
        f"7. **Limitations, Dead Ends & Causal Attribution:** {_box(has_neg)}",
        f"   - Recorded dead ends=`{len(ev['dead_ends'])}`, causal ablation=`{'present' if ev.get('ablation') else 'not recorded'}`.",
        f"8. **Supply Chain & OSPO Compliance:** {_box(has_audit)}",
        f"   - `audit-stack.json`: ok=`{ast_doc.get('ok')}`, policy=`{ast_doc.get('policy', 'not recorded')}`.",
        "",
    ]
    return _scrub_card_text("\n".join(lines), ev["cfg"], redact_paths=True)


def generate_card(
    root: Path,
    *,
    fmt: str = "md",
    campaign: Optional[str] = None,
    out_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Generate a publication-ready Anti-Slop Reproducibility / Model Card in `md`, `hf-model-card`, `latex`, or `neurips-checklist`."""
    f_norm = str(fmt or "md").strip().lower()
    if f_norm not in VALID_FORMATS:
        raise ValueError(f"Unsupported card format {fmt!r}; choose from: {', '.join(VALID_FORMATS)}")

    ev = collect_card_evidence(Path(root), campaign=campaign)
    if f_norm == "md":
        content = _render_md_card(ev)
    elif f_norm == "hf-model-card":
        content = _render_hf_model_card(ev)
    elif f_norm == "latex":
        content = _render_latex_card(ev)
    else:
        content = _render_neurips_checklist(ev)

    content = _scrub_card_text(content, ev["cfg"], redact_paths=True)
    written: Optional[str] = None
    if out_path is not None:
        op = Path(out_path)
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(content, encoding="utf-8")
        written = str(op.resolve())

    return {
        "ok": True,
        "schema": SCHEMA_CARD,
        "format": f_norm,
        "project_name": ev["project_name"],
        "campaign": ev["campaign"],
        "disclosure": ev["disclosure"],
        "assurance_vector": ev["assurance_vector"],
        "metric": ev["metric"],
        "written_path": written,
        "content": content,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog=os.environ.get("NN_PROG") or "nn card",
        description="Generate Anti-Slop Reproducibility Cards, HF Model Cards, Booktabs LaTeX tables, and NeurIPS Checklists.",
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument(
        "--format", "-f",
        dest="fmt",
        choices=VALID_FORMATS,
        default="md",
        help="Output format: md, hf-model-card, latex, or neurips-checklist (default: md)",
    )
    ap.add_argument("--campaign", default=None, help="Optional nnloop campaign name under experiments/loop/")
    ap.add_argument("--out", default=None, help="Optional file path to write the rendered card")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON output")
    a = ap.parse_args(argv)

    try:
        res = generate_card(
            Path(a.root),
            fmt=a.fmt,
            campaign=a.campaign,
            out_path=Path(a.out) if a.out else None,
        )
    except Exception as exc:  # noqa: BLE001
        if a.as_json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, indent=2))
        else:
            sys.stderr.write(f"nn card error: {type(exc).__name__}: {exc}\n")
        return 2

    if a.as_json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        print(res["content"], end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
