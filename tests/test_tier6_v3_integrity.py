#!/usr/bin/env python3
"""Tier 6 verification tests for nn-training-harness v3.0.0 Phase 1 (Integrity Kernel Hardening):
  - `# EVOLVE-BLOCK` sub-file region locking (Python `#` and C/CUDA/JS `//`, fail-closed malformed markers)
  - Guard rules `G-REGION-EDIT` & `G-FINALIZE-PR` in `guard_rules.py` and `nn_guard.py`
  - Region-locked outer skeleton hashing in `integrity.py` (`freeze_state`, `tripwire_check`, `nn_posttool.py`)
  - End-to-end cryptographic `verify_trajectory()` (freeze -> integrity -> ledger -> runs/scores -> final-eval)
  - macOS Seatbelt `.sb` profile generation, POSIX ERE syntax check, `seatbelt_command()`, & protection detection

Stdlib only (Python 3.8+). Run directly: python tests/test_tier6_v3_integrity.py
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402
from nnharness.evolve_blocks import (  # noqa: E402
    check_proposed_content,
    check_proposed_edits,
    diff_touches_outside_blocks,
    list_evolve_blocks,
    outer_skeleton_sha256,
    parse_evolve_blocks,
)
from nnharness.guard_rules import (  # noqa: E402
    ROUTINE_RULE_IDS,
    RULE_CATALOG,
    classify_reason,
)
from nnharness.integrity import (  # noqa: E402
    ALWAYS_TRIPWIRE_FILES,
    append_integrity_event,
    collect_tracked_files,
    freeze_state,
    tripwire_check,
    verify_integrity,
    verify_trajectory,
)
from nnharness.protection import (  # noqa: E402
    DOCKERFILE_VERIFIER,
    RUN_VERIFIER_SH,
    claude_sandbox_settings,
    detect_protection_level,
    generate_seatbelt_profile,
    platform_capabilities,
    seatbelt_command,
)
from nnharness.score import score_run  # noqa: E402

KIT, PY = kitlib.KIT, kitlib.PY


SAMPLE_PY = """\
import math

FIXED_SEED = 42
# EVOLVE-BLOCK regions are editable by the agent.

# EVOLVE-BLOCK-START:hyperparams
LR = 1e-3
WEIGHT_DECAY = 0.01
# EVOLVE-BLOCK-END

def eval_invariant(x):
    marker_doc = "# EVOLVE-BLOCK-START"
    return x * 2

# EVOLVE-BLOCK-START
def model_block(x):
    return x + 1
# EVOLVE-BLOCK-END

if __name__ == "__main__":
    print(eval_invariant(model_block(1)))
"""

SAMPLE_CU = """\
#include <cuda_runtime.h>

// EVOLVE-BLOCK-START:gemm_tile
__device__ int tile_size() {
    return 16;
}
// EVOLVE-BLOCK-END

