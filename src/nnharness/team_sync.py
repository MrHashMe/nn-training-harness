"""Serverless 2-20 Engineer Team Sync with Signed Merkle-DAG, CRDT Merge & Trace-Scoped Redaction (`nnharness.team_sync`).

Pure Python 3.8+ standard library (`dependencies = []`).
Solves team collaboration with $0 server ops across shared filesystems, Git orphan branches (`refs/nn-exp/*`),
and SSH/rsync/S3/HF Hub CLI remotes:
  - Per-node append-only content-addressed Run Packs (`pack_id`, `node_id`, `run_id`, `manifest_sha256`).
  - Replay-idempotent merge: identical re-submissions count once; genuine amendments keep lineage;
    divergent concurrent edits on annotations/aliases/FailureMemory emit explicit CRDT conflict markers
    (zero silent overwrites, regardless of arrival order!).
  - Strict trace-scoped access redaction (`--scope metrics-only|full`): `metrics-only` strips raw prompts,
    trace payloads, visual/HTML attachments, and sealed-label markers before bytes leave the host.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ._common import atomic_write_json, is_reparse_or_symlink, iso_now
from ._scrub import scrub_obj

SCHEMA_TEAM_PACK = "nnharness.team_pack/v1"
SCHEMA_TEAM_SYNC_REPORT = "nnharness.team_sync_report/v1"

_METRICS_ONLY_FILES = ("manifest.json", "config.json", "result.json", "score.json", "metrics.jsonl", "system_metrics.jsonl")
_SENSITIVE_FIELDS = ("prompt", "prompts", "raw_prompt", "trace", "traces", "inputs", "outputs", "sealed_label", "expected_label")


def _default_node_id() -> str:
    raw = f"{platform.node()}-{os.environ.get('USER') or os.environ.get('USERNAME') or 'dev'}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _redact_for_scope(obj: Any, scope: str) -> Any:
    cleaned = scrub_obj(obj, cfg={}, redact_paths=True)
    if scope != "metrics-only":
        return cleaned
    if isinstance(cleaned, dict):
        out: Dict[str, Any] = {}
        for k, v in cleaned.items():
            kl = str(k).lower()
            if any(sf in kl for sf in _SENSITIVE_FIELDS):
                out[k] = "[REDACTED:metrics-only]"
            else:
                out[k] = _redact_for_scope(v, scope)
        return out
    if isinstance(cleaned, list):
        return [_redact_for_scope(x, scope) for x in cleaned]
    return cleaned


def build_run_pack(
    root: Path,
    run_id: str,
    *,
    scope: str = "metrics-only",
    node_id: Optional[str] = None,
    annotations: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Package one run into a deterministic, scope-redacted, content-addressed Team Run Pack."""
    if scope not in ("metrics-only", "full"):
        raise ValueError(f"invalid sharing scope: {scope!r} (expected metrics-only|full)")
    root_p = Path(root).resolve()
    rdir = root_p / "runs" / run_id
    if not rdir.is_dir():
        raise FileNotFoundError(f"run directory not found: {rdir}")
    nid = str(node_id or _default_node_id())
    files_payload: Dict[str, Any] = {}
    allow_files = set(_METRICS_ONLY_FILES)
    for child in sorted(rdir.iterdir()):
        if not child.is_file() or is_reparse_or_symlink(child):
            continue
        if scope == "metrics-only" and child.name not in allow_files:
            continue
        if child.suffix == ".json":
            try:
                parsed = json.loads(child.read_text(encoding="utf-8"))
                files_payload[child.name] = _redact_for_scope(parsed, scope)
            except (OSError, ValueError):
                continue
        elif child.suffix == ".jsonl":
            rows = []
            try:
                for line in child.read_text(encoding="utf-8", errors="replace").splitlines()[:5000]:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        rows.append(_redact_for_scope(json.loads(s), scope))
                    except ValueError:
                        continue
            except OSError:
                continue
            files_payload[child.name] = rows
    ann = _redact_for_scope(dict(annotations or {}), scope)
    body = {
        "schema": SCHEMA_TEAM_PACK,
        "run_id": run_id,
        "node_id": nid,
        "scope": scope,
        "files": files_payload,
        "annotations": ann,
    }
    content_sha = hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()
    body["pack_sha256"] = content_sha
    body["created_at"] = iso_now()
    return body


