#!/usr/bin/env python3
"""Opt-in OpenLineage (v2.0 spec), MLflow, and MLCommons Croissant JSON-LD metadata exporter.

Exports verified run manifests, independent `score.json` receipts (both flat and nested
`expctl.score/v1`), dataset lineage from `experiments/data_manifest.json`, and parent resume
relationships without requiring any running server or third-party client library.
"""
from __future__ import annotations

import argparse
import inspect
import json
import math
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
try:
    from nnharness.version import VERSION as _VERSION
except ImportError:
    _VERSION = "9.0.0"

try:
    from nnharness._scrub import scrub_obj as _scrub_obj, scrub_text as _scrub_text
except ImportError:
    def _scrub_obj(obj: Any, cfg: Any = None, redact_paths: bool = False) -> Any:  # type: ignore
        return obj

    def _scrub_text(text: str, cfg: Any = None, redact_paths: bool = False) -> str:  # type: ignore
        return text

PRODUCER_URI = f"https://github.com/MrHashMe/nn-training-harness/v{_VERSION}"
OPENLINEAGE_SCHEMA_URL = "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent"
PARENT_RUN_FACET_SCHEMA = "https://openlineage.io/spec/facets/1-0-1/ParentRunFacet.json#/$defs/ParentRunFacet"
PROVENANCE_FACET_SCHEMA = "https://github.com/MrHashMe/nn-training-harness/schemas/openlineage/provenance-v1.json"
SCORE_FACET_SCHEMA = "https://github.com/MrHashMe/nn-training-harness/schemas/openlineage/score-v1.json"
DATA_MANIFEST_FACET_SCHEMA = "https://github.com/MrHashMe/nn-training-harness/schemas/openlineage/data-manifest-v1.json"
DATASET_SPLIT_FACET_SCHEMA = "https://github.com/MrHashMe/nn-training-harness/schemas/openlineage/dataset-split-v1.json"
PARENT_DATASET_FACET_SCHEMA = "https://github.com/MrHashMe/nn-training-harness/schemas/openlineage/parent-run-v1.json"
CROISSANT_CONFORMS_TO = "http://mlcommons.org/croissant/1.0"


def _read(p: Path) -> Dict[str, Any]:
    if not p.is_file():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _project_cfg(root: Path) -> Dict[str, Any]:
    return _read(root / ".claude" / "nn-training.json")


def _parse_score(sc: Dict[str, Any]) -> Dict[str, Any]:
    """Parse both flat (`status=='ok'`/`value`) and nested `expctl.score/v1` (`ok==True`/`metric.value`)."""
    if not isinstance(sc, dict) or not sc:
        return {
            "independently_scored": False,
            "metric": None,
            "value": None,
            "checkpoint_sha256": None,
            "constraints_ok": None,
        }
    ok_flag = sc.get("status") == "ok" or sc.get("ok") is True
    metric_raw = sc.get("metric")
    metric_name: Optional[str] = None
    raw_v: Any = None
    if isinstance(metric_raw, dict):
        if metric_raw.get("name") is not None:
            metric_name = str(metric_raw.get("name"))
        raw_v = metric_raw.get("value")
    else:
        if metric_raw is not None:
            metric_name = str(metric_raw)
        raw_v = sc.get("value")
        if raw_v is None and isinstance(sc.get("score"), (int, float)) and not isinstance(sc.get("score"), bool):
            raw_v = sc.get("score")
    value: Optional[float] = None
    if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool) and math.isfinite(float(raw_v)):
        value = float(raw_v)
    ckpt_sha = sc.get("checkpoint_sha256")
    if ckpt_sha is None and isinstance(sc.get("checkpoint"), dict):
        ckpt_sha = sc["checkpoint"].get("sha256")
    constraints_ok = sc.get("constraints_ok")
    if constraints_ok is None and isinstance(sc.get("constraints"), dict):
        constraints_ok = sc["constraints"].get("ok")
    return {
        "independently_scored": bool(ok_flag),
        "metric": metric_name,
        "value": value,
        "checkpoint_sha256": ckpt_sha,
        "constraints_ok": constraints_ok,
    }


