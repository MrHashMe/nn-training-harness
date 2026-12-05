"""Unified single-word `nn` CLI for the nn-training harness (Python 3.8+, pure stdlib).

Single source of truth via `COMMAND_REGISTRY` powering:
- Grouped `nn --help` and topic-aware `nn help <cmd|category>`
- Unknown-command typo suggestions via `difflib.get_close_matches`
- Shell completions (`nn completion bash|zsh|fish|powershell`)
- Non-greedy `--root` extraction and consistent `NN_PROG` forwarding
- Guided/auto-detecting `nn setup` wizard

Examples:
    nn status --brief
    nn launch --name baseline --seed 1 -- python train.py
    nn score <run>
    nn compare --a name=base --b name=cand --claim
    nn decide --a 0.71,0.72,0.70 --b 0.75,0.76,0.74 --direction maximize
    nn top --once
    nn kickoff
    nn completion bash
    nn setup --dry-run
"""
from __future__ import annotations

import argparse
import contextlib
import difflib
import io
import json
import os
import runpy
import shutil
import sys
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple

from ._entrypoints import (
    ablate_main,
    alerts_main,
    audit_figure_main,
    audit_stack_main,
    capsule_main,
    cards_main,
    ckpt_guard_main,
    closure_main,
    data_manifest_main,
    determinism_main,
    eval_compare_main,
    eval_import_main,
    expctl_main,
    export_rl_main,
    finalize_main,
    grader_check_main,
    init_main,
    kickoff_main,
    lineage_main,
    mcp_main,
    mfu_main,
    models_main,
    nnloop_main,
    nnremote_main,
    plugins_main,
    prompt_eval_main,
    query_main,
    radar_main,
    rescore_main,
    rollback_main,
    scaling_main,
    signing_main,
    sync_main,
    tui_main,
    ui_main,
    val_budget_main,
)
from .version import VERSION, kit_commit

# ------------------------------------------------------------------ Single Source of Truth Registry

CATEGORY_ORDER: Tuple[Tuple[str, str], ...] = (
    ("core", "Core experiment control"),
    ("verify", "Verification, evaluation & statistical gating"),
    ("security", "Security, supply-chain, signing & compliance"),
    ("diagnostics", "Telemetry, dashboards, alerts & lineage"),
    ("workflows", "Autonomous loops, remote execution & delivery"),
    ("setup", "Setup, scaffolding, completions & diagnostics"),
)

_CATEGORY_TITLES: Dict[str, str] = dict(CATEGORY_ORDER)


def _cmd_entry(
    category: str,
    summary: str,
    handler_kind: str,
    accepts_root: bool = True,
    subcommands: Tuple[str, ...] = (),
) -> Dict[str, Any]:
    return {
        "category": category,
        "summary": summary,
        "handler_kind": handler_kind,
        "accepts_root": bool(accepts_root),
        "subcommands": tuple(subcommands),
    }


