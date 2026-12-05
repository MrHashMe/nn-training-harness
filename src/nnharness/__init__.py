"""nnharness - pure-stdlib core package for the nn-training harness (Python 3.8+).

This package is designed to work identically whether imported from `src/nnharness/` in
the kit repository, installed via `pyproject.toml`, or vendored into a target project's
`.claude/nnharness/` directory by `install.py`. Zero third-party dependencies.
"""
from __future__ import annotations

from .client import Client
from .version import MIN_PYTHON, SCHEMA_VERSION, VERIFIED_AGENTS, VERSION, check_schema, kit_commit

__all__ = [
    "Client",
    "VERSION",
    "SCHEMA_VERSION",
    "MIN_PYTHON",
    "VERIFIED_AGENTS",
    "check_schema",
    "kit_commit",
]
__version__ = VERSION