def _extract_parent_run_id(man: Dict[str, Any]) -> Optional[str]:
    for cand in (
        man.get("resume_of"),
        man.get("parent_run_id"),
        (man.get("remote") or {}).get("resume_of") if isinstance(man.get("remote"), dict) else None,
    ):
        if cand and str(cand).strip():
            return str(cand).strip()
    return None


def _build_openlineage_inputs(root: Path, man: Dict[str, Any], cfg_root: Dict[str, Any]) -> List[Dict[str, Any]]:
    inputs: List[Dict[str, Any]] = []
    ns = f"nnharness:{root.name}"
    dm = _read(root / "experiments" / "data_manifest.json")
    if dm:
        splits = dm.get("splits") if isinstance(dm.get("splits"), dict) else {}
        inputs.append({
            "namespace": ns,
            "name": "experiments/data_manifest.json",
            "facets": {
                "nnharness_data_manifest": _scrub_obj(
                    {
                        "_producer": PRODUCER_URI,
                        "_schemaURL": DATA_MANIFEST_FACET_SCHEMA,
                        "schema": dm.get("schema"),
                        "root_merkle_sha256": dm.get("root_merkle_sha256"),
                        "data_license": dm.get("data_license") or (dm.get("licenses") or {}).get("data_license"),
                        "model_weight_license": dm.get("model_weight_license") or (dm.get("licenses") or {}).get("model_weight_license"),
                        "pii_mode": dm.get("pii_mode"),
                        "split_count": len(splits),
                    },
                    cfg_root,
                    redact_paths=False,
                ),
            },
        })
        for sname in sorted(splits.keys()):
            smeta = splits.get(sname)
            if not isinstance(smeta, dict):
                continue
            inputs.append({
                "namespace": ns,
                "name": f"dataset/{sname}",
                "facets": {
                    "nnharness_dataset_split": _scrub_obj(
                        {
                            "_producer": PRODUCER_URI,
                            "_schemaURL": DATASET_SPLIT_FACET_SCHEMA,
                            "split": str(sname),
                            "path": smeta.get("path"),
                            "merkle_sha256": smeta.get("merkle_sha256"),
                            "record_count": smeta.get("record_count"),
                            "file_count": smeta.get("file_count"),
                            "byte_size": smeta.get("byte_size"),
                        },
                        cfg_root,
                        redact_paths=False,
                    ),
                },
            })
    parent_rid = _extract_parent_run_id(man)
    if parent_rid:
        parent_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"nnharness://{root.name}/{parent_rid}"))
        inputs.append({
            "namespace": ns,
            "name": f"runs/{parent_rid}",
            "facets": {
                "nnharness_parent_run": {
                    "_producer": PRODUCER_URI,
                    "_schemaURL": PARENT_DATASET_FACET_SCHEMA,
                    "parent_run_id": parent_rid,
                    "parent_run_uuid": parent_uuid,
                },
            },
        })
    return inputs