COMMAND_REGISTRY: Dict[str, Dict[str, Any]] = {
    # --- Core experiment control
    "status": _cmd_entry("core", "Show active runs, best metric, and project status", "expctl", True),
    "launch": _cmd_entry("core", "Launch a tracked training run with provenance capture", "expctl", True),
    "watch": _cmd_entry("core", "Stream live progress and metrics of a running experiment", "expctl", True),
    "stop": _cmd_entry("core", "Gracefully stop an active run (or force-kill)", "expctl", True),
    "resume": _cmd_entry("core", "Resume a checkpointed run with linked parent lineage", "expctl", True),
    "curve": _cmd_entry("core", "Print metric progression curve for one or more runs", "expctl", True),
    "compare": _cmd_entry("core", "Compare baseline vs candidate runs with stats & receipts", "expctl", True),
    "ls": _cmd_entry("core", "List experiment runs filtered by state, tag, or name", "expctl", True),
    "query": _cmd_entry("core", "Filter, sort, and query runs with safe SQL-like DSL", "entrypoint", True),
    "models": _cmd_entry("core", "List LoggedModel multi-checkpoint ontology with verification badges", "entrypoint", True),
    "sweep": _cmd_entry(
        "core",
        "Standalone WAL-SQLite HPO sweep runner with condPED-ANOVA & constrained MOTPE",
        "entrypoint",
        True,
        ("init", "ask", "tell", "run", "importance", "status"),
    ),
    "cache": _cmd_entry(
        "core",
        "Content-addressed evaluation/stage action cache, CAS GC & data manifest diff",
        "entrypoint",
        True,
        ("run", "gc", "data-diff"),
    ),
    "plan": _cmd_entry("core", "Generate a structured experiment plan and budget spec", "expctl", True),
    "profile": _cmd_entry("core", "Profile step latency, throughput, and memory footprint", "expctl", True),
    "wrap": _cmd_entry("core", "Wrap external trainers (HF/Lightning/CSV) into metrics.jsonl", "expctl", True),
    "report": _cmd_entry("core", "Generate an experiment progress report from verified runs", "expctl", True),
    # --- Verification, evaluation & statistical gating
    "score": _cmd_entry("verify", "Independently score a run checkpoint via frozen evaluator", "expctl", True),
    "freeze": _cmd_entry("verify", "Hash-lock evaluator, splits, and protocol files", "expctl", True),
    "verify": _cmd_entry("verify", "Verify frozen hashes, integrity chain, trajectories & signatures", "expctl", True),
    "decide": _cmd_entry("verify", "Paired/multiplicity/e-value/parsimony statistical decision gate", "expctl", True),
    "val-budget": _cmd_entry("verify", "Adaptive overfitting validation-query budget & margin report", "entrypoint", True),
    "grader-check": _cmd_entry("verify", "7-probe ephemeral-worktree Grader Vaccine (anti-reward-hack)", "entrypoint", True),
    "final-eval": _cmd_entry("verify", "One-shot sealed holdout confirmation & final evaluation", "expctl", True),
    "audit-splits": _cmd_entry("verify", "Detect train/val/test leakage, group overlap & temporal leaks", "expctl", True),
    "export-check": _cmd_entry("verify", "Verify exported model/ONNX artifact parity against checkpoint", "expctl", True),
    "eval-import": _cmd_entry("verify", "Losslessly import Inspect AI / lm-eval / Giskard v3 reports", "entrypoint", False),
    "eval-compare": _cmd_entry("verify", "Paired McNemar & cluster-robust bootstrap eval comparison", "entrypoint", False),
    "eval-audit": _cmd_entry(
        "verify",
        "Frontier evaluation audits (denominator, rendered-date, quant-slice, judge calibration, ATIF v1.8)",
        "entrypoint",
        False,
    ),
    "rescore": _cmd_entry("verify", "Zero-GPU offline archived-trace re-scoring anchored in integrity.jsonl", "entrypoint", True),
    "ablate": _cmd_entry(
        "verify",
        "Leave-one-out AST hunk ablation & TOST causal attribution",
        "entrypoint",
        True,
        ("plan", "eval"),
    ),
    "determinism-check": _cmd_entry(
        "verify",
        "Elastic cross-world-size & RLVR rollout batch-invariance checks",
        "entrypoint",
        False,
    ),
    "audit-figure": _cmd_entry(
        "verify",
        "Deterministic SVG/PNG plot quality & XSS auditor (AI-Scientist-v2 pattern)",
        "entrypoint",
        False,
    ),
    "reliability": _cmd_entry(
        "verify",
        "Princeton 4-dimension / 12-metric Agent Reliability Profile & study budget",
        "entrypoint",
        False,
    ),
    "bisect": _cmd_entry(
        "verify",
        "Flaky eval-item quarantine & SPRT-gated statistical regression bisect",
        "entrypoint",
        True,
        ("flakes",),
    ),
    # --- Security, supply-chain, signing & compliance
    "sign": _cmd_entry(
        "security",
        "Zero-dep OpenSSH Ed25519 keygen, artifact signing & verification",
        "entrypoint",
        False,
        ("keygen", "sign", "verify"),
    ),
    "audit-stack": _cmd_entry(
        "security",
        "Offline OSPO license & ML CVE firewall with signed waivers",
        "entrypoint",
        True,
        ("audit", "waive"),
    ),
    "audit-ckpt": _cmd_entry(
        "security",
        "Zero-execution static pickle/zip-slip/Safetensors checkpoint scanner",
        "entrypoint",
        True,
        ("audit", "gc"),
    ),
    "gc-checkpoints": _cmd_entry(
        "security",
        "Ledger-pinned checkpoint garbage collector (dry-run by default)",
        "entrypoint",
        True,
    ),
    "closure": _cmd_entry("security", "Cross-OS canonical execution closure SHA-256 manifest", "entrypoint", True),
    "data-manifest": _cmd_entry(
        "security",
        "PII-free order-independent Merkle split & license provenance manifest",
        "entrypoint",
        True,
    ),
    "capsule": _cmd_entry(
        "security",
        "NovaFabric/ReproBridge Run Capsule export, offline verify & scorecard",
        "entrypoint",
        True,
        ("export", "verify", "scorecard"),
    ),
    "plugins": _cmd_entry(
        "security",
        "Inspect & audit SHA-256 allowlisted extension plugins (fail-closed)",
        "entrypoint",
        True,
        ("audit", "list", "closure"),
    ),
    # --- Telemetry, dashboards, alerts & lineage
    "top": _cmd_entry("diagnostics", "Live pure-stdlib SSH terminal cockpit (MFU, curves, alerts, radar)", "entrypoint", True),
    "ui": _cmd_entry("diagnostics", "Zero-dep live SSE local web dashboard & static HTML export", "entrypoint", True),
    "alerts": _cmd_entry("diagnostics", "Structured run/campaign health, grad-norm, grey-failure & tamper alerts", "entrypoint", True),
    "mfu": _cmd_entry("diagnostics", "Dense-peak MFU/HFU/Goodput calculator & bottleneck classifier", "entrypoint", True),
    "rollback": _cmd_entry("diagnostics", "Poison-aware K-step verified checkpoint rollback & quarantine", "entrypoint", True),
    "scaling": _cmd_entry("diagnostics", "CompleteP / Complete(d)P / Scion & Dion3/MuonH geometry validator", "entrypoint", False),
    "sync": _cmd_entry("diagnostics", "WAL SQLite warehouse & crash-isolated Trackio / hardened MLflow mirror", "entrypoint", True),
    "team-sync": _cmd_entry(
        "diagnostics",
        "Serverless 2-20 dev Team Run Pack sync with CRDT merge & trace-scoped redaction",
        "entrypoint",
        True,
        ("push", "pull"),
    ),
    "prompts": _cmd_entry(
        "diagnostics",
        "Immutable Git-like Prompt Registry (@champion/@production aliases, diffs & trace promotion)",
        "entrypoint",
        True,
        ("commit", "tag", "resolve", "diff", "list", "promote-trace"),
    ),
    "card": _cmd_entry("diagnostics", "Anti-Slop Reproducibility / HF Model Card, LaTeX & NeurIPS checklist", "entrypoint", True),
    "lineage": _cmd_entry("diagnostics", "Export verified runs/datasets to OpenLineage, MLflow or Croissant", "entrypoint", True),
    "radar": _cmd_entry(
        "diagnostics",
        "Ecosystem Radar watchlist, digest, triage & advisory staging",
        "entrypoint",
        True,
        (
            "check",
            "digest",
            "status",
            "decide",
            "snooze",
            "ignore",
            "regret",
            "elusion",
            "stage-advisory",
            "introspect",
        ),
    ),
    "prompt-eval": _cmd_entry(
        "diagnostics",
        "Closed-loop prompt budget/neutrality audit & GEPA trace harvester",
        "entrypoint",
        True,
        ("audit", "harvest", "report"),
    ),
    # --- Autonomous loops, remote execution & delivery
    "loop": _cmd_entry(
        "workflows",
        "Autonomous experiment loop (linear, MAP-Elites, tree, Pareto, AdaEvolve, MCGS)",
        "entrypoint",
        True,
        ("start", "resume", "status", "stop"),
    ),
    "evolve-harness": _cmd_entry(
        "workflows",
        "Opt-in RRSI/AutoSaddler offline trace-driven charter optimization (security guards hard-locked)",
        "entrypoint",
        True,
    ),
    "remote": _cmd_entry(
        "workflows",
        "Remote GPU & no-daemon Slurm job controller",
        "entrypoint",
        True,
        ("launch", "resume", "attach", "status", "dry-run"),
    ),
    "finalize": _cmd_entry("workflows", "Verify clean branch, sign attestation.json & prepare draft PR", "entrypoint", True),
    "export-rl": _cmd_entry("workflows", "Attested tamper-checked SFT / DPO / RLVR trajectory dataset exporter", "entrypoint", True),
    "mcp": _cmd_entry("workflows", "Strictly read-only JSON-RPC 2.0 MCP stdio server", "entrypoint", True),
    # --- Setup, scaffolding, completions & diagnostics
    "quickstart": _cmd_entry("setup", "One-command Karpathy-simple autoresearch folder + guard + vaccine + freeze", "builtin", True),
    "setup": _cmd_entry("setup", "Guided/auto-detecting repo setup wizard (templates + install + doctor)", "builtin", True),
    "init": _cmd_entry("setup", "Scaffold turnkey 3-minute autoresearch starters (ml|prompt|perf|page|scraper|agent)", "entrypoint", True),
    "install": _cmd_entry("setup", "Install, upgrade, sandbox, or uninstall the nn-training harness", "script", True),
    "kickoff": _cmd_entry("setup", "Locate & print durable KICKOFF_PROMPT.md for coding agents", "entrypoint", True),
    "completion": _cmd_entry(
        "setup",
        "Generate shell completion script for bash, zsh, fish, or powershell",
        "builtin",
        False,
        ("bash", "zsh", "fish", "powershell"),
    ),
    "doctor": _cmd_entry("setup", "Diagnose environment, hooks, permissions, telemetry, thin-pin & Windows ACLs (--fix-acls)", "expctl", True),
    "demo": _cmd_entry("setup", "Run zero-dep CPU end-to-end training & verification demo", "script", False),
    "hash": _cmd_entry("setup", "Compute canonical SHA-256 digests for protocol or artifact files", "expctl", True),
    "env": _cmd_entry("setup", "Capture hardware, Python, git, and ML stack environment snapshot", "expctl", True),
    "selftest": _cmd_entry("setup", "Run fast built-in harness integrity and CLI self-checks", "expctl", True),
    "handbook": _cmd_entry("setup", "Generate behavior-guided HARNESS_HANDBOOK.json & CI doc-drift audit", "entrypoint", True),
    "tcb-audit": _cmd_entry("verify", "Audit Trusted Computing Base (TCB) AST import boundary & LOC budget", "entrypoint", True),
    "gdpr": _cmd_entry(
        "control",
        "Live crypto-shreddable off-chain GDPR Art. 17 payload vault (store | verify | erase | audit)",
        "entrypoint",
        True,
        ("store", "verify", "erase", "audit"),
    ),
    "release-check": _cmd_entry("setup", "Run PyPI PEP 621/639/740 wheel/sdist & Trusted Publisher preflight", "entrypoint", True),
}

_INTERNAL_EXPCTL_CMDS: FrozenSet[str] = frozenset(("_supervise",))

