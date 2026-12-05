#!/usr/bin/env python3
"""Tier 15 verification tests for nn-training-harness v7.0.0 Pillar 1 & 3B:
  - Offline Advisory DB (`src/nnharness/data/advisories_2026_12.json`) & `tools/update_advisories.py`
  - Enterprise OSPO 4-Rule License Firewall, ML Stack CVE Scanner, SSRF Guard & Signed Waivers (`audit_stack.py`)
  - Zero-Execution Static Checkpoint Guard, Safetensors Header Validator, Atomic Write & Ledger-Safe GC (`ckpt_guard.py`)

Pure Python 3.8+ stdlib only (zero network calls). Run directly: python tests/test_tier15_v7_audit_ckpt.py
"""
from __future__ import annotations

import collections
import datetime
import json
import os
import pickle
import struct
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402
from nnharness import audit_stack, ckpt_guard, integrity, signing  # noqa: E402

KIT, PY = kitlib.KIT, kitlib.PY


def _make_safetensors(path: Path, header_obj: object, payload: bytes, *, header_len_override: Optional[int] = None) -> Path:
    hdr_bytes = json.dumps(header_obj).encode("utf-8")
    hlen = len(hdr_bytes) if header_len_override is None else int(header_len_override)
    path.write_bytes(struct.pack("<Q", hlen) + hdr_bytes + payload)
    return path


def test_advisory_db_and_updater(s: kitlib.Suite) -> None:
    print("== 1. Offline Advisory Database & tools/update_advisories.py ==")
    db = audit_stack.load_advisory_db()
    cve_ids = {c["id"] for c in db["cves"]}
    lic_ids = {r["id"] for r in db["license_rules"]}
    eol_ids = {r["id"] for r in db["retired"]}
    req_cves = {
        "CVE-2026-53995", "CVE-2026-142248", "CVE-2026-64849", "CVE-2026-2652",
        "CVE-2026-57845", "ADV-LITELLM-1.107.0-STEALER", "GHSA-mwj6-rfh8-7qf4",
        "CVE-2026-24747", "CVE-2025-32434", "BUG-TORCH-2.14-DROPOUT", "ADV-AIOHTTP-2026",
    }
    r_chk = kitlib.sh(
        [PY, str(KIT / "tools/update_advisories.py"), "--check", "--json"],
        cwd=KIT, env={"PYTHONPATH": str(KIT / "src")},
    )
    chk_obj = json.loads(r_chk.stdout) if r_chk.returncode == 0 else {}
    with tempfile.TemporaryDirectory(prefix="nn-t15-adv-") as td:
        ov = Path(td) / "overlay.json"
        out_db = Path(td) / "merged.json"
        ov.write_text(json.dumps({
            "snapshot_date": "2026-12-10",
            "cves": [{
                "id": "CVE-2026-99999",
                "package": "custom-ml-pkg",
                "affected_ranges": [["<1.2.0"]],
                "severity": "high",
                "title": "Custom offline overlay CVE",
                "summary": "Custom test overlay entry",
                "fixed_in": "1.2.0",
                "remediation": "Upgrade custom-ml-pkg>=1.2.0",
            }],
        }), encoding="utf-8")
        r_mrg = kitlib.sh(
            [PY, str(KIT / "tools/update_advisories.py"), "--merge", str(ov), "--out", str(out_db), "--json"],
            cwd=KIT, env={"PYTHONPATH": str(KIT / "src")},
        )
        merged = json.loads(out_db.read_text(encoding="utf-8")) if out_db.is_file() else {}
        s.check(
            db["schema"] == audit_stack.ADVISORY_SCHEMA
            and db["snapshot_date"] == "2026-12-05"
            and req_cves.issubset(cve_ids)
            and len(lic_ids) >= 15
            and len(eol_ids) >= 8
            and r_chk.returncode == 0 and chk_obj.get("ok") is True
            and r_mrg.returncode == 0
            and merged.get("snapshot_date") == "2026-12-10"
            and any(c["id"] == "CVE-2026-99999" for c in merged.get("cves", [])),
            f"bundled advisory DB & update_advisories.py validate and merge custom offline overlays ({len(cve_ids)} CVEs, {len(lic_ids)} license rules, {len(eol_ids)} EOL)",
            "t15.adv.db_and_merge",
        )


