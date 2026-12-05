#!/usr/bin/env python3
"""ClusterFuzzLite / Atheris fuzz target for nn-training-harness parsers.

Fuzzes four high-risk untrusted-input parser surfaces in pure Python stdlib:
  1. `nnharness.query` (`parse_query` + `eval_ast` DSL lexer/parser/evaluator)
  2. `nnharness.ckpt_guard` (`_scan_pickle_bytes`, `verify_safetensors_header`,
     `scan_checkpoint` static zero-execution archive/header scanners)
  3. `nnharness.score` (`_validate_svg_safety` & `validate_visual_artifact` SVG XSS gate)
  4. `nnharness.mcp_server` (`_exceeds_json_depth` & `serve_stdio` dual-framing JSON-RPC)

Expected parse/validation errors (`QuerySyntaxError`, `ValueError`) are handled;
unexpected exceptions, crashes, or hangs propagate to ClusterFuzzLite.

Python 3.8+ AST-compatible; pure stdlib + Atheris.
"""
from __future__ import annotations

import atexit
import io
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict

import atheris

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

with atheris.instrument_imports():
    from nnharness import ckpt_guard, mcp_server, query, score


_MAX_INPUT_BYTES = 8192

_SAMPLE_ROW: Dict[str, Any] = {
    "run_id": "run-0001",
    "name": "baseline_norm",
    "state": "completed",
    "metric_name": "val/loss",
    "metric_value": 1.42,
    "duration_s": 120.5,
    "vram_gb": 16.0,
    "independently_scored": True,
    "constraints_ok": True,
    "metrics": {"val/loss": 1.42, "train/loss": 1.15, "mfu": 0.44},
    "config": {"lr": 3e-4, "batch_size": 32, "arch": "transformer"},
    "tags": {"arch": "transformer", "stage": "sft"},
}


def _init_fixture() -> Dict[str, Path]:
    root = Path(tempfile.mkdtemp(prefix="cfl-nn-parsers-"))
    atexit.register(shutil.rmtree, str(root), True)
    (root / ".claude" / "state").mkdir(parents=True, exist_ok=True)
    rdir = root / "runs" / "r1"
    rdir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "runs_dir": "runs",
        "sealed_paths": ["data/sealed/**"],
        "sealed_tokens": ["SEALED_FUZZ_TOKEN_99"],
        "metric": {"name": "val/loss", "direction": "minimize"},
    }
    (root / ".claude" / "nn-training.json").write_text(
        json.dumps(cfg, indent=2), encoding="utf-8"
    )
    (rdir / "manifest.json").write_text(
        json.dumps({"run_id": "r1", "name": "fuzz_run"}), encoding="utf-8"
    )
    (rdir / "result.json").write_text(
        json.dumps({"run_id": "r1", "status": "ok", "val/loss": 1.42}), encoding="utf-8"
    )
    return {
        "root": root,
        "rdir": rdir,
        "svg": rdir / "fuzz.svg",
        "safetensors": root / "scratch.safetensors",
        "ckpt": root / "scratch.pt",
    }


_FIX = _init_fixture()
# Prevent fuzzed MCP `nn_run_diff` requests from spawning external `git` subprocesses.
mcp_server.safe_git = lambda *a, **kw: (1, "", "git disabled in fuzz harness")


def TestOneInput(data: bytes) -> None:
    if not data or len(data) > _MAX_INPUT_BYTES:
        return

    fdp = atheris.FuzzedDataProvider(data)
    mode = fdp.ConsumeIntInRange(0, 5)

    if mode == 0:
        expr = fdp.ConsumeUnicodeNoSurrogates(fdp.remaining_bytes())
        try:
            parsed = query.parse_query(expr)
        except (query.QuerySyntaxError, ValueError):
            return
        assert isinstance(parsed, dict)
        res = query.eval_ast(parsed.get("filter"), _SAMPLE_ROW)
        assert isinstance(res, bool)
        return

    if mode == 1:
        raw = fdp.ConsumeBytes(fdp.remaining_bytes())
        res = ckpt_guard._scan_pickle_bytes(raw, source_label="fuzz")
        assert isinstance(res, dict) and isinstance(res.get("ok"), bool)
        return

    if mode == 2:
        raw = fdp.ConsumeBytes(fdp.remaining_bytes())
        _FIX["safetensors"].write_bytes(raw)
        res = ckpt_guard.verify_safetensors_header(_FIX["safetensors"])
        assert isinstance(res, dict) and isinstance(res.get("ok"), bool)
        return

    if mode == 3:
        raw = fdp.ConsumeBytes(fdp.remaining_bytes())
        _FIX["ckpt"].write_bytes(raw)
        res = ckpt_guard.scan_checkpoint(_FIX["ckpt"])
        assert isinstance(res, dict) and isinstance(res.get("ok"), bool)
        return

    if mode == 4:
        svg_text = fdp.ConsumeUnicodeNoSurrogates(fdp.remaining_bytes())
        err_msg = score._validate_svg_safety(svg_text)
        assert err_msg is None or isinstance(err_msg, str)
        _FIX["svg"].write_bytes(svg_text.encode("utf-8", errors="replace"))
        _, meta, err = score.validate_visual_artifact(
            _FIX["rdir"], _FIX["root"], "fuzz.svg", cfg={}
        )
        assert (meta is None) != (err is None)
        return

    raw = fdp.ConsumeBytes(fdp.remaining_bytes())
    assert isinstance(mcp_server._exceeds_json_depth(raw), bool)
    out = io.BytesIO()
    rc = mcp_server.serve_stdio(_FIX["root"], stdin=io.BytesIO(raw), stdout=out)
    assert isinstance(rc, int)


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