# Flags that take an immediate following value token (so `_extract_root_flag` never greedily
# consumes `--root` when it appears as the argument to another flag, e.g. `--name --root`).
_VALUE_TAKING_FLAGS: FrozenSet[str] = frozenset((
    "-a", "-b", "-c", "-d", "-f", "-k", "-m", "-n", "-o", "-p", "-q", "-r", "-s", "-t", "-u", "-w",
    "--a", "--advisory-db", "--agent-pool", "--agents", "--alias", "--alpha",
    "--b", "--backend", "--bad-baseline", "--base", "--benchmark", "--bootstrap", "--branch", "--budget",
    "--campaign", "--cand", "--candidate", "--category", "--charter", "--checkpoint", "--ckpt", "--cluster-key", "--cmd",
    "--command", "--commits", "--config", "--constraints", "--copy-to",
    "--dataset", "--dir", "--direction", "--dist-dir",
    "--embargo", "--eval-cmd", "--expected", "--expires", "--export-cmd", "--export-hf-space", "--export-pages",
    "--export-rounds-jsonl", "--export-tensorboard",
    "--file", "--filter", "--format",
    "--good-baseline", "--group", "--group-col",
    "--host", "--hours",
    "--id", "--identity", "--in", "--infer-cmd", "--inputs-path", "--interval",
    "--key", "--kind",
    "--labels-path", "--lane", "--lease-s", "--limit", "--llm-mode", "--log", "--log-path",
    "--margin", "--max-disk-gb", "--max-gpu-hours", "--max-hours", "--max-loc", "--max-rules", "--max-runs", "--max-time", "--max-usd",
    "--message", "--method", "--metric", "--metrics", "--model", "--msg",
    "--n-val", "--name", "--node-id", "--noise-sd", "--note", "--notes",
    "--offline-fixture", "--on", "--operator", "--out", "--output",
    "--path", "--pattern", "--payload-file", "--payload-json", "--policy", "--port", "--profile", "--project", "--prompt-file", "--pubkey", "--python-cmd",
    "--quantile", "--queries", "--query",
    "--reason", "--record-id", "--reference-prompt-hash", "--remote", "--repo", "--results", "--retries", "--rope", "--rule",
    "--run", "--run-id", "--runs", "--runs-dir",
    "--sandbox", "--scope", "--score-cmd", "--search-strategy", "--seed", "--seeds", "--sig", "--sign-key", "--signature",
    "--sort", "--source", "--span-id", "--spec", "--split", "--state", "--steps", "--story", "--subject",
    "--svg-out", "--sweep",
    "--tag", "--tags", "--target", "--task", "--template", "--threshold", "--tier", "--timeout", "--title",
    "--topology", "--trace-id", "--traces", "--tracking-uri", "--trial",
    "--until", "--url",
    "--value", "--values", "--verdict", "--verifier", "--version",
    "--where", "--width", "--worker", "--worktree",
))


CORE_8_COMMANDS: Tuple[str, ...] = (
    "quickstart",
    "init",
    "status",
    "launch",
    "compare",
    "ui",
    "top",
    "finalize",
)

KEY_COMPANION_COMMANDS: Tuple[str, ...] = (
    "query",
    "models",
    "radar",
    "doctor",
    "audit-stack",
    "grader-check",
    "audit-figure",
    "mcp",
)


def render_help(topic: Optional[str] = None, *, show_all: bool = False) -> str:
    """Auto-generate concise Core-8 CLI overview, full `--all` catalog, or detailed topic help."""
    if topic is not None:
        t = topic.strip()
        if t in ("all", "--all"):
            return render_help(None, show_all=True)
        if t in COMMAND_REGISTRY:
            meta = COMMAND_REGISTRY[t]
            cat_id = str(meta["category"])
            cat_title = _CATEGORY_TITLES.get(cat_id, cat_id)
            subs = tuple(meta.get("subcommands") or ())
            lines = [
                f"nn {t} — {meta['summary']}",
                "",
                f"Category:    {cat_id} ({cat_title})",
                f"Handler:     {meta['handler_kind']}",
                "Root flag:   " + (
                    "supports --root PATH (before or after command)"
                    if meta.get("accepts_root")
                    else "does not take --root"
                ),
            ]
            if subs:
                lines.append(f"Subcommands: {', '.join(subs)}")
                lines.append(f"Usage:       nn [--root PATH] {t} <{'|'.join(subs)}> [options...]")
            elif meta.get("accepts_root"):
                lines.append(f"Usage:       nn [--root PATH] {t} [options...]")
            else:
                lines.append(f"Usage:       nn {t} [options...]")
            lines.append("")
            lines.append(f"Run `nn {t} --help` for full option details.")
            return "\n".join(lines) + "\n"

        if t in _CATEGORY_TITLES:
            cat_title = _CATEGORY_TITLES[t]
            cmds = [name for name, m in COMMAND_REGISTRY.items() if m["category"] == t]
            pad = max((len(c) for c in cmds), default=14) + 2
            lines = [
                f"nn help {t} — {cat_title} ({len(cmds)} commands)",
                "",
            ]
            for cname in cmds:
                lines.append(f"  {cname:<{pad}}{COMMAND_REGISTRY[cname]['summary']}")
            lines.append("")
            lines.append("Run `nn help <command>` or `nn <command> --help` for details.")
            return "\n".join(lines) + "\n"
        return ""

    pad = max((len(c) for c in COMMAND_REGISTRY), default=16) + 2
    lines = [
        f"nn (nn-training-harness v{VERSION}) — zero-dep ML control plane, integrity & verification CLI.",
        "",
        "Usage:",
        "  nn [--root PATH] <command> [args...]   (--root works before OR after commands that accept it)",
        "  nn help [<command>|<category>|--all]   (detailed command, category, or full catalog help)",
        "  nn --version                           (print harness version and git commit)",
    ]

    if not show_all:
        lines.append("")
        lines.append("Core 8 Workflow (start here):")
        for cname in CORE_8_COMMANDS:
            if cname in COMMAND_REGISTRY:
                lines.append(f"  {cname:<{pad}}{COMMAND_REGISTRY[cname]['summary']}")
        lines.append("")
        lines.append("Key Verification, Query & Ecosystem Companions:")
        for cname in KEY_COMPANION_COMMANDS:
            if cname in COMMAND_REGISTRY:
                lines.append(f"  {cname:<{pad}}{COMMAND_REGISTRY[cname]['summary']}")
        cat_list = ", ".join(cid for cid, _ in CATEGORY_ORDER)
        lines.append("")
        lines.append(f"Categories: {cat_list}")
        lines.append(f"Run `nn help --all` for all {len(COMMAND_REGISTRY)} commands, or `nn help <category>`.")
        return "\n".join(lines) + "\n"

    # Full grouped catalog auto-generated from COMMAND_REGISTRY
    for cat_id, cat_title in CATEGORY_ORDER:
        cmds = [name for name, m in COMMAND_REGISTRY.items() if m["category"] == cat_id]
        if not cmds:
            continue
        lines.append("")
        lines.append(f"{cat_title} [{cat_id}]:")
        for cname in cmds:
            lines.append(f"  {cname:<{pad}}{COMMAND_REGISTRY[cname]['summary']}")
    return "\n".join(lines) + "\n"


HELP = render_help()


# ------------------------------------------------------------------ Shell Completions (`nn completion`)