def test_cves_lockfiles_and_ssrf(s: kitlib.Suite) -> None:
    print("== 2. ML Stack CVEs, Lockfiles (uv/pylock/pixi), PEP 740, MLflow & SSRF ==")
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="nn-t15-cve-") as td:
        root = Path(td)
        (root / ".claude").mkdir()

        # 1. All critical/high ML stack CVEs caught accurately (including PEP 440 dev & local versions)
        rep_vuln = audit_stack.audit_stack(
            root,
            packages={
                "mlflow": "3.17.9",
                "datasets": "5.1.0",
                "litellm": "1.107.0",
                "hydra-core": "1.4.0.dev5",
                "torch": "2.14.0+cu130",
                "aiohttp": "3.14.4",
            },
            ai_gateway_enabled=True,
            webhooks_enabled=True,
            write_state=False,
        )
        rids_v = {f["rule_id"] for f in rep_vuln["findings"]}
        rep_old_torch = audit_stack.audit_stack(root, packages={"torch": "2.5.1"}, write_state=False)
        rids_t = {f["rule_id"] for f in rep_old_torch["findings"]}
        rep_clean = audit_stack.audit_stack(
            root,
            packages={
                "mlflow": "3.18.0",
                "datasets": "5.2.0",
                "litellm": "1.108.0",
                "hydra-core": "1.3.7",
                "torch": "2.11.0",
                "aiohttp": "3.14.5",
            },
            ai_gateway_enabled=False,
            webhooks_enabled=False,
            write_state=False,
        )
        rep_hydra_dev_ok = audit_stack.audit_stack(root, packages={"hydra-core": "1.4.0.dev10"}, write_state=False)
        s.check(
            not rep_vuln["ok"]
            and {
                "CVE-2026-53995", "CVE-2026-142248", "CVE-2026-64849", "CVE-2026-2652",
                "CVE-2026-57845", "ADV-LITELLM-1.107.0-STEALER", "GHSA-mwj6-rfh8-7qf4",
                "BUG-TORCH-2.14-DROPOUT", "ADV-AIOHTTP-2026",
            }.issubset(rids_v)
            and {"CVE-2025-32434", "CVE-2026-24747"}.issubset(rids_t)
            and rep_clean["ok"] is True
            and rep_hydra_dev_ok["ok"] is True,
            "all 11 ML stack CVEs/bugs trigger on vulnerable pins (incl. dev5 & +cu130) and pass on patched pins",
            "t15.audit.cves_matrix",
        )

        # 2. SSRF validator + MLflow target gate
        ssrf_blocks = [
            "http://169.254.169.254/latest/meta-data/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://10.0.0.5:5000",
            "http://192.168.1.20:5000",
            "http://172.16.0.10:5000",
            "http://[::ffff:169.254.169.254]/",
            "http://2852039166/",  # decimal 169.254.169.254
            "http://127.1:5000",  # 2-part short IPv4 loopback
            "http://169.254.43518/",  # 3-part short IPv4 metadata
            "http://[2002:a9fe:a9fe::1]/",  # 6to4-embedded 169.254.169.254
            "http://100.64.0.1/",  # RFC 6598 CGNAT (EKS/Tailscale/cloud VPC)
            "http://[::ffff:100.64.0.1]/",  # IPv4-mapped RFC 6598 CGNAT
            "http://[64:ff9b::169.254.169.254]/",  # NAT64 metadata
            "http://0x7f000001:5000",
            "http://127.0.0.1:5000",
            "http://[::ffff:127.0.0.1]:5000",
            "http://localhost:5000",
            "http://[::1]:5000",
            "file:///etc/passwd",
            "gopher://127.0.0.1:6379/_INFO",
        ]
        all_ssrf_blocked = all(not audit_stack.validate_remote_uri_ssrf(u)[0] for u in ssrf_blocks)
        loop_ok = (
            audit_stack.validate_remote_uri_ssrf("http://127.0.0.1:5000", allow_loopback=True)[0]
            and audit_stack.validate_remote_uri_ssrf("http://localhost:5000", allow_loopback=True)[0]
            and audit_stack.validate_remote_uri_ssrf("http://[::1]:5000", allow_loopback=True)[0]
            and audit_stack.validate_remote_uri_ssrf("http://[::ffff:127.0.0.1]:5000", allow_loopback=True)[0]
            and not audit_stack.validate_remote_uri_ssrf("http://169.254.169.254/", allow_loopback=True)[0]
            and not audit_stack.validate_remote_uri_ssrf("http://100.64.0.1/", allow_loopback=True)[0]
            and audit_stack.validate_remote_uri_ssrf("https://mlflow.example.com")[0]
        )
        mlf_old = audit_stack.audit_mlflow_target("https://mlflow.example.com", server_version="3.17.0")
        mlf_gw = audit_stack.audit_mlflow_target("https://mlflow.example.com", server_version="3.18.0", ai_gateway_enabled=True)
        mlf_ok = audit_stack.audit_mlflow_target("https://mlflow.example.com", server_version="3.18.0", ai_gateway_enabled=False)
        s.check(
            all_ssrf_blocked and loop_ok
            and not mlf_old["ok"] and any(f["rule_id"] == "CVE-2026-53995" for f in mlf_old["findings"])
            and not mlf_gw["ok"] and any(f["rule_id"] == "CVE-2026-142248" for f in mlf_gw["findings"])
            and mlf_ok["ok"] is True,
            "SSRF validator blocks metadata/RFC1918/IPv4-mapped/obfuscated/non-http/loopback; MLflow <3.18 & AI Gateway blocked",
            "t15.audit.ssrf_and_mlflow",
        )

        # 3. Offline lockfile discovery (uv.lock, pylock.toml + PEP 740, pixi.lock, requirements.txt) + dev-fast caching
        lf_dir = root / "lock_proj"
        (lf_dir / ".claude").mkdir(parents=True)
        (lf_dir / "uv.lock").write_text(
            'version = 1\n'
            '[[package]]\nname = "aiohttp"\nversion = "3.14.4"\n',
            encoding="utf-8",
        )
        (lf_dir / "pylock.toml").write_text(
            'lock-version = "1.0"\n'
            '[[packages]]\nname = "datasets"\nversion = "5.1.0"\n'
            '[[packages]]\nname = "torch"\nversion = "2.11.0"\n',
            encoding="utf-8",
        )
        (lf_dir / "pixi.lock").write_text(
            "packages:\n- name: torcHTune\n  version: 0.6.0\n",
            encoding="utf-8",
        )
        (lf_dir / "requirements-extra.txt").write_text("litellm==1.107.0\n", encoding="utf-8")

        r_prod = audit_stack.audit_stack(lf_dir, tier="prod-verified", write_state=True)
        r_fast1 = audit_stack.audit_stack(lf_dir, tier="dev-fast", write_state=False)
        r_fast2 = audit_stack.audit_stack(lf_dir, tier="dev-fast", write_state=False)
        # Mutate requirements file -> dev-fast cache MUST invalidate!
        time.sleep(0.02)
        (lf_dir / "requirements-extra.txt").write_text("litellm==1.108.0\n", encoding="utf-8")
        r_fast3 = audit_stack.audit_stack(lf_dir, tier="dev-fast", write_state=False)

        prod_rids = {f["rule_id"] for f in r_prod["findings"]}
        fast3_rids = {f["rule_id"] for f in r_fast3["findings"]}
        elapsed_s = time.perf_counter() - t0
        s.check(
            not r_prod["ok"]
            and {"CVE-2026-57845", "ADV-LITELLM-1.107.0-STEALER", "ADV-AIOHTTP-2026", "EOL-TORCHTUNE", "PEP740-PROVENANCE-MISSING"}.issubset(prod_rids)
            and (lf_dir / audit_stack.AUDIT_STATE_REL).is_file()
            and r_fast1["verification_tier"] == "dev-fast" and r_fast1["cache_hit"] is False
            and r_fast2["verification_tier"] == "dev-fast" and r_fast2["cache_hit"] is True
            and r_fast3["cache_hit"] is False and "ADV-LITELLM-1.107.0-STEALER" not in fast3_rids
            and elapsed_s < 2.0,
            f"offline lockfile parsers (pylock/pixi/req), PEP 740 check, and dev-fast cache+invalidation pass in {elapsed_s:.3f}s < 2s",
            "t15.audit.lockfiles_and_dev_fast",
        )


