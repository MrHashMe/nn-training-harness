"""Thin entrypoints routing `expctl`, `nnloop`, and `nnremote` console scripts to `.claude/` scripts."""
from __future__ import annotations

import runpy
import sys
from pathlib import Path
from typing import List, Optional

from .version import ensure_scripts_on_path


def _run_script(script_name: str, argv: Optional[List[str]] = None) -> int:
    try:
        scripts = ensure_scripts_on_path(Path(__file__))
    except FileNotFoundError as e:
        sys.stderr.write(f"nnharness: {e}\n")
        return 2
    mod_name = script_name[:-3] if script_name.endswith(".py") else script_name
    mod = __import__(mod_name)
    fn = getattr(mod, "main", None)
    if callable(fn):
        return int(fn(argv if argv is not None else sys.argv[1:]) or 0)
    runpy.run_path(str(scripts / script_name), run_name="__main__")
    return 0


def expctl_main(argv: Optional[List[str]] = None) -> int:
    return _run_script("expctl.py", argv)


def nnloop_main(argv: Optional[List[str]] = None) -> int:
    return _run_script("nnloop.py", argv)


def nnremote_main(argv: Optional[List[str]] = None) -> int:
    return _run_script("nnremote.py", argv)


def alerts_main(argv: Optional[List[str]] = None) -> int:
    from .alerts import main as _main

    return int(_main(argv) or 0)


def finalize_main(argv: Optional[List[str]] = None) -> int:
    from .finalize import main as _main

    return int(_main(argv) or 0)


def mcp_main(argv: Optional[List[str]] = None) -> int:
    from .mcp_server import main as _main

    return int(_main(argv) or 0)


def ui_main(argv: Optional[List[str]] = None) -> int:
    from .webui import main as _main

    return int(_main(argv) or 0)


def signing_main(argv: Optional[List[str]] = None) -> int:
    from .signing import main as _main

    return int(_main(argv) or 0)


def val_budget_main(argv: Optional[List[str]] = None) -> int:
    import argparse
    import json
    from .decide import val_budget_report

    ap = argparse.ArgumentParser(
        prog="nn val-budget",
        description="Report cumulative adaptive validation query budget and multiplicity margin multiplier.",
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--n-val", type=int, default=None, dest="n_val",
                    help="Validation set size for adaptive-query sqrt(n_val) limit scaling")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output (default)")
    args = ap.parse_args(argv)
    out = val_budget_report(Path(args.root).resolve(), n_val=args.n_val)
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out.get("ok") else 1


def grader_check_main(argv: Optional[List[str]] = None) -> int:
    from .vaccine import main as _main

    return int(_main(argv) or 0)


def init_main(argv: Optional[List[str]] = None) -> int:
    from .templates import main as _main

    return int(_main(argv) or 0)


def export_rl_main(argv: Optional[List[str]] = None) -> int:
    from .rl_export import main as _main

    return int(_main(argv) or 0)


def audit_stack_main(argv: Optional[List[str]] = None) -> int:
    from .audit_stack import main as _main

    return int(_main(argv) or 0)


def ckpt_guard_main(argv: Optional[List[str]] = None) -> int:
    from .ckpt_guard import main as _main

    return int(_main(argv) or 0)


def mfu_main(argv: Optional[List[str]] = None) -> int:
    from .telemetry import main as _main

    return int(_main(argv) or 0)


def rollback_main(argv: Optional[List[str]] = None) -> int:
    from .telemetry import rollback_main as _main

    return int(_main(argv) or 0)


def sync_main(argv: Optional[List[str]] = None) -> int:
    from .mirrors import main as _main

    return int(_main(argv) or 0)


def closure_main(argv: Optional[List[str]] = None) -> int:
    from .determinism import main_closure as _main

    return int(_main(argv) or 0)


def determinism_main(argv: Optional[List[str]] = None) -> int:
    from .determinism import main_determinism as _main

    return int(_main(argv) or 0)


def eval_import_main(argv: Optional[List[str]] = None) -> int:
    from .eval_bridge import main_import as _main

    return int(_main(argv) or 0)


def rescore_main(argv: Optional[List[str]] = None) -> int:
    from .eval_bridge import main_rescore as _main

    return int(_main(argv) or 0)


def scaling_main(argv: Optional[List[str]] = None) -> int:
    from .scaling import main as _main

    return int(_main(argv) or 0)


def data_manifest_main(argv: Optional[List[str]] = None) -> int:
    from .compliance import main_data_manifest as _main

    return int(_main(argv) or 0)


def capsule_main(argv: Optional[List[str]] = None) -> int:
    from .compliance import main_capsule as _main

    return int(_main(argv) or 0)
