#!/usr/bin/env python3
"""Tier 18 verification tests (v7.0.0 Pillar 6 & 7B — Compliance, Run Capsules, v6_golden & Dec-2026 Recipes):
1. `src/nnharness/compliance.py`:
   - `build_data_manifest()`: order-independent sorted binary SHA-256 Merkle commitments (NEVER XOR),
     distinct code/data/model-weight licenses, synthetic provenance, salted PII-free guarantees
     (zero raw PII persisted), and `integrity.jsonl` anchoring.
   - `evaluate_compliance_scorecard()`: ISO/IEC 42001, OWASP AISVS, HarnessRisk 6 operational phases,
     and RH-Detect reward-hacking defense checklist.
   - `export_capsule()` & `verify_capsule()`: self-contained `.tar.gz` and directory Run Capsules,
     100% offline verification, 1-byte tamper failure, tar-slip rejection, mechanical PII/secret scrubbing
     + verifier rejection of raw PII/secrets, and OpenSSH Ed25519 `nnharness.capsule/v1` signing with
     cross-namespace replay rejection.
2. Frozen backward-compatibility fixture (`tests/fixtures/ledgers/v6_golden/`):
   - Verified strictly read-only in-place without mutating a single byte.
3. Ecosystem & Dec-2026 consolidated recipes:
   - `recipes/harbor/harbor_adapter.py`: OpenEnv 0.13.0 bidirectional round-trip (`openenv.yaml` +
     runnable WebSocket `reset()/step()/state()` contract + companion Harbor `task.toml`).
   - `recipes/pretrain/`: TE 2.21.0 (`UE5M3` NVFP4, SM120/121 RHT, `nvidia-cutlass-dsl>=4.8.0`),
     CompleteP / Complete(d)P / Complete Scion + Dion3 / MuonH checks, opt-in Zephon 0.2.1 Trial check.
   - `recipes/rlvr/`: `trl>=1.18.1` / `verl>=0.9.1` / Unsloth boundary, RL-audit (`arXiv:2610.28027`)
     denominator / KL non-negativity / response-mask checks, Detent/FlashInfer batch-invariance check.
   - `recipes/tabular-ts/license_guard.py`: AGPL (`albumentationsx`, `deepchecks`), BSL (`lakefs>=1.87.0`),
     and NC (`tabpfn-2.5/3/3.5`) commercial blocks + clean delegation/fallback.
   - `recipes/cluster/`: Kueue 0.21.0, OpenTofu 1.13.5 (refusing BUSL Terraform), and Apptainer 1.6.0
     declarative blueprints with strict root/privileged/secret-mount refusal.

Stdlib only (Python 3.8+). Run directly: python tests/test_tier18_v7_compliance_recipes.py
"""
from __future__ import annotations

import ast
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Dict

TESTS_DIR = Path(__file__).resolve().parent
KIT = TESTS_DIR.parent
PY = sys.executable
SRC_DIR = KIT / "src"

for _p in (
    TESTS_DIR,
    SRC_DIR,
    KIT / "recipes" / "harbor",
    KIT / "recipes" / "pretrain",
    KIT / "recipes" / "rlvr",
    KIT / "recipes" / "tabular-ts",
    KIT / "recipes" / "cluster",
):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import check_preflight  # noqa: E402
import check_tito_parity  # noqa: E402
import cluster_blueprints  # noqa: E402
import harbor_adapter  # noqa: E402
import kitlib  # noqa: E402
import license_guard  # noqa: E402
from nnharness import audit_stack, compliance, integrity, signing  # noqa: E402