def test_ospo_firewall_and_signed_waivers(s: kitlib.Suite) -> None:
    print("== 3. 4-Rule OSPO License Firewall, Split Licenses & Signed Expiring Waivers ==")
    with tempfile.TemporaryDirectory(prefix="nn-t15-ospo-") as td:
        root = Path(td)
        (root / ".claude/state").mkdir(parents=True)
        (root / "experiments").mkdir()
        (root / "experiments/data_manifest.json").write_text(json.dumps({
            "schema": "nnharness.data_manifest/v1",
            "data_license": "CC-BY-NC-4.0",
            "model_weight_license": "unknown",
            "datasets": ["odc-by"],
            "models": ["tabpfn-3.5", "nvidia-open-model"],
        }), encoding="utf-8")

        rep_comm = audit_stack.audit_stack(
            root,
            policy="commercial",
            packages={
                "albumentationsx": "2.3.2",
                "deepchecks": "0.19.0",
                "lakefs": "1.87.0",
                "terraform": "1.10.0",
                "unsloth": "2026.1",
                "nvitop": "1.5.0",
                "cut-cross-entropy": "0.1.0",
                "albumentations": "2.0.8",
            },
            write_state=False,
        )
        comm_rids = {f["rule_id"] for f in rep_comm["findings"]}
        rep_res = audit_stack.audit_stack(
            root,
            policy="research",
            packages={"albumentationsx": "2.3.2", "deepchecks": "0.19.0", "lakefs": "1.87.0"},
            models=["tabpfn-3.5"],
            write_state=False,
        )
        s.check(
            not rep_comm["ok"]
            and {
                "OSPO-AGPL-ALBUMENTATIONSX", "OSPO-AGPL-DEEPCHECKS", "OSPO-BSL-LAKEFS",
                "OSPO-BSL-TERRAFORM", "OSPO-DUAL-UNSLOTH", "OSPO-DUAL-NVITOP",
                "OSPO-SAMPLE-CUT-CROSS-ENTROPY", "OSPO-NC-TABPFN-3.5",
                "OSPO-NC-CC-BY-NC", "OSPO-UNKNOWN-LICENSE",
                "OSPO-SPLIT-ODC-BY", "OSPO-SPLIT-NVIDIA-OPEN-MODEL", "EOL-ALBUMENTATIONS",
            }.issubset(comm_rids)
            and rep_res["ok"] is True,
            "4-rule OSPO firewall blocks AGPL/BSL/dual/sample/NC/UNKNOWN under commercial and separates split dataset/model terms",
            "t15.ospo.four_rules",
        )

        # Waiver guardrails: reject empty reason/operator & past expiry
        w_root = root / "waiver_proj"
        (w_root / ".claude/state").mkdir(parents=True)
        bad_w1 = audit_stack.add_waiver(w_root, rule_id="OSPO-AGPL-DEEPCHECKS", reason="", expires="2028-01-01", operator="alice")
        bad_w2 = audit_stack.add_waiver(w_root, rule_id="OSPO-AGPL-DEEPCHECKS", reason="ok", expires="2020-01-01", operator="alice")
        bad_w3 = audit_stack.add_waiver(w_root, rule_id="OSPO-AGPL-DEEPCHECKS", reason="ok", expires="2028-01-01", operator="")
        s.check(
            not bad_w1["ok"] and not bad_w2["ok"] and not bad_w3["ok"],
            "add_waiver rejects empty reason, empty operator, and past expiry dates",
            "t15.waiver.input_guards",
        )

        # Active waiver clears finding; expired waiver produces EXPIRED_WAIVER & blocks
        future_exp = (datetime.datetime.now(datetime.timezone.utc).date() + datetime.timedelta(days=90)).isoformat()
        ok_w = audit_stack.add_waiver(
            w_root,
            rule_id="OSPO-AGPL-DEEPCHECKS",
            reason="Offline internal QA evaluation only",
            expires=future_exp,
            operator="alice@org.example",
        )
        rep_waived = audit_stack.audit_stack(w_root, packages={"deepchecks": "0.19.0"}, write_state=False)
        # Plant an expired waiver directly on disk -> MUST emit EXPIRED_WAIVER and fail closed!
        waivers_p = w_root / audit_stack.WAIVERS_REL
        w_doc = json.loads(waivers_p.read_text(encoding="utf-8"))
        w_doc["waivers"][0]["expires"] = "2024-01-01"
        waivers_p.write_text(json.dumps(w_doc, indent=2), encoding="utf-8")
        rep_expired = audit_stack.audit_stack(w_root, packages={"deepchecks": "0.19.0"}, write_state=False)
        # Wave 5.5 Bug #6a: raw email PII MUST NEVER appear in immutable hash-chained integrity.jsonl!
        ij_raw = (w_root / ".claude/state/integrity.jsonl").read_text(encoding="utf-8")
        ij_chain_ok = integrity.verify_integrity(w_root, {})["ok"]
        s.check(
            ok_w["ok"] is True
            and ok_w.get("integrity_seq") == 0
            and "alice@org.example" not in ij_raw
            and "operator_sha256" in ij_raw
            and ij_chain_ok is True
            and rep_waived["ok"] is True
            and rep_waived["summary"]["waived_count"] == 1
            and not rep_expired["ok"]
            and any(f["rule_id"] == "EXPIRED_WAIVER" for f in rep_expired["findings"]),
            "active waiver clears finding & anchors non-PII operator_sha256 in integrity.jsonl; expired waiver triggers blocking EXPIRED_WAIVER",
            "t15.waiver.active_and_expired",
        )

        # Signed Ed25519 waiver under nnharness.waiver/v1 + cross-namespace replay rejection + custom --identity (Bug #10)
        if signing.ssh_keygen_available():
            s_root = root / "signed_waiver_proj"
            (s_root / ".claude/state").mkdir(parents=True)
            kp = signing.generate_keypair(root / "w_keys", identity="verifier@nnharness")
            allowed_p = s_root / ".claude/state/allowed_signers"
            allowed_p.write_text(Path(kp["allowed_signers"]).read_text(encoding="utf-8"), encoding="utf-8")

            w_sig = audit_stack.add_waiver(
                s_root,
                rule_id="OSPO-BSL-TERRAFORM",
                reason="Approved IaC migration window",
                expires=future_exp,
                operator="sec@org.example",
                sign_key=Path(kp["private_key"]),
            )
            rep_sig_ok = audit_stack.audit_stack(s_root, packages={"terraform": "1.10.0"}, write_state=False)
            # Cross-namespace replay: re-sign waivers.json under DEFAULT_NAMESPACE (attestation/v1) -> MUST REJECT!
            waiv_p = s_root / audit_stack.WAIVERS_REL
            signing.sign_file(waiv_p, Path(kp["private_key"]), namespace=signing.DEFAULT_NAMESPACE)
            rep_wrong_ns = audit_stack.audit_stack(s_root, packages={"terraform": "1.10.0"}, write_state=False)
            # Re-sign correctly, then tamper 1 byte -> MUST REJECT!
            signing.sign_file(waiv_p, Path(kp["private_key"]), namespace=audit_stack.WAIVER_NAMESPACE)
            waiv_p.write_text(waiv_p.read_text(encoding="utf-8").replace("sec@org.example", "evil@org.example"), encoding="utf-8")
            rep_tampered = audit_stack.audit_stack(s_root, packages={"terraform": "1.10.0"}, write_state=False)

            # Bug #10: Custom --identity signed waiver (non-default principal in allowed_signers)
            c_root = root / "custom_id_waiver_proj"
            (c_root / ".claude/state").mkdir(parents=True)
            kp_cust = signing.generate_keypair(root / "cust_keys", identity="operator@example.com")
            (c_root / ".claude/state/allowed_signers").write_text(
                Path(kp_cust["allowed_signers"]).read_text(encoding="utf-8"), encoding="utf-8"
            )
            w_cust = audit_stack.add_waiver(
                c_root,
                rule_id="OSPO-BSL-TERRAFORM",
                reason="Custom principal approval",
                expires=future_exp,
                operator="operator@example.com",
                sign_key=Path(kp_cust["private_key"]),
                identity="operator@example.com",
            )
            rep_cust_auto = audit_stack.audit_stack(c_root, packages={"terraform": "1.10.0"}, write_state=False)
            rep_cust_explicit = audit_stack.audit_stack(
                c_root, packages={"terraform": "1.10.0"}, identity="operator@example.com", write_state=False
            )
            rep_cust_wrong_id = audit_stack.audit_stack(
                c_root, packages={"terraform": "1.10.0"}, identity="someone-else@example.com", write_state=False
            )
            s.check(
                w_sig["ok"] is True and w_sig["namespace"] == audit_stack.WAIVER_NAMESPACE
                and rep_sig_ok["ok"] is True and rep_sig_ok["waivers"]["signature_ok"] is True
                and not rep_wrong_ns["ok"]
                and any(f["rule_id"] == "INVALID_WAIVER_SIGNATURE" for f in rep_wrong_ns["findings"])
                and not rep_tampered["ok"]
                and any(f["rule_id"] == "INVALID_WAIVER_SIGNATURE" for f in rep_tampered["findings"])
                and w_cust["ok"] is True and w_cust["identity"] == "operator@example.com"
                and rep_cust_auto["ok"] is True and rep_cust_auto["waivers"]["signature_ok"] is True
                and rep_cust_explicit["ok"] is True
                and not rep_cust_wrong_id["ok"]
                and any(f["rule_id"] == "INVALID_WAIVER_SIGNATURE" for f in rep_cust_wrong_id["findings"]),
                "Ed25519 signed waiver verifies under nnharness.waiver/v1 (default & custom --identity) and rejects cross-ns, wrong-id & tamper",
                "t15.waiver.ed25519_namespace_isolation",
            )