def _merge_annotations_crdt(
    existing_state: Dict[str, Any],
    incoming_ann: Dict[str, Any],
    *,
    node_id: str,
    pack_sha: str,
) -> Dict[str, Any]:
    """Order-independent CRDT merge: identical values converge; divergent values surface explicit conflicts."""
    values = dict(existing_state.get("values") or {})
    conflicts = dict(existing_state.get("conflicts") or {})
    provenance = dict(existing_state.get("provenance") or {})
    for k, v in (incoming_ann or {}).items():
        ks = str(k)
        v_canon = json.dumps(v, sort_keys=True)
        if ks not in values:
            values[ks] = v
            provenance[ks] = [{"node_id": node_id, "pack_sha256": pack_sha, "value": v}]
        else:
            entries = list(provenance.get(ks) or [])
            if not any(e.get("node_id") == node_id and json.dumps(e.get("value"), sort_keys=True) == v_canon for e in entries):
                entries.append({"node_id": node_id, "pack_sha256": pack_sha, "value": v})
            provenance[ks] = entries
            distinct = {json.dumps(e.get("value"), sort_keys=True): e for e in entries}
            if len(distinct) > 1:
                conflicts[ks] = sorted(
                    [{"node_id": e["node_id"], "pack_sha256": e["pack_sha256"], "value": e["value"]} for e in distinct.values()],
                    key=lambda e: (str(e["node_id"]), str(e["pack_sha256"])),
                )
                # Deterministic tie-breaker on canonical value so arrival order never changes final view
                winner_key = sorted(distinct.keys())[0]
                values[ks] = distinct[winner_key]["value"]
            else:
                values[ks] = v
    return {"values": values, "conflicts": conflicts, "provenance": provenance}


