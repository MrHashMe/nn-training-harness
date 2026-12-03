#!/usr/bin/env python3
"""Hook for the read-only subagents (experiment-reviewer, run-analyst): the guard's read-only rules alone.

Registered in the agents' frontmatter, so it applies only while those agents run, and with `onFailure: block`,
so a call is refused as well when this hook cannot start. Claude Code runs a project subagent's own hooks only
in a folder whose trust dialog was accepted, and never in a `-p` session. The project-wide nn_guard.py hook
applies the same rules whenever a call names one of these agents, which covers those sessions and agents that
ignore frontmatter hooks.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import nn_guard  # noqa: E402
except Exception as e:  # noqa: BLE001
    # The guard's file beside this one is missing or cannot be read as Python (a write of it that was cut off): a
    # refusal by this hook's own exit code (since 3 December 2026; it ended with exit code 1, which only
    # `onFailure: block` turned into one). By the exit code alone where stderr takes no line, as in nn_guard.run()
    try:
        sys.stderr.write(f"nn-training guard: nn_guard.py could not be loaded ({type(e).__name__}: {str(e)[:200]}), "
                         f"so the call is refused instead of passing unchecked. Install the kit again.\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass
    os._exit(2)

if __name__ == "__main__":
    sys.exit(nn_guard.run(sys.argv[1:] + ["--readonly"]))