def generate_completion(shell: str) -> str:
    """Generate a shell completion script for bash, zsh, fish, or powershell directly from `COMMAND_REGISTRY`."""
    sh = shell.strip().lower()
    all_cmds = sorted(COMMAND_REGISTRY.keys())
    sub_map: List[Tuple[str, Tuple[str, ...]]] = [
        (c, tuple(COMMAND_REGISTRY[c]["subcommands"]))
        for c in all_cmds
        if COMMAND_REGISTRY[c].get("subcommands")
    ]

    if sh == "bash":
        words = " ".join(all_cmds + ["help", "version"])
        cases: List[str] = []
        for cname, subs in sub_map:
            cases.append(
                f'        {cname})\n'
                f'            COMPREPLY=( $(compgen -W "{" ".join(subs)}" -- "${{cur}}") )\n'
                f'            return 0\n'
                f'            ;;'
            )
        cases.append(
            f'        help)\n'
            f'            COMPREPLY=( $(compgen -W "{" ".join(all_cmds + [c for c, _ in CATEGORY_ORDER])}" -- "${{cur}}") )\n'
            f'            return 0\n'
            f'            ;;'
        )
        case_block = "\n".join(cases)
        return (
            f"# bash completion for nn (nn-training-harness v{VERSION})\n"
            f"# Usage: eval \"$(nn completion bash)\"\n"
            f"_nn_completions() {{\n"
            f"    local cur prev cmd i\n"
            f"    COMPREPLY=()\n"
            f'    cur="${{COMP_WORDS[COMP_CWORD]}}"\n'
            f'    prev="${{COMP_WORDS[COMP_CWORD-1]}}"\n'
            f'    if [[ "${{prev}}" == "--root" ]]; then\n'
            f'        COMPREPLY=( $(compgen -d -- "${{cur}}") )\n'
            f"        return 0\n"
            f"    fi\n"
            f'    cmd=""\n'
            f"    i=1\n"
            f"    while [[ $i -lt $COMP_CWORD ]]; do\n"
            f'        case "${{COMP_WORDS[$i]}}" in\n'
            f"            --root) i=$((i+2)); continue ;;\n"
            f"            --root=*) i=$((i+1)); continue ;;\n"
            f"            -*) i=$((i+1)); continue ;;\n"
            f'            *) cmd="${{COMP_WORDS[$i]}}"; break ;;\n'
            f"        esac\n"
            f"    done\n"
            f'    if [[ -z "${{cmd}}" ]]; then\n'
            f'        COMPREPLY=( $(compgen -W "--root --help --version {words}" -- "${{cur}}") )\n'
            f"        return 0\n"
            f"    fi\n"
            f'    case "${{cmd}}" in\n'
            f"{case_block}\n"
            f"    esac\n"
            f"}}\n"
            f"complete -F _nn_completions nn\n"
        )

    if sh == "zsh":
        def _z_esc(s: str) -> str:
            return s.replace("'", "'\"'\"'").replace(":", "\\:")

        cmd_entries = "\n".join(
            f"        '{c}:{_z_esc(str(COMMAND_REGISTRY[c]['summary']))}'"
            for c in all_cmds
        )
        cmd_entries += "\n        'help:Show help for a command or category'"
        sub_cases: List[str] = []
        for cname, subs in sub_map:
            sub_words = " ".join(f"'{s}'" for s in subs)
            sub_cases.append(f"        {cname}) _values 'subcommand' {sub_words} ;;")
        help_words = " ".join(f"'{w}'" for w in all_cmds + [c for c, _ in CATEGORY_ORDER])
        sub_cases.append(f"        help) _values 'topic' {help_words} ;;")
        sub_block = "\n".join(sub_cases)
        return (
            f"#compdef nn\n"
            f"# zsh completion for nn (nn-training-harness v{VERSION})\n"
            f"# Usage: eval \"$(nn completion zsh)\"\n"
            f"_nn() {{\n"
            f"    local -a commands\n"
            f"    commands=(\n"
            f"{cmd_entries}\n"
            f"    )\n"
            f"    _arguments -C \\\n"
            f"        '--root[Project root directory]:dir:_files -/' \\\n"
            f"        '(-h --help)'{{-h,--help}}'[Show help]' \\\n"
            f"        '(-V --version)'{{-V,--version}}'[Show version]' \\\n"
            f"        '1: :->cmds' \\\n"
            f"        '*::arg:->args'\n"
            f"    case $state in\n"
            f"        cmds)\n"
            f"            _describe -t commands 'nn command' commands\n"
            f"            ;;\n"
            f"        args)\n"
            f"            case $line[1] in\n"
            f"{sub_block}\n"
            f"            esac\n"
            f"            ;;\n"
            f"    esac\n"
            f"}}\n"
            f"compdef _nn nn\n"
        )

    if sh == "fish":
        def _f_esc(s: str) -> str:
            return s.replace("\\", "\\\\").replace("'", "\\'")

        lines = [
            f"# fish completion for nn (nn-training-harness v{VERSION})",
            "# Usage: nn completion fish | source",
            "complete -c nn -f",
            "complete -c nn -n '__fish_use_subcommand' -l root -r -a '(__fish_complete_directories)' -d 'Project root directory'",
            "complete -c nn -n '__fish_use_subcommand' -s h -l help -d 'Show help'",
            "complete -c nn -n '__fish_use_subcommand' -s V -l version -d 'Show version'",
            "complete -c nn -n '__fish_use_subcommand' -a 'help' -d 'Show help for a command or category'",
        ]
        for cname in all_cmds:
            desc = _f_esc(str(COMMAND_REGISTRY[cname]["summary"]))
            lines.append(f"complete -c nn -n '__fish_use_subcommand' -a '{cname}' -d '{desc}'")
        for cname, subs in sub_map:
            for sub in subs:
                lines.append(f"complete -c nn -n '__fish_seen_subcommand_from {cname}' -a '{sub}'")
        for topic in all_cmds + [c for c, _ in CATEGORY_ORDER]:
            lines.append(f"complete -c nn -n '__fish_seen_subcommand_from help' -a '{topic}'")
        return "\n".join(lines) + "\n"

    if sh == "powershell":
        def _ps_esc(s: str) -> str:
            return s.replace("'", "''")

        cmd_rows = "\n".join(
            f"        @{{ Name = '{c}'; Desc = '{_ps_esc(str(COMMAND_REGISTRY[c]['summary']))}' }}"
            for c in all_cmds
        )
        cmd_rows += "\n        @{ Name = 'help'; Desc = 'Show help for a command or category' }"
        sub_rows = []
        for cname, subs in sub_map:
            arr = ", ".join(f"'{s}'" for s in subs)
            sub_rows.append(f"        '{cname}' = @({arr})")
        help_arr = ", ".join(f"'{w}'" for w in all_cmds + [c for c, _ in CATEGORY_ORDER])
        sub_rows.append(f"        'help' = @({help_arr})")
        sub_dict = "\n".join(sub_rows)
        return (
            f"# PowerShell completion for nn (nn-training-harness v{VERSION})\n"
            f"# Usage: nn completion powershell | Out-String | Invoke-Expression\n"
            f"Register-ArgumentCompleter -Native -CommandName nn -ScriptBlock {{\n"
            f"    param($wordToComplete, $commandAst, $cursorPosition)\n"
            f"    $commands = @(\n"
            f"{cmd_rows}\n"
            f"    )\n"
            f"    $subcommands = @{{\n"
            f"{sub_dict}\n"
            f"    }}\n"
            f"    $tokens = @($commandAst.CommandElements | ForEach-Object {{ $_.ToString() }})\n"
            f"    $cmd = $null\n"
            f"    for ($i = 1; $i -lt $tokens.Count; $i++) {{\n"
            f"        $t = $tokens[$i]\n"
            f"        if ($t -eq '--root') {{ $i++; continue }}\n"
            f"        if ($t -like '-*') {{ continue }}\n"
            f"        if ($t -eq $wordToComplete -and $i -eq ($tokens.Count - 1)) {{ break }}\n"
            f"        $cmd = $t; break\n"
            f"    }}\n"
            f"    if (-not $cmd) {{\n"
            f"        $commands | Where-Object {{ $_.Name -like \"$wordToComplete*\" }} | ForEach-Object {{\n"
            f"            [System.Management.Automation.CompletionResult]::new($_.Name, $_.Name, 'ParameterValue', $_.Desc)\n"
            f"        }}\n"
            f"    }} elseif ($subcommands.ContainsKey($cmd)) {{\n"
            f"        $subcommands[$cmd] | Where-Object {{ $_ -like \"$wordToComplete*\" }} | ForEach-Object {{\n"
            f"            [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', \"$cmd $_\")\n"
            f"        }}\n"
            f"    }}\n"
            f"}}\n"
        )

    raise ValueError(f"Unsupported shell {shell!r}; choose from bash, zsh, fish, powershell")


