# Maintainer Guide (`docs/dev/MAINTAINER_GUIDE.md`, `v9.2.0`)

Everything a fresh session or external maintainer needs to test, verify, and safely evolve `nn-training-harness` (`v9.2.0` — "Vanguard").

## 1. Architecture Boundaries

- **Core (`src/nnharness/` + `.claude/`):** Strict **Python 3.8+ standard library only**, zero runtime dependencies (`70` pure-stdlib modules in `src/nnharness/`).
- **CI-enforced TCB AST import boundary (`src/nnharness/tcb.py`):** The **15 TCB modules** (`_common`, `_net`, `_scrub`, `version`, `guard_rules`, `fencing`, `evolve_blocks`, `figure_audit`, `integrity`, `signing`, `score`, `protection`, `plugins`, `winjob`, `tcb`) and **3 guard/tripwire hooks** (`.claude/hooks/{nn_guard,nn_posttool,nn_readonly}.py`) MUST NEVER import non-TCB `nnharness.*` modules or third-party packages and must remain within `max_tcb_loc` (`25,000` LOC). Enforced via `python tools/check_tcb_boundary.py --json`.
- **Standalone portability:** `.claude/skills/nn-training/scripts/runlog.py` MUST remain 100% self-contained with zero imports from `nnharness` so users can copy it into any project.
- **Installer vendoring:** `install.py` copies `src/nnharness/` -> `<target>/.claude/nnharness/` with `owned=True` so `--uninstall` removes it cleanly.
- **Opt-in ML packs:** All third-party frameworks (`torch`, `unsloth`, `dspy`, `autogluon`, `triton`, etc.) live strictly inside isolated `recipes/<pack>/pyproject.toml` files.

## 2. Mandatory Gates Before Merging Any Change

```bash
# 1. Quick parallel tier (~1-2 min)
python tests/run.py --tier quick -j 4

# 2. Guard Golden Master (MANDATORY before & after any nn_guard.py edit! 331/331 cases, 0 diffs)
python tools/guard_golden.py --verify

# 3. Mutation testing gate (40/40 planted security/integrity faults must be caught)
python tools/mutation_gate.py

# 4. TCB AST import boundary & PyPI release preflight gates
python tools/check_tcb_boundary.py --json
python tools/pypi_preflight.py --build --check-github --json

# 5. Handbook doc-drift & schema registry gates (MUST exit 0 with {"ok": true, "issues": []})
PYTHONPATH=src python -m nnharness.cli handbook --root . --check-drift
python tests/test_schema_registry.py
python tests/test_prompt_proof.py

# 6. Blocking static type & security lint gates (0 errors)
mypy --config-file pyproject.toml --no-incremental --platform linux src/nnharness/
ruff check --select F,E9,B,S src/nnharness/

# 7. Continuous red-team stress gate (fast tier: 15/15 checks across 14 domains)
python tools/redteam_stress_suite.py --tier fast

# 8. Python 3.8 AST compatibility across every core script
python -c "import ast, pathlib; [ast.parse(f.read_text(encoding='utf-8'), filename=str(f), feature_version=(3,8)) for r in ('src','.claude/hooks','.claude/skills/nn-training/scripts','tools') for f in pathlib.Path(r).rglob('*.py')]; print('OK')"

# 9. Full tier before release
python tests/run.py --tier full -j 2 --json-out test-results.json
```

## 3. Cross-Platform & Shell Pitfalls

1. **Windows `shlex.split`:** Never use default `shlex.split(s, posix=True)` on commands containing Windows paths (`C:\...`); it strips backslashes. Always use `expctl._split_cmd()` (`posix=(os.name != "nt")`).
2. **Windows `os.kill(pid, 0)`:** Never use `os.kill(pid, 0)` on Windows (it terminates the process). Use `OpenProcess` + `GetExitCodeProcess` (`STILL_ACTIVE == 259`).
3. **Windows Python f-strings & Py 3.8 AST:** No backslashes inside `{...}` f-string expressions (fails on Python 3.8–3.11) and always put `from __future__ import annotations` at top of every module using generic type hints.
4. **Windows process trees:** Always attach spawned supervisors/runs to `nnharness.winjob.JobObject` so orphaned grandchildren terminate on stop.
5. **Locking:** Use `expctl.locked(path, fail_closed=True)` for any spending cap or hash-chained receipt (`chained()`).
6. **Git hooks/fsmonitor:** Subprocess git calls outside an agent guard disable repo hooks (`-c core.fsmonitor= -c core.hooksPath=/dev/null`).

## 4. Guard Repair Protocol

1. Never edit `nn_guard.py` without running `python tools/guard_golden.py --verify` before and after.
2. Add both the blocked attack row AND a harmless look-alike row to `tests/test_tier0_fixes.py` (or `tests/test_review_fixes.py`).
3. Verify the new test FAILS on an unpatched copy (altered-copy discipline) and PASSES with the fix.
4. Classify the new rule in `src/nnharness/guard_rules.py` and update `CHANGELOG.md` under **Guard behaviour**.
