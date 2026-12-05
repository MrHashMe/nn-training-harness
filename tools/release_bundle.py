#!/usr/bin/env python3
"""Build a reproducible release archive + SHA256SUMS + manifest (Codex Rank 12 / NEXT.md 3.9).

Usage:
    python tools/release_bundle.py --out-dir dist
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import stat
import sys
import tarfile
import time
import zipfile
from pathlib import Path
from typing import List

FIXED_MTIME = 0
FIXED_ZIP_DATE = (2026, 1, 1, 0, 0, 0)

KIT = Path(__file__).resolve().parents[1]
SRC = KIT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from nnharness.version import VERSION, kit_commit  # noqa: E402

INCLUDE_ROOTS = (
    "README.md",
    "CHANGELOG.md",
    "LICENSE",
    "pyproject.toml",
    "install.py",
    "install-legacy.json",
    "instructions-block.md",
    "KICKOFF_PROMPT.md",
    "mcp.json",
    "settings.fragment.json",
    "src",
    ".claude/agents",
    ".claude/hooks",
    ".claude/nn-training.json",
    ".claude/skills",
    "recipes",
    "tools",
    "benchmarks/demo_cpu.py",
    "benchmarks/protection_bench.py",
    "benchmarks/compare_protocol.py",
    "benchmarks/fixtures",
    "docs",
)


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            b = f.read(65536)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def collect_files() -> List[Path]:
    out: List[Path] = []
    for rel in INCLUDE_ROOTS:
        p = KIT / rel
        if p.is_file():
            out.append(p)
        elif p.is_dir():
            for f in sorted(p.rglob("*")):
                pos = f.relative_to(KIT).as_posix()
                if (f.is_file()
                        and "__pycache__" not in f.parts
                        and f.suffix not in (".pyc", ".pyo")
                        and not pos.startswith(".claude/state/")
                        and not pos.startswith("docs/upgrade/")):
                    out.append(f)
    return sorted(set(out), key=lambda p: p.relative_to(KIT).as_posix())


def _canonical_mode(path: Path, data: bytes) -> int:
    return 0o755 if (path.suffix in (".sh", ".py") and data.startswith(b"#!")) else 0o644


def build_bundle(out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"nn-training-harness-{VERSION}"
    files = collect_files()

    # Reproducible .tar.gz (mtime=0 on gzip header + normalized TarInfo uid/gid/uname/gname/mtime/mode)
    tar_path = out_dir / f"{stem}.tar.gz"
    with open(tar_path, "wb") as raw_f:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=FIXED_MTIME, compresslevel=9) as gz_f:
            with tarfile.open(fileobj=gz_f, mode="w", format=tarfile.PAX_FORMAT) as tf:
                for f in files:
                    arc = f"{stem}/{f.relative_to(KIT).as_posix()}"
                    data = f.read_bytes()
                    ti = tarfile.TarInfo(name=arc)
                    ti.size = len(data)
                    ti.mtime = FIXED_MTIME
                    ti.uid = 0
                    ti.gid = 0
                    ti.uname = ""
                    ti.gname = ""
                    ti.mode = _canonical_mode(f, data)
                    tf.addfile(ti, io.BytesIO(data))

    # Reproducible .zip (fixed ZipInfo date_time + normalized Unix external_attr)
    zip_path = out_dir / f"{stem}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for f in files:
            arc = f"{stem}/{f.relative_to(KIT).as_posix()}"
            data = f.read_bytes()
            zi = zipfile.ZipInfo(filename=arc, date_time=FIXED_ZIP_DATE)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.create_system = 3
            zi.external_attr = (stat.S_IFREG | _canonical_mode(f, data)) << 16
            zf.writestr(zi, data)

    sums = []
    for art in (tar_path, zip_path):
        sums.append(f"{_sha256(art)}  {art.name}")
    sums_path = out_dir / "SHA256SUMS"
    sums_path.write_text("\n".join(sums) + "\n", encoding="utf-8")

    manifest = {
        "version": VERSION,
        "commit": kit_commit(KIT),
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "file_count": len(files),
        "artifacts": [
            {"name": tar_path.name, "sha256": _sha256(tar_path), "bytes": tar_path.stat().st_size},
            {"name": zip_path.name, "sha256": _sha256(zip_path), "bytes": zip_path.stat().st_size},
        ],
    }
    man_path = out_dir / "release-manifest.json"
    man_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build release tarball, zip, SHA256SUMS, and manifest.")
    ap.add_argument("--out-dir", default="dist")
    a = ap.parse_args(argv)
    man = build_bundle(Path(a.out_dir))
    print(json.dumps(man, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