def test_ckpt_guard_security_and_gc(s: kitlib.Suite) -> None:
    print("== 4. Static Checkpoint Scanner (Pickle RCE Canary, Zip-Slip, Safetensors), Bit-Rot & GC ==")
    with tempfile.TemporaryDirectory(prefix="nn-t15-ckpt-") as td:
        root = Path(td)

        # 1. __reduce__ Pickle RCE canary (MUST block AND NEVER create canary file!)
        canary_file = root / "PWNED_CANARY.txt"

        class _EvilPayload:
            def __reduce__(self):
                return (os.system, (f'echo pwned > "{canary_file}"',))

        evil_pkl = root / "evil.pkl"
        evil_pkl.write_bytes(pickle.dumps(_EvilPayload(), protocol=4))
        res_evil = ckpt_guard.scan_checkpoint(evil_pkl)

        # Memo-indirected STACK_GLOBAL subprocess gadget + EXT1 opcode
        subproc_stream = (
            b"\x80\x04"
            + b"\x8c\x0asubprocess\x94"
            + b"\x8c\x05Popen\x94"
            + b"h\x00h\x01\x93"  # BINGET 0, BINGET 1, STACK_GLOBAL
            + b"."
        )
        subproc_pkl = root / "subproc_memo.pkl"
        subproc_pkl.write_bytes(subproc_stream)
        res_memo = ckpt_guard.scan_checkpoint(subproc_pkl)

        ext1_pkl = root / "ext1.pkl"
        ext1_pkl.write_bytes(b"\x80\x02\x82\x01.")
        res_ext1 = ckpt_guard.scan_checkpoint(ext1_pkl)

        # Concatenated 2-stream pickle smuggling (benign stream 1 + RCE stream 2) & torch.storage._load_from_bytes
        concat_pkl = root / "concat_smuggle.pkl"
        concat_pkl.write_bytes(pickle.dumps({"ok": 1}, protocol=4) + pickle.dumps(_EvilPayload(), protocol=4))
        res_concat = ckpt_guard.scan_checkpoint(concat_pkl)

        nested_loader_pkl = root / "nested_load_from_bytes.pkl"
        nested_loader_pkl.write_bytes(b"\x80\x04\x8c\x0dtorch.storage\x8c\x10_load_from_bytes\x93.")
        res_nested = ckpt_guard.scan_checkpoint(nested_loader_pkl)

        # Safe PyTorch-style zip checkpoint (collections.OrderedDict + primitive tensors)
        safe_pt = root / "safe_model.pt"
        safe_pkl_bytes = pickle.dumps(collections.OrderedDict([("step", 10), ("loss", 0.42), ("weights", [1.0, 2.0])]), protocol=4)
        with zipfile.ZipFile(safe_pt, "w") as zf:
            zf.writestr("archive/data.pkl", safe_pkl_bytes)
            zf.writestr("archive/data/0", b"\x00" * 16)
        res_safe_pt = ckpt_guard.scan_checkpoint(safe_pt)

        s.check(
            not res_evil["ok"] and not res_evil["safe"]
            and not canary_file.exists()
            and bool(res_evil["blocked_globals"])
            and not res_memo["ok"] and "subprocess.Popen" in res_memo["blocked_globals"]
            and not res_ext1["ok"] and any("EXT1" in i for i in res_ext1["issues"])
            and not res_concat["ok"] and bool(res_concat["blocked_globals"])
            and not res_nested["ok"] and "torch.storage._load_from_bytes" in res_nested["blocked_globals"]
            and res_safe_pt["ok"] is True and res_safe_pt["safe"] is True,
            "static pickle scanner blocks __reduce__ RCE (canary untouched), memoized STACK_GLOBAL, EXT1, 2-stream smuggling, & _load_from_bytes while allowing safe OrderedDict .pt zip",
            "t15.ckpt.pickle_rce_canary",
        )

        # 2. Zip-slip archive rejection BEFORE reading any bytes
        zipslip_pt = root / "zipslip.pt"
        with zipfile.ZipFile(zipslip_pt, "w") as zf:
            zf.writestr("../../outside_escape.txt", b"evil")
            zf.writestr("archive/data.pkl", safe_pkl_bytes)
        res_zs = ckpt_guard.scan_checkpoint(zipslip_pt)

        abs_zip_pt = root / "abs_zip.pt"
        with zipfile.ZipFile(abs_zip_pt, "w") as zf:
            zf.writestr("/etc/passwd", b"root:x:0:0")
        res_abs = ckpt_guard.scan_checkpoint(abs_zip_pt)
        s.check(
            not res_zs["ok"] and any("zip_slip" in i for i in res_zs["issues"]) and res_zs["members_scanned"] == []
            and not res_abs["ok"] and any("zip_slip" in i for i in res_abs["issues"]),
            "zip-slip traversal (../ and /etc/passwd) rejected BEFORE reading any archive member bytes",
            "t15.ckpt.zip_slip",
        )

        # Wave 5.5 Red-Team Regression Tests (Bugs #1, #2, #3, #4 from #210):
        # Bug #1: MEMOIZE / BINPUT memo-index desync RCE payload
        memo_desync_bytes = (
            b"\x80\x04"
            b"\x8c\x0bcollectionsq\x010"   # SHORT_BINUNICODE "collections", BINPUT 1, POP
            b"\x8c\x08builtins\x940"       # SHORT_BINUNICODE "builtins", MEMOIZE (CPython idx=1!), POP
            b"\x8c\x0bOrderedDictq\x020"   # SHORT_BINUNICODE "OrderedDict", BINPUT 2, POP
            b"\x8c\x04eval\x940"           # SHORT_BINUNICODE "eval", MEMOIZE (CPython idx=2!), POP
            b"h\x01h\x02\x93"              # BINGET 1, BINGET 2, STACK_GLOBAL
            b"\x8c\x14'MEMOIZE_RCE_PROVEN'\x85R."
        )
        memo_desync_pkl = root / "memo_desync.pkl"
        memo_desync_pkl.write_bytes(memo_desync_bytes)
        res_memo_desync = ckpt_guard.scan_checkpoint(memo_desync_pkl)

        # Bug #2: Duplicate ZIP member shadowing (1st archive/data.pkl malicious, 2nd benign)
        dup_zip_pt = root / "dup_member.pt"
        with zipfile.ZipFile(dup_zip_pt, "w") as zf:
            zf.writestr("archive/data.pkl", pickle.dumps(_EvilPayload(), protocol=4))
            zf.writestr("archive/data.pkl", pickle.dumps({"ok": 1}, protocol=4))
        res_dup_zip = ckpt_guard.scan_checkpoint(dup_zip_pt)

        # Bug #3: Raw-pickle + trailing 22-byte empty ZIP EOCD polyglot & zero-.pkl ZIP
        empty_eocd = b"PK\x05\x06" + (b"\x00" * 18)
        polyglot_pt = root / "polyglot.pt"
        polyglot_pt.write_bytes(pickle.dumps(_EvilPayload(), protocol=4) + empty_eocd)
        res_poly = ckpt_guard.scan_checkpoint(polyglot_pt)

        no_pkl_zip = root / "no_pkl.pt"
        with zipfile.ZipFile(no_pkl_zip, "w") as zf:
            zf.writestr("archive/version", b"3\n")
        res_no_pkl = ckpt_guard.scan_checkpoint(no_pkl_zip)

        # Bug #4: Protocol 5 NEXT_BUFFER stack-desync RCE payload
        next_buf_bytes = (
            b"\x80\x05"
            b"\x8c\x08builtins"
            b"\x8c\x04eval"
            b"\x8c\x0bcollections"
            b"\x97"  # NEXT_BUFFER
            b"00"    # POP, POP
            b"\x93"  # STACK_GLOBAL -> builtins.eval in CPython!
            b"\x8c\x11'NEXT_BUFFER_RCE'\x85R."
        )
        next_buf_pkl = root / "next_buf_p5.pkl"
        next_buf_pkl.write_bytes(next_buf_bytes)
        res_next_buf = ckpt_guard.scan_checkpoint(next_buf_pkl)

        s.check(
            not res_memo_desync["ok"] and not res_memo_desync["safe"]
            and not res_dup_zip["ok"] and any("duplicate_zip_member" in i for i in res_dup_zip["issues"])
            and not res_poly["ok"] and any("zip_polyglot" in i for i in res_poly["issues"])
            and not res_no_pkl["ok"] and any("pytorch_zip_missing_pkl" in i for i in res_no_pkl["issues"])
            and not res_next_buf["ok"] and any("NEXT_BUFFER" in i for i in res_next_buf["issues"])
            and not canary_file.exists(),
            "Wave 5.5 red-team bypasses closed: MEMOIZE/BINPUT desync, duplicate ZIP shadowing, raw-pickle+ZIP polyglot, zero-pkl ZIP, and Protocol 5 NEXT_BUFFER",
            "t15.ckpt.wave55_redteam_closures",
        )

        # 3. Safetensors header validation (valid + OOB + overlapping + oversized header)
        good_st = _make_safetensors(
            root / "good.safetensors",
            {"__metadata__": {"format": "pt"}, "w": {"dtype": "F32", "shape": [2, 2], "data_offsets": [0, 16]}},
            b"\x00" * 16,
        )
        oob_st = _make_safetensors(
            root / "oob.safetensors",
            {"w": {"dtype": "F32", "shape": [2, 2], "data_offsets": [0, 32]}},
            b"\x00" * 16,
        )
        ovlp_st = _make_safetensors(
            root / "overlap.safetensors",
            {
                "a": {"dtype": "F32", "shape": [2], "data_offsets": [0, 8]},
                "b": {"dtype": "F32", "shape": [2], "data_offsets": [4, 12]},
            },
            b"\x00" * 16,
        )
        huge_hdr_st = _make_safetensors(
            root / "huge_hdr.safetensors",
            {"w": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}},
            b"\x00" * 4,
            header_len_override=ckpt_guard.MAX_SAFETENSORS_HEADER_BYTES + 1,
        )
        r_good_st = ckpt_guard.scan_checkpoint(good_st)
        r_oob_st = ckpt_guard.scan_checkpoint(oob_st)
        r_ovlp_st = ckpt_guard.scan_checkpoint(ovlp_st)
        r_huge_st = ckpt_guard.scan_checkpoint(huge_hdr_st)
        s.check(
            r_good_st["ok"] is True and r_good_st["tensor_count"] == 1
            and not r_oob_st["ok"] and any("oob" in i for i in r_oob_st["issues"])
            and not r_ovlp_st["ok"] and any("overlapping" in i for i in r_ovlp_st["issues"])
            and not r_huge_st["ok"] and any("too_large" in i for i in r_huge_st["issues"]),
            "safetensors validator accepts valid headers and rejects OOB, overlapping, and >100MiB headers",
            "t15.ckpt.safetensors",
        )

        # 4. Atomic write + 1-byte bit-rot detection + verified fallback recovery
        ck_primary = root / "ckpts/step_200.bin"
        ck_fallback = root / "ckpts/step_100.bin"
        w_fb = ckpt_guard.atomic_write_checkpoint(ck_fallback, b"HEALTHY_SNAPSHOT_100")
        w_pr = ckpt_guard.atomic_write_checkpoint(ck_primary, b"HEALTHY_SNAPSHOT_200")
        v_ok = ckpt_guard.verify_checkpoint_integrity(ck_primary, w_pr["sha256"])
        # Flip 1 byte in primary checkpoint
        raw_p = bytearray(ck_primary.read_bytes())
        raw_p[0] ^= 0x01
        ck_primary.write_bytes(bytes(raw_p))
        v_fail = ckpt_guard.verify_checkpoint_integrity(ck_primary, w_pr["sha256"])
        v_rec = ckpt_guard.verify_checkpoint_integrity(
            ck_primary,
            w_pr["sha256"],
            fallback_candidates=[(ck_fallback, w_fb["sha256"])],
        )
        s.check(
            v_ok["ok"] is True and v_ok["verified"] is True and v_ok["used_fallback"] is False
            and v_fail["ok"] is False and v_fail["verified"] is False
            and v_rec["ok"] is True and v_rec["primary_ok"] is False
            and v_rec["used_fallback"] is True and Path(v_rec["active_path"]).resolve() == ck_fallback.resolve(),
            "atomic_write_checkpoint + verify_checkpoint_integrity catches 1-byte bit-rot and recovers verified fallback snapshot",
            "t15.ckpt.bitrot_and_fallback",
        )

        # 5. Ledger-pinned GC protection (integrity.jsonl, score.json, attestation.json NEVER deleted!)
        gc_root = root / "gc_proj"
        (gc_root / ".claude/state").mkdir(parents=True)
        run_ckpt = gc_root / "runs/r01/ckpt"
        run_ckpt.mkdir(parents=True)
        ckpts = []
        for idx in range(6):
            cp = run_ckpt / f"step_{idx:03d}.safetensors"
            cp.write_bytes(f"ckpt-payload-{idx}".encode("utf-8"))
            # Explicit strictly increasing mtimes so step_005 is newest and step_000 is oldest
            ts = 1700000000 + idx * 10
            os.utime(cp, (ts, ts))
            ckpts.append(cp)

        # Pin step_000 in integrity.jsonl, step_001 in runs/r01/score.json, step_002 in attestation.json
        integrity.append_integrity_event(gc_root, "score", {
            "run_id": "r01",
            "checkpoint": "runs/r01/ckpt/step_000.safetensors",
        })
        (gc_root / "runs/r01/score.json").write_text(json.dumps({
            "schema": "expctl.score/v1",
            "checkpoint": str(ckpts[1]),
        }), encoding="utf-8")
        (gc_root / "attestation.json").write_text(json.dumps({
            "schema": "nnharness.attestation/v1",
            "checkpoint_sha256": ckpt_guard.sha256_file(ckpts[2]),
        }), encoding="utf-8")

        # keep_last=1 -> step_005 kept as newest, step_000/001/002 protected as pinned, step_003/004 deleted!
        gc_dry = ckpt_guard.gc_checkpoints(gc_root, keep_last=1, dry_run=True)
        gc_apply = ckpt_guard.gc_checkpoints(gc_root, keep_last=1, dry_run=False)
        s.check(
            gc_dry["dry_run"] is True and len(gc_dry["deleted"]) == 0 and len(gc_dry["candidates"]) == 2
            and len(gc_apply["deleted"]) == 2
            and ckpts[0].is_file() and ckpts[1].is_file() and ckpts[2].is_file() and ckpts[5].is_file()
            and not ckpts[3].is_file() and not ckpts[4].is_file()
            and len(gc_apply["protected_pinned"]) == 3,
            "gc_checkpoints protects all checkpoints pinned in integrity.jsonl, score.json, and attestation.json while pruning unpinned old checkpoints",
            "t15.ckpt.gc_ledger_pinned",
        )

        # 6. CLI smoke tests for both modules
        env = {"PYTHONPATH": str(KIT / "src")}
        cli_a_bad = kitlib.sh([PY, "-m", "nnharness.ckpt_guard", "audit", str(evil_pkl), "--json"], cwd=KIT, env=env)
        cli_a_ok = kitlib.sh([PY, "-m", "nnharness.ckpt_guard", "audit", str(good_st), "--json"], cwd=KIT, env=env)
        cli_gc = kitlib.sh([PY, "-m", "nnharness.ckpt_guard", "gc", "--root", str(gc_root), "--keep-last", "1", "--json"], cwd=KIT, env=env)
        cli_aud = kitlib.sh(
            [PY, "-m", "nnharness.audit_stack", "--root", str(gc_root), "--tracking-uri", "http://169.254.169.254/", "--json"],
            cwd=KIT, env=env,
        )
        s.check(
            cli_a_bad.returncode == 1 and json.loads(cli_a_bad.stdout)["ok"] is False
            and cli_a_ok.returncode == 0 and json.loads(cli_a_ok.stdout)["ok"] is True
            and cli_gc.returncode == 0 and json.loads(cli_gc.stdout)["ok"] is True
            and cli_aud.returncode == 1 and json.loads(cli_aud.stdout)["ok"] is False,
            "CLI entrypoints for nnharness.ckpt_guard (audit/gc) and nnharness.audit_stack exit 0/1 accurately",
            "t15.cli.smoke",
        )


def main() -> int:
    s = kitlib.Suite("tier15_v7_audit_ckpt")
    test_advisory_db_and_updater(s)
    test_cves_lockfiles_and_ssrf(s)
    test_ospo_firewall_and_signed_waivers(s)
    test_ckpt_guard_security_and_gc(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
