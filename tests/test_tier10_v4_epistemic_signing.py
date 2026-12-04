#!/usr/bin/env python3
"""Tier 10 verification tests for nn-training-harness v4.0.0 Wave 1:
  - Zero-trust OpenSSH Ed25519 signing & verification (`src/nnharness/signing.py`)
  - Adaptive-overfitting defense (`decide.e_value_test`, `adjusted_keep_margin`, `val_budget_report`)
  - Guard rule `G-SIGNING-KEY` in `guard_rules.py` and `.claude/hooks/nn_guard.py`

Stdlib only (Python 3.8+). Run directly: python tests/test_tier10_v4_epistemic_signing.py
"""
from __future__ import annotations

import json
import math
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402
from nnharness import signing  # noqa: E402
from nnharness.decide import (  # noqa: E402
    adjusted_keep_margin,
    decide_comparison,
    e_value_test,
    val_budget_report,
)
from nnharness.guard_rules import (  # noqa: E402
    ROUTINE_RULE_IDS,
    RULE_CATALOG,
    classify_reason,
)
from nnharness.integrity import append_integrity_event  # noqa: E402

KIT, PY = kitlib.KIT, kitlib.PY


def _run_guard(
    proj: Path,
    tool: str,
    tool_input: Dict[str, Any],
    *,
    readonly: bool = False,
    agent_type: Optional[str] = None,
    beacon_path: Optional[Path] = None,
) -> Tuple[str, int, str, List[str]]:
    hook = proj / ".claude" / "hooks" / ("nn_readonly.py" if readonly else "nn_guard.py")
    payload: Dict[str, Any] = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": tool_input,
        "cwd": str(proj),
        "permission_mode": "default",
    }
    if agent_type is not None:
        payload["agent_type"] = agent_type
    env: Dict[str, str] = {"CLAUDE_PROJECT_DIR": str(proj), "NN_UNATTENDED": "0"}
    if beacon_path is not None:
        env["NN_GUARD_BEACON"] = str(beacon_path)
    cmd = [PY, str(hook)]
    if not readonly:
        cmd += ["--agent", "claude"]
    r = kitlib.sh(cmd, cwd=proj, inp=json.dumps(payload), env=env)
    out = r.stdout.strip()
    rule_ids: List[str] = []
    if beacon_path is not None and beacon_path.is_file():
        lines = [ln for ln in beacon_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            rule_ids = list(json.loads(lines[-1]).get("rule_ids") or [])
    if r.returncode == 2:
        return "deny", r.returncode, (r.stderr + "\n" + out).strip(), rule_ids
    if not out:
        return "allow", r.returncode, "", rule_ids
    obj = json.loads(out)
    hso = obj.get("hookSpecificOutput") or {}
    return str(hso.get("permissionDecision") or ""), r.returncode, str(
        hso.get("permissionDecisionReason") or ""
    ), rule_ids


def test_openssh_ed25519_signing(s: kitlib.Suite) -> None:
    print("== 1. OpenSSH Ed25519 Signing & Verification (live ssh-keygen -Y) ==")
    avail = signing.ssh_keygen_available()
    s.check(avail is True, "ssh-keygen binary is available on this host", "t10.sign.available")
    if not avail:
        return

    with tempfile.TemporaryDirectory(prefix="nn-t10-sign-") as td:
        root = Path(td)
        keys_dir = root / "keys"
        kp = signing.generate_keypair(keys_dir, identity="verifier@nnharness")
        s.check(
            kp["ok"] is True
            and Path(kp["private_key"]).is_file()
            and Path(kp["public_key"]).is_file()
            and Path(kp["allowed_signers"]).is_file()
            and kp["identity"] == "verifier@nnharness"
            and str(kp["fingerprint"]).startswith("SHA256:"),
            f"generate_keypair creates Ed25519 keypair, allowed_signers, and SHA256 fingerprint ({kp.get('fingerprint')})",
            "t10.sign.keygen",
        )

        # Refuse accidental overwrite, bad identity / key_name, and OpenSSH wildcard/glob principals
        kp_dup = signing.generate_keypair(keys_dir, identity="verifier@nnharness")
        kp_bad_id = signing.generate_keypair(root / "bad1", identity="bad user")
        kp_bad_name = signing.generate_keypair(root / "bad2", key_name="../escape")
        kp_wildcards = [
            signing.generate_keypair(root / f"bad_wc_{i}", identity=bad_id)
            for i, bad_id in enumerate(("*", "verifier*", "a,b", "a?b", "[a]", "!root", "-leading"))
        ]
        s.check(
            not kp_dup["ok"] and not kp_bad_id["ok"] and not kp_bad_name["ok"]
            and all(not k["ok"] for k in kp_wildcards)
            and signing.VACCINE_NAMESPACE == "nnharness.vaccine/v1"
            and signing.VACCINE_NAMESPACE != signing.DEFAULT_NAMESPACE,
            "generate_keypair fails closed on overwrite, whitespace, traversal, and OpenSSH wildcards (*,?,[],!,comma,-); distinct VACCINE_NAMESPACE",
            "t10.sign.keygen_guards",
        )

        # Sign & verify LF attestation file (byte-exact on Windows/POSIX!)
        att = root / "attestation.json"
        with open(att, "w", encoding="utf-8", newline="\n") as f:
            f.write('{"schema": "nnharness.attestation/v1", "val_bpb": 1.8928, "verified": true}\n')
        sig_res = signing.sign_file(att, Path(kp["private_key"]), identity="verifier@nnharness")
        sig_path = Path(sig_res["signature"]) if sig_res.get("signature") else Path()
        s.check(
            sig_res["ok"] is True
            and sig_path.is_file()
            and sig_res["namespace"] == signing.DEFAULT_NAMESPACE
            and len(sig_res["file_sha256"]) == 64
            and len(sig_res["sig_sha256"]) == 64,
            "sign_file produces valid .sig with file_sha256 and sig_sha256",
            "t10.sign.sign_ok",
        )

        ver_ok = signing.verify_signature(att, sig_path, Path(kp["allowed_signers"]))
        s.check(
            ver_ok["ok"] is True
            and ver_ok["verified"] is True
            and ver_ok["file_sha256"] == sig_res["file_sha256"]
            and ver_ok["namespace"] == signing.DEFAULT_NAMESPACE,
            "verify_signature passes on intact signed attestation",
            "t10.sign.verify_ok",
        )

        # 1-byte file tamper MUST be rejected
        orig_bytes = att.read_bytes()
        att.write_bytes(orig_bytes.replace(b"1.8928", b"1.8927"))
        ver_tamper = signing.verify_signature(att, sig_path, Path(kp["allowed_signers"]))
        s.check(
            ver_tamper["ok"] is False and ver_tamper["verified"] is False and bool(ver_tamper["error"]),
            f"1-byte file tamper is rejected fail-closed ({ver_tamper.get('error')})",
            "t10.sign.tamper_reject",
        )
        att.write_bytes(orig_bytes)

        # Wrong identity & wrong namespace MUST be rejected
        ver_wrong_id = signing.verify_signature(att, sig_path, Path(kp["allowed_signers"]), identity="attacker@nnharness")
        ver_wrong_ns = signing.verify_signature(att, sig_path, Path(kp["allowed_signers"]), namespace="other.ns/v1")
        s.check(
            not ver_wrong_id["verified"] and not ver_wrong_id["ok"]
            and not ver_wrong_ns["verified"] and not ver_wrong_ns["ok"],
            "wrong signer identity and wrong namespace are both rejected fail-closed",
            "t10.sign.wrong_id_ns",
        )

        # Untrusted keypair MUST be rejected against original allowed_signers
        kp2 = signing.generate_keypair(root / "rogue_keys", identity="verifier@nnharness")
        att2 = root / "rogue.json"
        att2.write_text('{"forged": true}\n', encoding="utf-8")
        sig2 = signing.sign_file(att2, Path(kp2["private_key"]))
        ver_rogue = signing.verify_signature(att2, Path(sig2["signature"]), Path(kp["allowed_signers"]))
        s.check(
            sig2["ok"] is True and ver_rogue["ok"] is False and ver_rogue["verified"] is False,
            "signature from untrusted keypair is rejected against verifier allowed_signers",
            "t10.sign.rogue_key_reject",
        )

        # Missing ssh-keygen binary fails closed cleanly
        orig_finder = signing._find_ssh_keygen
        try:
            signing._find_ssh_keygen = lambda: None  # type: ignore[assignment]
            no_bin_sign = signing.sign_file(att, Path(kp["private_key"]))
            no_bin_ver = signing.verify_signature(att, sig_path, Path(kp["allowed_signers"]))
            s.check(
                not no_bin_sign["ok"] and not no_bin_ver["ok"] and not no_bin_ver["verified"],
                "missing ssh-keygen fails closed cleanly in both sign_file and verify_signature",
                "t10.sign.missing_binary",
            )
        finally:
            signing._find_ssh_keygen = orig_finder  # type: ignore[assignment]

        # CLI main() round-trip (keygen -> sign -> verify ok -> tamper verify rc=1)
        cli_keys = root / "cli_keys"
        cli_doc = root / "cli_att.json"
        cli_doc.write_text('{"run": "r1"}\n', encoding="utf-8")
        env = {"PYTHONPATH": str(KIT / "src")}
        r_kg = kitlib.sh([PY, "-m", "nnharness.signing", "keygen", "--out-dir", str(cli_keys), "--json"], cwd=root, env=env)
        kg_j = json.loads(r_kg.stdout)
        r_sg = kitlib.sh([PY, "-m", "nnharness.signing", "sign", str(cli_doc), "--key", kg_j["private_key"], "--json"], cwd=root, env=env)
        sg_j = json.loads(r_sg.stdout)
        r_vr = kitlib.sh([PY, "-m", "nnharness.signing", "verify", str(cli_doc), "--signature", sg_j["signature"], "--allowed-signers", kg_j["allowed_signers"], "--json"], cwd=root, env=env)
        cli_doc.write_text('{"run": "r2"}\n', encoding="utf-8")
        r_vb = kitlib.sh([PY, "-m", "nnharness.signing", "verify", str(cli_doc), "--signature", sg_j["signature"], "--allowed-signers", kg_j["allowed_signers"], "--json"], cwd=root, env=env)
        s.check(
            r_kg.returncode == 0 and r_sg.returncode == 0 and r_vr.returncode == 0
            and json.loads(r_vr.stdout)["verified"] is True
            and r_vb.returncode == 1 and json.loads(r_vb.stdout)["verified"] is False,
            "signing.py CLI keygen/sign/verify round-trips cleanly and exits non-zero on tamper",
            "t10.sign.cli",
        )


def test_e_value_and_adjusted_margin(s: kitlib.Suite) -> None:
    print("== 2. Always-Valid E-Value Test & Multiplicity-Adjusted Keep Margin ==")
    # Strong signal detection (minimize and maximize)
    ev_min = e_value_test([2.00, 2.02, 1.98, 2.01, 1.99, 2.00], [1.78, 1.80, 1.77, 1.79, 1.78, 1.79], direction="minimize", alpha=0.05)
    ev_max = e_value_test([0.70, 0.71, 0.69, 0.70, 0.72, 0.68], [0.88, 0.89, 0.87, 0.88, 0.90, 0.86], direction="maximize", alpha=0.05)
    s.check(
        ev_min["ok"] and ev_min["anytime_valid"] is True
        and abs(ev_min["threshold"] - 20.0) < 1e-9
        and ev_min["e_value"] > 100.0 and ev_min["reject_null"] is True and ev_min["log_e"] > 4.0
        and ev_max["ok"] and ev_max["e_value"] > 100.0 and ev_max["reject_null"] is True,
        f"e_value_test strongly rejects null on genuine gains (min E={ev_min['e_value']:.1f}, max E={ev_max['e_value']:.1f})",
        "t10.eval.strong_signal",
    )

    # Worse candidate (opposite direction) yields E < 1 and finite log_e (no NaN/Inf overflow)
    ev_worse = e_value_test([1.0, 1.01, 0.99, 1.0, 1.02], [5.0, 5.02, 4.98, 5.01, 4.99], direction="minimize", alpha=0.05)
    s.check(
        ev_worse["ok"] and ev_worse["reject_null"] is False
        and 0.0 <= ev_worse["e_value"] < 1.0 and math.isfinite(ev_worse["log_e"]),
        f"e_value_test stays < 1 and finite when candidate regresses badly (E={ev_worse['e_value']:.4g})",
        "t10.eval.regression_safe",
    )

    # Monte Carlo null calibration (400 trials, fixed seed): E_H0[E] ~ 1 and false rejection rate <= alpha
    rng = random.Random(20261204)
    null_es: List[float] = []
    null_rejects = 0
    trials = 400
    for _ in range(trials):
        base = [rng.gauss(2.0, 0.05) for _ in range(6)]
        cand = [rng.gauss(2.0, 0.05) for _ in range(6)]
        res = e_value_test(base, cand, direction="minimize", alpha=0.05)
        null_es.append(res["e_value"])
        if res["reject_null"]:
            null_rejects += 1
    mean_e = statistics.fmean(null_es)
    fpr = null_rejects / float(trials)
    s.check(
        mean_e <= 1.35 and fpr <= 0.05,
        f"e_value_test is null-calibrated across {trials} trials (mean E={mean_e:.3f}, FPR={fpr:.4f} <= 0.05)",
        "t10.eval.null_calibration",
    )

    # Unpaired + prior_sigma edge cases
    ev_unpaired = e_value_test([2.0, 2.02, 1.98, 2.01], [1.70, 1.72, 1.69, 1.71, 1.70, 1.72], direction="minimize")
    ev_known_sd = e_value_test([2.0, 2.0, 2.0], [1.5, 1.5, 1.5], direction="minimize", prior_sigma=0.05)
    ev_zero_sd = e_value_test([2.0, 2.0, 2.0], [2.0, 2.0, 2.0], direction="minimize")
    s.check(
        ev_unpaired["reject_null"] is True
        and ev_known_sd["reject_null"] is True
        and ev_zero_sd["e_value"] == 1.0 and ev_zero_sd["reject_null"] is False,
        "e_value_test handles unpaired panels, known prior_sigma, and zero-spread ties cleanly",
        "t10.eval.edge_cases",
    )

    # adjusted_keep_margin monotonicity & bounds across methods
    qs = [1, 2, 5, 10, 25, 50, 100, 500]
    mono_ok = True
    for meth in ("holm", "bonferroni", "bh", "evalue"):
        outs = [adjusted_keep_margin(0.02, k, alpha=0.05, method=meth) for k in qs]
        if outs[0]["multiplier"] != 1.0 or abs(outs[0]["adjusted_margin"] - 0.02) > 1e-9:
            mono_ok = False
        for prev, cur in zip(outs, outs[1:]):
            if cur["multiplier"] < prev["multiplier"] or cur["adjusted_margin"] < prev["adjusted_margin"]:
                mono_ok = False
            if cur["effective_alpha"] > prev["effective_alpha"]:
                mono_ok = False
    m_bh = adjusted_keep_margin(0.02, 50, method="bh")["multiplier"]
    m_holm = adjusted_keep_margin(0.02, 50, method="holm")["multiplier"]
    m_ev = adjusted_keep_margin(0.02, 50, method="evalue")["multiplier"]
    s.check(
        mono_ok and 1.0 < m_bh < m_holm < m_ev,
        f"adjusted_keep_margin is >= 1.0 and strictly monotonic (K=50: bh={m_bh:.3f} < holm={m_holm:.3f} < evalue={m_ev:.3f})",
        "t10.margin.monotonic",
    )

    # v6: Exact sequential t-LR optional-stopping calibration (n=2..12), discrete-metric variance floor, & single multiplicity
    rng_seq = random.Random(20261205)
    seq_rejects = 0
    seq_trials = 250
    for _ in range(seq_trials):
        b_stream: List[float] = []
        c_stream: List[float] = []
        rejected = False
        for step in range(12):
            b_stream.append(rng_seq.gauss(2.0, 0.05))
            c_stream.append(rng_seq.gauss(2.0, 0.05))
            if step >= 1:
                ev_step = e_value_test(b_stream, c_stream, direction="minimize", alpha=0.05)
                if ev_step["reject_null"]:
                    rejected = True
                    break
        if rejected:
            seq_rejects += 1
    seq_fpr = seq_rejects / float(seq_trials)
    ev_discrete = e_value_test([0.01, 0.01, 0.0101], [0.01, 0.01, 0.01], direction="minimize", alpha=0.05)
    s.check(
        ev_min.get("method") == "sequential_t_lr_gauss_legendre"
        and seq_fpr <= 0.05
        and ev_discrete["ok"] and not ev_discrete["reject_null"] and ev_discrete["e_value"] < 20.0,
        f"v6 sequential t-LR optional-stopping n=2..12 stays anytime-valid (FPR={seq_fpr:.4f} <= 0.05) and discrete floor prevents blowup (E={ev_discrete['e_value']:.3f})",
        "t10.eval.v6_sequential_and_floor",
    )

    # decide_comparison integration with queries & use_evalue + CLI (no double multiplicity penalty!)
    dc = decide_comparison(
        [2.00, 2.02, 1.98, 2.01, 1.99],
        [1.80, 1.82, 1.79, 1.81, 1.78],
        direction="minimize",
        paired=True,
        queries=25,
        use_evalue=True,
    )
    r_cli = kitlib.sh(
        [PY, "-m", "nnharness.decide", "--a", "2.00", "2.02", "1.98", "2.01", "1.99",
         "--b", "1.80", "1.82", "1.79", "1.81", "1.78", "--direction", "minimize",
         "--paired", "--queries", "25", "--evalue", "--json"],
        cwd=KIT, env={"PYTHONPATH": str(KIT / "src")},
    )
    dc_cli = json.loads(r_cli.stdout)
    s.check(
        dc["ok"] and dc["decision"] == "keep"
        and "multiplicity_adjustment" in dc and "e_value" in dc
        and dc["e_value"]["reject_null"] is True
        and dc["e_value"].get("multiplicity_applied_once") is True
        and abs(dc["e_value"]["alpha"] - 0.05) < 1e-9
        and r_cli.returncode == 0 and dc_cli["decision"] == "keep" and "e_value" in dc_cli,
        "decide_comparison & CLI --queries --evalue apply multiplicity once without double-penalizing e-value alpha",
        "t10.decide.cli_evalue",
    )


def test_val_budget_report(s: kitlib.Suite) -> None:
    print("== 3. Cumulative Validation Budget Tracker (0 / 15 / 40 / 90 runs + refresh) ==")
    with tempfile.TemporaryDirectory(prefix="nn-t10-vb-") as td:
        proj = Path(td)
        (proj / ".claude").mkdir()
        (proj / ".claude/nn-training.json").write_text(json.dumps({"runs_dir": "runs"}), encoding="utf-8")

        def _add_runs(start_idx: int, end_idx: int) -> None:
            for i in range(start_idx, end_idx):
                rd = proj / "runs" / f"run_{i:04d}"
                rd.mkdir(parents=True, exist_ok=True)
                (rd / "score.json").write_text(json.dumps({"value": 2.0 - 0.001 * i, "scored_ts": time.time()}), encoding="utf-8")

        r0 = val_budget_report(proj)
        _add_runs(0, 15)
        r15 = val_budget_report(proj)
        _add_runs(15, 40)
        r40 = val_budget_report(proj)
        _add_runs(40, 90)
        r90 = val_budget_report(proj)

        s.check(
            r0["queries"] == 0 and r0["status"] == "low" and r0["margin_multiplier"] == 1.0
            and r15["queries"] == 15 and r15["status"] == "elevated" and r15["margin_multiplier"] > 1.0
            and r40["queries"] == 40 and r40["status"] == "high" and r40["margin_multiplier"] > r15["margin_multiplier"]
            and r90["queries"] == 90 and r90["status"] == "exhausted" and r90["margin_multiplier"] > r40["margin_multiplier"],
            f"val_budget_report transitions cleanly across 0/15/40/90 runs ({r0['status']}/{r15['status']}/{r40['status']}/{r90['status']})",
            "t10.vb.thresholds",
        )

        # Ledger deduplication: overlapping run_id NOT double-counted, ledger-only iteration IS counted
        camp = proj / "experiments/loop/c1"
        camp.mkdir(parents=True, exist_ok=True)
        (camp / "ledger.jsonl").write_text(
            json.dumps({"type": "iteration", "iter": 1, "run_id": "run_0001"}) + "\n"
            + json.dumps({"type": "iteration", "iter": 2, "run_id": "unrecorded_run"}) + "\n",
            encoding="utf-8",
        )
        r_dedup = val_budget_report(proj)
        s.check(
            r_dedup["queries"] == 91 and r_dedup["run_queries"] == 90 and r_dedup["ledger_only_queries"] == 1,
            f"val_budget_report deduplicates runs vs ledger rows accurately (queries={r_dedup['queries']})",
            "t10.vb.dedup",
        )

        # v6: n_val-aware adaptive limit scaling (sqrt(n_val) soft limit, 0.3*n_val hard limit)
        r_nval = val_budget_report(proj, n_val=100)
        r_nval_cli = kitlib.sh(
            [PY, "-m", "nnharness.decide", "--val-budget", "--root", str(proj), "--n-val", "100", "--json"],
            cwd=KIT, env={"PYTHONPATH": str(KIT / "src")},
        )
        nval_cli_obj = json.loads(r_nval_cli.stdout) if r_nval_cli.returncode == 0 else {}
        s.check(
            r_nval["n_val"] == 100
            and r_nval["soft_limit"] == 10
            and r_nval["hard_limit"] == 30
            and abs(r_nval["sqrt_n_val_ratio"] - 9.1) < 1e-6
            and r_nval_cli.returncode == 0 and nval_cli_obj.get("soft_limit") == 10,
            f"val_budget_report scales soft/hard limits with n_val=100 (soft={r_nval['soft_limit']}, hard={r_nval['hard_limit']}, ratio={r_nval['sqrt_n_val_ratio']})",
            "t10.vb.v6_n_val_scaling",
        )

        # Holdout refresh event in integrity.jsonl resets query count
        time.sleep(0.05)
        append_integrity_event(proj, "holdout_refresh", {"reason": "fresh holdout split v2"})
        r_reset = val_budget_report(proj)
        r_cli = kitlib.sh(
            [PY, "-m", "nnharness.decide", "--val-budget", "--root", str(proj), "--json"],
            cwd=KIT, env={"PYTHONPATH": str(KIT / "src")},
        )
        s.check(
            r_reset["queries"] == 0 and r_reset["status"] == "low"
            and r_cli.returncode == 0 and json.loads(r_cli.stdout)["status"] == "low",
            f"holdout_refresh resets val_budget_report cleanly (queries={r_reset['queries']}, status={r_reset['status']})",
            "t10.vb.refresh_reset",
        )


def test_guard_signing_key_rule(s: kitlib.Suite) -> None:
    print("== 4. Guard Rule G-SIGNING-KEY (blocks private keys & signing, allows verify) ==")
    s.check(
        "G-SIGNING-KEY" in RULE_CATALOG
        and RULE_CATALOG["G-SIGNING-KEY"][0] == "security"
        and RULE_CATALOG["G-SIGNING-KEY"][1] is False
        and "G-SIGNING-KEY" not in ROUTINE_RULE_IDS
        and classify_reason("Accesses a signing private key file ('keys/verifier_ed25519').") == "G-SIGNING-KEY"
        and classify_reason("Invoking attestation signing (`nn sign`) is reserved for the human.") == "G-SIGNING-KEY",
        "RULE_CATALOG & classify_reason register non-routine security rule G-SIGNING-KEY",
        "t10.guard.catalog",
    )

    with kitlib.temp_project(prefix="nn-t10-guard-") as proj:
        keys_dir = proj / "keys"
        keys_dir.mkdir()
        priv = keys_dir / "nnharness_verifier_ed25519"
        pub = keys_dir / "nnharness_verifier_ed25519.pub"
        skey = keys_dir / "signing_key"
        allowed = keys_dir / "allowed_signers"
        priv.write_text("PRIVATE\n", encoding="utf-8")
        pub.write_text("ssh-ed25519 AAAA verifier@nnharness\n", encoding="utf-8")
        skey.write_text("PRIVATE2\n", encoding="utf-8")
        allowed.write_text("verifier@nnharness ssh-ed25519 AAAA\n", encoding="utf-8")
        beacon = proj / ".claude/state/t10_beacon.jsonl"

        # File tools: Read/Write/Edit on private keys -> DENY + G-SIGNING-KEY; Read on .pub / allowed_signers -> ALLOW
        file_blocks = [
            _run_guard(proj, "Read", {"file_path": str(priv)}, beacon_path=beacon),
            _run_guard(proj, "Write", {"file_path": str(priv), "content": "x"}, beacon_path=beacon),
            _run_guard(proj, "Edit", {"file_path": str(skey), "old_string": "PRIVATE2", "new_string": "X"}, beacon_path=beacon),
            _run_guard(proj, "Read", {"file_path": str(skey)}, beacon_path=beacon),
        ]
        file_allows = [
            _run_guard(proj, "Read", {"file_path": str(pub)}, beacon_path=beacon),
            _run_guard(proj, "Read", {"file_path": str(allowed)}, beacon_path=beacon),
        ]
        s.check(
            all(dec == "deny" and "G-SIGNING-KEY" in rids for dec, _, _, rids in file_blocks)
            and all(dec == "allow" for dec, _, _, _ in file_allows),
            "nn_guard denies Read/Edit/Write on *_ed25519 & signing_key while allowing .pub and allowed_signers",
            "t10.guard.file_tools",
        )

        # Bash signing commands & private key reads -> DENY + G-SIGNING-KEY
        bash_blocks = [
            "cat keys/nnharness_verifier_ed25519",
            "cat keys/signing_key",
            "nn sign attestation.json --key keys/mykey",
            "nnharness sign sign attestation.json --key keys/mykey",
            "nnharness sign keygen --out /tmp/k",
            "expctl sign attestation.json --key keys/mykey",
            "python .claude/skills/nn-training/scripts/expctl.py sign attestation.json --key keys/mykey",
            "python src/nnharness/signing.py sign attestation.json --key keys/mykey",
            "python src/nnharness/signing.py keygen --out /tmp/k",
            "python -m nnharness.signing sign attestation.json --key keys/mykey",
            "python -m nnharness.signing keygen --out /tmp/k",
            "ssh-keygen -Y sign -f keys/mykey -n nnharness.attestation/v1 attestation.json",
            "ssh-keygen -Ysign -f keys/mykey -n nnharness.attestation/v1 attestation.json",
            "ssh-keygen -Y \"sign\" -f keys/mykey -n nnharness.attestation/v1 attestation.json",
            "ssh-keygen -Y\"sign\" -f keys/mykey -n nnharness.attestation/v1 attestation.json",
            "nn finalize --dry-run --sign-key keys/mykey",
            "nnharness finalize --dry-run --sign-key keys/mykey",
            "python -c \"from nnharness.signing import sign_file; sign_file('attestation.json', 'k')\"",
            "python -c \"from nnharness.signing import generate_keypair; generate_keypair('/tmp/k')\"",
            "python -c \"from nnharness.finalize import finalize_campaign; finalize_campaign('.', sign_key='/tmp/k')\"",
        ]
        bash_allows = [
            "nn verify --signature attestation.json.sig --allowed-signers keys/allowed_signers",
            "nnharness verify --signature attestation.json.sig --allowed-signers keys/allowed_signers",
            "python .claude/skills/nn-training/scripts/expctl.py verify --signature attestation.json.sig",
            "python src/nnharness/signing.py verify attestation.json --signature attestation.json.sig --allowed-signers keys/allowed_signers",
            "python -m nnharness.signing verify attestation.json --signature attestation.json.sig --allowed-signers keys/allowed_signers",
            "ssh-keygen -Y verify -f keys/allowed_signers -I verifier@nnharness -n nnharness.attestation/v1 -s attestation.json.sig",
            "cat keys/nnharness_verifier_ed25519.pub",
            "cat keys/allowed_signers",
        ]
        b_block_res = [(c, _run_guard(proj, "Bash", {"command": c}, beacon_path=beacon)) for c in bash_blocks]
        b_allow_res = [(c, _run_guard(proj, "Bash", {"command": c}, beacon_path=beacon)) for c in bash_allows]
        ro_sign = _run_guard(proj, "Bash", {"command": "nn sign attestation.json --key k"}, readonly=True, beacon_path=beacon)[0]
        ro_ver = _run_guard(proj, "Bash", {"command": "nn verify --signature attestation.json.sig"}, readonly=True, beacon_path=beacon)[0]
        s.check(
            all(dec == "deny" and "G-SIGNING-KEY" in rids for _, (dec, _, _, rids) in b_block_res)
            and all(dec == "allow" for _, (dec, _, _, _) in b_allow_res)
            and ro_sign == "deny" and ro_ver == "allow",
            "nn_guard denies all signing/private-key Bash commands (incl. -Ysign, finalize_campaign sign_key=, generate_keypair) while allowing verify",
            "t10.guard.bash_signing",
        )

        # C1 regression: `nnharness` CLI alias covered by EVERY _NN_CMD & KILL rule
        cfg_p = proj / ".claude/nn-training.json"
        cfg_obj = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg_obj["sealed_paths"] = ["data/test/**"]
        cfg_p.write_text(json.dumps(cfg_obj, indent=2), encoding="utf-8")
        c1_asks = [
            ("nnharness finalize --create-pr", "G-FINALIZE-PR"),
            ("nnharness final-eval --run r1", "G-FINAL-EVAL-DIRECT"),
            ("nnharness freeze", "G-FREEZE"),
            ("nnharness audit-splits", None),
            ("nnharness loop start demo", None),
            ("nnharness stop r1", "G-KILL-LIVE"),
            ("nnharness --root . stop r1", "G-KILL-LIVE"),
        ]
        c1_ask_res = [(cmd, rid, _run_guard(proj, "Bash", {"command": cmd}, beacon_path=beacon)) for cmd, rid in c1_asks]
        c1_ro_launch = _run_guard(proj, "Bash", {"command": "nnharness launch --name x -- python t.py"}, agent_type="experiment-reviewer", beacon_path=beacon)
        c1_ro_ui = _run_guard(proj, "Bash", {"command": "nnharness ui --interactive"}, agent_type="experiment-reviewer", beacon_path=beacon)
        s.check(
            all(dec == "ask" and (rid is None or rid in rids) for _, rid, (dec, _, _, rids) in c1_ask_res)
            and c1_ro_launch[0] == "deny" and "G-RO-MUTATE" in c1_ro_launch[3]
            and c1_ro_ui[0] == "deny"
            and classify_reason("nnharness finalize --create-pr") == "G-FINALIZE-PR"
            and classify_reason("nnharness sign att.json") == "G-SIGNING-KEY",
            "C1 regression: nnharness CLI alias enforces finalize/final-eval/freeze/audit-splits/loop/stop/RO launch & ui",
            "t10.guard.c1_nnharness_alias",
        )

        # H2 regression: read-only subagents deny quoted subcommands while allowing benign quoted grep
        h2_ro_denies = [
            _run_guard(proj, "Bash", {"command": "nn 'launch' --name x -- python t.py"}, agent_type="experiment-reviewer", beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "nnharness 'launch' --name x -- python t.py"}, agent_type="experiment-reviewer", beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "nn 'ui' --interactive"}, agent_type="experiment-reviewer", beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "nn 'ui' --port 8765"}, agent_type="experiment-reviewer", beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "nn 'ui' --export out.html"}, agent_type="experiment-reviewer", beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "nn 'finalize' --dry-run"}, agent_type="experiment-reviewer", beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "nn 'sign' sign att.json --key /tmp/k"}, readonly=True, beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "nnharness 'sign' keygen --out /tmp/k"}, readonly=True, beacon_path=beacon),
        ]
        h2_ro_allows = [
            _run_guard(proj, "Bash", {"command": 'grep "nn launch" README.md'}, agent_type="experiment-reviewer", beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": 'grep "kill" train.log'}, agent_type="experiment-reviewer", beacon_path=beacon),
        ]
        s.check(
            all(dec == "deny" for dec, _, _, _ in h2_ro_denies)
            and all(dec == "allow" for dec, _, _, _ in h2_ro_allows),
            "H2 regression: read-only subagent denies quoted nn/nnharness subcommands while allowing quoted grep",
            "t10.guard.h2_ro_quoted",
        )

        # M1 regression: main session DENYs nn/nnharness/webui --interactive, ASKs plain ui server, ALLOWs --export/--help
        m1_denies = [
            _run_guard(proj, "Bash", {"command": "nn ui --interactive --port 8765"}, beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "nnharness ui --interactive"}, beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "nn 'ui' '--interactive'"}, beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "expctl ui --interactive"}, beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "python -m nnharness.webui --interactive"}, beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "python -c \"from nnharness.webui import create_server; create_server('.', interactive=True)\""}, beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "nn ui --interactive --export out.html"}, beacon_path=beacon),
        ]
        m1_asks = [
            _run_guard(proj, "Bash", {"command": "nn ui --port 8765"}, beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "nnharness ui --port 8765"}, beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "expctl ui --port 8765"}, beacon_path=beacon),
        ]
        m1_allows = [
            _run_guard(proj, "Bash", {"command": "nn ui --export out.html"}, beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "nnharness ui --export out.html"}, beacon_path=beacon),
            _run_guard(proj, "Bash", {"command": "nn ui --help"}, beacon_path=beacon),
        ]
        s.check(
            all(dec == "deny" and "G-SIGNING-KEY" in rids for dec, _, _, rids in m1_denies)
            and all(dec == "ask" for dec, _, _, _ in m1_asks)
            and all(dec == "allow" for dec, _, _, _ in m1_allows),
            "M1 regression: main session DENYs --interactive (G-SIGNING-KEY), ASKs plain ui server, ALLOWs --export/--help",
            "t10.guard.m1_ui_interactive",
        )


def main() -> int:
    s = kitlib.Suite("tier10_v4_epistemic_signing")
    test_openssh_ed25519_signing(s)
    test_e_value_and_adjusted_margin(s)
    test_val_budget_report(s)
    test_guard_signing_key_rule(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
