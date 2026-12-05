"""Model-centric `LoggedModel` multi-checkpoint ontology (`nnharness.models`).

Inspired by MLflow 3's `LoggedModel` first-class artifact model, implemented in 100% pure
Python 3.8+ stdlib with zero server dependencies. Unifies every checkpoint across a run with:
  - persisted checkpoint SHA-256 & path (multi-checkpoint trajectory per run; NEVER hashes
    checkpoint binaries synchronously on read unless `compute_missing_digests=True`),
  - independent evaluator `score.json` & feasibility constraints,
  - `export_check.json` parity (`max_abs_diff`, `fidelity`),
  - `ckpt_guard` safety verdict (pickle/safetensors static audit),
  - `experiments/data_manifest.json` zero-PII Merkle dataset root,
  - `prompt_ref` / `prompt_sha256` immutable prompt lineage,
  - `attestation.json` / `.sig` cryptographic provenance status.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ._common import is_finite_real, is_reparse_or_symlink, load_config_fast, safe_json_loads
from ._scrub import scrub_obj

SCHEMA_LOGGED_MODEL = "nnharness.logged_model/v1"
SCHEMA_LOGGED_MODELS = "nnharness.logged_models/v1"

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_FINGERPRINT_FILES = frozenset({"manifest.json", "metrics.jsonl", "score.json", "result.json", "exit.json"})
_RUN_MARKER_FILES = frozenset({"manifest.json", "metrics.jsonl", "score.json", "result.json"})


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


def _read_sidecar_sha256(ckpt_path: Path, run_dir_res: Path) -> Optional[str]:
    """Read persisted SHA-256 from `<ckpt>.sha256` or `<stem>.sha256` sidecar strictly inside `run_dir`."""
    candidates = [ckpt_path.parent / (ckpt_path.name + ".sha256")]
    alt = ckpt_path.with_suffix(".sha256")
    if alt != candidates[0]:
        candidates.append(alt)
    for sc_p in candidates:
        try:
            sc_res = sc_p.resolve()
            if sc_res != run_dir_res and run_dir_res not in sc_res.parents:
                continue
            if not sc_res.is_file() or is_reparse_or_symlink(sc_res):
                continue
            if sc_res.stat().st_size > 4096:
                continue
            raw = sc_res.read_text(encoding="utf-8", errors="replace").strip()
            if not raw:
                continue
            tok = raw.splitlines()[0].strip().split()[0]
            if _HEX64_RE.fullmatch(tok):
                return tok.lower()
        except OSError:
            continue
    return None


def _model_id(run_id: str, ckpt_path: str, ckpt_sha: Optional[str], step: Optional[int]) -> str:
    seed = f"{run_id}|{ckpt_sha or ''}|{ckpt_path}|{step if step is not None else ''}"
    return "mdl-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


def _add_ckpt(
    ckpts: Dict[str, Dict[str, Any]],
    cpath: Optional[str],
    *,
    step: Optional[int],
    sha: Optional[str],
    val: Optional[float],
    tag: str,
) -> None:
    """Merge checkpoint metadata into `ckpts` keyed by persisted SHA-256 or path (hoisted to avoid B023)."""
    norm_sha = str(sha).strip() if isinstance(sha, str) and str(sha).strip() else None
    norm_path = str(cpath).strip() if isinstance(cpath, str) and str(cpath).strip() else None
    # Match an existing entry by path or sha before creating a new bucket
    existing_key: Optional[str] = None
    if norm_sha and norm_sha in ckpts:
        existing_key = norm_sha
    elif norm_path and norm_path in ckpts:
        existing_key = norm_path
    elif norm_path:
        for k, entry in ckpts.items():
            if entry.get("checkpoint_path") == norm_path and (
                not norm_sha or not entry.get("checkpoint_sha256") or entry.get("checkpoint_sha256") == norm_sha
            ):
                existing_key = k
                break
    key = existing_key or str(norm_sha or norm_path or f"step:{step}:{tag}")
    cur = ckpts.get(key)
    norm_step = int(step) if isinstance(step, int) and not isinstance(step, bool) else None
    norm_val = float(val) if (val is not None and is_finite_real(val)) else None
    if cur is None:
        ckpts[key] = {
            "checkpoint_path": norm_path,
            "checkpoint_sha256": norm_sha,
            "step": norm_step,
            "trainer_value": norm_val,
            "tags": [tag] if tag else [],
        }
    else:
        if norm_path and not cur["checkpoint_path"]:
            cur["checkpoint_path"] = norm_path
        if norm_sha and not cur["checkpoint_sha256"]:
            cur["checkpoint_sha256"] = norm_sha
        if norm_step is not None and cur["step"] is None:
            cur["step"] = norm_step
        if norm_val is not None and cur["trainer_value"] is None:
            cur["trainer_value"] = norm_val
        if tag and tag not in cur["tags"]:
            cur["tags"].append(tag)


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


def _resolve_prompt_sha_readonly(root: Path, prompt_ref: str) -> Optional[str]:
    """Strictly read-only prompt SHA-256 lookup under `experiments/prompts/` (never creates dirs)."""
    base = root / "experiments" / "prompts"
    if not base.is_dir() or is_reparse_or_symlink(base):
        return None
    raw = str(prompt_ref or "").strip()
    if not raw:
        return None
    if "@" in raw:
        name_part, target = raw.rsplit("@", 1)
    else:
        name_part, target = raw, "latest"
    slug = _SAFE_SLUG_RE.sub("-", name_part.strip()).strip("-.")
    if not slug or slug in (".", "..") or ".." in slug:
        return None
    pdir = base / slug
    try:
        pdir.resolve().relative_to(base.resolve())
    except ValueError:
        return None
    if not pdir.is_dir() or is_reparse_or_symlink(pdir):
        return None
    aliases = _read_json_safe(pdir / "aliases.json") or {}
    ver: Optional[int] = None
    if target == "latest":
        vers = sorted(int(p.stem[1:]) for p in pdir.glob("v*.json") if p.stem[1:].isdigit())
        if vers:
            ver = vers[-1]
    elif target.startswith("v") and target[1:].isdigit():
        ver = int(target[1:])
    elif target.isdigit():
        ver = int(target)
    elif target in aliases and isinstance(aliases[target], int):
        ver = int(aliases[target])
    if ver is None:
        return None
    rec = _read_json_safe(pdir / f"v{ver}.json")
    if isinstance(rec, dict) and isinstance(rec.get("sha256"), str) and rec["sha256"].strip():
        return rec["sha256"].strip()
    return None


def _extract_prompt_lineage(
    root: Path,
    man: Dict[str, Any],
    cfg_run: Dict[str, Any],
    res: Dict[str, Any],
    sc: Dict[str, Any],
) -> Tuple[Optional[str], Optional[str]]:
    """Extract `(prompt_ref, prompt_sha256)` from run manifest/config/result/score (strictly read-only)."""
    sources: List[Dict[str, Any]] = [man, cfg_run, res, sc]
    if isinstance(man.get("tags"), dict):
        sources.append(man["tags"])
    if isinstance(sc.get("extra"), dict):
        sources.append(sc["extra"])

    pref: Optional[str] = None
    psha: Optional[str] = None
    for src in sources:
        if not isinstance(src, dict):
            continue
        if pref is None:
            for k in ("prompt_ref", "resolved_prompt_ref"):
                val = src.get(k)
                if isinstance(val, str) and val.strip():
                    pref = val.strip()
                    break
            if pref is None:
                p_obj = src.get("prompt")
                if isinstance(p_obj, dict):
                    for k in ("resolved_ref", "ref", "name"):
                        val = p_obj.get(k)
                        if isinstance(val, str) and val.strip():
                            pref = val.strip()
                            break
                    if psha is None and isinstance(p_obj.get("sha256"), str) and p_obj["sha256"].strip():
                        psha = p_obj["sha256"].strip()
                elif isinstance(p_obj, str) and p_obj.strip() and len(p_obj.strip()) <= 160 and "\n" not in p_obj:
                    pref = p_obj.strip()
        if psha is None:
            for k in ("prompt_sha256", "prompt_hash"):
                val = src.get(k)
                if isinstance(val, str) and val.strip():
                    psha = val.strip()
                    break
        if pref is not None and psha is not None:
            break

    if pref is not None and psha is None:
        psha = _resolve_prompt_sha_readonly(root, pref)
    return pref, psha


def _scan_run_fingerprint(run_dir: Path) -> Optional[Tuple[int, int, int, int, int, int, str]]:
    """Single-pass `os.scandir()` stat fingerprint matching `mirrors.run_sync_fingerprints`."""
    has_marker = False
    m_sz = m_mt = man_mt = sc_mt = res_mt = ex_mt = 0
    man_sz = sc_sz = res_sz = ex_sz = 0
    is_nt = os.name == "nt"
    try:
        with os.scandir(run_dir) as it:
            for e in it:
                name = e.name
                if name not in _FINGERPRINT_FILES:
                    continue
                try:
                    if e.is_symlink() or not e.is_file(follow_symlinks=False):
                        continue
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if is_nt and (int(getattr(st, "st_file_attributes", 0) or 0) & 0x0400):
                    continue
                if name in _RUN_MARKER_FILES:
                    has_marker = True
                mt_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
                sz = int(st.st_size)
                if name == "metrics.jsonl":
                    m_sz, m_mt = sz, mt_ns
                elif name == "manifest.json":
                    man_mt, man_sz = mt_ns, sz
                elif name == "score.json":
                    sc_mt, sc_sz = mt_ns, sz
                elif name == "result.json":
                    res_mt, res_sz = mt_ns, sz
                elif name == "exit.json":
                    ex_mt, ex_sz = mt_ns, sz
    except OSError:
        return None
    if not has_marker:
        return None
    return (m_sz, m_mt, man_mt, sc_mt, res_mt, ex_mt, f"{man_sz}:{sc_sz}:{res_sz}:{ex_sz}")


def _load_sqlite_run_cache(
    runs_dir: Path,
    run_id: Optional[str] = None,
) -> Dict[str, Tuple[Tuple[int, int, int, int, int, int, str], Dict[str, Any]]]:
    """Read up-to-date cached run metadata from `runs/metrics.sqlite` strictly read-only."""
    db_path = runs_dir / "metrics.sqlite"
    if not db_path.is_file() or is_reparse_or_symlink(db_path):
        return {}
    conn: Optional[sqlite3.Connection] = None
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        params: Tuple[Any, ...] = ()
        sql = (
            "SELECT r.run_id, r.manifest_json, r.result_json, r.score_json, r.checkpoint_sha256, "
            "fp.metrics_size, fp.metrics_mtime_ns, fp.manifest_mtime_ns, fp.score_mtime_ns, "
            "fp.result_mtime_ns, fp.exit_mtime_ns, fp.meta_sig, fp.dir_name "
            "FROM runs r JOIN run_sync_fingerprints fp ON r.run_id = fp.run_id"
        )
        if run_id:
            sql += " WHERE r.run_id = ? OR fp.dir_name = ?"
            params = (run_id, run_id)
        rows = conn.execute(sql, params).fetchall()
    except (sqlite3.Error, OSError, ValueError):
        return {}
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    cache: Dict[str, Tuple[Tuple[int, int, int, int, int, int, str], Dict[str, Any]]] = {}
    for row in rows:
        dname = str(row["dir_name"] or row["run_id"])
        fp = (
            int(row["metrics_size"]),
            int(row["metrics_mtime_ns"]),
            int(row["manifest_mtime_ns"]),
            int(row["score_mtime_ns"]),
            int(row["result_mtime_ns"]),
            int(row["exit_mtime_ns"]),
            str(row["meta_sig"] or ""),
        )
        cache[dname] = (
            fp,
            {
                "manifest_json": row["manifest_json"],
                "result_json": row["result_json"],
                "score_json": row["score_json"],
                "checkpoint_sha256": row["checkpoint_sha256"],
            },
        )
    return cache


def _parse_cached_dict(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        obj = safe_json_loads(raw)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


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
    compute_missing_digests: bool = False,
) -> Dict[str, Any]:
    """Build first-class `LoggedModel` multi-checkpoint registry across `runs_dir` (strictly read-only).

    Never synchronously hashes checkpoint binaries on read unless `compute_missing_digests=True`.
    Reads persisted digests from `manifest.json`, `score.json`, `result.json`,
    `healthy_checkpoints.jsonl`, `artifacts_manifest.jsonl`, and `.sha256` sidecars, and uses
    `runs/metrics.sqlite` as a read-through cache when present and up-to-date.
    """
    eff_only_verified = bool(only_verified or verified_only)
    root = Path(root).resolve()
    eff_cfg = cfg if isinstance(cfg, dict) else load_config_fast(root)
    runs_rel = str(eff_cfg.get("runs_dir") or "runs")
    runs_dir = (root / runs_rel) if not Path(runs_rel).is_absolute() else Path(runs_rel)
    data_root = _data_manifest_root(root)
    att_map = _collect_attested_runs(root)
    _mcfg = eff_cfg.get("metric")
    mcfg: Dict[str, Any] = _mcfg if isinstance(_mcfg, dict) else {}
    default_metric = str(mcfg.get("name") or "") or None
    direction = str(mcfg.get("direction") or "minimize").lower()

    models: List[Dict[str, Any]] = []
    runs_scanned = 0
    sqlite_cache_hits = 0

    if runs_dir.is_dir() and not is_reparse_or_symlink(runs_dir):
        sqlite_cache = _load_sqlite_run_cache(runs_dir, run_id=run_id)
        rdirs = sorted(
            [
                d
                for d in runs_dir.iterdir()
                if d.is_dir() and not d.name.startswith((".", "_")) and not is_reparse_or_symlink(d)
            ],
            key=lambda p: p.name,
            reverse=True,
        )
        for rdir in rdirs:
            rid = rdir.name
            if run_id and rid != run_id:
                continue
            runs_scanned += 1

            cached_entry = sqlite_cache.get(rid)
            used_sqlite = False
            man: Dict[str, Any] = {}
            res: Dict[str, Any] = {}
            sc: Dict[str, Any] = {}
            if cached_entry is not None:
                cur_fp = _scan_run_fingerprint(rdir)
                if cur_fp is not None and cur_fp == cached_entry[0]:
                    row_c = cached_entry[1]
                    man = _parse_cached_dict(row_c.get("manifest_json"))
                    res = _parse_cached_dict(row_c.get("result_json"))
                    sc = _parse_cached_dict(row_c.get("score_json"))
                    used_sqlite = True
                    sqlite_cache_hits += 1
            if not used_sqlite:
                man = _read_json_safe(rdir / "manifest.json") or {}
                res = _read_json_safe(rdir / "result.json") or {}
                sc = _read_json_safe(rdir / "score.json") or {}

            cfg_run = _read_json_safe(rdir / "config.json") or {}
            ec = _read_json_safe(rdir / "export_check.json") or {}
            ckpt_aud = _read_json_safe(rdir / "ckpt_audit.json") or {}
            healthy_rows = _read_jsonl_safe(rdir / "healthy_checkpoints.jsonl")
            art_rows = _read_jsonl_safe(rdir / "artifacts_manifest.jsonl")

            sc_metric, sc_val, ind_scored, constraints_ok, sc_sha = _extract_score_fields(sc)
            commit = None
            _snap = man.get("snapshot")
            snap: Dict[str, Any] = _snap if isinstance(_snap, dict) else {}
            _snap_git = snap.get("git")
            _man_git = man.get("git")
            git_sub: Dict[str, Any] = (
                _snap_git if isinstance(_snap_git, dict) else (_man_git if isinstance(_man_git, dict) else {})
            )
            for ck in (snap.get("commit"), git_sub.get("commit"), man.get("commit"), man.get("git_commit")):
                if isinstance(ck, str) and ck.strip():
                    commit = ck.strip()
                    break
            att_info = (
                att_map.get(rid)
                or (att_map.get(commit) if commit else None)
                or {"attested": False, "signed": False}
            )
            prompt_ref, prompt_sha256 = _extract_prompt_lineage(root, man, cfg_run, res, sc)

            # Gather all distinct checkpoints logged during this run (multi-checkpoint ontology)
            ckpts: Dict[str, Dict[str, Any]] = {}
            man_ckpt_sha = (
                man.get("checkpoint_sha256")
                if isinstance(man.get("checkpoint_sha256"), str) and man.get("checkpoint_sha256", "").strip()
                else None
            )
            man_ckpts = man.get("checkpoints")
            if isinstance(man_ckpts, dict):
                for mp_k, mp_v in man_ckpts.items():
                    if isinstance(mp_v, str) and mp_v.strip():
                        _add_ckpt(ckpts, str(mp_k), step=None, sha=mp_v.strip(), val=None, tag="manifest")
                    elif isinstance(mp_v, dict):
                        _add_ckpt(
                            ckpts,
                            mp_v.get("path") or str(mp_k),
                            step=mp_v.get("step"),
                            sha=mp_v.get("sha256") or mp_v.get("checkpoint_sha256"),
                            val=mp_v.get("value"),
                            tag="manifest",
                        )
            elif isinstance(man_ckpts, list):
                for mp_item in man_ckpts:
                    if isinstance(mp_item, dict):
                        _add_ckpt(
                            ckpts,
                            mp_item.get("path") or mp_item.get("ckpt"),
                            step=mp_item.get("step"),
                            sha=mp_item.get("sha256") or mp_item.get("checkpoint_sha256"),
                            val=mp_item.get("value"),
                            tag="manifest",
                        )

            for hr in healthy_rows:
                _add_ckpt(
                    ckpts,
                    hr.get("path") or hr.get("ckpt"),
                    step=hr.get("step"),
                    sha=hr.get("sha256") or hr.get("checkpoint_sha256"),
                    val=hr.get("value") if hr.get("value") is not None else hr.get("metric_value"),
                    tag="best" if hr.get("is_best") else "healthy",
                )
            for ar in art_rows:
                if ar.get("type") in ("model", "checkpoint"):
                    for f in (ar.get("files") or []):
                        if isinstance(f, dict) and f.get("path"):
                            _add_ckpt(
                                ckpts,
                                f.get("path"),
                                step=ar.get("step"),
                                sha=f.get("sha256") or f.get("checkpoint_sha256"),
                                val=None,
                                tag=",".join(ar.get("aliases") or []) or "artifact",
                            )
            _best_obj = res.get("best")
            best_obj: Dict[str, Any] = _best_obj if isinstance(_best_obj, dict) else {}
            best_sha = (
                best_obj.get("sha256")
                or best_obj.get("checkpoint_sha256")
                or res.get("checkpoint_sha256")
                or sc_sha
                or man_ckpt_sha
            )
            if best_obj.get("ckpt"):
                _add_ckpt(
                    ckpts,
                    best_obj.get("ckpt"),
                    step=best_obj.get("step"),
                    sha=best_sha,
                    val=best_obj.get("value"),
                    tag="best",
                )
            if res.get("last_ckpt"):
                _add_ckpt(
                    ckpts,
                    res.get("last_ckpt"),
                    step=res.get("final_step"),
                    sha=res.get("last_ckpt_sha256"),
                    val=None,
                    tag="last",
                )
            if sc_sha or ind_scored:
                _add_ckpt(
                    ckpts,
                    sc.get("checkpoint") or best_obj.get("ckpt") or res.get("last_ckpt") or f"runs/{rid}",
                    step=best_obj.get("step") if best_obj.get("step") is not None else res.get("final_step"),
                    sha=sc_sha or man_ckpt_sha,
                    val=best_obj.get("value"),
                    tag="scored",
                )

            if not ckpts:
                continue

            rdir_res = rdir.resolve()
            for cinfo in ckpts.values():
                is_scored_ckpt = bool(
                    ind_scored
                    and (not sc_sha or not cinfo["checkpoint_sha256"] or cinfo["checkpoint_sha256"] == sc_sha)
                )
                eff_val = sc_val if is_scored_ckpt else cinfo["trainer_value"]
                eff_src = "evaluator" if is_scored_ckpt else ("trainer" if cinfo["trainer_value"] is not None else None)
                cpath_s = cinfo["checkpoint_path"]
                csha = cinfo["checkpoint_sha256"]
                csize: Optional[int] = None
                cfmt: Optional[str] = None
                sidecar_signed = False
                if cpath_s:
                    cp = Path(cpath_s)
                    cand = (rdir / cp) if not cp.is_absolute() else cp
                    try:
                        cand_res = cand.resolve()
                        if (
                            (cand_res == rdir_res or rdir_res in cand_res.parents)
                            and cand_res.is_file()
                            and not is_reparse_or_symlink(cand_res)
                        ):
                            csize = cand_res.stat().st_size
                            cfmt = cand_res.suffix.lstrip(".").lower() or "bin"
                            if not csha:
                                csha = _read_sidecar_sha256(cand_res, rdir_res)
                            if not csha and compute_missing_digests and csize <= 64 * 1024 * 1024:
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
                    "prompt_ref": prompt_ref,
                    "prompt_sha256": prompt_sha256,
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
        if mv is not None and is_finite_real(mv):
            fv = float(mv)
            return (scored_prio, 0, -fv if direction == "maximize" else fv, str(m.get("run_id") or ""))
        return (scored_prio, 1, 0.0, str(m.get("run_id") or ""))

    models.sort(key=_rank)
    if limit is not None and int(limit) > 0:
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
        "sqlite_cache_hits": sqlite_cache_hits,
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
    ap.add_argument(
        "--compute-missing-digests",
        action="store_true",
        help="Explicitly hash checkpoint binaries missing persisted SHA-256 metadata (default: off)",
    )
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    args = ap.parse_args(argv)
    res = collect_logged_models(
        Path(args.root),
        run_id=args.run,
        only_verified=args.verified_only,
        limit=args.limit,
        compute_missing_digests=args.compute_missing_digests,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(_format_models(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