def completion_main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog=os.environ.get("NN_PROG") or "nn completion",
        description="Generate shell completion script from COMMAND_REGISTRY (bash, zsh, fish, powershell).",
    )
    ap.add_argument(
        "shell",
        choices=("bash", "zsh", "fish", "powershell"),
        help="Target shell",
    )
    args = ap.parse_args(argv)
    sys.stdout.write(generate_completion(args.shell))
    return 0


# ------------------------------------------------------------------ Helpers

def _find_root_file(name: str) -> Optional[Path]:
    here = Path(__file__).resolve()
    for p in (here, *here.parents):
        cand = p / name
        if cand.is_file():
            return cand
    bundled = here.parent / "_kit_data" / name
    if bundled.is_file():
        return bundled
    return None


def _extract_root_flag(tokens: Sequence[str], *, stop_at_ddash: bool = True) -> Tuple[Optional[str], List[str]]:
    """Extract `--root PATH` or `--root=PATH` from a token list (non-greedy after value-taking flags).

    Stops at `--` when `stop_at_ddash=True`, and never consumes `--root` when immediately preceded
    by a value-taking flag such as `--name --root foo`.
    Returns `(root_value_or_None, remaining_tokens)`.
    """
    root_val: Optional[str] = None
    out: List[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if stop_at_ddash and tok == "--":
            out.extend(tokens[i:])
            break
        if tok == "--root" and i + 1 < n:
            root_val = tokens[i + 1]
            i += 2
            continue
        if tok.startswith("--root="):
            root_val = tok.split("=", 1)[1]
            i += 1
            continue
        # Preserve value-taking flag + its immediate value verbatim so `--name --root` stays intact!
        if tok in _VALUE_TAKING_FLAGS and i + 1 < n:
            out.append(tok)
            out.append(tokens[i + 1])
            i += 2
            continue
        out.append(tok)
        i += 1
    return root_val, out


def _with_nn_prog(prog: str, fn: Callable[..., int], *args: Any, **kwargs: Any) -> int:
    old = os.environ.get("NN_PROG")
    os.environ["NN_PROG"] = prog
    try:
        return int(fn(*args, **kwargs) or 0)
    finally:
        if old is None:
            os.environ.pop("NN_PROG", None)
        else:
            os.environ["NN_PROG"] = old


def _run_root_script(script_path: Path, argv_list: List[str], prog_name: Optional[str] = None) -> int:
    old_argv = sys.argv[:]
    old_prog = os.environ.get("NN_PROG")
    try:
        if prog_name:
            os.environ["NN_PROG"] = prog_name
        sys.argv = [prog_name or str(script_path)] + argv_list
        runpy.run_path(str(script_path), run_name="__main__")
        return 0
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else (1 if e.code else 0)
    finally:
        sys.argv = old_argv
        if prog_name:
            if old_prog is None:
                os.environ.pop("NN_PROG", None)
            else:
                os.environ["NN_PROG"] = old_prog


def _has_any_flag(tokens: Sequence[str], flags: Sequence[str]) -> bool:
    fset = set(flags)
    for tok in tokens:
        if tok == "--":
            break
        if tok in fset:
            return True
        if "=" in tok and tok.split("=", 1)[0] in fset:
            return True
    return False


def _warn_ignored_root(cmd_label: str) -> None:
    sys.stderr.write(f"nn: warning: --root is ignored by 'nn {cmd_label}'\n")


# ------------------------------------------------------------------ Guided Repo Setup Wizard (`nn setup`)

def _detect_environment(target: Path) -> Dict[str, Any]:
    """Inspect a repository directory and host PATH for agent CLIs, git, and sandbox runtimes."""
    agents_detected: List[str] = []
    checks = (
        ("claude", ("claude",), (".claude", "CLAUDE.md")),
        ("codex", ("codex",), (".codex", "AGENTS.md")),
        ("cursor", ("cursor",), (".cursor",)),
        ("gemini", ("gemini",), (".gemini", "GEMINI.md")),
        ("agy", ("agy",), (".agent",)),
    )
    for name, bins, markers in checks:
        found = any(shutil.which(b) is not None for b in bins) or any((target / m).exists() for m in markers)
        if found:
            agents_detected.append(name)
    container_rt = "docker" if shutil.which("docker") else ("podman" if shutil.which("podman") else None)
    return {
        "target": str(target),
        "target_exists": target.exists(),
        "is_git_repo": (target / ".git").exists(),
        "has_harness_config": (target / ".claude" / "nn-training.json").is_file(),
        "agents_detected": agents_detected,
        "container_runtime": container_rt,
        "platform": sys.platform,
    }


def _prompt_with_default(prompt: str, default: str) -> str:
    try:
        ans = input(f"{prompt} [{default}]: ").strip()
        return ans if ans else default
    except (EOFError, KeyboardInterrupt):
        return default


def setup_main(argv: Optional[List[str]] = None) -> int:
    from .templates import TEMPLATES, init_project

    ap = argparse.ArgumentParser(
        prog=os.environ.get("NN_PROG") or "nn setup",
        description="Guided / auto-detecting nn-training-harness repo setup wizard (templates + install + doctor + selftest).",
    )
    ap.add_argument("--root", "--target", dest="root", default=".", help="Project repository directory (default: .)")
    ap.add_argument(
        "--template", "-t",
        choices=TEMPLATES,
        default=None,
        help="Optional starter template to scaffold before installing the harness",
    )
    ap.add_argument(
        "--agents",
        default="auto",
        help="Agent targets: auto (default), all, or comma list (claude,codex,cursor,gemini,agy)",
    )
    ap.add_argument(
        "--sandbox",
        choices=("auto", "native", "container", "none"),
        default="auto",
        help="OS sandbox profile (default: auto)",
    )
    ap.add_argument("--mcp", action="store_true", help="Register strictly read-only local nn-training stdio MCP server")
    ap.add_argument("--python-cmd", default=None, help="Override Python command written into hooks and config")
    ap.add_argument("--skip-doctor", action="store_true", help="Skip running `nn doctor` after install")
    ap.add_argument("--skip-selftest", action="store_true", help="Skip running `nn selftest` after install")
    ap.add_argument(
        "--non-interactive", "-y",
        dest="non_interactive",
        action="store_true",
        help="Accept auto-detected defaults without interactive prompts",
    )
    ap.add_argument("--dry-run", action="store_true", help="Preview planned setup actions without modifying disk")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON report")
    args = ap.parse_args(argv)

    target = Path(args.root).resolve()
    detected = _detect_environment(target)
    interactive = (not args.non_interactive) and (not args.as_json) and (not args.dry_run) and sys.stdin.isatty()

    chosen_template = args.template
    chosen_agents = args.agents
    chosen_sandbox = args.sandbox
    enable_mcp = bool(args.mcp)

    if interactive:
        print(f"nn setup (nn-training-harness v{VERSION}) -> {target}")
        det_ag = ", ".join(detected["agents_detected"]) if detected["agents_detected"] else "none (will install claude)"
        print(f"  Detected agents: {det_ag} | container runtime: {detected['container_runtime'] or 'none'}")
        if chosen_template is None and not detected["has_harness_config"]:
            tpl_ans = _prompt_with_default(
                f"Scaffold starter template? ({'/'.join(TEMPLATES)} or none)",
                "none",
            ).lower()
            if tpl_ans in TEMPLATES:
                chosen_template = tpl_ans
        chosen_agents = _prompt_with_default("Agent integrations (auto/all/csv)", chosen_agents)
        sb_ans = _prompt_with_default("Sandbox mode (auto/native/container/none)", chosen_sandbox).lower()
        if sb_ans in ("auto", "native", "container", "none"):
            chosen_sandbox = sb_ans
        if not enable_mcp:
            mcp_ans = _prompt_with_default("Register read-only local MCP server? (y/N)", "n").lower()
            enable_mcp = mcp_ans in ("y", "yes")

    steps: List[Dict[str, Any]] = []
    overall_ok = True

    def _run_captured(fn: Callable[[], int]) -> Tuple[int, str, str]:
        if not args.as_json:
            return int(fn() or 0), "", ""
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc_val = int(fn() or 0)
        return rc_val, out_buf.getvalue(), err_buf.getvalue()

    # Step 1: Optional starter template scaffolding
    if chosen_template:
        if args.dry_run:
            steps.append({
                "step": "template",
                "status": "planned",
                "ok": True,
                "template": chosen_template,
                "target": str(target),
            })
        else:
            try:
                tpl_res = init_project(
                    chosen_template,
                    target,
                    init_git=not detected["is_git_repo"],
                    force=True,
                    python_cmd=args.python_cmd,
                    install_kit=False,
                )
                tpl_ok = bool(tpl_res.get("ok"))
                steps.append({
                    "step": "template",
                    "status": "ok" if tpl_ok else "failed",
                    "ok": tpl_ok,
                    "template": chosen_template,
                    "files": len(tpl_res.get("files") or ()),
                })
                if not tpl_ok:
                    overall_ok = False
            except Exception as exc:  # noqa: BLE001
                overall_ok = False
                steps.append({
                    "step": "template",
                    "status": "failed",
                    "ok": False,
                    "template": chosen_template,
                    "error": f"{type(exc).__name__}: {exc}",
                })

    # Step 2: Run install.py
    inst = _find_root_file("install.py")
    if inst is None:
        overall_ok = False
        steps.append({
            "step": "install",
            "status": "failed",
            "ok": False,
            "error": "install.py not found in this installation",
        })
    else:
        inst_args = ["--target", str(target), "--agents", chosen_agents, "--sandbox", chosen_sandbox]
        if enable_mcp:
            inst_args.append("--mcp")
        if args.python_cmd:
            inst_args.extend(["--python-cmd", args.python_cmd])
        if args.dry_run:
            inst_args.append("--dry-run")
        rc, out_s, err_s = _run_captured(lambda: _run_root_script(inst, inst_args, prog_name="nn install"))
        step_ok = rc == 0
        if not step_ok:
            overall_ok = False
        steps.append({
            "step": "install",
            "status": "planned" if (args.dry_run and step_ok) else ("ok" if step_ok else "failed"),
            "ok": step_ok,
            "rc": rc,
            "args": inst_args,
            "stdout_tail": out_s.strip()[-400:] if out_s else "",
            "stderr_tail": err_s.strip()[-400:] if err_s else "",
        })

    # Step 3: Selftest (when not dry-run and install succeeded)
    if not args.dry_run and not args.skip_selftest and overall_ok:
        rc, out_s, err_s = _run_captured(
            lambda: _with_nn_prog("nn", expctl_main, ["--root", str(target), "selftest"])
        )
        step_ok = rc == 0
        if not step_ok:
            overall_ok = False
        steps.append({
            "step": "selftest",
            "status": "ok" if step_ok else "failed",
            "ok": step_ok,
            "rc": rc,
            "stdout_tail": out_s.strip()[-400:] if out_s else "",
            "stderr_tail": err_s.strip()[-400:] if err_s else "",
        })

    # Step 4: Doctor (when not dry-run and not skipped)
    if not args.dry_run and not args.skip_doctor and overall_ok:
        rc, out_s, err_s = _run_captured(
            lambda: _with_nn_prog("nn", expctl_main, ["--root", str(target), "doctor"])
        )
        step_ok = rc == 0
        if not step_ok:
            overall_ok = False
        steps.append({
            "step": "doctor",
            "status": "ok" if step_ok else "failed",
            "ok": step_ok,
            "rc": rc,
            "stdout_tail": out_s.strip()[-400:] if out_s else "",
            "stderr_tail": err_s.strip()[-400:] if err_s else "",
        })

    next_steps = [
        f"nn --root {target} status --brief",
        f"nn --root {target} kickoff",
        f"nn --root {target} top --once",
    ]
    report = {
        "ok": overall_ok,
        "harness_version": VERSION,
        "target": str(target),
        "dry_run": bool(args.dry_run),
        "template": chosen_template,
        "agents": chosen_agents,
        "sandbox": chosen_sandbox,
        "mcp": enable_mcp,
        "detected": detected,
        "steps": steps,
        "next_steps": next_steps,
    }

    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        badge = "DRY-RUN OK" if (args.dry_run and overall_ok) else ("OK" if overall_ok else "FAILED")
        print(f"\nnn setup [{badge}] target={target}")
        for st in steps:
            print(f"  - {st['step']:10s} : {st['status']}")
        if overall_ok:
            print("Next steps:")
            for ns in next_steps:
                print(f"  {ns}")
    return 0 if overall_ok else 1


def quickstart_main(argv: Optional[List[str]] = None) -> int:
    """One-command Karpathy-simple autoresearch folder + guard + 7-probe vaccine + hash-lock freeze."""
    from .templates import TEMPLATES, init_project

    ap = argparse.ArgumentParser(
        prog=os.environ.get("NN_PROG") or "nn quickstart",
        description="Create a ready-to-run 3-file autoresearch workspace (target.py, eval.py, program.md) with guard, vaccine & freeze.",
    )
    ap.add_argument(
        "--template", "-t",
        choices=TEMPLATES,
        default="perf",
        help="Starter domain template (default: perf)",
    )
    ap.add_argument(
        "--dir", "-d", "--root", "--target",
        dest="target",
        default="./nn-quickstart",
        help="Target workspace directory (default: ./nn-quickstart)",
    )
    ap.add_argument("--agents", default="auto", help="Agent integrations to install (default: auto)")
    ap.add_argument("--sandbox", choices=("auto", "native", "container", "none"), default="auto", help="OS sandbox profile")
    ap.add_argument("--python-cmd", default=None, help="Override Python command")
    ap.add_argument("--no-vaccine", action="store_true", help="Skip 7-probe Grader Vaccine check")
    ap.add_argument("--force", action="store_true", help="Allow scaffolding into a non-empty directory")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON summary")
    args = ap.parse_args(argv)

    target = Path(args.target).resolve()
    res = init_project(
        args.template,
        target,
        init_git=not (target / ".git").exists(),
        force=bool(args.force or not target.exists()),
        python_cmd=args.python_cmd,
        install_kit=True,
        agents=args.agents,
        sandbox=args.sandbox,
        run_vaccine=not args.no_vaccine,
    )

    freeze_ok = False
    freeze_rc = 0
    if res.get("ok"):
        out_b, err_b = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_b), contextlib.redirect_stderr(err_b):
            freeze_rc = _with_nn_prog("nn", expctl_main, ["--root", str(target), "freeze"])
        freeze_ok = freeze_rc == 0

    overall_ok = bool(res.get("ok") and freeze_ok)
    summary = {
        "ok": overall_ok,
        "harness_version": VERSION,
        "template": args.template,
        "target_dir": str(target),
        "metric": res.get("metric"),
        "direction": res.get("direction"),
        "core_files": [res.get("target_file", "target.py"), res.get("eval_file", "eval.py"), "program.md"],
        "git_initialized": bool(res.get("git_initialized")),
        "kit_installed": bool(res.get("kit_installed")),
        "vaccine_ok": bool(res.get("vaccine_ok", True)) if not args.no_vaccine else None,
        "frozen": freeze_ok,
        "next_commands": [
            f"nn --root {target} status --brief",
            f"nn --root {target} loop start --campaign quick --max-runs 5",
            f"nn --root {target} ui",
            f"nn --root {target} top --once",
        ],
    }

    if args.as_json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        badge = "READY" if overall_ok else "FAILED"
        print(f"nn quickstart [{badge}] -> {target} (template={args.template}, metric={res.get('metric')} [{res.get('direction')}])")
        print("  3-file autoresearch layout: target.py (editable) | eval.py (hash-locked) | program.md (charter)")
        vac_s = "skipped" if args.no_vaccine else ("7/7 PASS" if summary["vaccine_ok"] else "FAIL")
        print(f"  Guard installed: {summary['kit_installed']} | Grader Vaccine: {vac_s} | Frozen: {freeze_ok}")
        print("  Next:")
        for cmd_s in summary["next_commands"]:
            print(f"    {cmd_s}")
    return 0 if overall_ok else 1


