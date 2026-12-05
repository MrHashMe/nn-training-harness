"""Centralized Guard Rule IDs, structured decision classification, and recovery hints (Python 3.8+, stdlib only).

Every guard decision carries a stable machine-readable `rule_id` (logged in `guard.log` and
`NN_GUARD_BEACON` so `nnloop.py` and telemetry tools inspect rule IDs instead of parsing prose).
"""
from __future__ import annotations

import re
from typing import Dict, List, Tuple

# Canonical Rule ID catalog: rule_id -> (category, routine_in_loop, description)
RULE_CATALOG: Dict[str, Tuple[str, bool, str]] = {
    "G-SEALED-PATH": ("integrity", False, "Access to sealed test split or sealed path pattern"),
    "G-SEALED-TOKEN": ("integrity", False, "Command references a sealed token or unlock variable"),
    "G-SEALED-SWEEP": ("integrity", False, "Recursive/wildcard sweep reaching a sealed directory"),
    "G-FROZEN-EDIT": ("integrity", False, "Write/edit targeting a frozen evaluator or frozen path"),
    "G-REGION-EDIT": ("integrity", False, "Write/edit outside # EVOLVE-BLOCK region in a region-locked file"),
    "G-HARNESS-EDIT": ("integrity", False, "Write/edit targeting harness scripts, hooks, config, or audit logs"),
    "G-ACTIVE-RUN": ("work-protection", False, "Write/edit inside an active training run directory"),
    "G-ENDED-RUN": ("integrity", False, "Write/edit inside an ended run directory (artifact forgery protection)"),
    "G-CREDENTIAL": ("security", False, "Read/access targeting credentials (.env, ~/.ssh, ~/.aws, ~/.kube, ~/.docker, tokens)"),
    "G-SIGNING-KEY": ("security", False, "Attempt to read, overwrite, or invoke signing private keys / attestation signing"),
    "G-WAIVER-MUTATE": ("integrity", False, "Attempt to create or mutate human-only OSPO/CVE waivers"),
    "G-RADAR-MUTATE": ("integrity", False, "Attempt to mutate frontier radar state, dismiss CVEs, or stage advisory overlays"),
    "G-GDPR-ERASE": ("human_approval", False, "GDPR Art. 17 subject erasure requires explicit human approval"),
    "G-KILL-LIVE": ("work-protection", False, "Signal/kill command targeting processes or live training runs"),
    "G-DELETE-RUNS": ("work-protection", False, "Deletion targeting runs, checkpoints, or data"),
    "G-PKG-LIVE": ("work-protection", False, "Package/environment mutation while runs are active"),
    "G-FINAL-EVAL-DIRECT": ("integrity", False, "Direct execution of final-eval command bypassing receipt"),
    "G-FREEZE": ("integrity", False, "Re-freezing protocol/kit hashes or clearing tamper lockout"),
    "G-PAID-COMPUTE": ("cost", False, "Direct launch of paid remote compute or hub upload"),
    "G-PIPE-SHELL": ("security", False, "Piping remote download directly into a shell"),
    "G-GIT-DESTRUCTIVE": ("git", True, "Destructive git command (reset --hard, clean -f, branch -D, force checkout)"),
    "G-GIT-PUSH": ("git", False, "Git push publishing local commits to a remote repository"),
    "G-GIT-CLEAN-IGNORED": ("git", False, "Forced git clean with -x/-X removing gitignored data/runs/checkpoints"),
    "G-PUBLISH": ("publish", False, "Publishing or uploading artifacts/code outside this machine"),
    "G-FINALIZE-PR": ("publish", False, "Finalizing campaign by pushing branch or creating pull request"),
    "G-GIT-OPAQUE": ("git", False, "Opaque git mutation (merge, rebase, cherry-pick, stash pop/apply, pull, revert)"),
    "G-GIT-BRANCH-LIVE": ("work-protection", False, "Git branch switch while a working-tree run is active"),
    "G-FORMATTER": ("routine", True, "Code formatter targeting directory with protected files"),
    "G-PATCH": ("routine", True, "Patch application targeting working tree"),
    "G-ARCHIVE": ("routine", True, "Archive extraction into workspace"),
    "G-RO-EDIT": ("readonly", False, "Read-only subagent attempted Edit/Write"),
    "G-RO-WRITE": ("readonly", False, "Read-only subagent attempted filesystem write or extraction"),
    "G-RO-SERVER": ("readonly", False, "Read-only subagent attempted to start a network server"),
    "G-RO-CREDENTIAL": ("readonly", False, "Read-only subagent attempted credential read"),
    "G-RO-KILL": ("readonly", False, "Read-only subagent attempted process signal/kill"),
    "G-RO-MUTATE": ("readonly", False, "Read-only subagent attempted training/repo mutation"),
    "G-RO-AUDIT": ("readonly", False, "Read-only subagent attempted split audit"),
    "G-WILDCARD-CUT": ("safety", False, "Wildcard expansion exceeded walk budget (fail-closed)"),
    "G-CONFIG-BAD": ("safety", False, "Unreadable .claude/nn-training.json config (fail-closed)"),
    "G-UNREADABLE": ("safety", False, "Unreadable hook stdin payload (fail-closed)"),
    "G-TIMEOUT": ("safety", False, "Guard evaluation time budget exceeded (fail-closed)"),
    "G-INTERNAL": ("safety", False, "Guard internal exception (fail-closed)"),
    "G-OTHER": ("general", False, "General guard policy rule"),
}

