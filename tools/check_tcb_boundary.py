#!/usr/bin/env python3
"""Standalone CLI enforcing the nn-training-harness TCB import boundary (`nnharness.tcb`)."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from nnharness.tcb import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