# ------------------------------------------------------------------ Main Dispatcher

def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    # Parse leading global `--root` before subcommand (e.g. `nn --root /repo status`)
    leading_root: Optional[str] = None
    while args and (args[0] == "--root" or args[0].startswith("--root=")):
        if args[0] == "--root":
            if len(args) < 2:
                sys.stderr.write("nn: --root requires a directory path\n")
                return 2
            leading_root = args[1]
            args = args[2:]
        else:
            leading_root = args[0].split("=", 1)[1]
            args = args[1:]

    if not args or args[0] in ("-h", "--help"):
        show_all = any(tok in ("--all", "all") for tok in args[1:])
        print(render_help(show_all=show_all).rstrip())
        return 0

    if args[0] == "help":
        if len(args) == 1:
            print(render_help().rstrip())
            return 0
        topic = args[1]
        if topic in ("--all", "all"):
            print(render_help(show_all=True).rstrip())
            return 0
        detail = render_help(topic)
        if detail:
            print(detail.rstrip())
            return 0
        candidates = sorted(list(COMMAND_REGISTRY.keys()) + list(_CATEGORY_TITLES.keys()))
        matches = difflib.get_close_matches(topic, candidates, n=3, cutoff=0.5)
        msg = f"nn help: unknown command or category {topic!r}."
        if matches:
            msg += " Did you mean: " + ", ".join(matches) + "?"
        sys.stderr.write(msg + "\nRun `nn --help` to see all available commands.\n")
        return 2

    if args[0] in ("-V", "--version", "version"):
        c = kit_commit()
        print(f"nnharness {VERSION}" + (f" ({c})" if c else ""))
        return 0

    cmd, rest = args[0], args[1:]

    # Catch unknown commands BEFORE falling through to expctl
    if cmd not in COMMAND_REGISTRY and cmd not in _INTERNAL_EXPCTL_CMDS:
        all_cmds = sorted(COMMAND_REGISTRY.keys())
        matches = difflib.get_close_matches(cmd, all_cmds, n=3, cutoff=0.6)
        msg = f"nn: unknown command {cmd!r}."
        if matches:
            msg += " Did you mean: " + ", ".join(f"nn {m}" for m in matches) + "?"
        sys.stderr.write(msg + "\nRun `nn --help` to see all available commands.\n")
        return 2

    def _with_root_front(sub_args: List[str]) -> List[str]:
        trail_root, cleaned = _extract_root_flag(sub_args, stop_at_ddash=True)
        eff = trail_root if trail_root is not None else leading_root
        return (["--root", eff] + cleaned) if eff is not None else cleaned

    def _with_subcmd_root(sub_args: List[str], root_subcmds: Tuple[str, ...], cmd_label: str) -> List[str]:
        trail_root, cleaned = _extract_root_flag(sub_args, stop_at_ddash=True)
        eff = trail_root if trail_root is not None else leading_root
        if eff is None:
            return cleaned
        if cleaned and cleaned[0] in root_subcmds:
            return [cleaned[0], "--root", eff] + cleaned[1:]
        if cleaned and cleaned[0] in ("-h", "--help"):
            return cleaned
        if leading_root is not None and trail_root is None:
            sub_lbl = f"{cmd_label} {cleaned[0]}" if (cleaned and not cleaned[0].startswith("-")) else cmd_label
            _warn_ignored_root(sub_lbl)
        return cleaned

    # --- Builtins
    if cmd == "completion":
        if leading_root is not None:
            _warn_ignored_root("completion")
        return _with_nn_prog("nn completion", completion_main, rest)
    if cmd == "setup":
        return _with_nn_prog("nn setup", setup_main, _with_root_front(rest))
    if cmd == "quickstart":
        return _with_nn_prog("nn quickstart", quickstart_main, _with_root_front(rest))

    # --- Controllers & standalone scripts
    if cmd == "loop":
        return _with_nn_prog("nn loop", nnloop_main, _with_root_front(rest))
    if cmd == "remote":
        return _with_nn_prog("nn remote", nnremote_main, _with_root_front(rest))
    if cmd == "install":
        inst = _find_root_file("install.py")
        if not inst:
            sys.stderr.write(
                "nn install: install.py not found from this vendored copy; run install.py from the kit repo.\n"
            )
            return 2
        trail_root, cleaned = _extract_root_flag(rest, stop_at_ddash=True)
        eff = trail_root if trail_root is not None else leading_root
        if eff is not None and not _has_any_flag(cleaned, ("--target", "--version", "-h", "--help")):
            cleaned = ["--target", eff] + cleaned
        elif leading_root is not None and _has_any_flag(cleaned, ("--version",)):
            _warn_ignored_root("install --version")
        return _run_root_script(inst, cleaned, prog_name="nn install")
    if cmd == "demo":
        if leading_root is not None:
            _warn_ignored_root("demo")
        demo = _find_root_file("benchmarks/demo_cpu.py")
        if demo:
            return _run_root_script(demo, rest, prog_name="nn demo")
        sys.stderr.write("nn demo: benchmarks/demo_cpu.py not found in this installation.\n")
        return 2

    # --- Direct package entrypoints (accepting `--root` directly)
    if cmd == "alerts":
        return _with_nn_prog("nn alerts", alerts_main, _with_root_front(rest))
    if cmd == "finalize":
        return _with_nn_prog("nn finalize", finalize_main, _with_root_front(rest))
    if cmd == "mcp":
        return _with_nn_prog("nn mcp", mcp_main, _with_root_front(rest))
    if cmd == "ui":
        return _with_nn_prog("nn ui", ui_main, _with_root_front(rest))
    if cmd == "val-budget":
        return _with_nn_prog("nn val-budget", val_budget_main, _with_root_front(rest))
    if cmd == "grader-check":
        return _with_nn_prog("nn grader-check", grader_check_main, _with_root_front(rest))
    if cmd == "export-rl":
        return _with_nn_prog("nn export-rl", export_rl_main, _with_root_front(rest))
    if cmd == "gc-checkpoints":
        return _with_nn_prog("nn gc-checkpoints", ckpt_guard_main, ["gc"] + _with_root_front(rest))
    if cmd == "mfu":
        return _with_nn_prog("nn mfu", mfu_main, _with_root_front(rest))
    if cmd == "rollback":
        return _with_nn_prog("nn rollback", rollback_main, _with_root_front(rest))
    if cmd == "closure":
        return _with_nn_prog("nn closure", closure_main, _with_root_front(rest))
    if cmd == "rescore":
        return _with_nn_prog("nn rescore", rescore_main, _with_root_front(rest))
    if cmd == "data-manifest":
        return _with_nn_prog("nn data-manifest", data_manifest_main, _with_root_front(rest))
    if cmd == "sync":
        return _with_nn_prog("nn sync", sync_main, _with_root_front(rest))
    if cmd == "card":
        return _with_nn_prog("nn card", cards_main, _with_root_front(rest))
    if cmd == "lineage":
        return _with_nn_prog("nn lineage", lineage_main, _with_root_front(rest))
    if cmd == "top":
        return _with_nn_prog("nn top", tui_main, _with_root_front(rest))
    if cmd == "kickoff":
        return _with_nn_prog("nn kickoff", kickoff_main, _with_root_front(rest))
    if cmd == "plugins":
        return _with_nn_prog("nn plugins", plugins_main, _with_root_front(rest))
    if cmd == "query":
        return _with_nn_prog("nn query", query_main, _with_root_front(rest))
    if cmd == "models":
        return _with_nn_prog("nn models", models_main, _with_root_front(rest))
    if cmd == "sweep":
        from .sweep import main as _sweep_main

        return _with_nn_prog("nn sweep", _sweep_main, _with_root_front(rest))
    if cmd == "cache":
        from .cas import main as _cas_main

        return _with_nn_prog("nn cache", _cas_main, _with_root_front(rest))
    if cmd == "prompts":
        from .prompts import main as _prompts_main

        return _with_nn_prog("nn prompts", _prompts_main, _with_root_front(rest))
    if cmd == "team-sync":
        from .team_sync import main as _tsync_main

        return _with_nn_prog("nn team-sync", _tsync_main, _with_root_front(rest))
    if cmd == "bisect":
        from .bisect_eval import main as _bisect_main

        return _with_nn_prog("nn bisect", _bisect_main, _with_root_front(rest))
    if cmd == "evolve-harness":
        from .evolve_harness import main as _evh_main

        return _with_nn_prog("nn evolve-harness", _evh_main, _with_root_front(rest))
    if cmd == "handbook":
        from .handbook import main as _hb_main

        return _with_nn_prog("nn handbook", _hb_main, _with_root_front(rest))
    if cmd == "tcb-audit":
        from .tcb import main as _tcb_main

        return _with_nn_prog("nn tcb-audit", _tcb_main, _with_root_front(rest))
    if cmd == "gdpr":
        from .gdpr_vault import main as _gdpr_main

        return _with_nn_prog("nn gdpr", _gdpr_main, _with_root_front(rest))
    if cmd == "release-check":
        import subprocess as _sp

        from .version import find_kit_root as _find_kit_root

        kit_r = _find_kit_root()
        preflight = (kit_r / "tools" / "pypi_preflight.py") if kit_r is not None else None
        if preflight is None or not preflight.is_file():
            sys.stderr.write("nn release-check: tools/pypi_preflight.py is only available in a source repository checkout.\n")
            return 2
        proc = _sp.run([sys.executable, str(preflight), *_with_root_front(rest)])
        return int(proc.returncode)
    if cmd == "reliability":
        from .reliability import main as _rel_main

        if leading_root is not None:
            _warn_ignored_root("reliability")
        return _with_nn_prog("nn reliability", _rel_main, rest)
    if cmd == "eval-audit":
        from . import eval_audits as _ea_mod

        _ea_main = getattr(_ea_mod, "main", None)
        if not callable(_ea_main):
            sys.stderr.write("nn eval-audit: nnharness.eval_audits.main is not available in this build.\n")
            return 2
        if leading_root is not None:
            _warn_ignored_root("eval-audit")
        return _with_nn_prog("nn eval-audit", _ea_main, rest)

    # --- Entrypoints with subcommand-scoped `--root` or custom root flags
    if cmd == "init":
        trail_root, cleaned = _extract_root_flag(rest, stop_at_ddash=True)
        eff = trail_root if trail_root is not None else leading_root
        if eff is not None and not _has_any_flag(cleaned, ("--dir", "-d", "--target", "--list", "-h", "--help")):
            cleaned = ["--dir", eff] + cleaned
        elif leading_root is not None and _has_any_flag(cleaned, ("--list",)):
            _warn_ignored_root("init --list")
        return _with_nn_prog("nn init", init_main, cleaned)
    if cmd == "audit-stack":
        trail_root, cleaned = _extract_root_flag(rest, stop_at_ddash=True)
        eff = trail_root if trail_root is not None else leading_root
        if cleaned and cleaned[0] in ("waive", "audit"):
            as_args = ([cleaned[0], "--root", eff] + cleaned[1:]) if eff is not None else cleaned
        elif cleaned and cleaned[0] in ("-h", "--help"):
            as_args = cleaned
        else:
            as_args = (["--root", eff] + cleaned) if eff is not None else cleaned
        return _with_nn_prog("nn audit-stack", audit_stack_main, as_args)
    if cmd == "audit-ckpt":
        trail_root, cleaned = _extract_root_flag(rest, stop_at_ddash=True)
        eff = trail_root if trail_root is not None else leading_root
        if cleaned and cleaned[0] == "gc":
            cg_args = (["gc", "--root", eff] + cleaned[1:]) if eff is not None else cleaned
        elif cleaned and cleaned[0] in ("audit", "-h", "--help"):
            if leading_root is not None and cleaned[0] == "audit":
                _warn_ignored_root("audit-ckpt audit")
            cg_args = cleaned
        else:
            if leading_root is not None:
                _warn_ignored_root("audit-ckpt audit")
            cg_args = ["audit"] + cleaned
        return _with_nn_prog("nn audit-ckpt", ckpt_guard_main, cg_args)
    if cmd == "capsule":
        return _with_nn_prog("nn capsule", capsule_main, _with_subcmd_root(rest, ("export", "scorecard"), "capsule"))
    if cmd == "prompt-eval":
        return _with_nn_prog(
            "nn prompt-eval",
            prompt_eval_main,
            _with_subcmd_root(rest, ("audit", "harvest", "report"), "prompt-eval"),
        )
    if cmd == "radar":
        radar_subs = tuple(COMMAND_REGISTRY["radar"]["subcommands"])
        return _with_nn_prog("nn radar", radar_main, _with_subcmd_root(rest, radar_subs, "radar"))
    if cmd == "ablate":
        trail_root, cleaned = _extract_root_flag(rest, stop_at_ddash=True)
        eff = trail_root if trail_root is not None else leading_root
        if eff is not None:
            if cleaned and cleaned[0] == "plan" and not _has_any_flag(cleaned[1:], ("--repo", "-h", "--help")):
                cleaned = ["plan", "--repo", eff] + cleaned[1:]
            elif leading_root is not None and (not cleaned or cleaned[0] not in ("-h", "--help")):
                sub_lbl = f"ablate {cleaned[0]}" if cleaned and not cleaned[0].startswith("-") else "ablate"
                _warn_ignored_root(sub_lbl)
        return _with_nn_prog("nn ablate", ablate_main, cleaned)

    # --- Entrypoints that do NOT accept `--root` (warn cleanly on leading_root)
    if cmd == "sign":
        if leading_root is not None:
            _warn_ignored_root("sign")
        return _with_nn_prog("nn sign", signing_main, rest)
    if cmd == "determinism-check":
        if leading_root is not None:
            _warn_ignored_root("determinism-check")
        return _with_nn_prog("nn determinism-check", determinism_main, rest)
    if cmd == "eval-import":
        if leading_root is not None:
            _warn_ignored_root("eval-import")
        return _with_nn_prog("nn eval-import", eval_import_main, rest)
    if cmd == "eval-compare":
        if leading_root is not None:
            _warn_ignored_root("eval-compare")
        return _with_nn_prog("nn eval-compare", eval_compare_main, rest)
    if cmd == "scaling":
        if leading_root is not None:
            _warn_ignored_root("scaling")
        return _with_nn_prog("nn scaling", scaling_main, rest)
    if cmd == "audit-figure":
        if leading_root is not None:
            _warn_ignored_root("audit-figure")
        return _with_nn_prog("nn audit-figure", audit_figure_main, rest)

    # --- Registered `expctl` subcommands (+ internal `_supervise`)
    trail_root, cleaned = _extract_root_flag(rest, stop_at_ddash=True)
    eff_root = trail_root if trail_root is not None else leading_root
    exp_args = (["--root", eff_root, cmd] + cleaned) if eff_root is not None else ([cmd] + cleaned)
    return _with_nn_prog("nn", expctl_main, exp_args)


if __name__ == "__main__":
    sys.exit(main())
