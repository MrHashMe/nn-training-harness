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
    expctl_main,
    export_rl_main,
    finalize_main,
    grader_check_main,
    init_main,
    mcp_main,
    nnloop_main,
    nnremote_main,
    signing_main,
    ui_main,
    val_budget_main,
)
from .version import VERSION, kit_commit

HELP = f"""nn (nn-training-harness v{VERSION}) — integrity, experiment control & SOTA ML CLI.

Usage:
  nn <command> [args...]

Core experiment control (expctl):
  status | launch | watch | stop | resume | curve | compare | ls
  score [--visual-artifact] | freeze | verify [--trajectory|--signature]
  decide [--queries|--evalue|--parsimony] | val-budget | sign [keygen|sign|verify]
  grader-check | init [--template ml|prompt|perf|page|scraper|agent] | export-rl
  final-eval | audit-splits | plan | profile | export-check | wrap | report
  doctor | demo | hash | env | selftest

Control plane, verification, delivery & live dashboard:
  nn grader-check [args] -> 6-probe ephemeral-worktree Grader Vaccine (anti-reward-hack)
  nn init [args...]      -> 6 turnkey 3-minute autoresearch starters (ml|prompt|perf|page|scraper|agent)
  nn export-rl [args...] -> attested tamper-checked SFT / DPO / RLVR trajectory dataset exporter
  nn alerts [args...]    -> structured run/campaign health, val-budget, cache-TTL & tamper alerts
  nn finalize [args...]  -> verified clean branch, signed attestation.json & draft PR
  nn sign [args...]      -> zero-dep OpenSSH Ed25519 keygen / sign / verify
  nn val-budget [args..] -> adaptive overfitting validation-query budget & margin report
  nn mcp [--root PATH]   -> strictly read-only 9-tool JSON-RPC 2.0 MCP stdio server (incl. nn_search_traces)
  nn ui [args...]        -> zero-dep live SSE local dashboard (cache gauges, visual diff, --interactive, --export)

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
    return None


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help", "help"):
        print(HELP.rstrip())
        return 0
    if args[0] in ("-V", "--version", "version"):
        c = kit_commit()
        print(f"nnharness {VERSION}" + (f" ({c})" if c else ""))
        return 0
    cmd, rest = args[0], args[1:]
    if cmd == "loop":
        return nnloop_main(rest)
    if cmd == "remote":
        return nnremote_main(rest)
    if cmd == "alerts":
        return alerts_main(rest)
    if cmd == "finalize":
        return finalize_main(rest)
    if cmd == "mcp":
        return mcp_main(rest)
    if cmd == "ui":
        return ui_main(rest)
    if cmd == "sign":
        return signing_main(rest)
    if cmd == "val-budget":
        return val_budget_main(rest)
    if cmd == "grader-check":
        return grader_check_main(rest)
    if cmd == "init":
        return init_main(rest)
    if cmd == "export-rl":
        return export_rl_main(rest)
    if cmd == "install":
        inst = _find_root_file("install.py")
        if not inst:
            sys.stderr.write("nn install: install.py not found from this vendored copy; run install.py from the kit repo.\n")
            return 2
        old_argv = sys.argv[:]
        try:
            sys.argv = [str(inst)] + rest
            runpy.run_path(str(inst), run_name="__main__")
            return 0
        except SystemExit as e:
            return int(e.code) if isinstance(e.code, int) else (1 if e.code else 0)
        finally:
            sys.argv = old_argv
    if cmd == "demo":
        demo = _find_root_file("benchmarks/demo_cpu.py")
        if demo:
            old_argv = sys.argv[:]
            try:
                sys.argv = [str(demo)] + rest
                runpy.run_path(str(demo), run_name="__main__")
                return 0
            except SystemExit as e:
                return int(e.code) if isinstance(e.code, int) else (1 if e.code else 0)
            finally:
                sys.argv = old_argv
    return expctl_main([cmd] + rest)


if __name__ == "__main__":
    sys.exit(main())