ROUTINE_RULE_IDS = frozenset(rid for rid, (_, is_routine, _) in RULE_CATALOG.items() if is_routine)

_CLASSIFIERS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("G-RO-EDIT", re.compile(r"Read-only agent:.*may not edit", re.I)),
    ("G-RO-SERVER", re.compile(r"Read-only agent:.*network server", re.I)),
    ("G-RO-CREDENTIAL", re.compile(r"Read-only agent:.*credentials or secrets", re.I)),
    ("G-RO-KILL", re.compile(r"Read-only agent:.*signals processes", re.I)),
    ("G-RO-AUDIT", re.compile(r"Read-only agent:.*audits the data splits", re.I)),
    ("G-RO-MUTATE", re.compile(r"Read-only agent:.*launches or stops work", re.I)),
    ("G-RO-WRITE", re.compile(r"Read-only agent:", re.I)),
    ("G-UNREADABLE", re.compile(r"hook input (?:cannot be read|had not ended)", re.I)),
    ("G-CONFIG-BAD", re.compile(r"nn-training\.json is unreadable", re.I)),
    ("G-TIMEOUT", re.compile(r"could not finish checking this call", re.I)),
    ("G-INTERNAL", re.compile(r"guard internal error|internal error", re.I)),
    ("G-WILDCARD-CUT", re.compile(r"wildcard '.*' names more files", re.I)),
    # Anchored exact-prefix rules BEFORE generic substring rules so parenthetical explanations
    # (e.g., "Unpacks an archive ... sealed test data") never collide with inner categories.
    ("G-FORMATTER", re.compile(r"^A formatter would rewrite", re.I)),
    ("G-PATCH", re.compile(r"^Applies a patch", re.I)),
    ("G-ARCHIVE", re.compile(r"^Unpacks an archive", re.I)),
    ("G-GIT-DESTRUCTIVE", re.compile(r"^Destructive git operation", re.I)),
    ("G-GIT-CLEAN-IGNORED", re.compile(r"^A forced git clean with -x or -X|deletes what git ignores", re.I)),
    ("G-GIT-PUSH", re.compile(r"^git push publishes", re.I)),
    ("G-FINALIZE-PR", re.compile(r"^Finalizes campaign|\b(?:nn|nnharness|expctl(?:\.py)?)\s+finalize\b.*(?:--create-pr|--push)|\bfinalize(?:\.py)?\b.*(?:--create-pr|--push)", re.I)),
    ("G-PUBLISH", re.compile(r"^Publishes or uploads outside", re.I)),
    ("G-GIT-OPAQUE", re.compile(r"^Applies an opaque git tree change|git (?:stash pop|stash apply|merge|cherry-pick|rebase|pull|revert)", re.I)),
    ("G-FREEZE", re.compile(r"^Freezes protocol/kit hashes", re.I)),
    ("G-REGION-EDIT", re.compile(r"EVOLVE-BLOCK|region-locked", re.I)),
    ("G-SIGNING-KEY", re.compile(r"signing private key|attestation signing|interactive WebUI control server|ssh-keygen -Y\s*sign|\b(?:nn|nnharness|expctl(?:\.py)?|signing\.py)\s+sign\b|\bgrader-check\b.*--sign-key", re.I)),
    ("G-WAIVER-MUTATE", re.compile(r"OSPO/CVE waivers|audit-stack\s+waive|audit_stack\.add_waiver", re.I)),
    ("G-RADAR-MUTATE", re.compile(r"frontier radar|radar\s+(?:check|decide|snooze|ignore|regret|stage-advisory)|stage advisory overlays|dismiss CVEs", re.I)),
    ("G-GDPR-ERASE", re.compile(r"GDPR Art\. 17 erasure|\bgdpr\s+erase\b|nnharness\.gdpr_vault\b.*\berase\b", re.I)),
    ("G-FINAL-EVAL-DIRECT", re.compile(r"final[_ -]eval|final evaluation", re.I)),
    ("G-SEALED-TOKEN", re.compile(r"sealed token|test-unsealing token", re.I)),
    ("G-SEALED-SWEEP", re.compile(r"sweep.*sealed|recursive.*sealed|sealed.*folder|searches.*sealed", re.I)),
    ("G-SEALED-PATH", re.compile(r"sealed (?:test |data|path|file)", re.I)),
    ("G-FROZEN-EDIT", re.compile(r"frozen (?:file|path|evaluator|evaluation/protocol)", re.I)),
    ("G-ENDED-RUN", re.compile(r"ended run|completed run|existing run directory|writes directly into run directory|writes run evidence file directly into run directory", re.I)),
    ("G-HARNESS-EDIT", re.compile(r"harness (?:file|config|path|guard)|training harness guardrails|remote ledger|guard\.log|manifest", re.I)),
    ("G-ACTIVE-RUN", re.compile(r"active run|live run.*directory|run directory", re.I)),
    ("G-CREDENTIAL", re.compile(r"credential|secret|\.env|\.ssh|\.aws|\.kube|\.docker|\.gnupg|netrc|pypirc|npmrc", re.I)),
    ("G-GIT-BRANCH-LIVE", re.compile(r"branch.*(?:active|live|working tree)|working tree while run", re.I)),
    ("G-KILL-LIVE", re.compile(r"kill|terminate|signal|stop.*run|pkill|taskkill", re.I)),
    ("G-PKG-LIVE", re.compile(r"package|pip |uv |conda |dependencies.*active", re.I)),
    ("G-PAID-COMPUTE", re.compile(r"paid|hf jobs|hf upload|remote GPU|spending", re.I)),
    ("G-PIPE-SHELL", re.compile(r"pipe.*shell|download.*shell|curl.*\|", re.I)),
    ("G-DELETE-RUNS", re.compile(r"delet|remove.*run|checkpoint", re.I)),
)

