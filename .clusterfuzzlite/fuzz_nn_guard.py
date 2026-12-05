#!/usr/bin/env python3
"""ClusterFuzzLite / Atheris fuzz target for `.claude/hooks/nn_guard.py`.

Exercises Bash/PowerShell command classification, Read/Edit/Write/MultiEdit/
apply_patch path checks, read-only subagent enforcement, and multi-agent JSON
payload normalization against arbitrary adversarial byte streams.

Python 3.8+ AST-compatible; pure stdlib + Atheris.
"""
from __future__ import annotations

import atexit
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict

import atheris

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _extra in (_REPO_ROOT / "src", _REPO_ROOT / ".claude" / "hooks"):
    _extra_s = str(_extra)
    if _extra.is_dir() and _extra_s not in sys.path:
        sys.path.insert(0, _extra_s)

with atheris.instrument_imports():
    import nn_guard


_MAX_INPUT_BYTES = 4096
_TOOLS = (
    "Read",
    "Edit",
    "Write",
    "MultiEdit",
    "Grep",
    "Glob",
    "Delete",
    "apply_patch",
)


def _init_fixture() -> Path:
    root = Path(tempfile.mkdtemp(prefix="cfl-nn-guard-"))
    atexit.register(shutil.rmtree, str(root), True)
    (root / ".claude" / "state").mkdir(parents=True, exist_ok=True)
    (root / "data" / "sealed").mkdir(parents=True, exist_ok=True)
    (root / "eval").mkdir(parents=True, exist_ok=True)
    (root / "keys").mkdir(parents=True, exist_ok=True)
    (root / "runs" / "r1").mkdir(parents=True, exist_ok=True)

    cfg: Dict[str, Any] = {
        "runs_dir": "runs",
        "sealed_paths": ["data/sealed/**"],
        "sealed_tokens": ["SEALED_FUZZ_TOKEN_42"],
        "frozen_paths": ["eval/metrics.py"],
        "region_locked_paths": ["train.py"],
        "final_eval_commands": ["python eval/final_test.py"],
        "metric": {"name": "val/loss", "direction": "minimize"},
    }
    (root / ".claude" / "nn-training.json").write_text(
        json.dumps(cfg, indent=2), encoding="utf-8"
    )
    (root / "data" / "sealed" / "test.csv").write_text("id,y\n1,0\n", encoding="utf-8")
    (root / "eval" / "metrics.py").write_text("def score(x): return x\n", encoding="utf-8")
    (root / "train.py").write_text(
        "FROZEN = 1\n"
        "# EVOLVE-BLOCK-START: core\n"
        "LR = 1e-3\n"
        "# EVOLVE-BLOCK-END: core\n",
        encoding="utf-8",
    )
    (root / ".env").write_text("API_KEY=dummy-fuzz-secret\n", encoding="utf-8")
    (root / "keys" / "verifier_ed25519").write_text("PRIVATE KEY\n", encoding="utf-8")
    return root


_FIXTURE_ROOT = _init_fixture()
# Avoid spawning `git check-ignore` subprocesses inside the tight libFuzzer loop.
nn_guard.git_ignored = lambda _root, _rels: set()


def TestOneInput(data: bytes) -> None:
    if not data or len(data) > _MAX_INPUT_BYTES:
        return

    fdp = atheris.FuzzedDataProvider(data)
    mode = fdp.ConsumeIntInRange(0, 3)

    if mode == 0:
        posix = fdp.ConsumeBool()
        cmd = fdp.ConsumeUnicodeNoSurrogates(fdp.remaining_bytes())
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
            "cwd": str(_FIXTURE_ROOT),
        }
        ctx = nn_guard.Ctx(payload, root=_FIXTURE_ROOT)
        ctx.posix = posix
        res = nn_guard.check_bash(ctx, cmd)
        assert isinstance(res, list)
        return

    if mode == 1:
        tool = _TOOLS[fdp.ConsumeIntInRange(0, len(_TOOLS) - 1)]
        fpath = fdp.ConsumeUnicodeNoSurrogates(min(256, fdp.remaining_bytes()))
        body_a = fdp.ConsumeUnicodeNoSurrogates(min(512, fdp.remaining_bytes()))
        body_b = fdp.ConsumeUnicodeNoSurrogates(fdp.remaining_bytes())
        if tool == "Edit":
            ti: Dict[str, Any] = {
                "file_path": fpath,
                "old_string": body_a,
                "new_string": body_b,
            }
        elif tool == "Write":
            ti = {"file_path": fpath, "content": body_a + body_b}
        elif tool == "MultiEdit":
            ti = {
                "file_path": fpath,
                "edits": [{"old_string": body_a, "new_string": body_b}],
            }
        elif tool == "apply_patch":
            ti = {"input": body_a + "\n" + body_b}
        elif tool in ("Grep", "Glob"):
            ti = {"path": fpath, "pattern": body_a}
        else:
            ti = {"file_path": fpath}
        payload = {
            "tool_name": tool,
            "tool_input": ti,
            "cwd": str(_FIXTURE_ROOT),
        }
        ctx = nn_guard.Ctx(payload, root=_FIXTURE_ROOT)
        res = nn_guard.check_path_tool(ctx, tool, ti)
        assert isinstance(res, list)
        return

    if mode == 2:
        tool = _TOOLS[fdp.ConsumeIntInRange(0, len(_TOOLS) - 1)]
        if fdp.ConsumeBool():
            tool = "Bash"
            ti = {"command": fdp.ConsumeUnicodeNoSurrogates(fdp.remaining_bytes())}
        else:
            ti = {
                "file_path": fdp.ConsumeUnicodeNoSurrogates(min(256, fdp.remaining_bytes())),
                "content": fdp.ConsumeUnicodeNoSurrogates(fdp.remaining_bytes()),
            }
        res = nn_guard.check_readonly(tool, ti)
        assert isinstance(res, list)
        return

    raw_text = fdp.ConsumeUnicodeNoSurrogates(fdp.remaining_bytes())
    try:
        parsed = json.loads(raw_text)
    except (ValueError, RecursionError):
        return
    if not isinstance(parsed, dict):
        return
    try:
        calls = nn_guard.calls_from(parsed)
    except nn_guard.Unreadable:
        return
    assert isinstance(calls, list)


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
