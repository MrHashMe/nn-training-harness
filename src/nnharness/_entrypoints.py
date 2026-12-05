"""Thin entrypoints routing `expctl`, `nnloop`, `nnremote`, and `nn` subcommands (Python 3.8+ pure stdlib)."""
from __future__ import annotations

import importlib.util
import os
import runpy
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from .version import ensure_scripts_on_path


def _find_kit_file(rel_path: str) -> Optional[Path]:
    """Locate a repository or packaged `_kit_data` file without relying on ephemeral cache paths."""
    here = Path(__file__).resolve()
    for p in (here, *here.parents):
        cand = p / rel_path
        if cand.is_file():
            return cand
    bundled = here.parent / "_kit_data" / rel_path
    if bundled.is_file():
        return bundled
    return None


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
        prog=os.environ.get("NN_PROG") or "nn val-budget",
        description="Report cumulative adaptive validation query budget and multiplicity margin multiplier.",
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--n-val", type=int, default=None, dest="n_val",
                    help="Validation set size for adaptive-query sqrt(n_val) limit scaling")
    ap.add_argument("--brief", action="store_true",
                    help="Print a concise one-line human-readable summary instead of JSON")
    ap.add_argument("--human", action="store_true",
                    help="Print a human-readable summary with recommendation instead of JSON")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output (default)")
    args = ap.parse_args(argv)
    out = val_budget_report(Path(args.root).resolve(), n_val=args.n_val)
    if (args.brief or args.human) and not args.as_json:
        status = str(out.get("status") or "unknown").upper()
        q = int(out.get("queries", 0))
        soft = int(out.get("soft_limit", 0))
        hard = int(out.get("hard_limit", 0))
        mult = float(out.get("margin_multiplier", 1.0))
        eff_a = float(out.get("effective_alpha", 0.05))
        method = str(out.get("method") or "holm")
        extra = ""
        if "sqrt_n_val_ratio" in out:
            extra = f" sqrt_ratio={float(out['sqrt_n_val_ratio']):.3g} (n_val={out.get('n_val')})"
        print(
            f"val-budget [{status}] queries={q}/{soft} (hard={hard}) "
            f"margin={mult:.3g}x eff_alpha={eff_a:.4g} ({method}){extra}"
        )
        if args.human and not args.brief and out.get("recommendation"):
            print(f"  {out['recommendation']}")
    else:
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


def cards_main(argv: Optional[List[str]] = None) -> int:
    from .cards import main as _main

    return int(_main(argv) or 0)


def ablate_main(argv: Optional[List[str]] = None) -> int:
    from .ablate import main as _main

    return int(_main(argv) or 0)


def eval_compare_main(argv: Optional[List[str]] = None) -> int:
    from .eval_bridge import main_compare as _main

    return int(_main(argv) or 0)


def lineage_main(argv: Optional[List[str]] = None) -> int:
    script_p = _find_kit_file("tools/export_lineage.py")
    if script_p is None:
        sys.stderr.write(
            "nn lineage: tools/export_lineage.py not found from this installation; "
            "run from the nn-training-harness kit checkout or reinstall the full package.\n"
        )
        return 2
    spec = importlib.util.spec_from_file_location("nnharness._export_lineage", str(script_p))
    if spec is None or spec.loader is None:
        sys.stderr.write(f"nn lineage: unable to load {script_p}\n")
        return 2
    mod = importlib.util.module_from_spec(spec)
    old_argv = sys.argv[:]
    try:
        spec.loader.exec_module(mod)
        fn = getattr(mod, "main", None)
        if not callable(fn):
            sys.stderr.write(f"nn lineage: {script_p} does not define main()\n")
            return 2
        prog = os.environ.get("NN_PROG") or "nn lineage"
        raw_args = list(sys.argv[1:] if argv is None else argv)
        sys.argv = [prog] + raw_args
        return int(fn(raw_args) or 0)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else (1 if exc.code else 0)
    finally:
        sys.argv = old_argv


def radar_main(argv: Optional[List[str]] = None) -> int:
    try:
        from .radar.engine import main as _main
    except ImportError:
        sys.stderr.write(
            "nn radar: Ecosystem Radar (`nnharness.radar`) is not installed in this environment.\n"
            "  Radar is maintainer-only by default; run from the full kit repository or install with `--with-radar`.\n"
        )
        return 2
    return int(_main(argv) or 0)


def tui_main(argv: Optional[List[str]] = None) -> int:
    from .tui import main as _main

    return int(_main(argv) or 0)


def prompt_eval_main(argv: Optional[List[str]] = None) -> int:
    from .prompt_eval import main as _main

    return int(_main(argv) or 0)