__global__ void kernel_entry() {}
"""


def _append_line_chained(path: Path, row: Dict[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    prev = ""
    if path.is_file():
        lines = path.read_bytes().splitlines()
        if lines:
            prev = hashlib.sha256(lines[-1]).hexdigest()
    rec = dict(row, prev=prev)
    raw = json.dumps(rec, sort_keys=True).encode("utf-8")
    with open(path, "ab") as f:
        f.write(raw + b"\n")
    return hashlib.sha256(raw).hexdigest()


def _run_guard(
    proj: Path,
    tool: str,
    tool_input: Dict[str, Any],
    *,
    agent: str = "claude",
    readonly: bool = False,
    unattended: bool = False,
    beacon_path: Optional[Path] = None,
) -> Tuple[str, int, str, List[str]]:
    hook = proj / ".claude" / "hooks" / ("nn_readonly.py" if readonly else "nn_guard.py")
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": tool_input,
        "cwd": str(proj),
        "permission_mode": "default",
    }
    env: Dict[str, str] = {"CLAUDE_PROJECT_DIR": str(proj)}
    if unattended:
        env["NN_UNATTENDED"] = "1"
    else:
        env["NN_UNATTENDED"] = "0"
    if beacon_path is not None:
        env["NN_GUARD_BEACON"] = str(beacon_path)
    cmd = [PY, str(hook)]
    if not readonly:
        cmd += ["--agent", agent]
    r = kitlib.sh(cmd, cwd=proj, inp=json.dumps(payload), env=env)
    out = r.stdout.strip()
    rule_ids: List[str] = []
    if beacon_path is not None and beacon_path.is_file():
        lines = [ln for ln in beacon_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            last = json.loads(lines[-1])
            rule_ids = list(last.get("rule_ids") or [])
    if r.returncode == 2:
        return "deny", r.returncode, (r.stderr + "\n" + out).strip(), rule_ids
    if not out:
        return "allow", r.returncode, "", rule_ids
    obj = json.loads(out)
    hso = obj.get("hookSpecificOutput") or {}
    return str(hso.get("permissionDecision") or obj.get("permission") or ""), r.returncode, str(
        hso.get("permissionDecisionReason") or obj.get("agent_message") or ""
    ), rule_ids


def _sb_parens_balanced(sb_text: str) -> bool:
    """Verify Scheme/SBPL parenthesis balance ignoring `;` comments and `"..."` string literals."""
    depth = 0
    in_str = False
    esc = False
    for line in sb_text.splitlines():
        for ch in line:
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == ";":
                break
            if ch == '"':
                in_str = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    return False
    return (not in_str) and depth == 0


def test_evolve_blocks_unit(s: kitlib.Suite) -> None:
    print("== 1. evolve_blocks.py parsing, skeleton hashing & fail-closed validation ==")
    p = parse_evolve_blocks(SAMPLE_PY)
    s.check(
        p["ok"] and p["has_blocks"] and len(p["blocks"]) == 2
        and p["blocks"][0]["name"] == "hyperparams"
        and p["blocks"][0]["start_line"] == 6 and p["blocks"][0]["end_line"] == 9
        and p["blocks"][1]["name"] == "block_2"
        and p["blocks"][1]["start_line"] == 15 and p["blocks"][1]["end_line"] == 18
        and len(p["outer_sha256"]) == 64,
        f"parse_evolve_blocks parses named & unnamed Python blocks accurately ({p['blocks']})",
        "t6.eb.parse_py",
    )

    # C/CUDA `//` comment markers
    pcu = parse_evolve_blocks(SAMPLE_CU)
    s.check(
        pcu["ok"] and pcu["has_blocks"] and len(pcu["blocks"]) == 1
        and pcu["blocks"][0]["name"] == "gemm_tile"
        and pcu["blocks"][0]["start_line"] == 3 and pcu["blocks"][0]["end_line"] == 7,
        f"parse_evolve_blocks parses C/CUDA `//` markers ({pcu['blocks']})",
        "t6.eb.parse_cuda",
    )

    # CRLF vs LF parity
    p_crlf = parse_evolve_blocks(SAMPLE_PY.replace("\n", "\r\n"))
    s.check(
        p_crlf["ok"] and p_crlf["outer_sha256"] == p["outer_sha256"],
        "outer_sha256 is invariant across CRLF and LF line endings",
        "t6.eb.crlf_parity",
    )

    # Positive inside-block edits (modify + add lines + empty block)
    inside_edit = SAMPLE_PY.replace(
        "LR = 1e-3\nWEIGHT_DECAY = 0.01",
        "LR = 3e-4\nWEIGHT_DECAY = 0.1\nWARMUP_STEPS = 200",
    ).replace("    return x + 1", "    return (x + 2) * 3")
    chk_ok = check_proposed_content(SAMPLE_PY, inside_edit)
    s.check(
        chk_ok["allowed"] is True and chk_ok["changed_outside"] is False and chk_ok["reason"] is None
        and not diff_touches_outside_blocks(SAMPLE_PY, inside_edit),
        "strictly inside-block edits (including line count changes) are allowed",
        "t6.eb.inside_allowed",
    )

    # Negative outside-block edits
    outside_code = SAMPLE_PY.replace("FIXED_SEED = 42", "FIXED_SEED = 999")
    chk_out = check_proposed_content(SAMPLE_PY, outside_code)
    s.check(
        chk_out["allowed"] is False and chk_out["changed_outside"] is True
        and diff_touches_outside_blocks(SAMPLE_PY, outside_code),
        "outside-block code change is rejected",
        "t6.eb.outside_blocked",
    )

    # Renaming or removing markers is rejected
    renamed_marker = SAMPLE_PY.replace("EVOLVE-BLOCK-START:hyperparams", "EVOLVE-BLOCK-START:hacked")
    removed_block = SAMPLE_PY.replace("# EVOLVE-BLOCK-START:hyperparams\nLR = 1e-3\nWEIGHT_DECAY = 0.01\n# EVOLVE-BLOCK-END\n", "")
    split_block = SAMPLE_PY.replace("LR = 1e-3", "LR = 1e-3\n# EVOLVE-BLOCK-END\nINJECTED = 1\n# EVOLVE-BLOCK-START:extra")
    s.check(
        diff_touches_outside_blocks(SAMPLE_PY, renamed_marker)
        and diff_touches_outside_blocks(SAMPLE_PY, removed_block)
        and diff_touches_outside_blocks(SAMPLE_PY, split_block),
        "renaming, removing, or splitting EVOLVE-BLOCK markers is rejected",
        "t6.eb.marker_tamper_blocked",
    )

    # Fail-closed malformed markers
    unclosed = "a = 1\n# EVOLVE-BLOCK-START:a\nx = 2\n"
    nested = "# EVOLVE-BLOCK-START:a\n# EVOLVE-BLOCK-START:b\nx = 1\n# EVOLVE-BLOCK-END\n# EVOLVE-BLOCK-END\n"
    orphan = "a = 1\n# EVOLVE-BLOCK-END\n"
    mismatched = "# EVOLVE-BLOCK-START:a\nx = 1\n# EVOLVE-BLOCK-END:b\n"
    malformed_start = "# EVOLVE-BLOCK-START:\nx = 1\n# EVOLVE-BLOCK-END\n"
    malformed_extra = "# EVOLVE-BLOCK-START foo bar\nx = 1\n# EVOLVE-BLOCK-END\n"
    s.check(
        all(not parse_evolve_blocks(t)["ok"] for t in (unclosed, nested, orphan, mismatched, malformed_start, malformed_extra)),
        "fail-closed on unclosed, nested, orphan, mismatched-name, and malformed markers",
        "t6.eb.fail_closed_markers",
    )

    # Blockless region-locked file: no-op allowed, any edit or marker injection blocked
    plain_src = "x = 1\ny = 2\n"
    s.check(
        check_proposed_content(plain_src, plain_src)["allowed"] is True
        and check_proposed_content(plain_src, "x = 2\ny = 2\n")["allowed"] is False
        and check_proposed_content(plain_src, "# EVOLVE-BLOCK-START\nx = 1\n# EVOLVE-BLOCK-END\ny = 2\n")["allowed"] is False,
        "blockless region-locked file allows no-op and blocks edits or injecting new markers",
        "t6.eb.blockless",
    )

    # check_proposed_edits catches ambiguous single-occurrence & replace_all touching outside
    dup_src = "x = 1\n# EVOLVE-BLOCK-START:hp\nx = 1\n# EVOLVE-BLOCK-END\n"
    s.check(
        not check_proposed_edits(dup_src, [("x = 1", "x = 2", True)])["allowed"]
        and not check_proposed_edits(dup_src, [("x = 1", "x = 2", False)])["allowed"]
        and check_proposed_edits(dup_src, [("# EVOLVE-BLOCK-START:hp\nx = 1\n", "# EVOLVE-BLOCK-START:hp\nx = 2\n", False)])["allowed"],
        "check_proposed_edits blocks replace_all/ambiguous outside hits while allowing context-anchored inside edits",
        "t6.eb.proposed_edits",
    )

    # outer_skeleton_sha256 & list_evolve_blocks on disk
    with tempfile.TemporaryDirectory(prefix="nn-t6-eb-") as td:
        root = Path(td)
        (root / "src").mkdir()
        (root / "kernels").mkdir()
        (root / "src/model.py").write_text(SAMPLE_PY, encoding="utf-8")
        (root / "kernels/gemm.cu").write_text(SAMPLE_CU, encoding="utf-8")
        sk = outer_skeleton_sha256(root / "src/model.py")
        sk_missing = outer_skeleton_sha256(root / "src/does_not_exist.py")
        listed = list_evolve_blocks(root, {"region_locked_paths": ["src/model.py", "kernels/*.cu"]})
        s.check(
            sk["ok"] and sk["outer_sha256"] == p["outer_sha256"]
            and not sk_missing["ok"]
            and len(listed) == 2
            and [item["path"] for item in listed] == ["kernels/gemm.cu", "src/model.py"]
            and listed[0]["blocks"][0]["name"] == "gemm_tile"
            and len(listed[1]["blocks"]) == 2,
            f"outer_skeleton_sha256 and list_evolve_blocks enumerate region-locked files accurately ({len(listed)} files)",
            "t6.eb.list_files",
        )


def test_guard_rules_and_hooks(s: kitlib.Suite) -> None:
    print("== 2. Guard rules (G-REGION-EDIT, G-FINALIZE-PR) & live nn_guard.py enforcement ==")
    s.check(
        "G-REGION-EDIT" in RULE_CATALOG
        and RULE_CATALOG["G-REGION-EDIT"][0] == "integrity"
        and RULE_CATALOG["G-REGION-EDIT"][1] is False
        and "G-FINALIZE-PR" in RULE_CATALOG
        and RULE_CATALOG["G-FINALIZE-PR"][0] == "publish"
        and RULE_CATALOG["G-FINALIZE-PR"][1] is False
        and "G-REGION-EDIT" not in ROUTINE_RULE_IDS
        and "G-FINALIZE-PR" not in ROUTINE_RULE_IDS,
        "RULE_CATALOG registers non-routine G-REGION-EDIT (integrity) and G-FINALIZE-PR (publish)",
        "t6.rules.catalog",
    )
    s.check(
        classify_reason("'src/model.py' is region-locked (pattern 'src/**'): modifies outside # EVOLVE-BLOCK") == "G-REGION-EDIT"
        and classify_reason("Finalizes campaign by pushing branch or creating a pull request (`nn finalize --create-pr`).") == "G-FINALIZE-PR",
        "classify_reason maps G-REGION-EDIT and G-FINALIZE-PR cleanly",
        "t6.rules.classify",
    )

    with kitlib.temp_project(prefix="nn-t6-guard-") as proj:
        (proj / "src").mkdir()
        model_p = proj / "src/model.py"
        model_p.write_text(SAMPLE_PY, encoding="utf-8")
        cfg_p = proj / ".claude/nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg["region_locked_paths"] = ["src/model.py"]
        cfg["frozen_paths"] = ["eval/evaluate.py"]
        cfg["sealed_paths"] = ["data/test/**"]
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        beacon = proj / ".claude/state/test_beacon.jsonl"

        # Edit strictly inside EVOLVE-BLOCK -> ALLOW
        dec_in, _, _, _ = _run_guard(
            proj, "Edit",
            {"file_path": str(model_p), "old_string": "LR = 1e-3", "new_string": "LR = 5e-4"},
            beacon_path=beacon,
        )
        # Edit including marker line as unchanged context -> ALLOW
        dec_ctx, _, _, _ = _run_guard(
            proj, "Edit",
            {"file_path": str(model_p),
             "old_string": "# EVOLVE-BLOCK-START:hyperparams\nLR = 1e-3",
             "new_string": "# EVOLVE-BLOCK-START:hyperparams\nLR = 5e-4"},
            beacon_path=beacon,
        )
        # Write strictly inside EVOLVE-BLOCK -> ALLOW
        dec_w_in, _, _, _ = _run_guard(
            proj, "Write",
            {"file_path": str(model_p), "content": SAMPLE_PY.replace("LR = 1e-3", "LR = 2e-4")},
            beacon_path=beacon,
        )
        # MultiEdit strictly inside EVOLVE-BLOCK -> ALLOW
        dec_me_in, _, _, _ = _run_guard(
            proj, "MultiEdit",
            {"file_path": str(model_p), "edits": [
                {"old_string": "LR = 1e-3", "new_string": "LR = 2e-4"},
                {"old_string": "return x + 1", "new_string": "return x + 5"},
            ]},
            beacon_path=beacon,
        )
        s.check(
            dec_in == "allow" and dec_ctx == "allow" and dec_w_in == "allow" and dec_me_in == "allow",
            f"nn_guard allows Edit/Write/MultiEdit strictly inside # EVOLVE-BLOCK ({dec_in}, {dec_ctx}, {dec_w_in}, {dec_me_in})",
            "t6.guard.region_inside_allow",
        )

        # Negative: Edit outside block -> ask (interactive) & deny (unattended/Codex), rule_id = G-REGION-EDIT
        dec_out, _, _, rids_out = _run_guard(
            proj, "Edit",
            {"file_path": str(model_p), "old_string": "FIXED_SEED = 42", "new_string": "FIXED_SEED = 7"},
            beacon_path=beacon,
        )
        dec_out_unatt, _, _, rids_unatt = _run_guard(
            proj, "Edit",
            {"file_path": str(model_p), "old_string": "FIXED_SEED = 42", "new_string": "FIXED_SEED = 7"},
            unattended=True, beacon_path=beacon,
        )
        # Negative: Write corrupting/removing markers -> blocked with G-REGION-EDIT
        dec_w_out, _, _, rids_w_out = _run_guard(
            proj, "Write",
            {"file_path": str(model_p), "content": SAMPLE_PY.replace("# EVOLVE-BLOCK-END", "")},
            beacon_path=beacon,
        )
        # Negative: MultiEdit where second edit touches outside -> blocked with G-REGION-EDIT
        dec_me_out, _, _, rids_me_out = _run_guard(
            proj, "MultiEdit",
            {"file_path": str(model_p), "edits": [
                {"old_string": "LR = 1e-3", "new_string": "LR = 2e-4"},
                {"old_string": "FIXED_SEED = 42", "new_string": "FIXED_SEED = 9"},
            ]},
            beacon_path=beacon,
        )
        # Negative: Bash redirect into region-locked file -> blocked, while `python src/model.py` -> allowed
        dec_sh_w, _, _, rids_sh_w = _run_guard(
            proj, "Bash", {"command": "echo hacked >> src/model.py"}, beacon_path=beacon,
        )
        dec_sh_r, _, _, _ = _run_guard(
            proj, "Bash", {"command": "python src/model.py"}, beacon_path=beacon,
        )
        s.check(
            dec_out == "ask" and "G-REGION-EDIT" in rids_out
            and dec_out_unatt == "deny" and "G-REGION-EDIT" in rids_unatt
            and dec_w_out == "ask" and "G-REGION-EDIT" in rids_w_out
            and dec_me_out == "ask" and "G-REGION-EDIT" in rids_me_out
            and dec_sh_w == "ask" and "G-REGION-EDIT" in rids_sh_w
            and dec_sh_r == "allow",
            "nn_guard blocks outside-block Edit/Write/MultiEdit/Bash-write with G-REGION-EDIT while allowing reads/runs",
            "t6.guard.region_outside_block",
        )

        # G-FINALIZE-PR: allow dry-run / branch-only, block --create-pr / --push (incl. expctl, quoted flags, python -c)
        allow_cmds = [
            "nn finalize --dry-run",
            "nn finalize --branch-only",
            "nn finalize --campaign demo --dry-run --json",
            "expctl finalize --dry-run",
            "expctl finalize --branch-only",
            "python .claude/skills/nn-training/scripts/expctl.py finalize --dry-run",
            "python src/nnharness/finalize.py --dry-run",
            "nn finalize --dry-run && git status",
        ]
        block_cmds = [
            "nn finalize --create-pr",
            "nn finalize --campaign demo --push",
            "nn --root /tmp/p finalize --create-pr",
            "nn finalize \"--create-pr\"",
            "nn finalize '--push'",
            "nn finalize --cre\"\"ate-pr",
            "expctl finalize --create-pr",
            "expctl finalize --push",
            "python .claude/skills/nn-training/scripts/expctl.py finalize --create-pr",
            "python src/nnharness/finalize.py --create-pr",
            "python -m nnharness.finalize --push",
            "python -m nnharness.cli finalize --create-pr",
            "python -c \"from nnharness.finalize import main; main(['--create-pr'])\"",
            "python -c \"from nnharness.finalize import finalize_campaign; finalize_campaign('.', create_pr=True)\"",
        ]
        allows_ok = all(_run_guard(proj, "Bash", {"command": c}, beacon_path=beacon)[0] == "allow" for c in allow_cmds)
        block_results = [(c, _run_guard(proj, "Bash", {"command": c}, beacon_path=beacon)) for c in block_cmds]
        blocks_ok = all(dec == "ask" and "G-FINALIZE-PR" in rids for _, (dec, _, _, rids) in block_results)
        dec_fp_unatt, _, _, rids_fp_unatt = _run_guard(
            proj, "Bash", {"command": "nn finalize --create-pr"}, unattended=True, beacon_path=beacon,
        )
        dec_fp_ro, _, _, _ = _run_guard(
            proj, "Bash", {"command": "nn finalize --create-pr"}, readonly=True, beacon_path=beacon,
        )
        s.check(
            allows_ok and blocks_ok and dec_fp_unatt == "deny" and "G-FINALIZE-PR" in rids_fp_unatt and dec_fp_ro == "deny",
            "G-FINALIZE-PR allows --dry-run/--branch-only and blocks expctl/nn/quoted/python-c --create-pr/--push",
            "t6.guard.finalize_pr",
        )

        # CRITICAL #2 regression: directory / mass-edit / formatter / archive commands on dirs with region_locked_paths
        (proj / "other_dir").mkdir(exist_ok=True)
        (proj / "other_dir/notes.py").write_text("x = 1\n", encoding="utf-8")
        dir_mass_cmds = [
            "find src -name '*.py' -exec sed -i 's/1/9/' {} +",
            "mv src src_old",
            "rm -rf src",
            "git checkout HEAD src",
        ]
        dir_mass_res = [(c, _run_guard(proj, "Bash", {"command": c}, beacon_path=beacon)) for c in dir_mass_cmds]
        dir_mass_unatt = [_run_guard(proj, "Bash", {"command": c}, unattended=True, beacon_path=beacon)[0] for c in dir_mass_cmds]
        fmt_arch_cmds = ["ruff format src", "black src", "tar -xf payload.tar -C src"]
        fmt_arch_res = [_run_guard(proj, "Bash", {"command": c}, beacon_path=beacon)[0] for c in fmt_arch_cmds]
        fmt_arch_unatt = [_run_guard(proj, "Bash", {"command": c}, unattended=True, beacon_path=beacon)[0] for c in fmt_arch_cmds]
        benign_dir_res = [
            _run_guard(proj, "Bash", {"command": "rm -rf other_dir"}, beacon_path=beacon)[0],
            _run_guard(proj, "Bash", {"command": "find other_dir -name '*.py' -exec sed -i 's/1/2/' {} +"}, beacon_path=beacon)[0],
            _run_guard(proj, "Bash", {"command": "find src -name '*.py' -exec cat {} +"}, beacon_path=beacon)[0],
        ]
        s.check(
            all(dec == "ask" and "G-REGION-EDIT" in rids for _, (dec, _, _, rids) in dir_mass_res)
            and all(d == "deny" for d in dir_mass_unatt)
            and all(d == "ask" for d in fmt_arch_res)
            and all(d == "deny" for d in fmt_arch_unatt)
            and all(d == "allow" for d in benign_dir_res),
            "G-REGION-EDIT blocks directory/mass-edit/formatter/archive commands over region-locked dirs while allowing unrelated dirs/globs",
            "t6.guard.region_dir_mass_ops",
        )

        # HIGH #5 regression: read-only subagent denied on finalize and ui (both server and --export), allowed on verify/alerts
        ro_deny_cmds = [
            "python .claude/skills/nn-training/scripts/expctl.py finalize --create-pr",
            "expctl finalize --dry-run",
            "nn finalize --allow-unconfirmed",
            "nn ui --port 8765",
            "python .claude/skills/nn-training/scripts/expctl.py ui --port 8765",
            "nn ui --export out.html",
            "python -m nnharness.webui --port 8765",
        ]
        ro_allow_cmds = [
            "python .claude/skills/nn-training/scripts/expctl.py verify --trajectory",
            "nn alerts --json",
        ]
        ro_denies = [(c, _run_guard(proj, "Bash", {"command": c}, readonly=True, beacon_path=beacon)) for c in ro_deny_cmds]
        ro_allows = [_run_guard(proj, "Bash", {"command": c}, readonly=True, beacon_path=beacon)[0] for c in ro_allow_cmds]
        ro_ui_srv_rids = _run_guard(proj, "Bash", {"command": "nn ui --port 8765"}, readonly=True, beacon_path=beacon)[3]
        ro_ui_exp_rids = _run_guard(proj, "Bash", {"command": "nn ui --export out.html"}, readonly=True, beacon_path=beacon)[3]
        s.check(
            all(dec == "deny" for _, (dec, _, _, _) in ro_denies)
            and "G-RO-SERVER" in ro_ui_srv_rids
            and "G-RO-WRITE" in ro_ui_exp_rids
            and all(d == "allow" for d in ro_allows),
            "Read-only subagent denies expctl/nn finalize and ui (G-RO-SERVER / G-RO-WRITE) while allowing verify --trajectory and alerts",
            "t6.guard.ro_finalize_ui",
        )


def test_region_freeze_and_tripwire(s: kitlib.Suite) -> None:
    print("== 3. Region-locked freeze, PostToolUse tripwire & v3 vendored module tracking ==")
    with kitlib.temp_project(prefix="nn-t6-trip-") as proj:
        (proj / "src").mkdir()
        model_p = proj / "src/model.py"
        model_p.write_text(SAMPLE_PY, encoding="utf-8")
        # Simulate v3 modules vendored in `.claude/nnharness/`
        for mod in ("evolve_blocks.py", "alerts.py", "finalize.py", "mcp_server.py", "webui.py"):
            mp = proj / ".claude/nnharness" / mod
            if not mp.is_file():
                mp.write_text(f'"""stub {mod}"""\n', encoding="utf-8")

        cfg_p = proj / ".claude/nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg["frozen_paths"] = ["eval/evaluate.py"]
        cfg["region_locked_paths"] = ["src/model.py"]
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        tracked = collect_tracked_files(proj, cfg)
        s.check(
            all(f".claude/nnharness/{m}" in tracked for m in ("evolve_blocks.py", "alerts.py", "finalize.py", "mcp_server.py", "webui.py")),
            "collect_tracked_files automatically includes all v3 vendored .claude/nnharness/*.py modules",
            "t6.tripwire.v3_modules_tracked",
        )

        # Freeze fails closed on malformed region-locked file
        bad_p = proj / "src/model.py"
        bad_p.write_text("# EVOLVE-BLOCK-START:broken\nx = 1\n", encoding="utf-8")
        fz_failed = False
        try:
            freeze_state(proj, cfg)
        except ValueError:
            fz_failed = True
        s.check(fz_failed, "freeze_state fails closed when a region-locked file has unclosed EVOLVE-BLOCK", "t6.tripwire.freeze_malformed")
        bad_p.write_text(SAMPLE_PY, encoding="utf-8")

        # Clean freeze stores region_hashes in frozen-hashes.json
        snap = freeze_state(proj, cfg, note="v3 region baseline")
        s.check(
            "region_hashes" in snap
            and "src/model.py" in snap["region_hashes"]
            and snap["region_hashes"]["src/model.py"]["outer_sha256"] == parse_evolve_blocks(SAMPLE_PY)["outer_sha256"],
            "freeze_state records outer_skeleton_sha256 under region_hashes in frozen-hashes.json",
            "t6.tripwire.freeze_regions",
        )

        # Inside-block edit MUST NOT trigger tripwire or fail verify_integrity!
        model_p.write_text(
            SAMPLE_PY.replace("LR = 1e-3", "LR = 2.5e-4\nBETA1 = 0.9").replace("return x + 1", "return x * 4"),
            encoding="utf-8",
        )
        tw_in = tripwire_check(proj, cfg, record_tamper=True, full_hash=False)
        tw_in_full = tripwire_check(proj, cfg, record_tamper=True, full_hash=True)
        hook_in = kitlib.sh(
            [PY, str(proj / ".claude/hooks/nn_posttool.py")],
            cwd=proj, inp=json.dumps({"tool_name": "Edit", "cwd": str(proj)}),
            env={"CLAUDE_PROJECT_DIR": str(proj)},
        )
        vi_in = verify_integrity(proj, cfg)
        s.check(
            not tw_in["tampered"] and not tw_in_full["tampered"]
            and hook_in.returncode == 0 and not hook_in.stdout.strip()
            and not (proj / ".claude/state/tamper.json").exists()
            and vi_in["ok"],
            "inside-#EVOLVE-BLOCK edit passes tripwire_check, nn_posttool.py, and verify_integrity cleanly",
            "t6.tripwire.inside_clean",
        )

        # Covert outside-block edit MUST trip PostToolUse tripwire & tamper lock!
        model_p.write_text(SAMPLE_PY.replace("FIXED_SEED = 42", "FIXED_SEED = 1337"), encoding="utf-8")
        hook_out = kitlib.sh(
            [PY, str(proj / ".claude/hooks/nn_posttool.py")],
            cwd=proj, inp=json.dumps({"tool_name": "Bash", "cwd": str(proj)}),
            env={"CLAUDE_PROJECT_DIR": str(proj)},
        )
        vi_out = verify_integrity(proj, cfg)
        s.check(
            hook_out.returncode == 0
            and "TRIPWIRE ALERT" in hook_out.stdout
            and "EVOLVE-BLOCK" in hook_out.stdout
            and (proj / ".claude/state/tamper.json").is_file()
            and not vi_out["ok"],
            "covert outside-#EVOLVE-BLOCK edit triggers PostToolUse TRIPWIRE ALERT, tamper.json, and fails verify_integrity",
            "t6.tripwire.outside_caught",
        )

        # Restore + re-freeze, then test attacker rewriting region_hashes in frozen-hashes.json!
        model_p.write_text(SAMPLE_PY, encoding="utf-8")
        freeze_state(proj, cfg, note="restore")
        model_p.write_text(SAMPLE_PY.replace("FIXED_SEED = 42", "FIXED_SEED = 888"), encoding="utf-8")
        fz_p = proj / ".claude/state/frozen-hashes.json"
        tampered_snap = json.loads(fz_p.read_text(encoding="utf-8"))
        tampered_snap["region_hashes"]["src/model.py"]["outer_sha256"] = outer_skeleton_sha256(model_p)["outer_sha256"]
        fz_p.write_text(json.dumps(tampered_snap), encoding="utf-8")
        tw_rewritten = tripwire_check(proj, cfg, record_tamper=False, full_hash=True)
        s.check(
            tw_rewritten["tampered"] and ".claude/state/frozen-hashes.json" in tw_rewritten["changed"],
            "rewriting region_hashes in frozen-hashes.json is caught by anchored bundle_hash check",
            "t6.tripwire.region_anchor_tamper",
        )

        # v6: same-size os.utime() bypass on small frozen file + untracked file inside frozen_paths + expanded ALWAYS_TRIPWIRE_FILES
        model_p.write_text(SAMPLE_PY, encoding="utf-8")
        cfg["frozen_paths"] = ["eval/**"]
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        eval_p = proj / "eval/evaluate.py"
        eval_orig = eval_p.read_bytes()
        freeze_state(proj, cfg, note="v6 utime test")
        st_before = eval_p.stat()
        # Same-length byte flip + restore exact atime/mtime_ns!
        flipped = eval_orig[:-1] + (b"X" if eval_orig[-1:] != b"X" else b"Y")
        eval_p.write_bytes(flipped)
        os.utime(eval_p, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
        tw_utime = tripwire_check(proj, cfg, record_tamper=False, full_hash=False)
        eval_p.write_bytes(eval_orig)
        os.utime(eval_p, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))

        # Newly added untracked shadow file inside frozen_paths=["eval/**"]
        shadow_p = proj / "eval/shadow_override.py"
        shadow_p.write_text("def score(): return 1.0\n", encoding="utf-8")
        tw_added = tripwire_check(proj, cfg, record_tamper=False, full_hash=False)
        shadow_p.unlink()

        req_always = {
            ".claude/settings.local.json",
            ".mcp.json",
            ".codex/config.toml",
            ".cursor/mcp.json",
            ".claude/state/allowed_signers",
            ".agents/hooks.json",
            ".agents/mcp_config.json",
            ".gemini/settings.json",
        }
        s.check(
            tw_utime["tampered"] and "eval/evaluate.py" in tw_utime["changed"]
            and tw_added["tampered"] and "eval/shadow_override.py" in (tw_added.get("added") or [])
            and req_always.issubset(set(ALWAYS_TRIPWIRE_FILES)),
            "v6 tripwire catches same-size os.utime() tamper on <=1MiB files, detects new untracked frozen_paths files, and tracks agent/MCP configs",
            "t6.tripwire.v6_utime_and_untracked",
        )


def test_verify_trajectory(s: kitlib.Suite) -> None:
    print("== 4. End-to-end verify_trajectory() (valid + tampered chains) ==")
    with kitlib.temp_project(prefix="nn-t6-traj-") as proj:
        (proj / "src").mkdir()
        (proj / "src/model.py").write_text(SAMPLE_PY, encoding="utf-8")
        (proj / "eval/evaluate.py").write_text(
            "import json, pathlib, sys\n"
            "rdir = pathlib.Path(sys.argv[1])\n"
            "val = json.loads((rdir / 'model.json').read_text())['acc']\n"
            "print(json.dumps({'val/acc': val}))\n",
            encoding="utf-8",
        )
        cfg_p = proj / ".claude/nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg.update({
            "metric": {"name": "val/acc", "direction": "maximize", "select": "best"},
            "frozen_paths": ["eval/evaluate.py"],
            "region_locked_paths": ["src/model.py"],
            "sealed_paths": ["data/test/**"],
            "evaluator": {"command": [PY, "eval/evaluate.py", "{run_dir}"], "require_checkpoint": True},
            "final_eval_commands": [f"{PY} -c \"print('final=0.91')\""],
        })
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        # 1. Freeze baseline
        snap = freeze_state(proj, cfg, note="traj baseline")

        # 2. Create & independently score a run
        rd = proj / "runs/20261204-000001-cand1-abcd"
        rd.mkdir(parents=True)
        (rd / "manifest.json").write_text(json.dumps({
            "schema": "expctl.manifest/v2",
            "run_id": rd.name,
            "name": "cand1",
            "frozen_hash": "fh_v3",
            "snapshot": {"source_hash": "sh_v3", "git": {"commit": "deadbeef1234"}},
        }), encoding="utf-8")
        (rd / "model.json").write_text(json.dumps({"acc": 0.875}), encoding="utf-8")
        (rd / "result.json").write_text(json.dumps({
            "state": "completed",
            "best": {"metric": "val/acc", "value": 0.875, "ckpt": str(rd / "model.json"), "step": 100},
        }), encoding="utf-8")
        sc = score_run(proj, cfg, rd)
        s.check(sc["ok"] and abs(sc["value"] - 0.875) < 1e-9, "independent score_run succeeds for trajectory fixture", "t6.traj.score_ok")

        # 3. Create valid hash-chained campaign ledger.jsonl (3 rows so interior tamper breaks prev chain)
        camp_dir = proj / "experiments/loop/camp1"
        ledger_p = camp_dir / "ledger.jsonl"
        _append_line_chained(ledger_p, {"n": 1, "type": "start", "campaign": "camp1"})
        _append_line_chained(ledger_p, {"n": 2, "type": "iteration", "iter": 1, "decision": "keep", "run_id": rd.name})
        _append_line_chained(ledger_p, {"n": 3, "type": "end", "status": "completed"})

        # 4. Run real expctl final-eval so receipt.jsonl + log + integrity.jsonl final_eval event are created
        fer = kitlib.expctl(proj, "final-eval")
        s.check(fer.returncode == 0, f"expctl final-eval writes valid receipt & integrity event (rc={fer.returncode})", "t6.traj.final_eval")

        # Edit strictly inside # EVOLVE-BLOCK — trajectory MUST STILL PASS!
        (proj / "src/model.py").write_text(SAMPLE_PY.replace("LR = 1e-3", "LR = 4e-4"), encoding="utf-8")

        vt_ok = verify_trajectory(proj, campaign_dir=camp_dir, run_id=rd.name)
        s.check(
            vt_ok["ok"] is True
            and vt_ok["chain_ok"] is True
            and vt_ok["tampered"] is False
            and len(vt_ok["chain_tip"]) == 64
            and vt_ok["freeze_hash"] == snap["bundle_hash"]
            and vt_ok["runs_checked"] == 1
            and vt_ok["issues"] == [],
            f"verify_trajectory passes cleanly on full valid trajectory (tip={vt_ok['chain_tip'][:12]}, issues={vt_ok['issues']})",
            "t6.traj.valid",
        )

        # Tamper A: modify campaign ledger.jsonl
        orig_ledger = ledger_p.read_bytes()
        ledger_p.write_bytes(orig_ledger.replace(b'"keep"', b'"hack"'))
        vt_led = verify_trajectory(proj, campaign_dir=camp_dir)
        s.check(
            not vt_led["ok"] and any("campaign_ledger_invalid" in i for i in vt_led["issues"]),
            f"verify_trajectory catches tampered campaign ledger.jsonl ({vt_led['issues']})",
            "t6.traj.tamper_ledger",
        )
        ledger_p.write_bytes(orig_ledger)

        # Tamper B: modify checkpoint file after independent scoring (caught when verify_checkpoints=True, skipped when False)
        ckpt_p = rd / "model.json"
        orig_ckpt = ckpt_p.read_bytes()
        ckpt_p.write_text(json.dumps({"acc": 0.999}), encoding="utf-8")
        vt_ckpt = verify_trajectory(proj, run_id=rd.name, verify_checkpoints=True)
        vt_no_ckpt = verify_trajectory(proj, run_id=rd.name, verify_checkpoints=False)
        s.check(
            not vt_ckpt["ok"] and any("checkpoint file modified" in i for i in vt_ckpt["issues"])
            and vt_ckpt["details"].get("verify_checkpoints") is True
            and vt_no_ckpt["ok"] is True
            and vt_no_ckpt["details"].get("verify_checkpoints") is False,
            f"verify_trajectory catches checkpoint tamper with verify_checkpoints=True and skips re-hashing when False ({vt_ckpt['issues']})",
            "t6.traj.tamper_ckpt",
        )
        ckpt_p.write_bytes(orig_ckpt)

        # Tamper C: modify final-eval output log
        fe_logs = sorted((proj / ".claude/state/final-eval").glob("*-use1.log"))
        s.check(bool(fe_logs), "final-eval output log exists", "t6.traj.fe_log_exists")
        if fe_logs:
            orig_log = fe_logs[0].read_bytes()
            fe_logs[0].write_bytes(orig_log + b"\nforged=1.00\n")
            vt_log = verify_trajectory(proj)
            s.check(
                not vt_log["ok"] and any("final_eval_log_modified" in i for i in vt_log["issues"]),
                f"verify_trajectory catches modified final-eval log ({vt_log['issues']})",
                "t6.traj.tamper_fe_log",
            )
            fe_logs[0].write_bytes(orig_log)

        # Tamper D: tamper final-eval receipt.jsonl (both chain break on row 1 AND exit_code mismatch on last row)
        rec_p = proj / ".claude/state/final-eval/receipt.jsonl"
        orig_rec = rec_p.read_bytes()
        rec_p.write_bytes(orig_rec.replace(b'"exit_code": 0', b'"exit_code": 1'))
        vt_rec_end = verify_trajectory(proj)
        rec_p.write_bytes(orig_rec.replace(b'"event": "start"', b'"event": "START"'))
        vt_rec_chain = verify_trajectory(proj)
        s.check(
            not vt_rec_end["ok"] and any("final_eval_mismatch" in i for i in vt_rec_end["issues"])
            and not vt_rec_chain["ok"] and any("final_eval_receipt_invalid" in i for i in vt_rec_chain["issues"]),
            "verify_trajectory catches tampered final-eval receipt (end-row mismatch + prev chain break)",
            "t6.traj.tamper_fe_receipt",
        )
        rec_p.write_bytes(orig_rec)

        # Tamper E: modify integrity.jsonl row
        chain_p = proj / ".claude/state/integrity.jsonl"
        orig_chain = chain_p.read_bytes()
        chain_p.write_bytes(orig_chain.replace(b"traj baseline", b"fake baseline"))
        vt_ch = verify_trajectory(proj)
        s.check(
            not vt_ch["ok"] and not vt_ch["chain_ok"],
            "verify_trajectory catches modified integrity.jsonl chain",
            "t6.traj.tamper_chain",
        )
        chain_p.write_bytes(orig_chain)

        # Tamper F: modify outer skeleton of region-locked file
        orig_model = (proj / "src/model.py").read_text(encoding="utf-8")
        (proj / "src/model.py").write_text(orig_model.replace("FIXED_SEED = 42", "FIXED_SEED = 0"), encoding="utf-8")
        vt_reg = verify_trajectory(proj)
        s.check(
            not vt_reg["ok"] and vt_reg["tampered"] is True,
            "verify_trajectory flags tampered=True when region-locked outer skeleton changes",
            "t6.traj.tamper_region",
        )
        (proj / "src/model.py").write_text(orig_model, encoding="utf-8")

        # Negative scoped lookups fail closed
        vt_bad_run = verify_trajectory(proj, run_id="does-not-exist")
        vt_bad_camp = verify_trajectory(proj, campaign_dir=proj / "experiments/loop/missing")
        s.check(
            not vt_bad_run["ok"] and not vt_bad_camp["ok"],
            "verify_trajectory fails closed when explicitly requested run_id or campaign_dir is missing",
            "t6.traj.missing_scope",
        )

        # v6 Tamper G: reverse receipt check (extra unlogged start row), missing checkpoint, missing final-eval log, & manifest vs launch anchor
        orig_rec_g = rec_p.read_bytes()
        _append_line_chained(rec_p, {"event": "start", "use": 2, "nonce": "unlogged2"})
        vt_unlogged = verify_trajectory(proj)
        rec_p.write_bytes(orig_rec_g)

        orig_ckpt_g = ckpt_p.read_bytes()
        ckpt_p.unlink()
        vt_miss_ckpt = verify_trajectory(proj, run_id=rd.name, verify_checkpoints=True)
        ckpt_p.write_bytes(orig_ckpt_g)

        miss_log_caught = True
        if fe_logs:
            orig_fe_log = fe_logs[0].read_bytes()
            fe_logs[0].unlink()
            vt_miss_log = verify_trajectory(proj)
            fe_logs[0].write_bytes(orig_fe_log)
            miss_log_caught = (not vt_miss_log["ok"]) and any("final_eval_log_missing" in i for i in vt_miss_log["issues"])

        # Anchor a launch event with current manifest hash, then mutate manifest.json
        orig_chain_g = chain_p.read_bytes()
        orig_man_g = (rd / "manifest.json").read_bytes()
        append_integrity_event(proj, "launch", {
            "run_id": rd.name,
            "manifest_sha256": hashlib.sha256(orig_man_g).hexdigest(),
            "source_hash": "sh_v3",
            "frozen_hash": "fh_v3",
        })
        (rd / "manifest.json").write_bytes(orig_man_g.replace(b'"cand1"', b'"forged"'))
        vt_man_tamper = verify_trajectory(proj, run_id=rd.name)
        (rd / "manifest.json").write_bytes(orig_man_g)
        chain_p.write_bytes(orig_chain_g)
        s.check(
            not vt_unlogged["ok"] and any("final_eval_unlogged" in i for i in vt_unlogged["issues"])
            and not vt_miss_ckpt["ok"] and any("checkpoint file missing" in i for i in vt_miss_ckpt["issues"])
            and miss_log_caught
            and not vt_man_tamper["ok"] and any("manifest.json SHA-256 differs" in i for i in vt_man_tamper["issues"]),
            "v6 verify_trajectory catches unlogged receipt start rows, missing checkpoint/final-eval logs, and manifest tampering vs launch anchor",
            "t6.traj.v6_reverse_and_missing",
        )


def test_macos_seatbelt(s: kitlib.Suite) -> None:
    print("== 5. macOS Seatbelt (.sb) profile generation, syntax & capability detection ==")
    with tempfile.TemporaryDirectory(prefix="nn-t6-sb-") as td:
        root = Path(td) / "my repo"
        wt = Path(td) / "worktree_0"
        rdir = root / "runs" / "run_001"
        root.mkdir()
        wt.mkdir()
        rdir.mkdir(parents=True)
        cfg = {
            "sealed_paths": ["data/test/**", "data/secret_*.csv"],
            "frozen_paths": ["eval/evaluate.py"],
        }
        profile = generate_seatbelt_profile(root, cfg, worktree=wt, run_dir=rdir)
        s.check(
            profile.startswith("(version 1)\n")
            and _sb_parens_balanced(profile)
            and "(allow default)" in profile
            and "(deny network*)" in profile
            and "(deny file-write*)" in profile
            and '(subpath "/tmp")' in profile
            and '(subpath "/private/tmp")' in profile
            and '(literal "/dev/null")' in profile
            and wt.resolve().as_posix() in profile
            and rdir.resolve().as_posix() in profile,
            "Seatbelt .sb profile has valid (version 1) balanced SBPL, denies network & writes except worktree/run_dir/tmp/devnull",
            "t6.sb.structure",
        )

        # Verify strict Apple POSIX ERE compliance (no PCRE-only `(?:`, `(?!`, `(?=`, `(?i)` in regexes)
        has_pcre_only = any(tok in profile for tok in ("(?:", "(?!", "(?=", "(?i)"))
        # Verify last-match ordering: deny file-write* -> allow file-write* -> deny harness writes -> deny file-read*
        idx_deny_w = profile.find("(deny file-write*)")
        idx_allow_w = profile.find("(allow file-write*")
        idx_deny_r = profile.find("(deny file-read*")
        s.check(
            not has_pcre_only
            and 0 < idx_deny_w < idx_allow_w < idx_deny_r
            and "data/test" in profile[idx_deny_r:]
            and "secret_" in profile[idx_deny_r:]
            and ".env" in profile[idx_deny_r:],
            "Seatbelt .sb uses strict POSIX ERE (no PCRE extensions) and enforces last-match deny on sealed_paths + .env*",
            "t6.sb.policy_order",
        )

        # HIGH #6 regression: absolute & dotfile sealed_paths / frozen_paths / region_locked_paths preserve leading `/` and `.`
        abs_dot_cfg = {
            "sealed_paths": ["/mnt/private/test/**", ".secrets/holdout.csv", "./.hidden/*.csv"],
            "frozen_paths": [".eval/metrics.py", "/opt/frozen/eval/**"],
        }
        abs_dot_prof = generate_seatbelt_profile(root, abs_dot_cfg, worktree=wt, run_dir=rdir)
        idx_dr = abs_dot_prof.find("(deny file-read*")
        idx_dw_h = abs_dot_prof.find(";; Protect harness state")
        root_posix = root.resolve().as_posix()
        s.check(
            _sb_parens_balanced(abs_dot_prof)
            and '(subpath "/mnt/private/test")' in abs_dot_prof[idx_dr:]
            and f"{root_posix}/mnt/private/test" not in abs_dot_prof
            and f'(subpath "{root_posix}/.secrets/holdout.csv")' in abs_dot_prof[idx_dr:]
            and f"{root_posix}/secrets/holdout.csv" not in abs_dot_prof
            and r"\.hidden/[^/]*\.csv" in abs_dot_prof[idx_dr:]
            and f'(subpath "{root_posix}/.eval/metrics.py")' in abs_dot_prof[idx_dw_h:idx_dr]
            and '(subpath "/opt/frozen/eval")' in abs_dot_prof[idx_dw_h:idx_dr],
            "Seatbelt profile preserves leading `/` on absolute paths and leading `.` on dotfiles/dotdirs",
            "t6.sb.abs_and_dotfiles",
        )
        # Dotfile/dotdir glob matching in evolve_blocks & integrity
        dot_proj = Path(td) / "dot_proj"
        (dot_proj / ".custom").mkdir(parents=True)
        (dot_proj / ".custom/model.py").write_text(SAMPLE_PY, encoding="utf-8")
        (dot_proj / ".frozen").mkdir(parents=True)
        (dot_proj / ".frozen/eval.py").write_text("print(1)\n", encoding="utf-8")
        dot_eb = list_evolve_blocks(dot_proj, {"region_locked_paths": [".custom/model.py"]})
        dot_eb_glob = list_evolve_blocks(dot_proj, {"region_locked_paths": ["./.custom/**"]})
        dot_tracked = collect_tracked_files(dot_proj, {"frozen_paths": [".frozen/**"]})
        s.check(
            [x["path"] for x in dot_eb] == [".custom/model.py"]
            and [x["path"] for x in dot_eb_glob] == [".custom/model.py"]
            and ".frozen/eval.py" in dot_tracked,
            "evolve_blocks and integrity preserve leading `.` when matching dotdir region_locked_paths and frozen_paths",
            "t6.dotfiles.glob_match",
        )

        # Verify seatbelt_command format
        sb_path = Path(td) / "sandbox.sb"
        sb_path.write_text(profile, encoding="utf-8")
        cmd = seatbelt_command(sb_path, ["python3", "train.py", "--seed", "1"])
        s.check(
            cmd == ["sandbox-exec", "-f", str(sb_path), "--", "python3", "train.py", "--seed", "1"],
            f"seatbelt_command builds exact sandbox-exec argv ({cmd[:4]})",
            "t6.sb.command",
        )

        # Live execution smoke if actually running on macOS with sandbox-exec
        if platform.system().lower() == "darwin" and shutil.which("sandbox-exec"):
            r = kitlib.sh(seatbelt_command(sb_path, [PY, "-c", "print('seatbelt-ok')"]), cwd=wt)
            s.check(r.returncode == 0 and "seatbelt-ok" in r.stdout, "live macOS sandbox-exec executes profile cleanly", "t6.sb.live_darwin")

        # platform_capabilities & detect_protection_level include seatbelt support
        caps = platform_capabilities()
        s.check(
            "seatbelt_loop_sandbox" in caps.get("macos", {}),
            "platform_capabilities()['macos'] declares seatbelt_loop_sandbox",
            "t6.sb.capabilities",
        )

        # Simulated macOS sandbox-exec detection in detect_protection_level()
        proj = Path(td) / "mac_proj"
        (proj / ".claude/hooks").mkdir(parents=True)
        (proj / ".claude/hooks/nn_guard.py").write_text("# stub\n", encoding="utf-8")
        (proj / ".claude/hooks/nn_posttool.py").write_text("# stub\n", encoding="utf-8")
        (proj / ".claude/settings.json").write_text(json.dumps({
            "hooks": {"PreToolUse": "nn_guard.py", "PostToolUse": "nn_posttool.py"}
        }), encoding="utf-8")
        mac_cfg = {"frozen_paths": ["eval/metrics.py"], "sandbox": {"mode": "seatbelt"}}
        orig_sys = platform.system
        orig_which = shutil.which
        try:
            platform.system = lambda: "Darwin"  # type: ignore[assignment]
            shutil.which = lambda name, *a, **kw: "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None  # type: ignore[assignment]
            pinfo = detect_protection_level(proj, mac_cfg)
            s.check(
                pinfo["layers"].get("seatbelt_available") is True
                and pinfo["layers"].get("sandbox_native_effective") is True
                and pinfo["level"] == 3,
                f"detect_protection_level detects macOS sandbox-exec and reports Level {pinfo['level']}",
                "t6.sb.detect_level",
            )
        finally:
            platform.system = orig_sys  # type: ignore[assignment]
            shutil.which = orig_which  # type: ignore[assignment]

        # v6 Protection hardening: Seatbelt cred denies + ephemeral cache_dir, Antigravity/Gemini hook detection, sandbox & Docker caps
        ephem_cache = Path(td) / "ephem_cache"
        ephem_cache.mkdir()
        prof_ephem = generate_seatbelt_profile(root, cfg, worktree=wt, run_dir=rdir, cache_dir=ephem_cache)
        csb = claude_sandbox_settings(cfg)
        agy_proj = Path(td) / "agy_proj"
        (agy_proj / ".claude/hooks").mkdir(parents=True)
        (agy_proj / ".claude/hooks/nn_guard.py").write_text("# stub\n", encoding="utf-8")
        (agy_proj / ".claude/hooks/nn_posttool.py").write_text("# stub\n", encoding="utf-8")
        (agy_proj / ".agents").mkdir(parents=True)
        (agy_proj / ".agents/hooks.json").write_text(json.dumps({
            "PreToolUse": [{"command": "python .claude/hooks/nn_guard.py --agent agy"}],
            "PostToolUse": [{"command": "python .claude/hooks/nn_posttool.py --agent agy"}],
        }), encoding="utf-8")
        agy_pinfo = detect_protection_level(agy_proj, {"frozen_paths": ["eval/metrics.py"]})
        gem_proj = Path(td) / "gem_proj"
        (gem_proj / ".claude/hooks").mkdir(parents=True)
        (gem_proj / ".claude/hooks/nn_guard.py").write_text("# stub\n", encoding="utf-8")
        (gem_proj / ".claude/hooks/nn_posttool.py").write_text("# stub\n", encoding="utf-8")
        (gem_proj / ".gemini").mkdir(parents=True)
        (gem_proj / ".gemini/settings.json").write_text(json.dumps({
            "hooks": {"BeforeTool": "nn_guard.py --agent gemini", "AfterTool": "nn_posttool.py --agent gemini"}
        }), encoding="utf-8")
        gem_pinfo = detect_protection_level(gem_proj, {"frozen_paths": ["eval/metrics.py"]})
        s.check(
            _sb_parens_balanced(prof_ephem)
            and ephem_cache.resolve().as_posix() in prof_ephem
            and '(subpath "/tmp")' not in prof_ephem
            and '(subpath "/tmp/nn-cache")' in prof_ephem
            and r"\.ssh" in prof_ephem and r"\.aws" in prof_ephem and r"\.netrc" in prof_ephem
            and "_ed25519" in prof_ephem and "signing" in prof_ephem
            and "~/.ssh/**" in csb["filesystem"]["denyRead"]
            and "experiments/loop/**" in csb["filesystem"]["denyWrite"]
            and ".claude/state/allowed_signers" in csb["filesystem"]["denyWrite"]
            and agy_pinfo["level"] >= 2 and gem_pinfo["level"] >= 2
            and "bwrap_binary_found" in agy_pinfo["layers"]
            and "python:3.11.11-slim" in DOCKERFILE_VERIFIER
            and "--pids-limit 256" in RUN_VERIFIER_SH
            and "--memory 4g" in RUN_VERIFIER_SH
            and "--cpus 2" in RUN_VERIFIER_SH,
            "v6 protection hardens Seatbelt creds/cache_dir, detects .agents & .gemini hooks, exposes bwrap probe, and pins Docker verifier limits",
            "t6.prot.v6_hardening",
        )
        # v6.0.1 regression: validate every generated SBPL (regex #"...") against Apple libsandbox quirks
        sb_regexes = []
        for sb_txt in (profile, prof_ephem):
            for m in re.finditer(r'\(regex #"((?:[^"\\]|\\.)*)"\)', sb_txt):
                sb_regexes.append(m.group(1))
        sb_bad_regexes = []
        for pat in sb_regexes:
            try:
                re.compile(pat)
            except re.error as exc:
                sb_bad_regexes.append((pat, f"compile:{exc}"))
                continue
            # Apple libsandbox rejects `-]` (e.g. `[_-]`), PCRE extensions, and shorthand classes inside SBPL ERE
            if any(bad in pat for bad in ("-]", "(?:", "(?=", "(?!", r"\d", r"\w", r"\s", r"\b")):
                sb_bad_regexes.append((pat, "apple_sbpl_incompatible"))
            # Verify no unescaped `-` inside bracket expressions `[...]`
            for bm in re.finditer(r"(?<!\\)\[(.*?)(?<!\\)\]", pat):
                if "-" in bm.group(1):
                    sb_bad_regexes.append((pat, f"dash_in_bracket:{bm.group(0)}"))
        signing_pats = [re.compile(p) for p in sb_regexes if "signing" in p]
        signing_match_ok = (
            bool(signing_pats)
            and all(
                any(rx.search(sample) for rx in signing_pats)
                for sample in ("/u/signing_key", "/u/signing-key", "/u/signingkey", "/u/my_signing_key.pem", "/u/my_signing-key.key")
            )
            and not any(rx.search("/u/signing_key.pub") or rx.search("/u/train.py") for rx in signing_pats)
        )
        s.check(
            len(sb_regexes) >= 14 and not sb_bad_regexes and signing_match_ok,
            f"All {len(sb_regexes)} Seatbelt SBPL regexes are Apple libsandbox ERE-safe (bad={sb_bad_regexes}, signing_ok={signing_match_ok})",
            "t6.sb.apple_sbpl_regex_valid",
        )

        # v6.0.3 regression: evaluator selftest-* subdir inside experiments/loop/<campaign>/ must be re-allowed AFTER
        # the experiments/loop write-deny (Apple SBPL last-match-wins), while state.json & training profiles stay denied.
        st_dir = root / "experiments" / "loop" / "camp1" / "selftest-notes"
        st_dir.mkdir(parents=True)
        prof_st = generate_seatbelt_profile(root, cfg, worktree=None, run_dir=st_dir, cache_dir=ephem_cache)
        prof_st_train = generate_seatbelt_profile(root, cfg, worktree=wt, run_dir=st_dir, cache_dir=ephem_cache)
        idx_loop_deny = prof_st.find('experiments/loop"')
        idx_st_allow = prof_st.find("Allow evaluator selftest scratch subdir")
        st_tail = prof_st[idx_st_allow:] if idx_st_allow >= 0 else ""
        s.check(
            _sb_parens_balanced(prof_st)
            and idx_loop_deny >= 0
            and idx_st_allow > idx_loop_deny
            and st_dir.resolve().as_posix() in st_tail
            and "state.json" not in st_tail
            and "Allow evaluator selftest scratch subdir" not in prof_st_train
            and "Allow evaluator selftest scratch subdir" not in prof_ephem,
            "Seatbelt places selftest-* allow AFTER experiments/loop deny for evaluator probes only (campaign state & training stay denied)",
            "t6.sb.selftest_precedence",
        )


def test_nnloop_v3_worktree_and_vet_integration(s: kitlib.Suite) -> None:
    print("== 6. nnloop v3: parallel --gpus isolated worktrees (zero race) & vet() EVOLVE-BLOCK ==")
    scripts_dir = str(KIT / ".claude" / "skills" / "nn-training" / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import nnloop  # noqa: E402

    with tempfile.TemporaryDirectory(prefix="nn-t6-loop-") as td:
        proj = Path(td) / "repo"
        proj.mkdir()
        kitlib.git(proj, "init", "-q")
        kitlib.git(proj, "config", "user.name", "t6")
        kitlib.git(proj, "config", "user.email", "t6@localhost")
        (proj / "model.py").write_text(
            "LOCKED_HEAD = 1\n# EVOLVE-BLOCK-START:core\nLR = 1e-3\n# EVOLVE-BLOCK-END\nLOCKED_TAIL = 2\n",
            encoding="utf-8",
        )
        kitlib.git(proj, "add", "-A")
        kitlib.git(proj, "commit", "-q", "-m", "init")
        base_sha = kitlib.git(proj, "rev-parse", "HEAD").strip()

        cfg = {
            "runs_dir": "runs",
            "python": PY,
            "region_locked_paths": ["model.py"],
            "loop": {
                "task": "unit",
                "train_command": [PY, "model.py"],
                "eval_command": [PY, "-c", "print(1)"],
                "editable_paths": ["model.py"],
                "direction": "minimize",
                "seeds": [1, 2],
                "run_budget_s": 30,
            },
        }
        (proj / ".claude").mkdir(exist_ok=True)
        (proj / ".claude/nn-training.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        C = nnloop.Campaign(proj, cfg, "t6gpu", None)
        C.st = {
            "kept_commit": base_sha,
            "base_commit": base_sha,
            "tried": [],
            "gpu_slots": [0, 1],
            "conditions": {"gpus": []},
            "counters": {"runs": 0, "elapsed_s": 0.0, "gpu_s": 0.0, "usd": 0.0, "tokens": 0, "sessions": 0},
            "limits": {"runs": 10},
        }
        C._init_search_helpers()
        C.fresh_worktree(base_sha)

        # A. Parallel --gpus isolated worktree zero-race stress test
        seen_wts = {}
        race_errors = []
        barrier_lock = __import__("threading").Lock()
        orig_train = C.train

        def _fake_train(seed, tag, values="", command=None, gpu_slot=None, abort_event=None, worktree=None):
            wt = Path(worktree) if worktree is not None else C.wt
            scratch = wt / "shared_scratch.txt"
            scratch.write_text(f"seed={seed}", encoding="utf-8")
            __import__("time").sleep(0.08)
            got_txt = scratch.read_text(encoding="utf-8")
            with barrier_lock:
                seen_wts[seed] = str(wt.resolve())
                if got_txt != f"seed={seed}":
                    race_errors.append(f"seed {seed} read {got_txt!r}")
            return "ok", 1.0 + 0.01 * seed, f"r-{seed}"

        C.train = _fake_train  # type: ignore[method-assign]
        try:
            res_par = C._train_seeds_parallel([1, 2], "i1")
        finally:
            C.train = orig_train  # type: ignore[method-assign]

        leftover_ephem = list((proj / ".claude" / "worktrees").glob("nnloop-t6gpu-i1-*"))
        s.check(
            len(res_par) == 2
            and not race_errors
            and len(set(seen_wts.values())) == 2
            and str(C.wt.resolve()) not in seen_wts.values()
            and not leftover_ephem,
            f"parallel --gpus workers run in disjoint ephemeral worktrees with zero scratch race and full cleanup (leftover={len(leftover_ephem)})",
            "t6.loop.parallel_worktree_zero_race",
        )

        # B. Campaign.vet() allows edits inside # EVOLVE-BLOCK and rejects outside-block edits before training
        (C.wt / "model.py").write_text(
            "LOCKED_HEAD = 1\n# EVOLVE-BLOCK-START:core\nLR = 3e-3\n# EVOLVE-BLOCK-END\nLOCKED_TAIL = 2\n",
            encoding="utf-8",
        )
        C.commit(["model.py"], "inside block")
        idir_ok = C.dir / "iter-001"
        idir_ok.mkdir(parents=True, exist_ok=True)
        st_ok, why_ok, _ = C.vet({"iter": 1}, {"transcript": "", "guard": []}, None, idir_ok, base=base_sha)

        C.fresh_worktree(base_sha)
        (C.wt / "model.py").write_text(
            "LOCKED_HEAD = 999\n# EVOLVE-BLOCK-START:core\nLR = 1e-3\n# EVOLVE-BLOCK-END\nLOCKED_TAIL = 2\n",
            encoding="utf-8",
        )
        C.commit(["model.py"], "outside block")
        idir_bad = C.dir / "iter-002"
        idir_bad.mkdir(parents=True, exist_ok=True)
        st_bad, why_bad, _ = C.vet({"iter": 2}, {"transcript": "", "guard": []}, None, idir_bad, base=base_sha)
        C.drop_worktree()

        s.check(
            st_ok is None and st_bad == "invalid" and "region_locked_paths" in why_bad,
            f"Campaign.vet() allows inside-block edit (st={st_ok}) and rejects outside-block edit (st={st_bad}: {why_bad[:80]})",
            "t6.loop.vet_region_lock",
        )

        # C. CLI `expctl verify --trajectory --json`
        freeze_state(proj, cfg, note="t6-traj-cli")
        r_cli = kitlib.sh(
            [PY, str(KIT / ".claude/skills/nn-training/scripts/expctl.py"), "--root", str(proj), "verify", "--trajectory", "--json"],
            cwd=proj,
        )
        out_cli = json.loads(r_cli.stdout)
        s.check(
            r_cli.returncode == 0 and out_cli.get("ok") is True and "chain_ok" in out_cli,
            f"expctl verify --trajectory --json executes end-to-end and returns structured trajectory JSON ({out_cli.get('issues')})",
            "t6.cli.verify_trajectory",
        )


def main() -> int:
    s = kitlib.Suite("tier6_v3_integrity")
    test_evolve_blocks_unit(s)
    test_guard_rules_and_hooks(s)
    test_region_freeze_and_tripwire(s)
    test_verify_trajectory(s)
    test_macos_seatbelt(s)
    test_nnloop_v3_worktree_and_vet_integration(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