def to_openlineage_event(root: Path, run_dir: Path) -> Dict[str, Any]:
    root = Path(root).resolve()
    cfg_root = _project_cfg(root)
    man = _read(run_dir / "manifest.json")
    res = _read(run_dir / "result.json")
    sc = _parse_score(_read(run_dir / "score.json"))
    rid = man.get("run_id") or run_dir.name
    run_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"nnharness://{root.name}/{rid}"))
    state = res.get("state") or "unknown"
    etype = "COMPLETE" if state == "completed" else ("FAIL" if state in ("failed", "lost") else "ABORT")
    facets: Dict[str, Any] = {
        "nnharness_provenance": {
            "_producer": PRODUCER_URI,
            "_schemaURL": PROVENANCE_FACET_SCHEMA,
            "run_id": rid,
            "source_hash": ((man.get("snapshot") or {}).get("source_hash") or man.get("source_hash")),
            "git_commit": ((man.get("snapshot") or {}).get("git") or {}).get("commit"),
            "frozen_hash": man.get("frozen_hash"),
            "seed": man.get("seed"),
        },
        "nnharness_score": {
            "_producer": PRODUCER_URI,
            "_schemaURL": SCORE_FACET_SCHEMA,
            "independently_scored": sc["independently_scored"],
            "metric": sc["metric"],
            "value": sc["value"],
            "checkpoint_sha256": sc["checkpoint_sha256"],
            "constraints_ok": sc["constraints_ok"],
        },
    }
    parent_rid = _extract_parent_run_id(man)
    if parent_rid:
        parent_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"nnharness://{root.name}/{parent_rid}"))
        facets["parent"] = {
            "_producer": PRODUCER_URI,
            "_schemaURL": PARENT_RUN_FACET_SCHEMA,
            "run": {"runId": parent_uuid},
            "job": {"namespace": f"nnharness:{root.name}", "name": parent_rid},
        }
    return {
        "eventType": etype,
        "eventTime": res.get("ended_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "producer": PRODUCER_URI,
        "schemaURL": OPENLINEAGE_SCHEMA_URL,
        "job": {"namespace": f"nnharness:{root.name}", "name": man.get("name") or rid},
        "run": {
            "runId": run_uuid,
            "facets": facets,
        },
        "inputs": _build_openlineage_inputs(root, man, cfg_root),
        "outputs": [{"namespace": f"nnharness:{root.name}", "name": f"runs/{rid}"}],
    }


def to_mlflow_record(root: Path, run_dir: Path) -> Dict[str, Any]:
    root = Path(root).resolve()
    cfg_root = _project_cfg(root)
    man = _read(run_dir / "manifest.json")
    cfg_raw = _read(run_dir / "config.json")
    cfg_scrubbed = _scrub_obj(cfg_raw, cfg_root, redact_paths=False)
    if not isinstance(cfg_scrubbed, dict):
        cfg_scrubbed = {}
    res = _read(run_dir / "result.json")
    sc = _parse_score(_read(run_dir / "score.json"))
    metrics = dict(res.get("metrics") or {})
    if sc["independently_scored"] and sc["metric"] and sc["value"] is not None:
        metrics[f"verified/{sc['metric']}"] = float(sc["value"])
    params: Dict[str, str] = {}
    for k, v in cfg_scrubbed.items():
        ks = _scrub_text(str(k), cfg_root, redact_paths=False)
        vs = _scrub_text(str(v), cfg_root, redact_paths=False)[:250]
        params[ks] = vs
    tags = {
        "nnharness.run_id": str(man.get("run_id") or run_dir.name),
        "nnharness.source_hash": str(((man.get("snapshot") or {}).get("source_hash") or man.get("source_hash") or "")),
        "nnharness.independently_scored": str(sc["independently_scored"]).lower(),
        "nnharness.checkpoint_sha256": str(sc["checkpoint_sha256"] or ""),
    }
    parent_rid = _extract_parent_run_id(man)
    if parent_rid:
        tags["nnharness.parent_run_id"] = parent_rid
    return {
        "run_name": _scrub_text(str(man.get("name") or run_dir.name), cfg_root, redact_paths=False),
        "status": "FINISHED" if res.get("state") == "completed" else "FAILED",
        "params": params,
        "metrics": metrics,
        "tags": tags,
    }


def _encoding_format_for(rel_path: str) -> str:
    lo = str(rel_path or "").lower()
    if lo.endswith(".jsonl") or lo.endswith(".ndjson"):
        return "application/jsonl"
    if lo.endswith(".json"):
        return "application/json"
    if lo.endswith(".csv"):
        return "text/csv"
    if lo.endswith(".tsv"):
        return "text/tab-separated-values"
    if lo.endswith(".parquet"):
        return "application/vnd.apache.parquet"
    if lo.endswith(".txt"):
        return "text/plain"
    return "application/octet-stream"


def to_croissant_metadata(root: Path) -> Dict[str, Any]:
    """Emit an MLCommons Croissant 1.0 JSON-LD dataset & provenance descriptor for a project."""
    root = Path(root).resolve()
    cfg_root = _project_cfg(root)
    dm = _read(root / "experiments" / "data_manifest.json")
    splits = dm.get("splits") if isinstance(dm.get("splits"), dict) else {}
    licenses = dm.get("licenses") if isinstance(dm.get("licenses"), dict) else {}
    data_license = str(dm.get("data_license") or licenses.get("data_license") or "unknown")
    model_license = str(dm.get("model_weight_license") or licenses.get("model_weight_license") or "unknown")
    root_merkle = str(dm.get("root_merkle_sha256") or "")
    created_at = str(dm.get("created_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))

    distribution: List[Dict[str, Any]] = []
    record_sets: List[Dict[str, Any]] = []
    if dm:
        distribution.append({
            "@type": "cr:FileObject",
            "@id": "data-manifest",
            "name": "experiments/data_manifest.json",
            "description": "Salted SHA-256 Merkle commitment manifest generated by nn-training-harness.",
            "contentUrl": "experiments/data_manifest.json",
            "encodingFormat": "application/json",
            "sha256": root_merkle or None,
        })
    for sname in sorted(splits.keys()):
        smeta = splits.get(sname)
        if not isinstance(smeta, dict):
            continue
        fid = f"split-{sname}"
        rel_p = _scrub_text(str(smeta.get("path") or sname), cfg_root, redact_paths=False)
        byte_sz = smeta.get("byte_size")
        rec_cnt = smeta.get("record_count")
        distribution.append({
            "@type": "cr:FileObject",
            "@id": fid,
            "name": str(sname),
            "description": f"Dataset split '{sname}' (files={smeta.get('file_count')}, records={rec_cnt}).",
            "contentUrl": rel_p,
            "encodingFormat": _encoding_format_for(rel_p),
            "sha256": smeta.get("merkle_sha256"),
            "contentSize": f"{int(byte_sz)} B" if isinstance(byte_sz, (int, float)) else None,
        })
        record_sets.append({
            "@type": "cr:RecordSet",
            "@id": f"recordset-{sname}",
            "name": str(sname),
            "description": f"Verified split '{sname}' committed via {smeta.get('commitment_algorithm') or 'sha256-sorted-binary-merkle-v1'}.",
            "recordCount": int(rec_cnt) if isinstance(rec_cnt, (int, float)) else None,
            "field": [
                {
                    "@type": "cr:Field",
                    "@id": f"recordset-{sname}/record",
                    "name": "record",
                    "dataType": "sc:Text",
                    "source": {"fileObject": {"@id": fid}},
                }
            ],
        })

    runs_rel = cfg_root.get("runs_dir") or "runs"
    runs_dir = Path(runs_rel) if Path(runs_rel).is_absolute() else (root / runs_rel)
    run_dirs = sorted(d for d in runs_dir.iterdir() if d.is_dir() and not d.name.startswith((".", "_"))) if runs_dir.is_dir() else []
    verified_runs: List[Dict[str, Any]] = []
    for rd in run_dirs:
        sc = _parse_score(_read(rd / "score.json"))
        man = _read(rd / "manifest.json")
        if sc["independently_scored"]:
            verified_runs.append({
                "run_id": str(man.get("run_id") or rd.name),
                "metric": sc["metric"],
                "value": sc["value"],
                "checkpoint_sha256": sc["checkpoint_sha256"],
            })

    doc: Dict[str, Any] = {
        "@context": {
            "@language": "en",
            "@vocab": "https://schema.org/",
            "citeAs": "cr:citeAs",
            "column": "cr:column",
            "conformsTo": "dct:conformsTo",
            "cr": "http://mlcommons.org/croissant/",
            "data": {"@id": "cr:data", "@type": "@json"},
            "dataType": {"@id": "cr:dataType", "@type": "@vocab"},
            "dct": "http://purl.org/dc/terms/",
            "field": "cr:field",
            "fileObject": "cr:fileObject",
            "fileSet": "cr:fileSet",
            "format": "cr:format",
            "recordSet": "cr:recordSet",
            "sc": "https://schema.org/",
            "source": "cr:source",
        },
        "@type": "sc:Dataset",
        "conformsTo": CROISSANT_CONFORMS_TO,
        "name": _scrub_text(str(cfg_root.get("name") or root.name), cfg_root, redact_paths=False),
        "description": (
            f"MLCommons Croissant 1.0 dataset & training provenance descriptor exported by "
            f"nn-training-harness v{_VERSION}."
        ),
        "version": str(dm.get("harness_version") or _VERSION),
        "license": data_license,
        "datePublished": created_at,
        "distribution": distribution,
        "recordSet": record_sets,
        "nnharness:provenance": _scrub_obj(
            {
                "producer": PRODUCER_URI,
                "root_merkle_sha256": root_merkle or None,
                "pii_mode": dm.get("pii_mode") or "unknown",
                "salted": bool(dm.get("salted", False)),
                "model_weight_license": model_license,
                "licenses": licenses,
                "synthetic_data": dm.get("synthetic_data") if isinstance(dm.get("synthetic_data"), dict) else {},
                "run_count": len(run_dirs),
                "verified_runs": verified_runs,
            },
            cfg_root,
            redact_paths=False,
        ),
    }
    return doc


def _invoke_lineage_plugin(
    plugin_obj: Any,
    root: Path,
    run_dirs: List[Path],
    *,
    run_dir: Optional[Path],
    config: Dict[str, Any],
    options: Dict[str, Any],
) -> Any:
    target = plugin_obj
    if isinstance(target, type):
        target = target()
    if not callable(target):
        for meth in ("export", "export_lineage", "render", "build"):
            fn = getattr(target, meth, None)
            if callable(fn):
                target = fn
                break
    if not callable(target):
        raise TypeError(f"Lineage exporter plugin {type(plugin_obj).__name__!r} is not callable")

    try:
        sig = inspect.signature(target)
        params = list(sig.parameters.values())
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        has_varpos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        pos_only = [p for p in params if p.kind == inspect.Parameter.POSITIONAL_ONLY]
        pos_or_kw = [p for p in params if p.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD]
        kw_only = [p for p in params if p.kind == inspect.Parameter.KEYWORD_ONLY]
    except (TypeError, ValueError):
        return target(root, run_dirs)

    avail: Dict[str, Any] = {
        "root": root,
        "run_dirs": run_dirs,
        "runs": run_dirs,
        "run_dir": run_dir if run_dir is not None else (run_dirs[0] if len(run_dirs) == 1 else None),
        "config": config,
        "options": options,
    }
    if has_varpos and has_varkw and not pos_only and not pos_or_kw:
        return target(root, run_dirs, config=config, options=options)

    args_out: List[Any] = []
    kwargs_out: Dict[str, Any] = {}
    used: Set[str] = set()
    fallback_pos = [root, run_dirs, config, options]
    fb_idx = 0

    for p in pos_only:
        if p.name in avail:
            args_out.append(avail[p.name])
            used.add(p.name)
        elif fb_idx < len(fallback_pos):
            args_out.append(fallback_pos[fb_idx])
            fb_idx += 1

    last_unknown = -1
    for idx, p in enumerate(pos_or_kw):
        if p.name not in avail and p.default is inspect.Parameter.empty:
            last_unknown = idx

    for idx, p in enumerate(pos_or_kw):
        if idx <= last_unknown:
            if p.name in avail:
                args_out.append(avail[p.name])
                used.add(p.name)
            elif fb_idx < len(fallback_pos):
                args_out.append(fallback_pos[fb_idx])
                fb_idx += 1
        elif p.name in avail:
            kwargs_out[p.name] = avail[p.name]
            used.add(p.name)

    for p in kw_only:
        if p.name in avail:
            kwargs_out[p.name] = avail[p.name]
            used.add(p.name)

    if has_varkw:
        for k in ("run_dirs", "run_dir", "config", "options"):
            if k not in used and k not in kwargs_out:
                kwargs_out[k] = avail[k]
    return target(*args_out, **kwargs_out)


def export_with_plugin(
    root: Path,
    plugin_name: str,
    *,
    run_dir: Optional[Path] = None,
    options: Optional[Dict[str, Any]] = None,
    entry_points_override: Optional[Dict[str, Sequence[Any]]] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Export lineage metadata via a fail-closed SHA-256 allowlisted `nnharness.lineage_exporters` plugin.

    Strictly verifies allowlist membership, workspace isolation, and SHA-256 digest via
    `nnharness.plugins.load_plugin` BEFORE executing any plugin code (raising `PluginSecurityError`
    fail-closed on any violation).
    """
    from nnharness.plugins import load_plugin

    root_p = Path(root).resolve()
    plugin_obj = load_plugin(
        root_p,
        "nnharness.lineage_exporters",
        plugin_name,
        entry_points_override=entry_points_override,
        search_paths=search_paths,
    )

    cfg_root = _project_cfg(root_p)
    if run_dir is not None:
        r_p = Path(run_dir)
        if not r_p.is_absolute():
            r_p = (root_p / r_p).resolve()
        run_dirs = [r_p]
    else:
        runs_rel = cfg_root.get("runs_dir") or "runs"
        runs_dir = Path(runs_rel) if Path(runs_rel).is_absolute() else (root_p / runs_rel)
        run_dirs = (
            sorted(d for d in runs_dir.iterdir() if d.is_dir() and not d.name.startswith((".", "_")))
            if runs_dir.is_dir()
            else []
        )

    raw_out = _invoke_lineage_plugin(
        plugin_obj,
        root_p,
        run_dirs,
        run_dir=run_dirs[0] if (run_dir is not None and run_dirs) else None,
        config=cfg_root,
        options=dict(options or {}),
    )
    scrubbed = _scrub_obj(raw_out, cfg_root, redact_paths=False)

    if isinstance(scrubbed, list):
        return {
            "ok": True,
            "format": f"plugin:{plugin_name}",
            "plugin": plugin_name,
            "group": "nnharness.lineage_exporters",
            "root": str(root_p),
            "count": len(scrubbed),
            "records": scrubbed,
        }
    if isinstance(scrubbed, dict):
        records = scrubbed.get("records") if isinstance(scrubbed.get("records"), list) else None
        count = len(records) if records is not None else len(run_dirs)
        out: Dict[str, Any] = {
            "ok": bool(scrubbed.get("ok", True)),
            "format": f"plugin:{plugin_name}",
            "plugin": plugin_name,
            "group": "nnharness.lineage_exporters",
            "root": str(root_p),
            "count": count,
            "data": scrubbed,
        }
        if records is not None:
            out["records"] = records
        return out
    return {
        "ok": True,
        "format": f"plugin:{plugin_name}",
        "plugin": plugin_name,
        "group": "nnharness.lineage_exporters",
        "root": str(root_p),
        "count": len(run_dirs),
        "data": scrubbed,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Export verified runs/datasets to OpenLineage, MLflow, Croissant JSON-LD, or allowlisted plugin.")
    ap.add_argument("--root", default=".")
    ap.add_argument("--format", choices=("openlineage", "mlflow", "croissant"), default="openlineage")
    ap.add_argument(
        "--exporter-plugin",
        default=None,
        help="Optional SHA-256 allowlisted nnharness.lineage_exporters plugin name",
    )
    ap.add_argument("--out", help="output JSON path (default stdout)")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    if a.exporter_plugin:
        from nnharness.plugins import PluginSecurityError

        try:
            res = export_with_plugin(root, str(a.exporter_plugin))
        except (PluginSecurityError, OSError, ValueError, TypeError) as exc:
            sys.stderr.write(f"export_lineage: {exc}\n")
            return 2
        text = json.dumps(res, indent=2) + "\n"
    elif a.format == "croissant":
        text = json.dumps(to_croissant_metadata(root), indent=2) + "\n"
    else:
        cfg_root = _project_cfg(root)
        runs_rel = cfg_root.get("runs_dir") or "runs"
        runs_dir = Path(runs_rel) if Path(runs_rel).is_absolute() else (root / runs_rel)
        dirs = sorted(d for d in runs_dir.iterdir() if d.is_dir() and not d.name.startswith((".", "_"))) if runs_dir.is_dir() else []
        fn = to_openlineage_event if a.format == "openlineage" else to_mlflow_record
        payload: List[Dict[str, Any]] = [fn(root, d) for d in dirs]
        text = json.dumps({"format": a.format, "count": len(payload), "records": payload}, indent=2) + "\n"
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