def plugins_main(argv: Optional[List[str]] = None) -> int:
    import argparse
    import json
    from .plugins import (
        PLUGIN_GROUPS,
        audit_plugins,
        list_allowed_plugins,
        plugin_closure_manifest,
    )

    ap = argparse.ArgumentParser(
        prog=os.environ.get("NN_PROG") or "nn plugins",
        description="Inspect and audit SHA-256 allowlisted nnharness extension plugins (fail-closed).",
    )
    ap.add_argument(
        "action",
        nargs="?",
        choices=("audit", "list", "closure"),
        default="audit",
        help="Subcommand: audit (default), list, or closure",
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument(
        "--group",
        choices=PLUGIN_GROUPS,
        default=None,
        help="Optional extension group filter (for `list`)",
    )
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON output")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()

    if args.action == "list":
        rows = list_allowed_plugins(root)
        if args.group:
            rows = [r for r in rows if r.get("group") == args.group]
        payload: Dict[str, Any] = {
            "ok": True,
            "action": "list",
            "root": str(root),
            "group": args.group,
            "count": len(rows),
            "plugins": rows,
        }
        if args.as_json:
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0
        if not rows:
            print(f"No allowlisted plugins configured in {root} (fail-closed default).")
            return 0
        for row in rows:
            st = "VALID" if row.get("valid") else "INVALID"
            print(f"  [{st:7s}] {row.get('group')}:{row.get('name')}  sha256={str(row.get('sha256') or '')[:16]}")
        return 0

    if args.action == "closure":
        manifest = plugin_closure_manifest(root)
        payload = {"ok": True, "action": "closure", "root": str(root), **manifest}
        if args.as_json:
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0
        digest = str(manifest.get("manifest_sha256") or manifest.get("closure_sha256") or "")
        print(
            f"Plugin closure: {manifest.get('verified_count', manifest.get('plugin_count', 0))} verified plugin(s), "
            f"digest={digest[:16]}"
        )
        return 0

    report = audit_plugins(root)
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        status = "OK" if report.get("ok") else "BLOCKED"
        verified = int(report.get("verified_count", 0))
        allowed = int(report.get("allowed_count", 0))
        unverified = int(report.get("unverified_count", 0))
        unlisted = int(report.get("unlisted_installed_count", 0))
        print(
            f"nn plugins audit [{status}] verified={verified}/{allowed} "
            f"unverified={unverified} unlisted_installed={unlisted}"
        )
        for iss in report.get("issues") or []:
            print(f"  ISSUE: {iss}")
    return 0 if report.get("ok") else 1


def kickoff_main(argv: Optional[List[str]] = None) -> int:
    import argparse
    import json

    ap = argparse.ArgumentParser(
        prog=os.environ.get("NN_PROG") or "nn kickoff",
        description="Locate and print the durable KICKOFF_PROMPT.md for pasting into a coding agent.",
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--path-only", action="store_true", help="Print only the durable file path")
    ap.add_argument("--copy-to", default=None, help="Optional destination path to write a durable project-local copy")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON output")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    candidates = [
        ("project_skill", root / ".claude" / "skills" / "nn-training" / "KICKOFF_PROMPT.md"),
        ("project_root", root / "KICKOFF_PROMPT.md"),
    ]
    kit_file = _find_kit_file("KICKOFF_PROMPT.md")
    if kit_file is not None:
        candidates.append(("kit_bundle", kit_file))

    found_path: Optional[Path] = None
    found_source = "missing"
    for label, cand in candidates:
        if cand.is_file():
            found_path = cand.resolve()
            found_source = label
            break

    if found_path is None:
        msg = "KICKOFF_PROMPT.md not found in project root, .claude/skills/nn-training/, or kit bundle."
        if args.as_json:
            print(json.dumps({"ok": False, "error": msg, "root": str(root)}, indent=2, sort_keys=True))
        else:
            sys.stderr.write(f"nn kickoff: {msg}\n")
        return 1

    text = found_path.read_text(encoding="utf-8", errors="replace")
    copied_to: Optional[str] = None
    if args.copy_to:
        dest = Path(args.copy_to)
        if not dest.is_absolute():
            dest = root / dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
        copied_to = str(dest.resolve())

    if args.as_json:
        payload: Dict[str, Any] = {
            "ok": True,
            "path": str(found_path),
            "source": found_source,
            "chars": len(text),
            "lines": len(text.splitlines()),
            "copied_to": copied_to,
        }
        if not args.path_only:
            payload["content"] = text
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    if args.path_only:
        print(copied_to or str(found_path))
        return 0

    if sys.stderr.isatty():
        sys.stderr.write(f"# KICKOFF_PROMPT.md ({found_source}): {copied_to or found_path}\n")
    sys.stdout.write(text)
    if text and not text.endswith("\n"):
        sys.stdout.write("\n")
    return 0


def query_main(argv: Optional[List[str]] = None) -> int:
    from .query import main as _main

    return int(_main(argv) or 0)


def models_main(argv: Optional[List[str]] = None) -> int:
    from .models import main as _main

    return int(_main(argv) or 0)


def audit_figure_main(argv: Optional[List[str]] = None) -> int:
    from .figure_audit import main as _main

    return int(_main(argv) or 0)
