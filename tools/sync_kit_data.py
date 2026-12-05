#!/usr/bin/env python3
"""Synchronize or verify the packaged `src/nnharness/_kit_data/` bundle (Python 3.8+, stdlib only).

Keeps the wheel-bundled copies of `install.py`, `.claude/{hooks,agents,skills,nn-training.json}`,
`settings.fragment.json`, `instructions-block.md`, `KICKOFF_PROMPT.md`, `install-legacy.json`,
`mcp.json`, `benchmarks/demo_cpu.py`, and `tools/sync_trackio.py` byte-identical (modulo CRLF/LF)
to the repository root so `pip install nnharness` / `uvx nnharness` works standalone in any empty
directory outside a git clone.

Usage:
    python tools/sync_kit_data.py          # sync repo root -> src/nnharness/_kit_data/
    python tools/sync_kit_data.py --check  # exit 0 if in sync, exit 1 on any drift/extra/missing file
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
from pathlib import Path
from typing import Dict

KIT_ROOT = Path(__file__).resolve().parents[1]
DEST_ROOT = KIT_ROOT / "src" / "nnharness" / "_kit_data"

SYNC_FILES = (
    "install.py",
    "install-legacy.json",
    "settings.fragment.json",
    "instructions-block.md",
    "KICKOFF_PROMPT.md",
    "mcp.json",
    ".claude/nn-training.json",
    "benchmarks/demo_cpu.py",
    "tools/sync_trackio.py",
    "tools/export_lineage.py",
)

SYNC_TREES = (
    ".claude/hooks",
    ".claude/agents",
    ".claude/skills/nn-training",
)


def _norm_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def collect_expected(root: Path = KIT_ROOT) -> Dict[str, Path]:
    out: Dict[str, Path] = {}
    for rel in SYNC_FILES:
        p = root / rel
        if not p.is_file():
            raise FileNotFoundError(f"Expected source file missing: {rel}")
        out[rel] = p
    for tree in SYNC_TREES:
        base = root / tree
        if not base.is_dir():
            raise FileNotFoundError(f"Expected source directory missing: {tree}")
        for f in sorted(base.rglob("*")):
            if not f.is_file():
                continue
            if "__pycache__" in f.parts or f.suffix in (".pyc", ".pyo"):
                continue
            rel = f.relative_to(root).as_posix()
            out[rel] = f
    return out


def check_sync(root: Path = KIT_ROOT, dest: Path = DEST_ROOT) -> Dict[str, object]:
    expected = collect_expected(root)
    missing = []
    drifted = []
    extra = []
    for rel, src in sorted(expected.items()):
        dst = dest / rel
        if not dst.is_file():
            missing.append(rel)
        elif _norm_sha(src) != _norm_sha(dst):
            drifted.append(rel)
    if dest.is_dir():
        for f in sorted(dest.rglob("*")):
            if not f.is_file():
                continue
            if "__pycache__" in f.parts or f.suffix in (".pyc", ".pyo"):
                continue
            rel = f.relative_to(dest).as_posix()
            if rel not in expected:
                extra.append(rel)
    ok = not (missing or drifted or extra)
    return {
        "ok": ok,
        "expected_count": len(expected),
        "missing": missing,
        "drifted": drifted,
        "extra": extra,
    }


def sync_bundle(root: Path = KIT_ROOT, dest: Path = DEST_ROOT) -> Dict[str, object]:
    expected = collect_expected(root)
    copied = 0
    removed = 0
    dest.mkdir(parents=True, exist_ok=True)
    # Remove stale files first
    for f in sorted(dest.rglob("*")):
        if not f.is_file():
            continue
        if "__pycache__" in f.parts or f.suffix in (".pyc", ".pyo"):
            f.unlink()
            continue
        rel = f.relative_to(dest).as_posix()
        if rel not in expected:
            f.unlink()
            removed += 1
    # Clean empty dirs
    for d in sorted((p for p in dest.rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)):
        try:
            if not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass
    # Copy expected files with normalized LF for consistent cross-platform wheel builds
    for rel, src in sorted(expected.items()):
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        raw = src.read_bytes()
        norm = raw.replace(b"\r\n", b"\n")
        if not dst.is_file() or dst.read_bytes() != norm:
            dst.write_bytes(norm)
            copied += 1
    # Remove any stray __pycache__ dirs under dest
    for d in sorted(dest.rglob("__pycache__")):
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
    return {"ok": True, "expected_count": len(expected), "copied": copied, "removed": removed}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="sync_kit_data.py",
        description="Sync or check packaged src/nnharness/_kit_data/ wheel assets.",
    )
    ap.add_argument("--check", action="store_true", help="Verify sync without modifying files (exit 1 on drift)")
    args = ap.parse_args(argv)
    if args.check:
        res = check_sync()
        if res["ok"]:
            print(f"sync_kit_data: OK ({res['expected_count']} files in sync)")
            return 0
        print(
            f"sync_kit_data: DRIFT DETECTED (missing={len(res['missing'])}, "
            f"drifted={len(res['drifted'])}, extra={len(res['extra'])})",
            file=sys.stderr,
        )
        for label in ("missing", "drifted", "extra"):
            for item in res[label]:
                print(f"  {label}: {item}", file=sys.stderr)
        print("Run: python tools/sync_kit_data.py", file=sys.stderr)
        return 1
    res = sync_bundle()
    print(
        f"sync_kit_data: synced {res['expected_count']} files "
        f"(updated={res['copied']}, removed={res['removed']})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
