# Contributing to `nn-training-harness`

Thank you for helping make AI-assisted ML experimentation verifiable, honest, and reproducible.

## Core Engineering Invariants

Every change to the harness core (`src/nnharness/`, `.claude/hooks/`, `.claude/skills/nn-training/scripts/`, `install.py`, `tools/`) **must** preserve these non-negotiable invariants:

1. **Zero external dependencies in core (`Python 3.8+` pure standard library only):**
   - Always include `from __future__ import annotations` in Python modules.
   - Do **not** use runtime Python 3.10+ `X | Y` type unions, `str.removeprefix()`, `dict1 | dict2`, or `match`/`case`.
   - Third-party packages (PyTorch, Modal, Daytona, Trackio, DSPy, Harbor) belong strictly inside opt-in `recipes/*/` packs or lazy dynamic imports behind explicit CLI flags.
2. **Fail-closed security & integrity:**
   - Never weaken sealed-path redaction, frozen-file tripwires, signature verification, or guard denials.
   - Any new guard rule or security behavior must include both unit tests and a golden-master case in `tools/guard_golden.py` (update fixtures via `python tools/guard_golden.py --update` only when intentional and reviewed).
3. **Cross-platform compatibility:**
   - Core tests run across Linux (`ubuntu-24.04` / `ubuntu-latest`), Windows (`windows-latest`), and Apple macOS (`macos-latest`) on Python 3.8 through 3.x.
   - Write shell scripts with LF line endings and avoid POSIX-only assumptions in Python code.

## Local Development Setup

```bash
git clone https://github.com/MrHashMe/nn-training-harness.git
cd nn-training-harness
pip install -e . --no-build-isolation
```

## Pre-PR Verification Checklist

Run these fast gates locally before opening a pull request:

```bash
# 1. Quick test tier (parallel)
python tests/run.py --tier quick -j 4

# 2. Guard golden-master regression gate
python tools/guard_golden.py --verify

# 3. Security mutation testing gate (all planted bypasses must be caught)
python tools/mutation_gate.py

# 4. Python 3.8 syntax check & lint
ruff check --select F,E9 .
python -c "import ast, pathlib; [ast.parse(p.read_text(encoding='utf-8'), filename=str(p), feature_version=(3, 8)) for p in pathlib.Path('src').rglob('*.py')]; print('Py 3.8 AST OK')"
```

For full architecture notes, shell pitfalls, and test tiers, see [docs/dev/MAINTAINER_GUIDE.md](docs/dev/MAINTAINER_GUIDE.md).

## Pull Request Guidelines

- Keep PRs focused on a single feature, bug fix, or security hardening slice.
- Add regression tests covering every bug fix or new CLI flag.
- Update documentation (`README.md`, `CHANGELOG.md`, `docs/`) when changing user-facing commands or guarantees.
- Never commit personal paths, API keys, private signing keys, or large binary checkpoints.