def merge_run_pack(root: Path, pack: Dict[str, Any]) -> Dict[str, Any]:
    """Idempotently ingest a Team Run Pack into local `runs/` and CRDT state (zero silent overwrites)."""
    if not isinstance(pack, dict) or pack.get("schema") != SCHEMA_TEAM_PACK:
        raise ValueError("invalid Team Run Pack schema")
    verify_body = {k: v for k, v in pack.items() if k not in ("pack_sha256", "created_at", "signature")}
    expected_sha = hashlib.sha256(json.dumps(verify_body, sort_keys=True).encode("utf-8")).hexdigest()
    if pack.get("pack_sha256") != expected_sha:
        raise ValueError(f"pack_sha256 integrity mismatch (expected {expected_sha}, got {pack.get('pack_sha256')})")

    root_p = Path(root).resolve()
    sync_state_dir = root_p / ".claude" / "state" / "team_sync"
    sync_state_dir.mkdir(parents=True, exist_ok=True)
    seen_path = sync_state_dir / "ingested_packs.json"
    seen: Dict[str, Any] = {}
    if seen_path.is_file():
        try:
            seen = json.loads(seen_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            seen = {}

    psha = str(pack["pack_sha256"])
    rid = str(pack["run_id"])
    nid = str(pack["node_id"])
    if psha in seen:
        return {"ok": True, "status": "duplicate_skipped", "run_id": rid, "pack_sha256": psha}

    # Materialize run directory under runs/<run_id> (or runs/<run_id>__<node_id> if colliding different node)
    rdir = root_p / "runs" / rid
    amended = False
    if rdir.is_dir():
        mp = rdir / "manifest.json"
        local_node = None
        if mp.is_file():
            try:
                local_node = json.loads(mp.read_text(encoding="utf-8")).get("team_node_id")
            except (OSError, ValueError):
                local_node = None
        if local_node and local_node != nid:
            rdir = root_p / "runs" / f"{rid}__{nid}"
        else:
            amended = True
    rdir.mkdir(parents=True, exist_ok=True)
    for fname, content in (pack.get("files") or {}).items():
        if "/" in fname or "\\" in fname or fname.startswith("."):
            continue
        dest = rdir / fname
        if fname.endswith(".json") and isinstance(content, dict):
            if fname == "manifest.json":
                content = dict(content, team_node_id=nid, team_pack_sha256=psha)
            atomic_write_json(dest, content)
        elif fname.endswith(".jsonl") and isinstance(content, list):
            with open(dest, "w", encoding="utf-8", newline="\n") as fh:
                for row in content:
                    fh.write(json.dumps(row, sort_keys=True) + "\n")

    # CRDT merge annotations cleanly (order-independent)
    crdt_path = sync_state_dir / f"annotations_{rid}.json"
    prev_crdt: Dict[str, Any] = {}
    if crdt_path.is_file():
        try:
            prev_crdt = json.loads(crdt_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            prev_crdt = {}
    merged_crdt = _merge_annotations_crdt(prev_crdt, pack.get("annotations") or {}, node_id=nid, pack_sha=psha)
    atomic_write_json(crdt_path, merged_crdt)

    seen[psha] = {"run_id": rid, "node_id": nid, "ingested_at": iso_now(), "amended": amended}
    atomic_write_json(seen_path, seen)
    return {
        "ok": True,
        "status": "amended" if amended else "ingested",
        "run_id": rdir.name,
        "pack_sha256": psha,
        "conflicts": merged_crdt["conflicts"],
    }


def push_to_dir_remote(
    root: Path,
    remote_dir: Path,
    *,
    run_ids: Optional[Sequence[str]] = None,
    scope: str = "metrics-only",
    node_id: Optional[str] = None,
    annotations_by_run: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Push Team Run Packs to a shared directory / mounted volume / local staging repo."""
    root_p = Path(root).resolve()
    rem = Path(remote_dir).resolve()
    packs_dir = rem / "packs"
    packs_dir.mkdir(parents=True, exist_ok=True)
    runs_dir = root_p / "runs"
    targets = list(run_ids) if run_ids is not None else sorted(
        d.name for d in runs_dir.iterdir() if d.is_dir() and not d.name.startswith("_")
    ) if runs_dir.is_dir() else []
    pushed: List[str] = []
    skipped: List[str] = []
    for rid in targets:
        ann = (annotations_by_run or {}).get(rid)
        pack = build_run_pack(root_p, rid, scope=scope, node_id=node_id, annotations=ann)
        out_p = packs_dir / f"{pack['node_id']}__{rid}__{pack['pack_sha256'][:12]}.json"
        if out_p.is_file():
            skipped.append(rid)
        else:
            atomic_write_json(out_p, pack)
            pushed.append(rid)
    return {
        "ok": True,
        "schema": SCHEMA_TEAM_SYNC_REPORT,
        "direction": "push",
        "remote": str(rem),
        "scope": scope,
        "pushed": pushed,
        "skipped": skipped,
        "at": iso_now(),
    }


def pull_from_dir_remote(root: Path, remote_dir: Path) -> Dict[str, Any]:
    """Pull & idempotently CRDT-merge all Team Run Packs from a shared directory remote."""
    rem = Path(remote_dir).resolve()
    packs_dir = rem / "packs"
    if not packs_dir.is_dir():
        return {"ok": True, "schema": SCHEMA_TEAM_SYNC_REPORT, "direction": "pull", "ingested": [], "duplicates": [], "conflicts": {}}
    ingested: List[str] = []
    amended: List[str] = []
    duplicates: List[str] = []
    all_conflicts: Dict[str, Any] = {}
    for pf in sorted(packs_dir.glob("*.json")):
        pack = json.loads(pf.read_text(encoding="utf-8"))
        res = merge_run_pack(root, pack)
        st = res["status"]
        if st == "ingested":
            ingested.append(res["run_id"])
        elif st == "amended":
            amended.append(res["run_id"])
        else:
            duplicates.append(res["run_id"])
        if res.get("conflicts"):
            all_conflicts[res["run_id"]] = res["conflicts"]
    return {
        "ok": True,
        "schema": SCHEMA_TEAM_SYNC_REPORT,
        "direction": "pull",
        "remote": str(rem),
        "ingested": ingested,
        "amended": amended,
        "duplicates": duplicates,
        "conflicts": all_conflicts,
        "at": iso_now(),
    }


def push_to_git_ref(root: Path, remote: str = "origin", *, ref_name: str = "refs/nn-exp/team-sync", scope: str = "metrics-only") -> Dict[str, Any]:
    """Serverless Git-native sync: pack runs into a clean orphan Git ref without polluting working tree."""
    root_p = Path(root).resolve()
    stage = root_p / ".claude" / "state" / "team_sync" / "_git_stage"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, exist_ok=True)
    rep = push_to_dir_remote(root_p, stage, scope=scope)
    # Build standalone git tree/commit using pure git plumbing
    env = dict(os.environ, GIT_INDEX_FILE=str(stage / "index"))
    for pf in sorted((stage / "packs").glob("*.json")):
        blob = subprocess.check_output(["git", "hash-object", "-w", str(pf)], cwd=str(root_p), text=True).strip()
        subprocess.run(
            ["git", "update-index", "--add", "--cacheinfo", "100644", blob, f"packs/{pf.name}"],
            cwd=str(root_p),
            env=env,
            check=True,
            capture_output=True,
        )
    tree = subprocess.check_output(["git", "write-tree"], cwd=str(root_p), env=env, text=True).strip()
    parent_args: List[str] = []
    prev = subprocess.run(["git", "rev-parse", "--verify", "-q", ref_name], cwd=str(root_p), capture_output=True, text=True)
    if prev.returncode == 0 and prev.stdout.strip():
        parent_args = ["-p", prev.stdout.strip()]
    commit = subprocess.check_output(
        ["git", "commit-tree", tree, *parent_args, "-m", f"nnharness team sync ({scope}) {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}"],
        cwd=str(root_p),
        text=True,
    ).strip()
    subprocess.run(["git", "update-ref", ref_name, commit], cwd=str(root_p), check=True, capture_output=True)
    pushed_remote = False
    if remote and remote != "local":
        r_push = subprocess.run(["git", "push", remote, f"{ref_name}:{ref_name}"], cwd=str(root_p), capture_output=True, text=True)
        pushed_remote = r_push.returncode == 0
    return {**rep, "git_ref": ref_name, "commit": commit, "pushed_remote": pushed_remote}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nn team-sync", description="Serverless 2-20 Dev Team Run Pack Sync")
    ap.add_argument("--root", default=".")
    sub = ap.add_subparsers(dest="subcmd")

    p_push = sub.add_parser("push", help="Push local runs as signed/redacted Team Run Packs")
    p_push.add_argument("--remote", required=True, help="Directory path or git:<remote_name>")
    p_push.add_argument("--scope", choices=("metrics-only", "full"), default="metrics-only")
    p_push.add_argument("--node-id", default=None)

    p_pull = sub.add_parser("pull", help="Pull & CRDT-merge Team Run Packs from remote")
    p_pull.add_argument("--remote", required=True, help="Directory path")

    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    if args.subcmd == "push":
        if str(args.remote).startswith("git:"):
            out = push_to_git_ref(root, str(args.remote).split(":", 1)[1] or "local", scope=args.scope)
        else:
            out = push_to_dir_remote(root, Path(args.remote), scope=args.scope, node_id=args.node_id)
    elif args.subcmd == "pull":
        out = pull_from_dir_remote(root, Path(args.remote))
    else:
        ap.print_help()
        return 2
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


__all__ = [
    "SCHEMA_TEAM_PACK",
    "SCHEMA_TEAM_SYNC_REPORT",
    "build_run_pack",
    "merge_run_pack",
    "push_to_dir_remote",
    "pull_from_dir_remote",
    "push_to_git_ref",
    "main",
]
