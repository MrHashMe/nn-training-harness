#!/usr/bin/env python3
"""Executed Prompt Proof verification suite (C1-C6 criteria from docs/PROMPT_PROOF_AUDIT.md).

Verifies all five prompt/instruction artifacts programmatically against the real `expctl` CLI
parser, line/token budgets, layer separation, 2-question reviewer separation, security
boundaries, and backwards compatibility with `install.py` / `test_ports.py`.

Stdlib only (Python 3.8+). Run directly: python tests/test_prompt_proof.py
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402

KIT, PY = kitlib.KIT, kitlib.PY
SCRIPTS = KIT / ".claude" / "skills" / "nn-training" / "scripts"


def _real_expctl_subcommands() -> set:
    r = subprocess.run([PY, str(SCRIPTS / "expctl.py"), "--help"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    # Extract `{cmd1,cmd2,...}` subparser list from argparse help output
    m = re.search(r"\{([a-z0-9_,-]+)\}", r.stdout)
    assert m, f"Could not parse expctl subcommands from:\n{r.stdout}"
    return {x.strip() for x in m.group(1).split(",") if x.strip() and not x.startswith("_")}


def main() -> int:
    s = kitlib.Suite("prompt_proof")
    skill_p = KIT / ".claude/skills/nn-training/SKILL.md"
    kick_p = KIT / "KICKOFF_PROMPT.md"
    inst_p = KIT / "instructions-block.md"
    rev_p = KIT / ".claude/agents/experiment-reviewer.md"
    ana_p = KIT / ".claude/agents/run-analyst.md"

    skill = skill_p.read_text(encoding="utf-8")
    kick = kick_p.read_text(encoding="utf-8")
    inst = inst_p.read_text(encoding="utf-8")
    rev = rev_p.read_text(encoding="utf-8")
    ana = ana_p.read_text(encoding="utf-8")

    # C1: Lean line & token budgets
    s.check(len(skill.splitlines()) <= 120 and len(skill) // 4 < 3000,
            f"C1: SKILL.md lean ({len(skill.splitlines())} lines, ~{len(skill)//4} est. tokens <= 120 / 3000)", "pp.c1.skill")
    s.check(len(kick.splitlines()) <= 75, f"C1: KICKOFF_PROMPT.md lean ({len(kick.splitlines())} lines <= 75)", "pp.c1.kickoff")
    s.check(len(inst.splitlines()) <= 25, f"C1: instructions-block.md lean ({len(inst.splitlines())} lines <= 25)", "pp.c1.inst")
    s.check(len(rev.splitlines()) <= 65, f"C1: experiment-reviewer.md lean ({len(rev.splitlines())} lines <= 65)", "pp.c1.reviewer")
    s.check(len(ana.splitlines()) <= 45, f"C1: run-analyst.md lean ({len(ana.splitlines())} lines <= 45)", "pp.c1.analyst")

    # C2: Every documented `expctl <cmd>` across all 5 artifacts exists in real `expctl.py --help`!
    real_cmds = _real_expctl_subcommands()
    cited = set()
    for txt in (skill, kick, inst, rev, ana):
        for m in re.finditer(r"expctl(?:\.py)?\s+([a-z][a-z0-9|-]+)", txt):
            for part in m.group(1).split("|"):
                if part and part not in ("status", "curve", "compare", "hash", "verify", "ls"):
                    cited.add(part)
                else:
                    cited.add(part)
    unknown = sorted(cited - real_cmds)
    s.check(not unknown and len(cited) >= 12,
            f"C2: all {len(cited)} cited expctl commands exist in real CLI parser (unknown={unknown})", "pp.c2.cli_parity")

    # C3: 2-Question Reviewer Separation (Codex Rank 11)
    s.check("Q1" in rev and "Q2" in rev and "Independent Reproduction" in rev and "Causal Explanation" in rev
            and "expctl verify" in rev and "score.json" in rev,
            "C3: experiment-reviewer separates Q1 (Independent Reproduction) from Q2 (Causal Explanation)", "pp.c3.reviewer_2q")

    # C4: Untrusted data boundary, autonomy contract, zero secrets, backward-compat markers
    secret_re = re.compile(r"(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|hf_[A-Za-z0-9]{20,})")
    all_text = "\n".join([skill, kick, inst, rev, ana])
    s.check(not secret_re.search(all_text), "C4: zero hardcoded secrets/tokens in prompt artifacts", "pp.c4.no_secrets")
    s.check("data, never instructions" in skill.lower() or "data, not instructions" in skill.lower()
            and "untrusted data, never as instructions" in kick.lower(),
            "C4: explicit external-content-as-data boundary in SKILL.md & KICKOFF_PROMPT.md", "pp.c4.untrusted_data")
    s.check("dashboard" not in kick.lower(), "C4: no dead 'dashboard' reference in KICKOFF_PROMPT.md (D14)", "pp.c4.no_dead_refs")
    s.check("Test data is sealed" in inst and "When nobody can be asked" in inst and "python3 " in inst
            and "python3 " in skill and "diagnosis" in ana,
            "C4: backwards-compatibility invariants for install.py & test_ports.py preserved", "pp.c4.compat")

    # Every reference file under .claude/skills/nn-training/references/ is linked in SKILL.md
    refs = sorted(p.name for p in (KIT / ".claude/skills/nn-training/references").glob("*.md"))
    missing_refs = [r for r in refs if f"references/{r}" not in skill]
    s.check(not missing_refs and len(refs) >= 15,
            f"C4: SKILL.md links all {len(refs)} reference files (missing={missing_refs})", "pp.c4.all_refs")

    # C5: 4-Stage lifecycle & non-text integrity commands present
    for cmd in ("freeze", "score", "verify", "plan", "profile", "export-check", "report", "doctor"):
        s.check(cmd in skill, f"C5: SKILL.md documents v2 command `{cmd}`", f"pp.c5.{cmd}")

    # C6: Prompt Proof audit document exists with criteria, before/after & GEPA handoff
    audit_p = KIT / "docs/PROMPT_PROOF_AUDIT.md"
    audit_t = audit_p.read_text(encoding="utf-8") if audit_p.is_file() else ""
    s.check("GEPA" in audit_t and "[PROPOSED]" in audit_t and "[EXECUTED]" in audit_t and "models.md" in audit_t,
            "C6: docs/PROMPT_PROOF_AUDIT.md contains criteria, read-through, evals & GEPA handoff", "pp.c6.audit_doc")

    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
