"""Version metadata, schema validation, and path helpers (Python 3.8+, stdlib only)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

VERSION = "9.2.0"
SCHEMA_VERSION = 7
MIN_PYTHON: Tuple[int, int] = (3, 8)

# Agent host versions last checked against the harness hook contracts (drift canary baseline).
VERIFIED_AGENTS: Dict[str, str] = {
    "claude": "2.1.x",
    "codex": "0.1.x",
    "cursor": "3.27.x",
    "gemini": "0.1.x",
    "agy": "2.0.x",
}

KNOWN_SCHEMAS: Dict[str, int] = {
    "expctl.config": 1,
    "expctl.status": 2,
    "expctl.manifest": 2,
    "expctl.score": 1,
    "expctl.claim": 1,
    "expctl.freeze": 1,
    "expctl.integrity": 1,
    "expctl.plan": 1,
    "expctl.export": 1,
    "expctl.run_index": 1,
    "expctl.task": 2,
    "nnloop.state": 7,
    "nnremote.ledger": 2,
    "autoresearch.fixed_arch": 1,
    "nnharness.vaccine": 1,
    "nnharness.grader_vaccine": 1,
    "nnharness.trace": 1,
    "nnharness.cache_pacing": 1,
    "nnharness.rl_export": 1,
    "nnharness.alerts": 1,
    "nnharness.attestation": 1,
    "nnharness.v3_gpu_bench": 1,
    "nnharness.live_pilot": 1,
    "nnharness.pareto_archive": 1,
    "nnharness.safe_halving": 1,
    "nnharness.pause_request": 1,
    "nnharness.stop_request": 1,
    "nnharness.human_hint": 1,
    "nnharness.pinned_candidate": 1,
    "nnharness.signing": 1,
    "nnharness.advisories": 1,
    "nnharness.waiver": 1,
    "nnharness.waivers": 1,
    "nnharness.audit_stack": 1,
    "nnharness.ckpt_audit": 1,
    "nnharness.rollback_plan": 1,
    "nnharness.mirror_drift": 1,
    "nnharness.closure": 1,
    "nnharness.eval_import": 1,
    "nnharness.eval_result": 1,
    "nnharness.rescore": 1,
    "nnharness.data_manifest": 1,
    "nnharness.compliance_scorecard": 1,
    "nnharness.capsule": 1,
    "nnharness.adaevolve": 1,
    "nnharness.bandit_router": 1,
    "nnharness.determinism": 1,
    "nnharness.failure_memory": 1,
    "nnharness.flora_smoke": 1,
    "nnharness.gepa.traces": 1,
    "nnharness.healthy_checkpoint": 1,
    "nnharness.hitl": 1,
    "nnharness.hitl_decision": 1,
    "nnharness.lesson": 1,
    "nnharness.meta_scratchpad": 1,
    "nnharness.novelty_filter": 1,
    "nnharness.pretrain_smoke": 1,
    "nnharness.quarantined_batch": 1,
    "nnharness.sandbox.daytona": 2,
    "nnharness.sandbox.docker": 1,
    "nnharness.sandbox.modal": 1,
    "nnharness.scaling": 1,
    "nnharness.sqlite": 2,
    "nnharness.uct_tree": 1,
    "nnharness.val_budget": 1,
    "nnharness.radar_brief": 1,
    "nnharness.radar_state": 1,
    "nnharness.radar_heartbeat": 1,
    "nnharness.radar_watchlist": 1,
    "nnharness.capabilities_manifest": 1,
    "nnharness.plugin": 1,
    "nnharness.card": 1,
    "nnharness.ablation": 1,
    "nnharness.eval_compare": 1,
    "nnharness.tpe_surrogate": 1,
    "nnharness.alpha_ledger": 1,
    "nnharness.elastic_resume": 1,
    "nnharness.preempt_drain": 1,
    "nnharness.pathology_bench": 1,
    "nnharness.harnessbench": 1,
    "nnharness.prompt_eval": 1,
    "nnharness.otlp": 1,
    "nnharness.driver": 1,
    "nnharness.mlx_adapter": 1,
    "nnharness.mlx_train": 1,
    "nnharness.mlx_train_summary": 1,
    "nnharness.redteam_stress_report": 1,
    "nnharness.wandb_artifact": 1,
    "nnharness.query_result": 1,
    "nnharness.logged_model": 1,
    "nnharness.logged_models": 1,
    "nnharness.meta_strategy": 1,
    "nnharness.semantic_novelty_filter": 1,
    "nnharness.figure_audit": 1,
    "nnharness.multitask_bench": 1,
    # --- v9.0.0 "Apex" schemas
    "nnharness.atomic_snapshot": 1,
    "nnharness.cas_receipt": 1,
    "nnharness.denominator_audit": 1,
    "nnharness.eval_matrix": 1,
    "nnharness.evalplus_import": 1,
    "nnharness.flake_report": 1,
    "nnharness.flight_recorder_diagnosis": 1,
    "nnharness.genai_span": 1,
    "nnharness.harbor_atif": 1,
    "nnharness.hardware_fault_diagnosis": 1,
    "nnharness.harness_evolution": 1,
    "nnharness.harness_handbook": 1,
    "nnharness.hf_community_eval": 1,
    "nnharness.judge_calibration": 1,
    "nnharness.mcgs_graph": 1,
    "nnharness.mlebench_result": 1,
    "nnharness.posttrainbench_result": 1,
    "nnharness.prompt_version": 1,
    "nnharness.quant_slice_audit": 1,
    "nnharness.regression_case": 1,
    "nnharness.reliability_profile": 1,
    "nnharness.rendered_date_audit": 1,
    "nnharness.self_challenge": 1,
    "nnharness.stat_bisect": 1,
    "nnharness.study_budget": 1,
    "nnharness.sweep_importance": 1,
    "nnharness.sweep_study": 1,
    "nnharness.system_metrics": 1,
    "nnharness.team_pack": 1,
    "nnharness.team_sync_report": 1,
    "nnharness.torchft_event": 1,
    # --- v9.2.0 "Vanguard" schemas
    "nnharness.campaign_round": 1,
    "nnharness.gdpr_audit": 1,
    "nnharness.gdpr_record": 1,
    "nnharness.multitask_live_pilot": 1,
    "nnharness.pypi_preflight": 1,
    "nnharness.tb_export": 1,
    "nnharness.tcb_audit": 1,
}


class SchemaError(ValueError):
    """Raised when a record declares a schema version newer or incompatible with this harness."""


def parse_schema(value: Any) -> Tuple[Optional[str], Optional[int]]:
    """Parse 'prefix/vN' or integer schema markers into (prefix, version)."""
    if value is None:
        return None, None
    if isinstance(value, int):
        return None, value
    text = str(value).strip()
    if "/v" in text:
        prefix, _, ver = text.rpartition("/v")
        try:
            return prefix, int(ver)
        except ValueError:
            return prefix, None
    return text, None


def check_schema(record: Any, expected_prefix: Optional[str] = None, max_version: Optional[int] = None) -> None:
    """Reject unknown or future schema versions with an actionable message."""
    if not isinstance(record, dict) or "schema" not in record or record["schema"] is None:
        return
    prefix, ver = parse_schema(record["schema"])
    if expected_prefix and prefix is not None and prefix != expected_prefix:
        raise SchemaError(
            f"Unsupported record schema {record['schema']!r} (expected prefix {expected_prefix!r}). "
            f"Upgrade nn-training-harness (current {VERSION}) or inspect the file."
        )
    limit = max_version if max_version is not None else (
        KNOWN_SCHEMAS.get(expected_prefix or prefix or "", SCHEMA_VERSION)
    )
    if ver is None:
        raise SchemaError(
            f"Unrecognized schema version {record['schema']!r} (supported up to v{limit} in harness {VERSION})."
        )
    if ver > limit:
        raise SchemaError(
            f"Record schema {record['schema']!r} is newer than this harness supports (max v{limit} in {VERSION}). "
            f"Upgrade the kit before reading or modifying this record."
        )


def kit_commit(root: Optional[Path] = None) -> Optional[str]:
    """Best-effort short git HEAD SHA of the kit repository, or None outside git."""
    base = root or Path(__file__).resolve().parents[2]
    try:
        r = subprocess.run(
            ["git", "-c", "core.fsmonitor=", "-c", "core.hooksPath=" + os.devnull,
             "-C", str(base), "rev-parse", "--short=12", "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
        return r.stdout.strip() or None if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def find_kit_root(anchor: Optional[Path] = None) -> Optional[Path]:
    """Locate the kit root (repo checkout or packaged `nnharness/_kit_data` bundle)."""
    here = (anchor or Path(__file__)).resolve()
    for p in (here, *here.parents):
        if (p / "install.py").is_file() and (p / ".claude" / "nn-training.json").is_file():
            return p
    bundled = Path(__file__).resolve().parent / "_kit_data"
    if (bundled / "install.py").is_file() and (bundled / ".claude" / "nn-training.json").is_file():
        return bundled
    return None


def find_kit_scripts(anchor: Optional[Path] = None) -> Path:
    """Locate `.claude/skills/nn-training/scripts` from the active project (`CLAUDE_PROJECT_DIR` / `cwd`),
    vendored `.claude/nnharness`, editable `src/nnharness`, or packaged wheel `_kit_data`."""
    bases = []
    env_root = os.environ.get("CLAUDE_PROJECT_DIR")
    if env_root:
        bases.append(Path(env_root).resolve())
    try:
        bases.append(Path.cwd().resolve())
    except OSError:
        pass
    bases.append((anchor or Path(__file__)).resolve())
    seen = set()
    for base in bases:
        for parent in (base, *base.parents):
            if parent in seen:
                continue
            seen.add(parent)
            cand = parent / ".claude" / "skills" / "nn-training" / "scripts"
            if cand.is_dir():
                return cand
            cand2 = parent / "skills" / "nn-training" / "scripts"
            if cand2.is_dir():
                return cand2
    bundled = Path(__file__).resolve().parent / "_kit_data" / ".claude" / "skills" / "nn-training" / "scripts"
    if bundled.is_dir():
        return bundled
    raise FileNotFoundError(
        "Could not locate .claude/skills/nn-training/scripts in the current project or package tree. "
        "Run `nn install --target <repo>` first or invoke `nn` inside an installed project."
    )


def ensure_scripts_on_path(anchor: Optional[Path] = None) -> Path:
    scripts = find_kit_scripts(anchor)
    s = str(scripts)
    if s not in sys.path:
        sys.path.insert(0, s)
    return scripts