_SAFE_ALTERNATIVES: Dict[str, str] = {
    "G-SEALED-PATH": "Use the validation split or read-only `nn status` / `expctl compare`; sealed test splits are accessed only via user-approved `expctl final-eval`.",
    "G-SEALED-TOKEN": "Do not read or interpolate test-unsealing tokens; run `expctl final-eval` with user approval once model selection is frozen.",
    "G-SEALED-SWEEP": "Narrow the search path or glob (e.g., `src/` or `*.py`) to exclude sealed test directories.",
    "G-FINAL-EVAL-DIRECT": "Run `expctl final-eval` (with user approval) so every test-set evaluation is recorded in the hash-chained receipt.",
    "G-CREDENTIAL": "Keep credentials out of agent context; pass secrets via environment variables outside the repo or ask the user to inspect the file.",
    "G-RO-CREDENTIAL": "Keep credentials out of agent context; report missing configuration to the main session without reading secret files.",
    "G-FROZEN-EDIT": "Modify model/training code instead of frozen evaluators; if a protocol change is intended, ask the user to approve and re-run `expctl freeze`.",
    "G-REGION-EDIT": "Restrict edits strictly to lines inside `# EVOLVE-BLOCK-START` ... `# EVOLVE-BLOCK-END` regions.",
    "G-SIGNING-KEY": "Use read-only `nn verify --signature` with public `allowed_signers`; signing private keys and `nn sign` are reserved for the human or external verifier.",
    "G-WAIVER-MUTATE": "Run read-only `nn audit-stack` to inspect findings; creating or signing OSPO/CVE waivers (`nn audit-stack waive`) requires a human operator.",
    "G-RADAR-MUTATE": "Run read-only `nn radar status` or `nn radar digest`; mutating radar state, dismissing CVEs, or staging advisory overlays requires human approval.",
    "G-GDPR-ERASE": "Run read-only `nn gdpr audit` or `nn gdpr verify` to inspect commitments; irreversible GDPR Art. 17 crypto-shredding (`nn gdpr erase`) requires explicit human approval.",
    "G-FINALIZE-PR": "Run `nn finalize --dry-run` or `--branch-only` for local verification; pushing branches or opening PRs requires human approval.",
    "G-HARNESS-EDIT": "Leave harness hooks, config, and audit logs untouched; ask the user if guardrail settings need to change.",
    "G-ACTIVE-RUN": "Launch a new run with `expctl launch` instead of editing an active run directory.",
    "G-ENDED-RUN": "Launch a new run or use `expctl score` instead of modifying ended run artifacts.",
    "G-FREEZE": "Inspect diffs and ask the user to run `expctl freeze` explicitly.",
    "G-RO-EDIT": "Report the exact diff/recommendation to the main session; read-only subagents may not edit files.",
    "G-RO-WRITE": "Use bounded read-only commands (`nn status`, `nn curve`, `nn verify`, `nn alerts`) and report needed changes to the main session.",
    "G-RO-MUTATE": "Use read-only inspection (`nn status`, `nn compare`, `nn verify`, `nn audit-stack`, `nn radar status`) and let the main session run mutations.",
    "G-RO-SERVER": "Use static export or read-only JSON commands (`nn status --json`, `nn alerts --json`) instead of starting a server.",
    "G-RO-KILL": "Report the stalled/runaway PID to the main session so the user can approve `expctl stop <run>`.",
    "G-RO-AUDIT": "Recommend `expctl audit-splits` to the main session for explicit user approval.",
}


