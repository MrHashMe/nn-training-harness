## Summary
- What changed and why?

## Related Issues
Closes #

## Verification Checklist
- [ ] Core changes (`src/nnharness/`, `.claude/`, `install.py`, `tools/`) remain **Python 3.8+ pure standard library only** (no runtime 3.10+ syntax, no third-party core imports)
- [ ] `python tests/run.py --tier quick -j 4` passes
- [ ] `python tools/guard_golden.py --verify` passes (0 unexpected diffs)
- [ ] `python tools/mutation_gate.py` catches all mutants
- [ ] `ruff check --select F,E9 .` passes with 0 errors
- [ ] Regression tests added for new behavior or bug fixes
- [ ] No personal paths, secrets, private keys, or large checkpoints committed
