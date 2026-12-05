"""Model-centric `LoggedModel` multi-checkpoint ontology (`nnharness.models`).

Inspired by MLflow 3's `LoggedModel` first-class artifact model, implemented in 100% pure
Python 3.8+ stdlib with zero server dependencies. Unifies every checkpoint across a run with:
  - checkpoint SHA-256 & path (multi-checkpoint trajectory per run),
  - independent evaluator `score.json` & feasibility constraints,
  - `export_check.json` parity (`max_abs_diff`, `fidelity`),
  - `ckpt_guard` safety verdict (pickle/safetensors static audit),
  - `experiments/data_manifest.json` zero-PII Merkle dataset root,
  - `attestation.json` / `.sig` cryptographic provenance status.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ._common import is_finite_real, is_reparse_or_symlink, load_config_fast, safe_json_loads
from ._scrub import scrub_obj

SCHEMA_LOGGED_MODEL = "nnharness.logged_model/v1"
SCHEMA_LOGGED_MODELS = "nnharness.logged_models/v1"


def _read_json_safe(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file() or is_reparse_or_symlink(path):
        return None
    try:
        obj = safe_json_loads(path.read_text(encoding="utf-8", errors="replace"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def _read_jsonl_safe(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file() or is_reparse_or_symlink(path):
        return []
    out: List[Dict[str, Any]] = []
    try:
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                obj = safe_json_loads(s)
                if isinstance(obj, dict):
                    out.append(obj)
            except ValueError:
                continue
    except OSError:
        return []
    return out


def _model_id(run_id: str, ckpt_path: str, ckpt_sha: Optional[str], step: Optional[int]) -> str:
    seed = f"{run_id}|{ckpt_sha or ''}|{ckpt_path}|{step if step is not None else ''}"
    return "mdl-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


def _extract_score_fields(sc: Dict[str, Any]) -> Tuple[Optional[str], Optional[float], bool, Optional[bool], Optional[str]]:
    if not isinstance(sc, dict) or not sc:
        return None, None, False, None, None
    m_name: Optional[str] = None
    m_val: Optional[float] = None
    if isinstance(sc.get("metric"), dict):
        m_name = str(sc["metric"].get("name")) if sc["metric"].get("name") else None
        raw = sc["metric"].get("value")
        if is_finite_real(raw):
            m_val = float(raw)
    else:
        m_name = str(sc.get("metric")) if isinstance(sc.get("metric"), str) else None
        if is_finite_real(sc.get("value")):
            m_val = float(sc["value"])
    ok = bool(sc.get("ok") is True or sc.get("status") == "ok") and m_val is not None
    c_ok: Optional[bool] = None
    if "constraints_ok" in sc:
        c_ok = bool(sc["constraints_ok"])
    elif isinstance(sc.get("constraints"), dict) and "ok" in sc["constraints"]:
        c_ok = bool(sc["constraints"]["ok"])
    c_sha = sc.get("checkpoint_sha256")
    if not isinstance(c_sha, str) or not c_sha.strip():
        c_sha = None
    return m_name, m_val, ok, c_ok, c_sha


def _data_manifest_root(root: Path) -> Optional[str]:
    dm = _read_json_safe(root / "experiments" / "data_manifest.json")
    if not isinstance(dm, dict):
        return None
    for k in ("merkle_root", "dataset_merkle_root", "manifest_sha256", "root_sha256"):
        if isinstance(dm.get(k), str) and dm[k].strip():
            return dm[k].strip()
    return None


def _collect_attested_runs(root: Path) -> Dict[str, Dict[str, bool]]:
    """Map run_id/commit -> {attested, signed} across campaigns & root attestation files."""
    info: Dict[str, Dict[str, bool]] = {}
    candidates = [root / "attestation.json", root / "experiments" / "attestation.json"]
    loop_dir = root / "experiments" / "loop"
    if loop_dir.is_dir() and not is_reparse_or_symlink(loop_dir):
        for cdir in sorted(loop_dir.iterdir()):
            if cdir.is_dir() and not is_reparse_or_symlink(cdir):
                candidates.append(cdir / "attestation.json")
    for ap in candidates:
        att = _read_json_safe(ap)
        if not att:
            continue
        sig_exists = ap.with_suffix(ap.suffix + ".sig").is_file()
        for key in (att.get("candidate_run"), att.get("best_run"), att.get("run_id"), att.get("candidate_commit")):
            if isinstance(key, str) and key.strip():
                prev = info.get(key.strip(), {"attested": False, "signed": False})
                info[key.strip()] = {"attested": True, "signed": prev["signed"] or sig_exists}
    return info


def collect_logged_models(
    root: Path,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    run_id: Optional[str] = None,
    only_verified: bool = False,
    verified_only: bool = False,
    limit: int = 200,
) -> Dict[str, Any]:
    """Build first-class `LoggedModel` multi-checkpoint registry across `runs_dir` (strictly read-only)."""
    eff_only_verified = bool(only_verified or verified_only)
    root = Path(root).resolve()
    eff_cfg = cfg if isinstance(cfg, dict) else load_config_fast(root)
    runs_rel = str(eff_cfg.get("runs_dir") or "runs")
    runs_dir = (root / runs_rel) if not Path(runs_rel).is_absolute() else Path(runs_rel)
    data_root = _data_manifest_root(root)
    att_map = _collect_attested_runs(root)
    mcfg = eff_cfg.get("metric") if isinstance(eff_cfg.get("metric"), dict) else {}
    default_metric = str(mcfg.get("name") or "") or None
    direction = str(mcfg.get("direction") or "minimize").lower()

    models: List[Dict[str, Any]] = []
    runs_scanned = 0

    if runs_dir.is_dir() and not is_reparse_or_symlink(runs_dir):
        rdirs = sorted(
            [d for d in runs_dir.iterdir() if d.is_dir() and not d.name.startswith((".", "_")) and not is_reparse_or_symlink(d)],
            key=lambda p: p.name,
            reverse=True,
        )
        for rdir in rdirs:
            rid = rdir.name
            if run_id and rid != run_id:
                continue
            runs_scanned += 1
            man = _read_json_safe(rdir / "manifest.json") or {}
            res = _read_json_safe(rdir / "result.json") or {}
            sc = _read_json_safe(rdir / "score.json") or {}
            ec = _read_json_safe(rdir / "export_check.json") or {}
            ckpt_aud = _read_json_safe(rdir / "ckpt_audit.json") or {}
            healthy_rows = _read_jsonl_safe(rdir / "healthy_checkpoints.jsonl")
            art_rows = _read_jsonl_safe(rdir / "artifacts_manifest.jsonl")

            sc_metric, sc_val, ind_scored, constraints_ok, sc_sha = _extract_score_fields(sc)
            commit = None
            snap = man.get("snapshot") if isinstance(man.get("snapshot"), dict) else {}
            for ck in (snap.get("commit"), man.get("commit"), man.get("git_commit")):
                if isinstance(ck, str) and ck.strip():
                    commit = ck.strip()
                    break
            att_info = att_map.get(rid) or (att_map.get(commit) if commit else None) or {"attested": False, "signed": False}

            # Gather all distinct checkpoints logged during this run (multi-checkpoint ontology!)
            ckpts: Dict[str, Dict[str, Any]] = {}

            def _add_ckpt(cpath: Optional[str], *, step: Optional[int], sha: Optional[str], val: Optional[float], tag: str) -> None:
                key = str(sha or cpath or f"step:{step}:{tag}")
                cur = ckpts.get(key)
                if cur is None:
                    ckpts[key] = {
                        "checkpoint_path": str(cpath) if cpath else None,
                        "checkpoint_sha256": str(sha) if sha else None,
                        "step": int(step) if isinstance(step, int) and not isinstance(step, bool) else None,
                        "trainer_value": float(val) if is_finite_real(val) else None,
                        "tags": [tag] if tag else [],
                    }
                else:
                    if cpath and not cur["checkpoint_path"]:
                        cur["checkpoint_path"] = str(cpath)
                    if sha and not cur["checkpoint_sha256"]:
                        cur["checkpoint_sha256"] = str(sha)
                    if step is not None and cur["step"] is None:
                        cur["step"] = int(step)
                    if is_finite_real(val) and cur["trainer_value"] is None:
                        cur["trainer_value"] = float(val)
                    if tag and tag not in cur["tags"]:
                        cur["tags"].append(tag)

            for hr in healthy_rows:
                _add_ckpt(
                    hr.get("path") or hr.get("ckpt"),
                    step=hr.get("step"),
                    sha=hr.get("sha256"),
                    val=hr.get("value") or hr.get("metric_value"),
                    tag="best" if hr.get("is_best") else "healthy",
                )
            for ar in art_rows:
                if ar.get("type") in ("model", "checkpoint"):
                    for f in (ar.get("files") or []):
                        if isinstance(f, dict) and f.get("path"):
                            _add_ckpt(
                                f.get("path"),
                                step=ar.get("step"),
                                sha=f.get("sha256"),
                                val=None,
                                tag=",".join(ar.get("aliases") or []) or "artifact",
                            )
            best_obj = res.get("best") if isinstance(res.get("best"), dict) else {}
            if best_obj.get("ckpt"):
                _add_ckpt(best_obj.get("ckpt"), step=best_obj.get("step"), sha=sc_sha, val=best_obj.get("value"), tag="best")
            if res.get("last_ckpt"):
                _add_ckpt(res.get("last_ckpt"), step=res.get("final_step"), sha=None, val=None, tag="last")
            if sc_sha or ind_scored:
                _add_ckpt(
                    sc.get("checkpoint") or best_obj.get("ckpt") or res.get("last_ckpt") or f"runs/{rid}",
                    step=best_obj.get("step") if best_obj.get("step") is not None else res.get("final_step"),
                    sha=sc_sha,
                    val=best_obj.get("value"),
                    tag="scored",
                )

            if not ckpts:
                continue

            for cinfo in ckpts.values():
                is_scored_ckpt = bool(ind_scored and (not sc_sha or not cinfo["checkpoint_sha256"] or cinfo["checkpoint_sha256"] == sc_sha))
                eff_val = sc_val if is_scored_ckpt else cinfo["trainer_value"]
                eff_src = "evaluator" if is_scored_ckpt else ("trainer" if cinfo["trainer_value"] is not None else None)
                cpath_s = cinfo["checkpoint_path"]
                csha = cinfo["checkpoint_sha256"]
                csize: Optional[int] = None
                cfmt: Optional[str] = None
                sidecar_signed = False
                if cpath_s:
                    cp = Path(cpath_s)
                    if not cp.is_absolute():
                        cand = rdir / cp
                    else:
                        cand = cp
                    try:
                        cand_res = cand.resolve()
                        rdir_res = rdir.resolve()
                        if (cand_res == rdir_res or rdir_res in cand_res.parents) and cand_res.is_file() and not is_reparse_or_symlink(cand_res):
                            csize = cand_res.stat().st_size
                            cfmt = cand_res.suffix.lstrip(".").lower() or "bin"
                            if not csha and csize <= 64 * 1024 * 1024:
                                h = hashlib.sha256()
                                with open(cand_res, "rb") as fh:
                                    for chunk in iter(lambda: fh.read(65536), b""):
                                        h.update(chunk)
                                csha = h.hexdigest()
                            if (cand_res.parent / (cand_res.name + ".sig")).is_file():
                                sidecar_signed = True
                    except OSError:
                        pass
                is_verified = bool(is_scored_ckpt and constraints_ok is not False)
                exp_ok = bool(ec.get("ok")) if ec else None
                ckpt_ok = bool(ckpt_aud.get("ok")) if ckpt_aud else None
                entry = {
                    "schema": SCHEMA_LOGGED_MODEL,
                    "model_id": _model_id(rid, str(cpath_s or ""), csha, cinfo["step"]),
                    "run_id": rid,
                    "run_name": str(man.get("name") or rid),
                    "seed": man.get("seed"),
                    "commit": commit,
                    "step": cinfo["step"],
                    "checkpoint_path": cpath_s,
                    "checkpoint_sha256": csha,
                    "sha256": csha,
                    "format": cfmt,
                    "size_bytes": csize,
                    "tags": cinfo["tags"],
                    "metric_name": sc_metric or best_obj.get("metric") or default_metric,
                    "metric_value": eff_val,
                    "metric_source": eff_src,
                    "independently_scored": is_scored_ckpt,
                    "constraints_ok": constraints_ok if is_scored_ckpt else None,
                    "verified": is_verified,
                    "export_ok": exp_ok,
                    "export_parity_ok": exp_ok,
                    "export_max_abs_diff": float(ec["max_abs_diff"]) if is_finite_real(ec.get("max_abs_diff")) else None,
                    "export_fidelity": float(ec["fidelity"]) if is_finite_real(ec.get("fidelity")) else None,
                    "ckpt_safe": ckpt_ok,
                    "ckpt_audit_ok": ckpt_ok,
                    "data_merkle_root": data_root,
                    "attested": bool(att_info["attested"]),
                    "signed": bool(att_info["signed"] or sidecar_signed),
                }
                if eff_only_verified and not is_verified:
                    continue
                models.append(entry)

    # Sort best metric first (scored before unscored), then newest run_id
    def _rank(m: Dict[str, Any]) -> Tuple[int, int, float, str]:
        scored_prio = 0 if m.get("independently_scored") else 1
        mv = m.get("metric_value")
        if is_finite_real(mv):
            fv = float(mv)
            return (scored_prio, 0, -fv if direction == "maximize" else fv, str(m.get("run_id") or ""))
        return (scored_prio, 1, 0.0, str(m.get("run_id") or ""))

    models.sort(key=_rank)
    if limit > 0:
        models = models[: int(limit)]

    verified_cnt = sum(1 for m in models if m.get("verified"))
    return {
        "schema": SCHEMA_LOGGED_MODELS,
        "ok": True,
        "runs_scanned": runs_scanned,
        "count": len(models),
        "total_models": len(models),
        "verified_models": verified_cnt,
        "direction": direction,
        "data_merkle_root": data_root,
        "models": scrub_obj(models, cfg=eff_cfg, redact_paths=False),
    }


def _format_models(res: Dict[str, Any]) -> str:
    models = res.get("models") or []
    lines = [f"LoggedModels: {res['count']} checkpoint(s) across {res['runs_scanned']} run(s)"]
    if not models:
        return lines[0] + "\n(no logged checkpoints found)"
    lines.append(f"{'MODEL_ID':<16} {'RUN_ID':<28} {'STEP':>6} {'METRIC':>11} {'SCORED':<7} {'EXPORT':<7} {'TAGS'}")
    lines.append("-" * 94)
    for m in models:
        mv = f"{float(m['metric_value']):.5f}" if is_finite_real(m.get("metric_value")) else "-"
        st = str(m["step"]) if m.get("step") is not None else "-"
        sc = "yes" if m.get("independently_scored") else "no"
        ex = "pass" if m.get("export_ok") is True else ("fail" if m.get("export_ok") is False else "-")
        tags = ",".join(m.get("tags") or [])
        lines.append(
            f"{str(m.get('model_id', ''))[:16]:<16} {str(m.get('run_id', ''))[:28]:<28} "
            f"{st:>6} {mv:>11} {sc:<7} {ex:<7} {tags}"
        )
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    prog = os.environ.get("NN_PROG") or "nn models"
    ap = argparse.ArgumentParser(
        prog=prog,
        description="Model-centric LoggedModel multi-checkpoint lineage registry (pure stdlib).",
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--run", default=None, help="Filter checkpoints for a single run_id")
    ap.add_argument("--verified-only", action="store_true", help="Only list independently scored models passing constraints")
    ap.add_argument("--limit", type=int, default=100, help="Maximum models to display (default: 100)")
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    args = ap.parse_args(argv)
    res = collect_logged_models(Path(args.root), run_id=args.run, only_verified=args.verified_only, limit=args.limit)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(_format_models(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