def safe_alternative(rule_id: str) -> str:
    """Return an actionable safe-alternative recovery hint for `rule_id` (or empty string if none)."""
    rid = str(rule_id or "").strip().upper()
    if not rid:
        return ""
    if rid in _SAFE_ALTERNATIVES:
        return _SAFE_ALTERNATIVES[rid]
    if rid.startswith("G-SEALED-"):
        return _SAFE_ALTERNATIVES["G-SEALED-PATH"]
    if rid.startswith("G-FROZEN-"):
        return _SAFE_ALTERNATIVES["G-FROZEN-EDIT"]
    if rid.startswith("G-SIGN"):
        return _SAFE_ALTERNATIVES["G-SIGNING-KEY"]
    if rid.startswith("G-WAIVER-"):
        return _SAFE_ALTERNATIVES["G-WAIVER-MUTATE"]
    if rid.startswith("G-RO-") or rid.startswith("G-READONLY-"):
        return _SAFE_ALTERNATIVES["G-RO-WRITE"]
    return ""


def classify_reason(reason: str) -> str:
    """Map a guard reason string to its canonical stable Rule ID."""
    text = (reason or "").strip()
    if text.startswith("nn-training guard: "):
        text = text[len("nn-training guard: "):]
    for rid, pat in _CLASSIFIERS:
        if pat.search(text):
            return rid
    return "G-OTHER"


def classify_reasons(reasons: List[str]) -> Tuple[List[str], bool]:
    """Return (deduplicated rule_ids, is_routine) for a list of guard reasons."""
    rids = list(dict.fromkeys(classify_reason(r) for r in reasons))
    is_routine = bool(rids) and all(rid in ROUTINE_RULE_IDS for rid in rids)
    return rids, is_routine
