"""Unified single-word `nn` CLI for the nn-training harness (Python 3.8+, stdlib only).

Examples:
    nn status --brief
    nn launch --name baseline --seed 1 -- python train.py
    nn score <run>
    nn compare --a name=base --b name=cand --claim
    nn decide --a 0.71,0.72,0.70 --b 0.75,0.76,0.74 --direction maximize
    nn freeze --note "protocol v1"
    nn verify
    nn plan --task "charlm" --metric dev/loss --direction minimize
    nn profile -- python train.py --steps 50
    nn export-check <run> --export-cmd "..."
    nn wrap --format hf --log-path runs/r1/trainer_state.json -- python train.py
    nn ls --state completed
    nn report
    nn doctor
    nn demo
    nn loop status <name>
    nn remote status
"""
from __future__ import annotations

import runpy
import sys
from pathlib import Path
from typing import List, Optional

from ._entrypoints import (
    alerts_main,
    audit_stack_main,
    capsule_main,
    ckpt_guard_main,
    closure_main,
    data_manifest_main,
    determinism_main,
    eval_import_main,
    expctl_main,
    export_rl_main,
    finalize_main,
    grader_check_main,
    init_main,
    mcp_main,
    mfu_main,
    nnloop_main,
    nnremote_main,
    rescore_main,
    rollback_main,
    scaling_main,
    signing_main,
    sync_main,
    ui_main,
    val_budget_main,
)
from .version import VERSION, kit_commit

HELP = f"""nn (nn-training-harness v{VERSION}) — frontier control plane, integrity & SOTA ML CLI.

Usage:
  nn [--root PATH] <command> [args...]   (--root works before OR after any subcommand)

Core experiment control (expctl):
  status | launch | watch | stop | resume | curve | compare | ls
  score [--visual-artifact] | freeze | verify [--trajectory|--signature]
  decide [--queries|--evalue|--parsimony] | val-budget [--n-val N] | sign [keygen|sign|verify]
  grader-check | init [--template ml|prompt|perf|page|scraper|agent] | export-rl
  final-eval | audit-splits [--group-col C --embargo E] | plan | profile | export-check | wrap | report
  doctor | demo | hash | env | selftest

Security, Supply-Chain, Telemetry & Compliance (v7 Frontier Control Plane):
  nn audit-stack [args]  -> offline OSPO license & ML CVE firewall (with signed waivers & SSRF guard)
  nn audit-ckpt [paths]  -> zero-execution static pickle/zip-slip/Safetensors checkpoint scanner
  nn gc-checkpoints      -> ledger-pinned checkpoint garbage collector (dry-run by default)
  nn mfu [args...]       -> dense-peak MFU/HFU/Goodput calculator & bottleneck classifier
  nn rollback [args...]  -> poison-aware K-step verified checkpoint rollback & batch quarantine
  nn closure [args...]   -> cross-OS canonical execution closure SHA-256 (dev-fast / prod-verified)
  nn determinism-check   -> elastic cross-world-size & RLVR rollout batch-invariance checks
  nn eval-import [args]  -> lossless Inspect AI / lm-eval / Giskard v3 importer & date-drift pin
  nn rescore <run> ...   -> zero-GPU offline archived-trace re-scoring anchored in integrity.jsonl
  nn scaling [args...]   -> CompleteP / Complete(d)P / Complete Scion & Dion3/MuonH geometry validator
  nn data-manifest       -> PII-free order-independent Merkle split & license provenance manifest
  nn capsule [cmd]       -> NovaFabric/ReproBridge Run Capsule export / offline verify / scorecard

Control plane, verification, delivery & live dashboard:
  nn grader-check [args] -> 7-probe ephemeral-worktree Grader Vaccine (anti-reward-hack)
  nn init [args...]      -> 6 turnkey 3-minute autoresearch starters (ml|prompt|perf|page|scraper|agent)
  nn export-rl [args...] -> attested tamper-checked SFT / DPO / RLVR trajectory dataset exporter
  nn alerts [args...]    -> structured run/campaign health, grad-norm, grey-failure, drift & tamper alerts
  nn finalize [args...]  -> verified clean branch, signed attestation.json & draft PR
  nn sign [args...]      -> zero-dep OpenSSH Ed25519 keygen / sign / verify
  nn val-budget [args..] -> adaptive overfitting validation-query budget & margin report
  nn mcp [--root PATH]   -> strictly read-only 12-tool JSON-RPC 2.0 MCP stdio server
  nn ui [args...]        -> zero-dep live SSE local dashboard (MFU/OSPO/drift, visual diff, --export)
  nn sync [args...]      -> WAL SQLite warehouse & crash-isolated Trackio / hardened MLflow mirror

Controllers & setup:
  nn loop <args...>      -> nnloop (linear|map-elites|tree|pareto|ada-evolve, agy/gemini/--agent-pool)
  nn remote <args...>    -> nnremote (remote GPU & no-daemon Slurm controller)
  nn install <args...>   -> install.py (install / upgrade / sandbox / --agents agy,gemini / --mcp / uninstall)
  nn --version           -> print version and commit
"""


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


def _extract_root_flag(tokens: List[str], *, stop_at_ddash: bool = True) -> tuple:
    """Extract `--root PATH` or `--root=PATH` from a token list (stopping at `--` if requested).
    Returns `(root_value_or_None, remaining_tokens)`."""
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
        out.append(tok)
        i += 1
    return root_val, out