def _load_py_module(path: Path, mod_name: str) -> Any:
    spec = importlib.util.spec_from_file_location(mod_name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_data_manifest_merkle_and_pii_safety(s: kitlib.Suite) -> None:
    print("== 1. PII-Safe Order-Independent Merkle Data Manifests ==")
    with kitlib.temp_project(prefix="nn-t18-dm-") as proj:
        fr = kitlib.expctl(proj, "freeze", "--note", "dm-base")
        assert fr.returncode == 0

        data_dir = proj / "data"
        data_dir.mkdir(exist_ok=True)
        # Plant synthetic PII inside input records (must NEVER appear in manifest!)
        pii_email = "alice.patient@hospital.org"
        pii_ssn = "123-45-6789"
        pii_phone = "415-555-0199"
        rec_a = {"id": 1, "email": pii_email, "ssn": pii_ssn, "label": 1}
        rec_b = {"id": 2, "phone": pii_phone, "text": "clean row", "label": 0}
        rec_c = {"id": 3, "text": "third row", "label": 1}

        f_order1 = data_dir / "train_a.jsonl"
        f_order2 = data_dir / "train_b.jsonl"
        f_val = data_dir / "val.csv"
        f_order1.write_text(
            json.dumps(rec_a) + "\n" + json.dumps(rec_b) + "\n" + json.dumps(rec_c) + "\n",
            encoding="utf-8",
        )
        # Permute BOTH line order and JSON key order
        f_order2.write_text(
            json.dumps(rec_c, sort_keys=False) + "\n"
            + json.dumps({"label": 1, "ssn": pii_ssn, "email": pii_email, "id": 1}) + "\n"
            + json.dumps({"label": 0, "text": "clean row", "phone": pii_phone, "id": 2}) + "\n",
            encoding="utf-8",
        )
        f_val.write_text("id,y\n10,0.5\n11,0.9\n", encoding="utf-8")

        m1 = compliance.build_data_manifest(
            proj,
            {"train": "data/train_a.jsonl", "val": "data/val.csv"},
            code_license="Apache-2.0",
            data_license="ODC-By-1.0",
            model_weight_license="Llama-3-Community",
            synthetic_meta={
                "generator": "teacher-v7",
                "prompt": "Generate synthetic math pairs",
                "terms_url": "https://example.org/terms",
                "share": 0.25,
            },
            pii_salt="org-secret-salt-2026",
            out_path=proj / "experiments" / "data_manifest.json",
        )
        # Reversed split insertion order + shuffled train_b.jsonl must match root Merkle identically!
        m2 = compliance.build_data_manifest(
            proj,
            {"val": "data/val.csv", "train": "data/train_b.jsonl"},
            code_license="Apache-2.0",
            data_license="ODC-By-1.0",
            model_weight_license="Llama-3-Community",
            pii_salt="org-secret-salt-2026",
            out_path=proj / "experiments" / "data_manifest_perm.json",
        )

        # Non-XOR verification: duplicate record [A, A] MUST NOT cancel out to empty Merkle root
        f_dup = data_dir / "dup.jsonl"
        f_empty = data_dir / "empty.jsonl"
        f_dup.write_text(json.dumps(rec_a) + "\n" + json.dumps(rec_a) + "\n", encoding="utf-8")
        f_empty.write_text("", encoding="utf-8")
        m_dup = compliance.build_data_manifest(proj, {"train": "data/dup.jsonl"}, out_path=proj / "experiments" / "dm_dup.json")
        m_emp = compliance.build_data_manifest(proj, {"train": "data/empty.jsonl"}, out_path=proj / "experiments" / "dm_emp.json")

        raw_manifest = (proj / "experiments" / "data_manifest.json").read_text(encoding="utf-8")
        man_obj = m1["manifest"]
        no_raw_pii = (
            pii_email not in raw_manifest
            and pii_ssn not in raw_manifest
            and pii_phone not in raw_manifest
            and "org-secret-salt-2026" not in raw_manifest
            and "Generate synthetic math pairs" not in raw_manifest
        )
        chain_txt = (proj / ".claude" / "state" / "integrity.jsonl").read_text(encoding="utf-8")
        vi = integrity.verify_integrity(proj, json.loads((proj / ".claude" / "nn-training.json").read_text(encoding="utf-8")))

        s.check(
            m1["ok"] and m2["ok"]
            and m1["root_merkle_sha256"] == m2["root_merkle_sha256"]
            and m1["manifest"]["splits"]["train"]["merkle_sha256"] == m2["manifest"]["splits"]["train"]["merkle_sha256"]
            and m_dup["root_merkle_sha256"] != m_emp["root_merkle_sha256"]
            and man_obj["pii_mode"] == "salted_commitment_only"
            and man_obj["licenses"]["code_license"] == "Apache-2.0"
            and man_obj["licenses"]["data_license"] == "ODC-By-1.0"
            and man_obj["licenses"]["model_weight_license"] == "Llama-3-Community"
            and man_obj["synthetic_data"]["enabled"] is True
            and len(man_obj["synthetic_data"]["prompt_hash"]) == 64
            and no_raw_pii
            and m1["anchored_in_integrity"] is True
            and '"data_manifest"' in chain_txt
            and vi["ok"] is True,
            "build_data_manifest produces order-independent non-XOR Merkle roots, distinct licenses, synthetic provenance, 0 raw PII, and integrity.jsonl anchor",
            "t18.compliance.data_manifest",
        )

        # CLI smoke check for main_data_manifest
        cli_out = proj / "experiments" / "cli_dm.json"
        rc_cli = compliance.main_data_manifest([
            "--root", str(proj),
            "--split", "train=data/train_a.jsonl",
            "--data-license", "CC-BY-4.0",
            "--model-weight-license", "Apache-2.0",
            "--out", str(cli_out),
            "--json",
        ])
        s.check(
            rc_cli == 0 and cli_out.is_file(),
            "main_data_manifest CLI writes validated manifest cleanly",
            "t18.compliance.data_manifest_cli",
        )


def test_scorecard_and_run_capsules(s: kitlib.Suite) -> None:
    print("== 2. ISO 42001 / OWASP AISVS / HarnessRisk Scorecard & Run Capsules ==")
    with kitlib.temp_project(prefix="nn-t18-cap-") as proj:
        # Configure rich harness settings so all scorecard controls can be verified
        cfg_p = proj / ".claude" / "nn-training.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg["frozen_paths"] = ["eval.py"]
        cfg["sealed_paths"] = ["data/sealed/**"]
        cfg["val_eval_budget"] = 20
        cfg["evaluator"] = {"command": ["{python}", "eval.py"]}
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        (proj / "eval.py").write_text("print('{\"score\": 0.91}')\n", encoding="utf-8")
        kitlib.git(proj, "add", "-A")
        kitlib.git(proj, "commit", "-q", "-m", "configure compliance fixture")

        fr = kitlib.expctl(proj, "freeze", "--note", "capsule-base")
        assert fr.returncode == 0

        # Populate supporting evidence: data_manifest, audit-stack, grader-vaccine, closure, and a run with planted PII
        (proj / "data").mkdir(exist_ok=True)
        (proj / "data" / "train.jsonl").write_text('{"x": 1}\n{"x": 2}\n', encoding="utf-8")
        compliance.build_data_manifest(proj, {"train": "data/train.jsonl"}, data_license="MIT", model_weight_license="Apache-2.0")

        state_dir = proj / ".claude" / "state"
        (state_dir / "audit-stack.json").write_text(json.dumps({"ok": True, "policy": "commercial"}), encoding="utf-8")
        (state_dir / "grader-vaccine.json").write_text(json.dumps({"ok": True, "probes_passed": 7}), encoding="utf-8")
        (state_dir / "closure.json").write_text(json.dumps({"schema": "nnharness.closure/v1", "closure_sha256": "abc123"}), encoding="utf-8")

        run_dir = proj / "runs" / "r_cap_1"
        run_dir.mkdir(parents=True, exist_ok=True)
        # Plant raw PII & secret inside manifest metadata to confirm mechanical scrubbing on export
        planted_secret = "sk-proj-" + "AABBCCDD11223344EEFF"
        (run_dir / "manifest.json").write_text(
            json.dumps({
                "schema": "expctl.manifest/v2",
                "run_id": "r_cap_1",
                "notes": f"contact bob.owner@company.com ssn 987-65-4321 token {planted_secret}",
            }, indent=2) + "\n",
            encoding="utf-8",
        )

        # 2a. Automated scorecard check (4 frameworks, 17 controls)
        sc = compliance.evaluate_compliance_scorecard(proj, cfg)
        fws = sc["frameworks"]
        s.check(
            sc["ok"] is True
            and sc["passed_checks"] == sc["total_checks"]
            and set(fws.keys()) == {"iso_42001", "owasp_aisvs", "harness_risk", "rh_detect"}
            and len(fws["iso_42001"]["checks"]) == 3
            and len(fws["owasp_aisvs"]["checks"]) == 4
            and len(fws["harness_risk"]["checks"]) == 6
            and len(fws["rh_detect"]["checks"]) == 4,
            f"evaluate_compliance_scorecard passes all 4 frameworks ({sc['passed_checks']}/{sc['total_checks']}, {sc['score_pct']}%)",
            "t18.compliance.scorecard",
        )

        # 2b. Export .tar.gz Run Capsule + offline verify + mechanical PII/secret scrub check
        cap_tar = proj.parent / "run_capsule.tar.gz"
        exp = compliance.export_capsule(proj, cap_tar, run_id="r_cap_1")
        ver = compliance.verify_capsule(cap_tar)
        with tarfile.open(cap_tar, "r:gz") as tf:
            names = tf.getnames()
            repro_txt = tf.extractfile("REPRODUCE.md").read().decode("utf-8")  # type: ignore[union-attr]
            man_in_tar = tf.extractfile("runs/r_cap_1/manifest.json").read().decode("utf-8")  # type: ignore[union-attr]
        scrubbed_ok = (
            "bob.owner@company.com" not in man_in_tar
            and "987-65-4321" not in man_in_tar
            and planted_secret not in man_in_tar
            and "[REDACTED_PII_EMAIL]" in man_in_tar
            and "[REDACTED_PII_SSN]" in man_in_tar
            and "[REDACTED_SECRET]" in man_in_tar
        )
        s.check(
            exp["ok"] is True and ver["ok"] is True
            and ver["chain_ok"] is True and ver["pii_clean"] is True
            and ver["files_verified"] >= 6
            and "capsule_manifest.json" in names and "scorecard.json" in names and "REPRODUCE.md" in names
            and "Specify" in repro_txt and "Execute" in repro_txt and "Preserve" in repro_txt
            and scrubbed_ok,
            f"export_capsule (.tar.gz) + offline verify_capsule pass with {ver['files_verified']} verified files and mechanical PII/secret scrubbing",
            "t18.compliance.capsule_tar_roundtrip",
        )

        # 2c. 1-byte tamper detection in directory capsule + raw PII rejection in verify_capsule
        cap_dir = proj.parent / "run_capsule_dir"
        exp_d = compliance.export_capsule(proj, cap_dir, run_id="r_cap_1")
        ver_d_ok = compliance.verify_capsule(cap_dir)
        # Flip 1 byte in REPRODUCE.md -> MUST FAIL sha256_mismatch
        rp = cap_dir / "REPRODUCE.md"
        orig_rp = rp.read_bytes()
        rp.write_bytes(orig_rp[:-1] + (b"X" if orig_rp[-1:] != b"X" else b"Y"))
        ver_d_tamper = compliance.verify_capsule(cap_dir)
        rp.write_bytes(orig_rp)
        # Plant raw PII into REPRODUCE.md AND recompute its manifest hash -> verify_capsule MUST STILL FAIL pii_clean=False!
        poisoned_rp = orig_rp + b"\nLeaked email: leak@evil.org\n"
        rp.write_bytes(poisoned_rp)
        cm_p = cap_dir / "capsule_manifest.json"
        cm = json.loads(cm_p.read_text(encoding="utf-8"))
        import hashlib
        cm["files"]["REPRODUCE.md"] = {"sha256": hashlib.sha256(poisoned_rp).hexdigest(), "size": len(poisoned_rp)}
        cm_p.write_text(json.dumps(cm, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        ver_d_pii = compliance.verify_capsule(cap_dir)

        # 2d. Tar-slip traversal archive MUST be rejected without extracting outside temp dir
        slip_tar = proj.parent / "evil_slip.tar.gz"
        with tarfile.open(slip_tar, "w:gz") as tf:
            ti = tarfile.TarInfo(name="../../escaped_pwn.txt")
            payload = b"pwned"
            ti.size = len(payload)
            tf.addfile(ti, io.BytesIO(payload))
        ver_slip = compliance.verify_capsule(slip_tar)

        s.check(
            exp_d["ok"] and ver_d_ok["ok"]
            and (not ver_d_tamper["ok"]) and any("sha256_mismatch" in i for i in ver_d_tamper["issues"])
            and (not ver_d_pii["ok"]) and (ver_d_pii["pii_clean"] is False)
            and (not ver_slip["ok"]) and any("tar_slip_rejected" in i for i in ver_slip["issues"])
            and not (proj.parent / "escaped_pwn.txt").exists(),
            "verify_capsule catches 1-byte tamper, raw PII markers even with updated manifest hashes, and tar-slip traversal",
            "t18.compliance.capsule_tamper_pii_tarslip",
        )

        # 2e. Ed25519 signing under nnharness.capsule/v1 + cross-namespace rejection (when ssh-keygen available)
        if shutil.which("ssh-keygen"):
            kp = signing.generate_keypair(proj.parent / "cap_keys", identity="auditor@nnharness", overwrite=True)
            priv = Path(kp["private_key"])
            allowed = Path(kp["allowed_signers"])

            signed_tar = proj.parent / "signed_capsule.tar.gz"
            exp_s = compliance.export_capsule(proj, signed_tar, run_id="r_cap_1", sign_key=priv, identity="auditor@nnharness")
            ver_s_ok = compliance.verify_capsule(signed_tar, allowed_signers=allowed, identity="auditor@nnharness")

            # Cross-namespace replay test: sign capsule_manifest.json under nnharness.attestation/v1 instead of capsule/v1
            signed_dir = proj.parent / "signed_capsule_dir"
            compliance.export_capsule(proj, signed_dir, run_id="r_cap_1")
            signing.sign_file(
                signed_dir / "capsule_manifest.json",
                priv,
                namespace=signing.DEFAULT_NAMESPACE,  # wrong namespace!
                identity="auditor@nnharness",
            )
            ver_wrong_ns = compliance.verify_capsule(signed_dir, allowed_signers=allowed, identity="auditor@nnharness")

            s.check(
                exp_s["ok"] and ver_s_ok["ok"] and ver_s_ok["signature_verified"] is True
                and (not ver_wrong_ns["ok"]) and ver_wrong_ns["signature_verified"] is False,
                "Run Capsule Ed25519 signature passes under nnharness.capsule/v1 and rejects cross-namespace attestation/v1 replay",
                "t18.compliance.capsule_signing_ns",
            )

        # 2f. Regression #6: email operator in audit_stack.add_waiver() -> export_capsule() -> verify_capsule()
        w_res = audit_stack.add_waiver(
            proj,
            rule_id="LIC-AGPL-ALBUMENTATIONSX",
            reason="approved internal benchmark waiver",
            expires="2099-01-01",
            operator="alice@company.com",
        )
        chain_after_waiver = (proj / ".claude" / "state" / "integrity.jsonl").read_text(encoding="utf-8")
        cap_waiver = proj.parent / "waiver_email_capsule.tar.gz"
        exp_w = compliance.export_capsule(proj, cap_waiver, run_id="r_cap_1")
        ver_w = compliance.verify_capsule(cap_waiver)
        cap_blob_parts = []
        with tarfile.open(cap_waiver, "r:gz") as tf:
            for member in tf.getmembers():
                if member.isfile():
                    fh = tf.extractfile(member)
                    if fh is not None:
                        cap_blob_parts.append(fh.read().decode("utf-8", errors="replace"))
        cap_all_text = "\n".join(cap_blob_parts)
        s.check(
            w_res.get("ok") is True
            and exp_w.get("ok") is True
            and not (exp_w.get("warnings") or [])
            and ver_w.get("ok") is True
            and ver_w.get("chain_ok") is True
            and ver_w.get("integrity_chain_ok") is True
            and ver_w.get("pii_clean") is True
            and "alice@company.com" not in chain_after_waiver
            and "alice@company.com" not in cap_all_text,
            "add_waiver(operator='alice@company.com') -> export_capsule() -> verify_capsule() keeps integrity chain intact with zero raw email PII",
            "t18.compliance.waiver_email_capsule_e2e",
        )

        # 2g. Regression #6b: legacy integrity.jsonl with raw PII is preserved byte-for-byte (never corrupting hash chain) with explicit warning
        integrity.append_integrity_event(
            proj,
            "legacy_note",
            {"note": "legacy operator legacy.user@example.org"},
        )
        orig_chain_bytes = (proj / ".claude" / "state" / "integrity.jsonl").read_bytes()
        cap_legacy = proj.parent / "legacy_pii_capsule.tar.gz"
        exp_leg = compliance.export_capsule(proj, cap_legacy, run_id="r_cap_1")
        ver_leg = compliance.verify_capsule(cap_legacy)
        with tarfile.open(cap_legacy, "r:gz") as tf:
            bundled_chain_bytes = tf.extractfile("integrity.jsonl").read()  # type: ignore[union-attr]
            bundled_sc = json.loads(tf.extractfile("scorecard.json").read().decode("utf-8"))  # type: ignore[union-attr]
        s.check(
            exp_leg.get("ok") is True
            and bundled_chain_bytes == orig_chain_bytes
            and any("integrity.jsonl" in w for w in (exp_leg.get("warnings") or []))
            and any("integrity.jsonl" in w for w in (bundled_sc.get("warnings") or []))
            and ver_leg.get("chain_ok") is True
            and ver_leg.get("integrity_chain_ok") is True
            and ver_leg.get("pii_clean") is False
            and ver_leg.get("ok") is False,
            "export_capsule preserves legacy integrity.jsonl byte-for-byte with warning instead of breaking SHA-256 chain; verify_capsule reports chain_ok=True, pii_clean=False",
            "t18.compliance.legacy_chain_pii_preserved",
        )


def test_v6_golden_backward_compat(s: kitlib.Suite) -> None:
    print("== 3. Frozen v6.0.3 Golden Ledger Backward Compatibility ==")
    v6_dir = KIT / "tests" / "fixtures" / "ledgers" / "v6_golden"
    before_files: Dict[str, str] = {}
    if v6_dir.is_dir():
        for p in sorted(x for x in v6_dir.rglob("*") if x.is_file()):
            before_files[p.relative_to(v6_dir).as_posix()] = integrity.sha256_file(p)

    cfg = json.loads((v6_dir / ".claude" / "nn-training.json").read_text(encoding="utf-8"))
    vi = integrity.verify_integrity(v6_dir, cfg)
    vt = integrity.verify_trajectory(v6_dir)
    sc = compliance.evaluate_compliance_scorecard(v6_dir, cfg)

    with tempfile.TemporaryDirectory(prefix="nn-t18-v6cap-") as td:
        cap_p = Path(td) / "v6_golden.tar.gz"
        exp = compliance.export_capsule(v6_dir, cap_p, run_id="r_v6")
        ver = compliance.verify_capsule(cap_p)

    after_files: Dict[str, str] = {
        p.relative_to(v6_dir).as_posix(): integrity.sha256_file(p)
        for p in sorted(x for x in v6_dir.rglob("*") if x.is_file())
    }
    s.check(
        v6_dir.is_dir()
        and len(before_files) >= 6
        and vi["ok"] is True and vi["claims_checked"] == 1
        and vt["ok"] is True and vt["tampered"] is False and vt["runs_checked"] == 1
        and sc["frameworks"]["iso_42001"]["checks"][1]["passed"] is True
        and sc["frameworks"]["iso_42001"]["checks"][2]["passed"] is True
        and exp["ok"] is True and ver["ok"] is True and ver["chain_ok"] is True
        and before_files == after_files,
        f"Frozen v6.0.3 golden fixture passes verify_integrity, verify_trajectory, scorecard & capsule export/verify with 0 mutations ({len(before_files)} files intact)",
        "t18.compat.v6_golden_readonly",
    )


def test_openenv_and_dec2026_recipes(s: kitlib.Suite) -> None:
    print("== 4. OpenEnv 0.13.0 <-> Harbor & Dec-2026 Consolidated Recipe Upgrades ==")
    # 4a. OpenEnv 0.13.0 bidirectional round-trip + runnable WebSocket reset/step/state contract
    with tempfile.TemporaryDirectory(prefix="nn-t18-openenv-") as td:
        base = Path(td)
        oe_out = base / "openenv_export"
        nn_back = base / "nn_reimported"

        exp_oe = harbor_adapter.export_to_openenv(KIT / "recipes" / "autoresearch", oe_out, task_name="autoresearch-oe")
        val_oe = harbor_adapter.validate_openenv_dir(oe_out)
        val_hb = harbor_adapter.validate_harbor_dir(oe_out)
        imp_oe = harbor_adapter.import_openenv_task(oe_out, nn_back)

        # Execute generated server/openenv_contract.py WebSocket JSON-RPC frames live
        contract_p = oe_out / "server" / "openenv_contract.py"
        ast.parse(contract_p.read_text(encoding="utf-8"), filename=str(contract_p), feature_version=(3, 8))
        cmod = _load_py_module(contract_p, "t18_openenv_contract")
        env = cmod.OpenEnvContract()
        r_reset = json.loads(env.handle_ws_frame(json.dumps({"id": 1, "method": "reset", "params": {"seed": 7}})))
        r_step = json.loads(env.handle_ws_frame(json.dumps({"id": 2, "method": "step", "params": {"action": {"type": "submit", "reward": 0.95}}})))
        r_state = json.loads(env.handle_ws_frame(json.dumps({"id": 3, "method": "state"})))
        r_bad = json.loads(env.handle_ws_frame(json.dumps({"id": 4, "method": "drop_table"})))

        # CLI check for validate-openenv
        r_cli = subprocess.run(
            [PY, str(KIT / "recipes" / "harbor" / "harbor_adapter.py"), "validate-openenv", "--src", str(oe_out), "--json"],
            cwd=str(KIT), capture_output=True, text=True, timeout=30,
        )
        reimp_task = json.loads((nn_back / "nn-training.task.json").read_text(encoding="utf-8"))

        s.check(
            exp_oe["ok"] and val_oe["ok"] and val_hb["ok"] and imp_oe["ok"]
            and val_oe["openenv_version"] == "0.13.0"
            and set(val_oe["rpc_methods"]) >= {"reset", "step", "state"}
            and r_reset["ok"] and r_step["ok"] and r_step["done"] is True and abs(r_step["reward"] - 0.95) < 1e-6
            and r_state["ok"] and r_state["step"] == 1 and r_state["seed"] == 7
            and r_bad["ok"] is False
            and r_cli.returncode == 0
            and reimp_task["upstream"]["format"] == "openenv_0.13",
            "OpenEnv 0.13.0 export -> validate (OpenEnv + Harbor 1.0) -> live WebSocket RPC reset/step/state -> import round-trip passes",
            "t18.recipe.openenv_013_roundtrip",
        )

    # 4b. Pretrain Dec-2026 checks: TE 2.21.0 UE5M3 NVFP4 / SM120-121 RHT / cutlass-dsl>=4.8.0, CompleteP/Scion + Dion3/MuonH, Zephon 0.2.1 Trial
    te_ok = check_preflight.validate_te_221_nvfp4({
        "te_version": "2.21.0",
        "block_scale_format": "UE5M3",
        "sm_arch": "sm120",
        "cutlass_dsl_version": "4.8.0",
        "rht_16x16_wgrad": True,
        "weight_2d_16x16_block": True,
        "stochastic_rounding": "gradients_only",
        "high_precision_linear_pct": 15.0,
    })
    te_bad = check_preflight.validate_te_221_nvfp4({
        "te_version": "2.19.0",
        "block_scale_format": "FP16",
        "sm_arch": "sm120",
        "cutlass_dsl_version": "4.5.0",
        "rht_16x16_wgrad": False,
        "weight_2d_16x16_block": True,
        "stochastic_rounding": "gradients_only",
        "high_precision_linear_pct": 15.0,
    })
    sc_ok = check_preflight.validate_complete_scaling_and_optimizer({
        "scaling_mode": "complete_d_p", "alpha": 0.75, "proxy_depth": 4, "target_depth": 32,
        "qk_norm": True, "optimizer": "dion3", "rms_scale": 0.2, "submatrix_fraction": 0.25, "error_feedback": True,
    })
    sc_scion = check_preflight.validate_complete_scaling_and_optimizer({
        "scaling_mode": "complete_scion", "alpha": 0.8, "proxy_depth": 4, "target_depth": 16,
        "norm_type": "spectral", "spectral_norm_constraint": True, "optimizer": "muonh", "rms_scale": 0.2, "weight_decay": 0.0,
    })
    sc_bad = check_preflight.validate_complete_scaling_and_optimizer({
        "scaling_mode": "complete_p", "alpha": 0.5, "optimizer": "muonh", "weight_decay": 0.1,
        "muon_params": ["lm_head.weight"],
    })
    sample_b = [{"step": 0, "tokens": [1, 2, 3]}, {"step": 1, "tokens": [4, 5, 6]}]
    zeph_ok = check_preflight.smoke_check_zephon_dataloader(
        sample_b, sample_b, world_size_a=2, grad_accum_a=4, micro_bs_a=2,
        world_size_b=4, grad_accum_b=2, micro_bs_b=2,
    )
    zeph_bad = check_preflight.smoke_check_zephon_dataloader(
        sample_b, [{"step": 0, "tokens": [1, 2, 3]}, {"step": 1, "tokens": [9, 9, 9]}],
        world_size_a=2, grad_accum_a=4, micro_bs_a=2,
        world_size_b=4, grad_accum_b=2, micro_bs_b=2,
    )
    r_pre = subprocess.run(
        [PY, str(KIT / "recipes" / "pretrain" / "check_preflight.py"), "--check", "--check-te", "--check-scaling", "--check-zephon"],
        cwd=str(KIT), capture_output=True, text=True, timeout=30,
    )
    s.check(
        te_ok["ok"] and (not te_bad["ok"]) and len(te_bad["issues"]) >= 3
        and sc_ok["ok"] and sc_scion["ok"] and (not sc_bad["ok"])
        and zeph_ok["ok"] and (not zeph_bad["ok"]) and zeph_bad["first_divergent_step"] == 1
        and r_pre.returncode == 0 and json.loads(r_pre.stdout).get("ok") is True,
        "recipes/pretrain validates TE 2.21.0 UE5M3/SM120-RHT/cutlass-dsl>=4.8.0, Complete(d)P/Scion + Dion3/MuonH, and Zephon 0.2.1 Trial elastic dataloader",
        "t18.recipe.pretrain_dec2026",
    )

    # 4c. RLVR Dec-2026 checks: pyproject versions + RL-audit (arXiv:2610.28027) + Detent/FlashInfer batch-invariance
    rlvr_pyproj = (KIT / "recipes" / "rlvr" / "pyproject.toml").read_text(encoding="utf-8")
    k3 = check_tito_parity.schulman_k3_kl([-0.4, -1.2, -0.7], [-0.5, -1.0, -0.6])
    rla_ok = check_tito_parity.audit_rl_objective(
        loss_denominators=[3.0, 2.0],
        kl_values=k3,
        response_masks=[[0, 0, 1, 1, 1], [0, 0, 0, 1, 1]],
        prompt_lengths=[2, 3],
    )
    rla_bad_denom = check_tito_parity.audit_rl_objective(
        loss_denominators=[3.0, 99.0],
        kl_values=k3,
        response_masks=[[0, 0, 1, 1, 1], [0, 0, 0, 1, 1]],
        prompt_lengths=[2, 3],
    )
    rla_bad_kl = check_tito_parity.audit_rl_objective(
        loss_denominators=[3.0, 2.0],
        kl_values=[0.01, -0.25],
        response_masks=[[0, 0, 1, 1, 1], [0, 0, 0, 1, 1]],
        prompt_lengths=[2, 3],
    )
    rla_bad_mask = check_tito_parity.audit_rl_objective(
        loss_denominators=[4.0, 2.0],
        kl_values=k3,
        response_masks=[[0, 1, 1, 1, 1], [0, 0, 0, 1, 1]],
        prompt_lengths=[2, 3],
    )
    bi_ok = check_tito_parity.check_batch_invariance([-0.5, -1.2, -0.3], [-0.5, -1.2, -0.3], tol=0.0)
    bi_bad = check_tito_parity.check_batch_invariance([-0.5, -1.2, -0.3], [-0.5, -1.20001, -0.3], tol=0.0)
    s.check(
        "trl>=1.18.1" in rlvr_pyproj and "verl>=0.9.1" in rlvr_pyproj and "AGPL-3.0" in rlvr_pyproj
        and rla_ok["ok"]
        and (not rla_bad_denom["ok"]) and (not rla_bad_denom["denominator_consistent"])
        and (not rla_bad_kl["ok"]) and (not rla_bad_kl["kl_non_negative"])
        and (not rla_bad_mask["ok"]) and (not rla_bad_mask["response_mask_valid"])
        and bi_ok["ok"] and bi_ok["zero_drift"] is True
        and (not bi_bad["ok"]) and bi_bad["first_drift_idx"] == 1,
        "recipes/rlvr updates trl>=1.18.1/verl>=0.9.1/Unsloth notice and enforces RL-audit (arXiv:2610.28027) + Detent/FlashInfer zero-drift checks",
        "t18.recipe.rlvr_dec2026",
    )

    # 4d. Tabular-TS OSPO license_guard (AGPL + BSL + NC commercial blocks + research opt-out)
    lg_clean = license_guard.check_license_compliance(
        ["xgboost-3.4", "chronos-2"],
        packages=["kornia>=0.9.1", "lakefs==1.86.0"],
        commercial=True,
    )
    lg_blocks = license_guard.check_license_compliance(
        ["tabpfn-3.5"],
        packages=["albumentationsx>=2.3.2", "deepchecks", "lakefs>=1.87.0"],
        commercial=True,
    )
    lg_research = license_guard.check_license_compliance(
        ["tabpfn-3.5"],
        packages=["albumentationsx>=2.3.2", "deepchecks", "lakefs>=1.87.0"],
        commercial=False,
    )
    s.check(
        lg_clean["ok"] is True
        and lg_blocks["ok"] is False and len(lg_blocks["violations"]) == 4
        and lg_research["ok"] is True,
        f"recipes/tabular-ts license_guard flags TabPFN-3.5 NC + albumentationsx/deepchecks AGPL + lakefs>=1.87.0 BSL ({len(lg_blocks['violations'])} violations)",
        "t18.recipe.tabular_ospo_guard",
    )


def test_cluster_blueprints_pack(s: kitlib.Suite) -> None:
    print("== 5. Declarative GPU Cluster Blueprint Pack (Kueue 0.21 / OpenTofu 1.13.5 / Apptainer 1.6.0) ==")
    cdir = KIT / "recipes" / "cluster"
    pack_ok = all((cdir / fn).is_file() for fn in ("pyproject.toml", "nn-training.task.json", "README.md", "cluster_blueprints.py"))
    task_doc = json.loads((cdir / "nn-training.task.json").read_text(encoding="utf-8")) if pack_ok else {}

    with tempfile.TemporaryDirectory(prefix="nn-t18-cluster-") as td:
        out_dir = Path(td) / "rendered"
        spec = cluster_blueprints.ClusterBlueprintSpec(
            name="b200-pretrain",
            nodes=4,
            gpus_per_node=8,
            spend_cap_usd=500.0,
            mounts=[cluster_blueprints.ClusterMount(host_path="/data/datasets", container_path="/mnt/data", read_only=True)],
        )
        res = cluster_blueprints.generate_all_blueprints(spec, out_dir=out_dir)
        bp = res.get("blueprints") or {}
        ky = bp.get("kueue_yaml") or ""
        th = bp.get("opentofu_hcl") or ""
        ad = bp.get("apptainer_def") or ""

        kueue_ok = (
            "kind: ClusterQueue" in ky and "kind: TrainJob" in ky
            and 'kueue.x-k8s.io/version: "0.21.0"' in ky
            and "kueue.x-k8s.io/podset-required-topology:" in ky
            and "reclaimWithinCohort: LowerPriority" in ky
            and 'nvidia.com/container-toolkit-min-version: "1.20.2"' in ky
            and "runAsNonRoot: true" in ky and "allowPrivilegeEscalation: false" in ky
            and "NN_SPEND_CAP_USD" in ky and "EXP_RUN_DIR" in ky
        )
        tofu_ok = (
            'required_version = ">= 1.13.5"' in th
            and "encryption {" in th and 'key_provider "pbkdf2"' in th and 'method "aes_gcm"' in th
            and "enforced = true" in th and 'iac_license                      = "MPL-2.0"' in th
            and "nn_spend_cap_usd" in th
        )
        appt_ok = (
            "org.nn-training-harness.apptainer_version 1.6.0" in ad
            and "org.nn-training-harness.license BSD-3-Clause" in ad
            and "org.nn-training-harness.rootless true" in ad
            and "NN_SPEND_CAP_USD=500.00" in ad
            and "HF_HUB_OFFLINE=1" in ad
            and "--containall --no-home --cleanenv" in ad
        )

        # Negative safety & licensing checks
        bad_tf = cluster_blueprints.validate_cluster_spec(cluster_blueprints.ClusterBlueprintSpec(iac_engine="terraform"))
        bad_noenc = cluster_blueprints.validate_cluster_spec(cluster_blueprints.ClusterBlueprintSpec(state_encryption=False))
        bad_root = cluster_blueprints.validate_cluster_spec(cluster_blueprints.ClusterBlueprintSpec(run_as_root=True))
        bad_uid0 = cluster_blueprints.validate_cluster_spec(cluster_blueprints.ClusterBlueprintSpec(run_as_user=0))
        bad_priv = cluster_blueprints.validate_cluster_spec(cluster_blueprints.ClusterBlueprintSpec(privileged=True))
        bad_hnet = cluster_blueprints.validate_cluster_spec(cluster_blueprints.ClusterBlueprintSpec(host_network=True))
        bad_cap = cluster_blueprints.validate_cluster_spec(cluster_blueprints.ClusterBlueprintSpec(add_capabilities=["SYS_ADMIN"]))
        bad_mounts = []
        for mp in ("/etc", "/private/etc/passwd", "/private/var/run/docker.sock", "~/.ssh", "/var/run"):
            e = cluster_blueprints.validate_cluster_spec(
                cluster_blueprints.ClusterBlueprintSpec(
                    mounts=[cluster_blueprints.ClusterMount(host_path=mp, container_path="/mnt/x")]
                )
            )
            if not e:
                bad_mounts.append(mp)

        r_sc = subprocess.run(
            [PY, str(cdir / "cluster_blueprints.py"), "--self-check"],
            cwd=str(KIT), capture_output=True, text=True, timeout=30,
        )
        sc_json = json.loads(r_sc.stdout) if r_sc.returncode == 0 and r_sc.stdout.strip() else {}

        s.check(
            pack_ok and task_doc.get("schema") == "expctl.task/v2"
            and res["ok"] is True and len(res["written"]) == 3
            and kueue_ok and tofu_ok and appt_ok
            and bool(bad_tf) and bool(bad_noenc) and bool(bad_root) and bool(bad_uid0)
            and bool(bad_priv) and bool(bad_hnet) and bool(bad_cap) and len(bad_mounts) == 0
            and r_sc.returncode == 0 and sc_json.get("ok") is True,
            "recipes/cluster generates hardened Kueue 0.21.0, OpenTofu 1.13.5 (refusing BUSL Terraform), and Apptainer 1.6.0 blueprints and blocks all unsafe configs",
            "t18.cluster.blueprints_and_guards",
        )


def main() -> int:
    s = kitlib.Suite("tier18")
    test_data_manifest_merkle_and_pii_safety(s)
    test_scorecard_and_run_capsules(s)
    test_v6_golden_backward_compat(s)
    test_openenv_and_dec2026_recipes(s)
    test_cluster_blueprints_pack(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