def _run_root_script(script_path: Path, argv_list: List[str], prog_name: Optional[str] = None) -> int:
    old_argv = sys.argv[:]
    try:
        sys.argv = [prog_name or str(script_path)] + argv_list
        runpy.run_path(str(script_path), run_name="__main__")
        return 0
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else (1 if e.code else 0)
    finally:
        sys.argv = old_argv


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
    if not args or args[0] in ("-h", "--help", "help"):
        print(HELP.rstrip())
        return 0
    if args[0] in ("-V", "--version", "version"):
        c = kit_commit()
        print(f"nnharness {VERSION}" + (f" ({c})" if c else ""))
        return 0
    cmd, rest = args[0], args[1:]

    def _with_root_front(sub_args: List[str]) -> List[str]:
        trail_root, cleaned = _extract_root_flag(sub_args, stop_at_ddash=True)
        eff = trail_root if trail_root is not None else leading_root
        return (["--root", eff] + cleaned) if eff is not None else cleaned

    def _with_subcmd_root(sub_args: List[str], root_subcmds: tuple) -> List[str]:
        trail_root, cleaned = _extract_root_flag(sub_args, stop_at_ddash=True)
        eff = trail_root if trail_root is not None else leading_root
        if cleaned and cleaned[0] in root_subcmds:
            return ([cleaned[0], "--root", eff] + cleaned[1:]) if eff is not None else cleaned
        if eff is not None and (not cleaned or not cleaned[0].startswith("-")):
            # If subcommand doesn't take --root (e.g. `verify`, `audit`), drop leading_root cleanly
            if cleaned and cleaned[0] not in root_subcmds:
                return cleaned
        return (["--root", eff] + cleaned) if eff is not None else cleaned

    if cmd == "loop":
        return nnloop_main(_with_root_front(rest))
    if cmd == "remote":
        return nnremote_main(_with_root_front(rest))
    if cmd == "alerts":
        return alerts_main(_with_root_front(rest))
    if cmd == "finalize":
        return finalize_main(_with_root_front(rest))
    if cmd == "mcp":
        return mcp_main(_with_root_front(rest))
    if cmd == "ui":
        return ui_main(_with_root_front(rest))
    if cmd == "sign":
        return signing_main(rest)
    if cmd == "val-budget":
        return val_budget_main(_with_root_front(rest))
    if cmd == "grader-check":
        return grader_check_main(_with_root_front(rest))
    if cmd == "init":
        return init_main(rest)
    if cmd == "export-rl":
        return export_rl_main(_with_root_front(rest))
    if cmd == "audit-stack":
        trail_root, cleaned = _extract_root_flag(rest, stop_at_ddash=True)
        eff = trail_root if trail_root is not None else leading_root
        if cleaned and cleaned[0] in ("waive", "audit"):
            as_args = ([cleaned[0], "--root", eff] + cleaned[1:]) if eff is not None else cleaned
        else:
            as_args = (["--root", eff] + cleaned) if eff is not None else cleaned
        return audit_stack_main(as_args)
    if cmd == "audit-ckpt":
        trail_root, cleaned = _extract_root_flag(rest, stop_at_ddash=True)
        eff = trail_root if trail_root is not None else leading_root
        if cleaned and cleaned[0] == "gc":
            cg_args = (["gc", "--root", eff] + cleaned[1:]) if eff is not None else cleaned
        elif cleaned and cleaned[0] in ("audit", "-h", "--help"):
            cg_args = cleaned
        else:
            cg_args = ["audit"] + cleaned
        return ckpt_guard_main(cg_args)
    if cmd == "gc-checkpoints":
        return ckpt_guard_main(["gc"] + _with_root_front(rest))
    if cmd == "mfu":
        return mfu_main(_with_root_front(rest))
    if cmd == "rollback":
        return rollback_main(_with_root_front(rest))
    if cmd == "closure":
        return closure_main(_with_root_front(rest))
    if cmd == "determinism-check":
        return determinism_main(rest)
    if cmd == "eval-import":
        return eval_import_main(rest)
    if cmd == "rescore":
        return rescore_main(_with_root_front(rest))
    if cmd == "scaling":
        return scaling_main(rest)
    if cmd == "data-manifest":
        return data_manifest_main(_with_root_front(rest))
    if cmd == "capsule":
        return capsule_main(_with_subcmd_root(rest, ("export", "scorecard")))
    if cmd == "sync":
        return sync_main(_with_root_front(rest))
    if cmd == "install":
        inst = _find_root_file("install.py")
        if not inst:
            sys.stderr.write("nn install: install.py not found from this vendored copy; run install.py from the kit repo.\n")
            return 2
        return _run_root_script(inst, rest, prog_name="nn install")
    if cmd == "demo":
        demo = _find_root_file("benchmarks/demo_cpu.py")
        if demo:
            return _run_root_script(demo, rest, prog_name="nn demo")
    trail_root, cleaned = _extract_root_flag(rest, stop_at_ddash=True)
    eff_root = trail_root if trail_root is not None else leading_root
    exp_args = (["--root", eff_root, cmd] + cleaned) if eff_root is not None else ([cmd] + cleaned)
    return expctl_main(exp_args)


if __name__ == "__main__":
    sys.exit(main())
