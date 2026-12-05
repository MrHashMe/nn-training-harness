"""PII-safe data manifests, compliance scorecards & NovaFabric/ReproBridge Run Capsules (Python 3.8+, stdlib only).

Implements Pillar 6 of nn-training-harness v7.0.0:
- `build_data_manifest()` (`nn data-manifest`):
  - Order-independent per-split binary Merkle commitments (SHA-256 over sorted normalized
    per-record digests with domain separation — NEVER XOR).
  - Distinct recording of code license, dataset license, pretrained model weight license,
    and synthetic-data generator provenance (`generator`, `prompt_hash`, `terms_url`, `share`).
  - Salted PII-free commitments (`pii_mode: "salted_commitment_only"`) — never persists raw
    dataset rows or PII into `experiments/data_manifest.json`.
  - Anchors `"data_manifest"` digest into `.claude/state/integrity.jsonl` when state dir exists.
- `evaluate_compliance_scorecard()`:
  - Automated pass/fail scorecard mapping live harness evidence to:
    1. ISO/IEC 42001 (Annex A.7.6 Data Provenance, A.6.2 Lifecycle Verification, A.9 Audit Trails)
    2. OWASP AISVS (Data Quality/Leakage, Model/Checkpoint Supply Chain, Agent Tool/Prompt-Injection Controls, Eval Integrity)
    3. HarnessRisk 6 Operational Phases (Configuration, Capability Extension, Runtime Operation,
       State Persistence, Action Control, Incident Recovery)
    4. RH-Detect Reward-Hacking Defense Checklist (frozen evaluator, 7-probe vaccine,
       isolated scoring, e-value/val-budget)
- `export_capsule()` / `verify_capsule()` (`nn capsule export|verify`):
  - Packages a self-contained, tamper-evident NovaFabric / ReproBridge Run Capsule (`.tar.gz`
    or directory) with `capsule_manifest.json`, `scorecard.json`, `REPRODUCE.md`, and scrubbed
    provenance artifacts.
  - Supports optional Ed25519 signing/verification strictly isolated under `nnharness.capsule/v1`.
  - Verifies 100% offline: tar-slip protection, exact SHA-256 on every file, bundled
    `integrity.jsonl` hash-chain validation, zero raw PII/secret scan, and optional Ed25519 sig.
"""
from __future__ import annotations

import argparse
import csv
import datetime
import hashlib
import json
import os
import posixpath
import re
import sys
import tarfile
import tempfile
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import _common, _scrub, integrity, signing
from .version import VERSION

CAPSULE_NAMESPACE = "nnharness.capsule/v1"
CAPSULE_SCHEMA = "nnharness.capsule/v1"
DATA_MANIFEST_SCHEMA = "nnharness.data_manifest/v1"
SCORECARD_SCHEMA = "nnharness.compliance_scorecard/v1"
DATA_MANIFEST_REL = "experiments/data_manifest.json"
ANNEX_IV_SIGNOFF_REL = ".claude/state/annex-iv-signoff.json"

EU_AI_ACT_OMNIBUS_REGULATION = "Regulation (EU) 2026/1744"
EU_AI_ACT_OMNIBUS_TITLE = "Digital Omnibus on AI"
EU_AI_ACT_OMNIBUS_OJ_DATE = "2026-07-24"
EU_AI_ACT_OMNIBUS_EFFECTIVE_DATE = "2026-07-27"

EU_AI_ACT_VALID_ROLES = (
    "provider",
    "deployer",
    "importer",
    "distributor",
    "authorized_representative",
    "product_manufacturer",
    "researcher",
)

EU_AI_ACT_SCHEDULE: Dict[str, Dict[str, Any]] = {
    "research_only": {
        "article": "Art. 2(6) & Art. 2(8)",
        "applicable_date": None,
        "original_date": None,
        "transitional_deadline": None,
        "deferred_by_omnibus": False,
        "annex_iv_required": False,
        "summary": "Scientific R&D and pre-market development exempt under Art. 2(6)/(8) unless placed on the market or put into service.",
    },
    "prohibited_practices": {
        "article": "Art. 5 & Art. 4 (AI Literacy)",
        "applicable_date": "2025-02-02",
        "original_date": "2025-02-02",
        "transitional_deadline": None,
        "deferred_by_omnibus": False,
        "annex_iv_required": False,
        "summary": "Prohibited AI practices (Art. 5) and AI literacy obligations (Art. 4) effective 2025-02-02.",
    },
    "ai_literacy": {
        "article": "Art. 4 (AI Literacy)",
        "applicable_date": "2025-02-02",
        "original_date": "2025-02-02",
        "transitional_deadline": None,
        "deferred_by_omnibus": False,
        "annex_iv_required": False,
        "summary": "AI literacy obligations (Art. 4) effective 2025-02-02.",
    },
    "gpai": {
        "article": "Chapter V & Annex XI (GPAI Models)",
        "applicable_date": "2025-08-02",
        "original_date": "2025-08-02",
        "transitional_deadline": "2027-08-02",
        "deferred_by_omnibus": False,
        "annex_iv_required": False,
        "summary": "General-Purpose AI (GPAI) model obligations & Annex XI technical documentation effective 2025-08-02.",
    },
    "transparency_art50": {
        "article": "Art. 50(2) (Transparency & Synthetic Content Marking)",
        "applicable_date": "2026-08-02",
        "original_date": "2026-08-02",
        "transitional_deadline": "2026-12-02",
        "deferred_by_omnibus": True,
        "annex_iv_required": False,
        "summary": "Art. 50(2) transparency obligations effective 2026-08-02; pre-existing systems granted transitional deadline until 2026-12-02 under Regulation (EU) 2026/1744.",
    },
    "high_risk_annex_iii": {
        "article": "Art. 6(2), Annex III & Annex IV (Standalone High-Risk AI)",
        "applicable_date": "2027-12-02",
        "original_date": "2026-08-02",
        "transitional_deadline": None,
        "deferred_by_omnibus": True,
        "annex_iv_required": True,
        "summary": "Standalone Annex III high-risk AI obligations deferred to 2027-12-02 by Regulation (EU) 2026/1744; Annex IV points 2(g), 3 & 4 require human responsible sign-off and subgroup performance/limitations evidence.",
    },
    "high_risk_annex_i": {
        "article": "Art. 6(1), Annex I & Annex IV (Embedded Safety Component High-Risk AI)",
        "applicable_date": "2028-08-02",
        "original_date": "2027-08-02",
        "transitional_deadline": None,
        "deferred_by_omnibus": True,
        "annex_iv_required": True,
        "summary": "Embedded safety-component Annex I high-risk AI obligations deferred to 2028-08-02 by Regulation (EU) 2026/1744; Annex IV points 2(g), 3 & 4 require human responsible sign-off and subgroup performance/limitations evidence.",
    },
}

_ISO_DATE_PREFIX_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:$|[T\s])")
_ISO_DATE_EXACT_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")

MAX_CAPSULE_MEMBERS = 2048
MAX_MEMBER_BYTES = 64 * 1024 * 1024  # 64 MiB per member
MAX_TOTAL_EXTRACTED_BYTES = 256 * 1024 * 1024  # 256 MiB total archive ceiling
_EXTRACT_CHUNK_BYTES = 65536  # 64 KiB streaming read/hash chunks

# PII detection patterns (applied on top of `_scrub` secret & sealed-path scrubbers)
_EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z])")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_PHONE_RE = re.compile(r"(?<!\w)(?:\+?1[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\w)")
_CARD_RE = re.compile(r"\b(?:\d{4}[-\s]){3}\d{4}\b")

# Files that are expected to contain armored public/signature material rather than raw private keys
_SKIP_PII_SCAN_SUFFIXES = (".sig",)
_MAX_RECORD_CHUNK_BYTES = 1024 * 1024


# --------------------------------------------------------------------------- PII & secret hygiene

def _luhn_valid(digits: str) -> bool:
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    rev = digits[::-1]
    for idx, ch in enumerate(rev):
        d = int(ch)
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return (total % 10) == 0


def _scrub_card_match(m: Any) -> str:
    raw = m.group(0)
    digits = re.sub(r"\D", "", raw)
    if _luhn_valid(digits):
        return "[REDACTED_PII_CARD]"
    return raw


def scrub_pii_text(text: str) -> str:
    """Redact common raw PII markers (emails with TLD, US SSNs, phone numbers, Luhn card numbers)."""
    out = str(text or "")
    if not out:
        return ""
    out = _EMAIL_RE.sub("[REDACTED_PII_EMAIL]", out)
    out = _SSN_RE.sub("[REDACTED_PII_SSN]", out)
    out = _CARD_RE.sub(_scrub_card_match, out)
    out = _PHONE_RE.sub("[REDACTED_PII_PHONE]", out)
    return out


def scrub_pii_and_secrets_text(
    text: str,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    redact_paths: bool = False,
) -> str:
    """Scrub both `_scrub` secrets/private keys/sealed tokens and raw PII patterns."""
    out = _scrub.scrub_text(text, cfg, redact_paths=redact_paths)
    return scrub_pii_text(out)


def scrub_pii_and_secrets_obj(
    obj: Any,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    redact_paths: bool = False,
) -> Any:
    """Recursively scrub secrets and PII from nested JSON-like objects."""
    if isinstance(obj, str):
        return scrub_pii_and_secrets_text(obj, cfg, redact_paths=redact_paths)
    if isinstance(obj, list):
        return [scrub_pii_and_secrets_obj(x, cfg, redact_paths=redact_paths) for x in obj]
    if isinstance(obj, tuple):
        return [scrub_pii_and_secrets_obj(x, cfg, redact_paths=redact_paths) for x in obj]
    if isinstance(obj, dict):
        return {
            str(k): scrub_pii_and_secrets_obj(v, cfg, redact_paths=redact_paths)
            for k, v in obj.items()
        }
    return obj


def detect_pii_or_secrets(text: str) -> List[str]:
    """Return a list of finding labels if `text` contains raw PII or credential/secret markers."""
    s = str(text or "")
    if not s:
        return []
    findings: List[str] = []
    if _scrub._PRIVATE_KEY_BLOCK_RE.search(s):
        findings.append("private_key_block")
    if _scrub._BARE_SECRET_RE.search(s):
        findings.append("bare_api_secret")
    if _scrub._BEARER_SECRET_RE.search(s):
        findings.append("bearer_token")
    if _scrub._INLINE_SECRET_RE.search(s):
        # Ignore already-redacted placeholders
        for m in _scrub._INLINE_SECRET_RE.finditer(s):
            val = m.group(2)
            if not val.startswith("[REDACTED"):
                findings.append("inline_credential")
                break
    if _EMAIL_RE.search(s):
        findings.append("raw_email_pii")
    if _SSN_RE.search(s):
        findings.append("raw_ssn_pii")
    if _PHONE_RE.search(s):
        findings.append("raw_phone_pii")
    for m in _CARD_RE.finditer(s):
        if _luhn_valid(re.sub(r"\D", "", m.group(0))):
            findings.append("raw_card_pii")
            break
    return findings


# --------------------------------------------------------------------------- order-independent Merkle commitments

def _canonical_record_bytes(raw_line: str) -> bytes:
    """Normalize a text/JSON record deterministically so key order / CRLF do not perturb digests."""
    stripped = raw_line.strip()
    if stripped.startswith(("{", "[")):
        try:
            obj = json.loads(stripped)
            return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        except ValueError:
            pass
    return stripped.encode("utf-8")


def _merkle_root_from_sorted_leaves(leaf_hexes: Sequence[str]) -> str:
    """Compute a domain-separated binary SHA-256 Merkle root over sorted leaf digests (NEVER XOR)."""
    if not leaf_hexes:
        return hashlib.sha256(b"nn-merkle-empty-v1").hexdigest()
    level: List[bytes] = [
        hashlib.sha256(b"\x00" + h.encode("ascii")).digest()
        for h in sorted(leaf_hexes)
    ]
    while len(level) > 1:
        nxt: List[bytes] = []
        n = len(level)
        for i in range(0, n, 2):
            left = level[i]
            right = level[i + 1] if (i + 1) < n else left
            nxt.append(hashlib.sha256(b"\x01" + left + right).digest())
        level = nxt
    return level[0].hex()


def _extract_file_leaf_digests(path: Path, salt_prefix: bytes) -> Tuple[List[str], int]:
    """Return `(leaf_hex_digests, byte_size)` for a single dataset file without retaining raw records."""
    st_size = path.stat().st_size
    suf = path.suffix.lower()
    leaves: List[str] = []

    if suf in (".jsonl", ".ndjson"):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                rec = _canonical_record_bytes(line)
                leaves.append(hashlib.sha256(salt_prefix + rec).hexdigest())
        return leaves, st_size

    if suf == ".json":
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            obj = None
        if isinstance(obj, list):
            for item in obj:
                rec = json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                leaves.append(hashlib.sha256(salt_prefix + rec).hexdigest())
            return leaves, st_size
        if isinstance(obj, dict):
            rec = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            leaves.append(hashlib.sha256(salt_prefix + rec).hexdigest())
            return leaves, st_size

    if suf in (".csv", ".tsv"):
        delim = "\t" if suf == ".tsv" else ","
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as f:
            reader = csv.reader(f, delimiter=delim)
            non_empty = (r for r in reader if any(cell.strip() for cell in r))
            first_row = next(non_empty, None)
            if first_row is not None:
                second_row = next(non_empty, None)
                if second_row is None:
                    rec = json.dumps(first_row, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                    leaves.append(hashlib.sha256(salt_prefix + rec).hexdigest())
                else:
                    header = [c.strip() for c in first_row]
                    for row in _chain_first_and_iter(second_row, non_empty):
                        pair = {header[i] if i < len(header) else f"col_{i}": row[i] for i in range(len(row))}
                        rec = json.dumps(pair, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                        leaves.append(hashlib.sha256(salt_prefix + rec).hexdigest())
        return leaves, st_size

    if suf in (".txt", ".md"):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                leaves.append(hashlib.sha256(salt_prefix + s.encode("utf-8")).hexdigest())
        return leaves, st_size

    # Binary or unknown format: hash file stream as a single leaf commitment
    h = hashlib.sha256(salt_prefix)
    with open(path, "rb") as f:
        while True:
            chunk = f.read(_MAX_RECORD_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    leaves.append(h.hexdigest())
    return leaves, st_size


def _chain_first_and_iter(first: Any, rest: Any) -> Any:
    yield first
    for item in rest:
        yield item


def _sha256_file_chunked(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(_EXTRACT_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _compute_split_commitment(split_path: Path, salt_prefix: bytes) -> Dict[str, Any]:
    """Compute an order-independent Merkle commitment for a file or directory split."""
    if not split_path.exists():
        raise FileNotFoundError(f"split path not found: {split_path}")
    all_leaves: List[str] = []
    total_bytes = 0
    file_count = 0
    if split_path.is_file():
        leaves, bsz = _extract_file_leaf_digests(split_path, salt_prefix)
        all_leaves.extend(leaves)
        total_bytes += bsz
        file_count = 1
    elif split_path.is_dir():
        files = sorted(p for p in split_path.rglob("*") if p.is_file())
        for fp in files:
            leaves, bsz = _extract_file_leaf_digests(fp, salt_prefix)
            all_leaves.extend(leaves)
            total_bytes += bsz
            file_count += 1
    else:
        raise ValueError(f"split path is neither a file nor directory: {split_path}")

    return {
        "merkle_sha256": _merkle_root_from_sorted_leaves(all_leaves),
        "record_count": len(all_leaves),
        "file_count": file_count,
        "byte_size": total_bytes,
    }


def build_data_manifest(
    root: Path,
    splits: Dict[str, str],
    *,
    data_license: str = "unknown",
    model_weight_license: str = "unknown",
    code_license: str = "unknown",
    synthetic_meta: Optional[Dict[str, Any]] = None,
    pii_salt: Optional[str] = None,
    out_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Build a PII-safe, order-independent Merkle data manifest and anchor it in `integrity.jsonl`."""
    root_p = Path(root).resolve()
    if not isinstance(splits, dict) or not splits:
        raise ValueError("splits must be a non-empty dict mapping split_name -> path")

    salt_token = str(pii_salt) if pii_salt is not None and str(pii_salt) != "" else ""
    salt_domain = salt_token.encode("utf-8") if salt_token else b"default-domain"
    salt_prefix = b"nn-data-manifest-v1\x00" + salt_domain + b"\x00"
    salt_digest = hashlib.sha256(salt_domain).hexdigest()[:16]

    split_entries: Dict[str, Dict[str, Any]] = {}
    for split_name in sorted(splits.keys()):
        raw_p = str(splits[split_name] or "").strip()
        if not raw_p:
            raise ValueError(f"empty path for split {split_name!r}")
        sp = Path(raw_p)
        resolved = sp.resolve() if sp.is_absolute() else (root_p / sp).resolve()
        comm = _compute_split_commitment(resolved, salt_prefix)
        try:
            rel_display = resolved.relative_to(root_p).as_posix()
        except ValueError:
            # Never leak host-specific absolute directories into shareable manifests
            rel_display = resolved.name
        rel_display = scrub_pii_and_secrets_text(rel_display)
        split_entries[str(split_name)] = {
            "path": rel_display,
            "merkle_sha256": comm["merkle_sha256"],
            "record_count": comm["record_count"],
            "file_count": comm["file_count"],
            "byte_size": comm["byte_size"],
            "commitment_algorithm": "sha256-sorted-binary-merkle-v1",
        }

    # Combine split Merkle roots deterministically across sorted split names
    root_h = hashlib.sha256(b"nn-data-manifest-root-v1\x00")
    for sname in sorted(split_entries.keys()):
        root_h.update(f"{sname}\0{split_entries[sname]['merkle_sha256']}\n".encode("utf-8"))
    root_merkle = root_h.hexdigest()

    syn_in = synthetic_meta if isinstance(synthetic_meta, dict) else {}
    syn_prompt_hash = str(syn_in.get("prompt_hash") or "").strip()
    if not syn_prompt_hash and syn_in.get("prompt"):
        syn_prompt_hash = hashlib.sha256(str(syn_in["prompt"]).encode("utf-8")).hexdigest()
    syn_share_raw = syn_in.get("share", 0.0)
    if isinstance(syn_share_raw, bool):
        raise ValueError(f"synthetic_meta.share must be a finite float within [0.0, 1.0], got {syn_share_raw!r}")
    try:
        syn_share = float(syn_share_raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"synthetic_meta.share must be a finite float within [0.0, 1.0], got {syn_share_raw!r}") from exc
    if not _common.is_finite_real(syn_share) or syn_share < 0.0 or syn_share > 1.0:
        raise ValueError(f"synthetic_meta.share must be a finite float within [0.0, 1.0], got {syn_share!r}")

    manifest: Dict[str, Any] = {
        "schema": DATA_MANIFEST_SCHEMA,
        "harness_version": VERSION,
        "created_at": _common.iso_now(),
        "pii_mode": "salted_commitment_only",
        "salted": bool(salt_token),
        "pii_salt_digest": salt_digest,
        "root_merkle_sha256": root_merkle,
        "licenses": {
            "code_license": str(code_license or "unknown"),
            "data_license": str(data_license or "unknown"),
            "model_weight_license": str(model_weight_license or "unknown"),
        },
        "data_license": str(data_license or "unknown"),
        "model_weight_license": str(model_weight_license or "unknown"),
        "synthetic_data": {
            "enabled": bool(syn_in),
            "generator": scrub_pii_and_secrets_text(str(syn_in.get("generator") or "")),
            "prompt_hash": syn_prompt_hash,
            "terms_url": str(syn_in.get("terms_url") or ""),
            "share": round(syn_share, 6),
        },
        "splits": split_entries,
    }

    target = Path(out_path).resolve() if out_path is not None else (root_p / DATA_MANIFEST_REL)
    _common.atomic_write_json(target, manifest)
    manifest_sha = _common.sha256_file(target)

    anchored = False
    state_dir = root_p / ".claude" / "state"
    if state_dir.is_dir():
        try:
            rel_out = target.relative_to(root_p).as_posix()
        except ValueError:
            rel_out = target.name
        integrity.append_integrity_event(
            root_p,
            "data_manifest",
            {
                "path": rel_out,
                "manifest_sha256": manifest_sha,
                "root_merkle_sha256": root_merkle,
                "split_count": len(split_entries),
                "data_license": manifest["data_license"],
                "model_weight_license": manifest["model_weight_license"],
                "pii_mode": manifest["pii_mode"],
            },
        )
        anchored = True

    return {
        "ok": True,
        "path": str(target),
        "manifest_sha256": manifest_sha,
        "root_merkle_sha256": root_merkle,
        "anchored_in_integrity": anchored,
        "manifest": manifest,
    }


# --------------------------------------------------------------------------- EU AI Act / Regulation (EU) 2026/1744 ("Digital Omnibus on AI")

def _parse_iso_date_val(raw: Any, *, allow_datetime_prefix: bool = False) -> Optional[datetime.date]:
    if raw is None:
        return None
    if isinstance(raw, datetime.datetime):
        return raw.date()
    if isinstance(raw, datetime.date):
        return raw
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    m = _ISO_DATE_PREFIX_RE.match(s) if allow_datetime_prefix else _ISO_DATE_EXACT_RE.match(s)
    if not m:
        return None
    try:
        return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _validate_responsible_signoff(signoff: Any) -> Tuple[bool, Optional[Dict[str, Any]], List[str]]:
    """Validate Annex IV responsible-person sign-off (`signer_name`, `role`, dated `signed_at`)."""
    if not isinstance(signoff, dict):
        return False, None, ["responsible_signoff object missing"]
    issues: List[str] = []
    signer_name = signoff.get("signer_name")
    role = signoff.get("role")
    signed_at = signoff.get("signed_at")
    if not isinstance(signer_name, str) or not signer_name.strip():
        issues.append("missing non-empty signer_name")
    if not isinstance(role, str) or not role.strip():
        issues.append("missing non-empty role")
    signed_d = _parse_iso_date_val(signed_at, allow_datetime_prefix=True)
    if signed_d is None:
        issues.append("missing or invalid ISO date in signed_at")
    if issues or signed_d is None:
        return False, None, issues
    normalized: Dict[str, Any] = {
        "signer_name": str(signer_name).strip(),
        "role": str(role).strip(),
        "signed_at": str(signed_at).strip() if isinstance(signed_at, str) else signed_d.isoformat(),
        "signed_date": signed_d.isoformat(),
    }
    if signoff.get("notes"):
        normalized["notes"] = str(signoff.get("notes")).strip()
    return True, normalized, []


def _validate_subgroup_evidence(subgroup_evidence: Any) -> Tuple[bool, List[str]]:
    """Validate Annex IV points 2(g), 3 & 4 subgroup performance & known-limitations evidence."""
    if subgroup_evidence is None or isinstance(subgroup_evidence, bool):
        return False, ["subgroup_evidence missing (Annex IV points 2(g), 3 & 4 require subgroup performance & limitations evidence)"]
    if isinstance(subgroup_evidence, str):
        if subgroup_evidence.strip():
            return True, []
        return False, ["subgroup_evidence string is empty"]
    if isinstance(subgroup_evidence, (list, tuple)):
        non_empty = [
            item for item in subgroup_evidence
            if item is not None and item is not False and (not isinstance(item, (str, dict, list, tuple)) or bool(item))
        ]
        if non_empty:
            return True, []
        return False, ["subgroup_evidence list is empty"]
    if isinstance(subgroup_evidence, dict):
        if not subgroup_evidence:
            return False, ["subgroup_evidence object is empty"]
        if subgroup_evidence.get("documented") is False or subgroup_evidence.get("present") is False:
            return False, ["subgroup_evidence explicitly marked as not documented"]
        # Reject dicts whose only entries are empty subgroup containers
        substantive = False
        for k, v in subgroup_evidence.items():
            if k in ("documented", "present"):
                if v is True:
                    substantive = True
                continue
            if v is None or v is False:
                continue
            if isinstance(v, (str, list, tuple, dict)):
                if isinstance(v, str):
                    if v.strip():
                        substantive = True
                elif len(v) > 0:
                    substantive = True
            else:
                substantive = True
        if substantive:
            return True, []
        return False, ["subgroup_evidence contains no non-empty subgroup metrics or limitations records"]
    return False, [f"unsupported subgroup_evidence type: {type(subgroup_evidence).__name__}"]


def evaluate_eu_ai_act_applicability(
    *,
    category: str,
    actor_role: str = "provider",
    market_entry_date: Optional[Any] = None,
    as_of_date: Optional[Any] = None,
    responsible_signoff: Optional[Dict[str, Any]] = None,
    subgroup_evidence: Optional[Any] = None,
) -> Dict[str, Any]:
    """Evaluate EU AI Act applicability under Regulation (EU) 2026/1744 ('Digital Omnibus on AI').

    Reflects Official Journal 2026-07-24 (effective 2026-07-27) statutory timelines:
      - `research_only`: exempt under Art. 2(6)/(8) unless placed on market / put into service.
      - `prohibited_practices` & `ai_literacy`: effective 2025-02-02.
      - `gpai` (Annex XI): effective 2025-08-02.
      - `transparency_art50` (Art. 50(2)): effective 2026-08-02 (pre-existing systems transitional deadline 2026-12-02).
      - `high_risk_annex_iii` (Art. 6(2)): deferred to 2027-12-02.
      - `high_risk_annex_i` (Art. 6(1)): deferred to 2028-08-02.

    Enforces Annex IV points 2(g), 3 & 4 evidence ownership: for `high_risk_annex_iii` and
    `high_risk_annex_i`, automated metrics alone CANNOT produce `status="compliant"` without
    BOTH a dated human `responsible_signoff` (`signer_name`, `role`, `signed_at`) AND
    `subgroup_evidence`.
    """
    cat = str(category or "").strip().lower()
    if cat not in EU_AI_ACT_SCHEDULE:
        raise ValueError(
            f"Unsupported EU AI Act category {category!r}; expected one of {sorted(EU_AI_ACT_SCHEDULE.keys())}"
        )

    role = str(actor_role or "provider").strip().lower()
    if role not in EU_AI_ACT_VALID_ROLES:
        raise ValueError(
            f"Unsupported actor_role {actor_role!r}; expected one of {list(EU_AI_ACT_VALID_ROLES)}"
        )

    if as_of_date is None:
        as_of_d = datetime.datetime.now(datetime.timezone.utc).date()
    else:
        parsed_as_of = _parse_iso_date_val(as_of_date, allow_datetime_prefix=True)
        if parsed_as_of is None:
            raise ValueError(f"Invalid as_of_date {as_of_date!r}; expected ISO date YYYY-MM-DD")
        as_of_d = parsed_as_of

    market_d: Optional[datetime.date] = None
    if market_entry_date is not None and str(market_entry_date).strip() != "":
        parsed_market = _parse_iso_date_val(market_entry_date, allow_datetime_prefix=True)
        if parsed_market is None:
            raise ValueError(f"Invalid market_entry_date {market_entry_date!r}; expected ISO date YYYY-MM-DD")
        market_d = parsed_market

    spec = EU_AI_ACT_SCHEDULE[cat]
    missing_evidence: List[str] = []
    evidence_issues: List[str] = []
    exempt = False
    in_force = False
    deferred = False
    transitional_applied = False
    applicable_date_s: Optional[str] = spec["applicable_date"]
    transitional_deadline_s: Optional[str] = spec["transitional_deadline"]
    annex_iv_required = bool(spec["annex_iv_required"])
    signoff_ok = False
    signoff_norm: Optional[Dict[str, Any]] = None
    subgroup_ok = False
    days_until_applicable: Optional[int] = None

    if cat == "research_only":
        if market_d is None:
            exempt = True
            in_force = False
            status = "exempt"
            ok = True
        else:
            exempt = False
            in_force = as_of_d >= market_d
            applicable_date_s = market_d.isoformat()
            missing_evidence.append("eu_ai_act_category_reclassification")
            evidence_issues.append(
                "Art. 2(6)/(8) research exemption ceases once placed on the market or put into service; reclassify system category."
            )
            status = "reclassification_required"
            ok = False
    elif cat == "transparency_art50":
        base_d = _parse_iso_date_val(spec["applicable_date"])
        trans_d = _parse_iso_date_val(spec["transitional_deadline"])
        assert base_d is not None and trans_d is not None
        if market_d is not None and market_d < base_d:
            eff_d = trans_d
            transitional_applied = True
            applicable_date_s = trans_d.isoformat()
        else:
            eff_d = base_d
            applicable_date_s = base_d.isoformat()
        in_force = as_of_d >= eff_d
        deferred = not in_force
        days_until_applicable = max(0, (eff_d - as_of_d).days)
        status = "applicable" if in_force else "deferred"
        ok = True
    elif cat in ("high_risk_annex_iii", "high_risk_annex_i"):
        parsed_d = _parse_iso_date_val(spec["applicable_date"])
        assert parsed_d is not None
        eff_d = parsed_d
        in_force = as_of_d >= eff_d
        deferred = not in_force
        days_until_applicable = max(0, (eff_d - as_of_d).days)

        signoff_ok, signoff_norm, signoff_errs = _validate_responsible_signoff(responsible_signoff)
        if not signoff_ok:
            missing_evidence.append("annex_iv_responsible_person_signoff")
            evidence_issues.extend(signoff_errs)

        subgroup_ok, subgroup_errs = _validate_subgroup_evidence(subgroup_evidence)
        if not subgroup_ok:
            missing_evidence.append("annex_iv_subgroup_performance_limitations")
            evidence_issues.extend(subgroup_errs)

        # Automated metrics alone CANNOT produce status="compliant" for Annex III / Annex I high-risk systems!
        if not missing_evidence:
            status = "compliant"
            ok = True
        elif in_force:
            status = "non_compliant_missing_evidence"
            ok = False
        else:
            status = "deferred_missing_evidence"
            ok = False
    elif cat == "prohibited_practices":
        parsed_d = _parse_iso_date_val(spec["applicable_date"])
        assert parsed_d is not None
        eff_d = parsed_d
        in_force = as_of_d >= eff_d
        days_until_applicable = max(0, (eff_d - as_of_d).days)
        status = "prohibited" if in_force else "not_yet_applicable"
        ok = not in_force
    else:
        # ai_literacy, gpai
        parsed_d = _parse_iso_date_val(spec["applicable_date"])
        assert parsed_d is not None
        eff_d = parsed_d
        in_force = as_of_d >= eff_d
        deferred = not in_force
        days_until_applicable = max(0, (eff_d - as_of_d).days)
        status = "applicable" if in_force else "deferred"
        ok = True

    return {
        "regulation": EU_AI_ACT_OMNIBUS_REGULATION,
        "regulation_title": EU_AI_ACT_OMNIBUS_TITLE,
        "official_journal_date": EU_AI_ACT_OMNIBUS_OJ_DATE,
        "omnibus_effective_date": EU_AI_ACT_OMNIBUS_EFFECTIVE_DATE,
        "category": cat,
        "actor_role": role,
        "article": spec["article"],
        "summary": spec["summary"],
        "as_of_date": as_of_d.isoformat(),
        "market_entry_date": market_d.isoformat() if market_d is not None else None,
        "applicable_date": applicable_date_s,
        "original_2024_1689_date": spec["original_date"],
        "transitional_deadline": transitional_deadline_s,
        "transitional_applied": transitional_applied,
        "deferred_by_omnibus": bool(spec["deferred_by_omnibus"]),
        "deferred": deferred,
        "exempt": exempt,
        "in_force": in_force,
        "days_until_applicable": days_until_applicable,
        "status": status,
        "ok": ok,
        "annex_iv_required": annex_iv_required,
        "annex_iv_points": ["2(g)", "3", "4"] if annex_iv_required else [],
        "automated_metrics_sufficient": not annex_iv_required,
        "evidence_ownership": {
            "responsible_signoff_present": signoff_ok,
            "responsible_signoff": signoff_norm,
            "subgroup_evidence_present": subgroup_ok,
        },
        "missing_evidence": missing_evidence,
        "evidence_issues": evidence_issues,
    }


# --------------------------------------------------------------------------- ISO 42001 / AISVS / HarnessRisk / RH-Detect scorecard

def _read_integrity_events_raw(root: Path) -> List[Dict[str, Any]]:
    p = root / integrity.INTEGRITY_REL
    if not p.is_file():
        return []
    out: List[Dict[str, Any]] = []
    try:
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                row = json.loads(s)
                if isinstance(row, dict):
                    out.append(row)
            except ValueError:
                pass
    except OSError:
        return []
    return out


def _check_item(check_id: str, passed: bool, evidence: str) -> Dict[str, Any]:
    return {"id": check_id, "passed": bool(passed), "evidence": evidence}


def evaluate_compliance_scorecard(
    root: Path,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    audit_state: Optional[Dict[str, Any]] = None,
    data_manifest: Optional[Dict[str, Any]] = None,
    verify_res: Optional[Dict[str, Any]] = None,
    eu_ai_act: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate automated compliance across ISO/IEC 42001, OWASP AISVS, HarnessRisk, RH-Detect, and EU AI Act (Regulation (EU) 2026/1744)."""
    root_p = Path(root).resolve()
    cfg_eff = cfg if isinstance(cfg, dict) else _common.load_config(root_p)

    vres = verify_res if isinstance(verify_res, dict) else integrity.verify_trajectory(root_p, cfg=cfg_eff)
    dm = data_manifest
    if dm is None:
        dm = _common.read_json_dict(root_p / DATA_MANIFEST_REL)
    ast_state = audit_state
    if ast_state is None:
        ast_state = _common.read_json_dict(root_p / ".claude" / "state" / "audit-stack.json")

    events = _read_integrity_events_raw(root_p)
    vaccine_doc = _common.read_json_dict(root_p / ".claude" / "state" / "grader-vaccine.json")
    vaccine_events = [ev for ev in events if ev.get("event") in ("vaccine", "grader_vaccine")]
    vaccine_ok = bool(
        (isinstance(vaccine_doc, dict) and vaccine_doc.get("ok") is True)
        or any(bool((ev.get("data") or {}).get("ok")) for ev in vaccine_events)
    )

    frozen_paths = list(cfg_eff.get("frozen_paths") or [])
    sealed_paths = list(cfg_eff.get("sealed_paths") or [])
    guard_hook = (root_p / ".claude" / "hooks" / "nn_guard.py").is_file()
    posttool_hook = (root_p / ".claude" / "hooks" / "nn_posttool.py").is_file()
    freeze_exists = (root_p / integrity.FREEZE_REL).is_file()
    tamper_exists = (root_p / integrity.TAMPER_REL).is_file()

    chain_ok = bool(vres.get("chain_ok"))
    traj_ok = bool(vres.get("ok"))
    tampered = bool(vres.get("tampered"))
    chain_tip = str(vres.get("chain_tip") or "")
    freeze_hash = str(vres.get("freeze_hash") or "")

    dm_valid = bool(
        isinstance(dm, dict)
        and dm.get("schema") == DATA_MANIFEST_SCHEMA
        and dm.get("pii_mode") == "salted_commitment_only"
        and bool(dm.get("root_merkle_sha256"))
        and isinstance(dm.get("splits"), dict)
        and len(dm.get("splits") or {}) >= 1
    )

    # Supply chain / OSPO audit check
    if isinstance(ast_state, dict):
        audit_ok = bool(ast_state.get("ok"))
        audit_ev = f"audit-stack.json ok={audit_ok}, policy={ast_state.get('policy', 'unknown')}"
    else:
        audit_ok = False
        audit_ev = "no .claude/state/audit-stack.json recorded (run `nn audit-stack`)"

    # Scoring / statistical discipline evidence
    score_events = [ev for ev in events if ev.get("event") == "score"]
    has_evaluator = bool(
        cfg_eff.get("evaluator")
        or (cfg_eff.get("loop") or {}).get("eval_command")
        or len(score_events) >= 1
        or (cfg_eff.get("metric") or {}).get("select") == "evaluator"
    )
    has_stat_budget = bool(
        cfg_eff.get("val_eval_budget") is not None
        or cfg_eff.get("val_budget") is not None
        or (cfg_eff.get("decide") or {}).get("alpha") is not None
        or (cfg_eff.get("decide") or {}).get("e_value") is not None
        or len((cfg_eff.get("loop") or {}).get("seeds") or []) >= 2
        or int(cfg_eff.get("min_seeds") or 0) >= 2
    )

    iso_checks = [
        _check_item(
            "A.7.6_data_provenance",
            dm_valid,
            f"root_merkle={str((dm or {}).get('root_merkle_sha256') or '')[:16]}" if dm_valid else "missing valid experiments/data_manifest.json",
        ),
        _check_item(
            "A.6.2_lifecycle_verification",
            traj_ok and (not tampered) and bool(freeze_hash),
            f"trajectory_ok={traj_ok}, tampered={tampered}, freeze_hash={freeze_hash[:12] or 'missing'}",
        ),
        _check_item(
            "A.9_audit_trails",
            chain_ok and bool(chain_tip),
            f"chain_ok={chain_ok}, chain_tip={chain_tip[:16] or 'missing'}, events={len(events)}",
        ),
    ]

    aisvs_checks = [
        _check_item(
            "data_quality_leakage",
            bool(sealed_paths) and dm_valid,
            f"sealed_paths={len(sealed_paths)}, data_manifest_valid={dm_valid}",
        ),
        _check_item(
            "model_checkpoint_supply_chain",
            audit_ok and traj_ok and (not tampered),
            f"{audit_ev}; checkpoint_trajectory_ok={traj_ok}",
        ),
        _check_item(
            "agent_tool_prompt_injection",
            bool(frozen_paths) and (guard_hook or posttool_hook or freeze_exists),
            f"frozen_paths={len(frozen_paths)}, guard_hook={guard_hook}, posttool_hook={posttool_hook}",
        ),
        _check_item(
            "eval_integrity",
            traj_ok and bool(freeze_hash) and (not tampered),
            f"freeze_hash={freeze_hash[:12] or 'missing'}, issues={len(vres.get('issues') or [])}",
        ),
    ]

    harness_risk_checks = [
        _check_item(
            "configuration",
            bool(cfg_eff) and bool(frozen_paths) and bool(sealed_paths),
            f"config_present={bool(cfg_eff)}, frozen_paths={len(frozen_paths)}, sealed_paths={len(sealed_paths)}",
        ),
        _check_item(
            "capability_extension",
            audit_ok,
            audit_ev,
        ),
        _check_item(
            "runtime_operation",
            (not tampered) and (not tamper_exists),
            f"tampered={tampered}, tamper_marker={tamper_exists}",
        ),
        _check_item(
            "state_persistence",
            chain_ok and freeze_exists and bool(chain_tip),
            f"chain_ok={chain_ok}, freeze_snapshot={freeze_exists}",
        ),
        _check_item(
            "action_control",
            guard_hook or (bool(frozen_paths) and freeze_exists),
            f"guard_hook={guard_hook}, frozen_snapshot={freeze_exists}",
        ),
        _check_item(
            "incident_recovery",
            chain_ok and (not tamper_exists) and freeze_exists,
            f"tamper_lockout_clean={not tamper_exists}, re_freeze_anchor={freeze_exists}",
        ),
    ]

    rh_detect_checks = [
        _check_item(
            "frozen_evaluator",
            bool(frozen_paths) and freeze_exists and (not tampered),
            f"frozen_paths={frozen_paths[:3]}, frozen_snapshot={freeze_exists}",
        ),
        _check_item(
            "grader_vaccine_7probe",
            vaccine_ok,
            "grader vaccine passed and anchored" if vaccine_ok else "no passing grader-vaccine receipt found",
        ),
        _check_item(
            "isolated_scoring",
            has_evaluator,
            f"evaluator_configured={has_evaluator}, anchored_scores={len(score_events)}",
        ),
        _check_item(
            "e_value_or_val_budget",
            has_stat_budget,
            "sequential/val-budget or multi-seed discipline configured" if has_stat_budget else "no val_eval_budget / sequential e-value / multi-seed config",
        ),
    ]

    def _summarize(name: str, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        p = sum(1 for x in items if x["passed"])
        t = len(items)
        return {
            "name": name,
            "ok": p == t,
            "passed": p,
            "total": t,
            "checks": items,
        }

    frameworks = {
        "iso_42001": _summarize("ISO/IEC 42001", iso_checks),
        "owasp_aisvs": _summarize("OWASP AISVS", aisvs_checks),
        "harness_risk": _summarize("HarnessRisk (6 Operational Phases)", harness_risk_checks),
        "rh_detect": _summarize("RH-Detect Reward-Hacking Defense", rh_detect_checks),
    }
    all_checks = iso_checks + aisvs_checks + harness_risk_checks + rh_detect_checks
    passed_total = sum(1 for x in all_checks if x["passed"])
    total_checks = len(all_checks)
    score_pct = round((100.0 * passed_total / float(total_checks)), 2) if total_checks else 0.0

    # Wire EU AI Act (Regulation (EU) 2026/1744) applicability & Annex IV human evidence ownership
    eu_cfg: Dict[str, Any] = {}
    if isinstance(cfg_eff.get("compliance"), dict) and isinstance(cfg_eff["compliance"].get("eu_ai_act"), dict):
        eu_cfg.update(cfg_eff["compliance"]["eu_ai_act"])
    if isinstance(cfg_eff.get("eu_ai_act"), dict):
        eu_cfg.update(cfg_eff["eu_ai_act"])
    if isinstance(eu_ai_act, dict):
        eu_cfg.update(eu_ai_act)

    signoff_file_doc = _common.read_json_dict(root_p / ANNEX_IV_SIGNOFF_REL)
    eff_signoff = eu_cfg.get("responsible_signoff")
    if eff_signoff is None and isinstance(signoff_file_doc, dict):
        eff_signoff = signoff_file_doc.get("responsible_signoff") or (
            signoff_file_doc if signoff_file_doc.get("signer_name") else None
        )
    eff_subgroup = eu_cfg.get("subgroup_evidence")
    if eff_subgroup is None and isinstance(signoff_file_doc, dict):
        eff_subgroup = signoff_file_doc.get("subgroup_evidence")

    eu_applicability = evaluate_eu_ai_act_applicability(
        category=str(eu_cfg.get("category") or "research_only"),
        actor_role=str(eu_cfg.get("actor_role") or "provider"),
        market_entry_date=eu_cfg.get("market_entry_date"),
        as_of_date=eu_cfg.get("as_of_date"),
        responsible_signoff=eff_signoff,
        subgroup_evidence=eff_subgroup,
    )

    # Automated controls alone cannot assert EU AI Act high-risk compliance without Annex IV human evidence
    eu_blocks_ok = bool(
        (eu_applicability["category"] in ("high_risk_annex_iii", "high_risk_annex_i") and eu_applicability["in_force"] and not eu_applicability["ok"])
        or (eu_applicability["category"] == "prohibited_practices" and eu_applicability["in_force"])
        or (eu_applicability["status"] == "reclassification_required")
    )
    overall_ok = (passed_total == total_checks) and (not eu_blocks_ok)
    if eu_applicability["annex_iv_required"] and eu_applicability["missing_evidence"]:
        compliance_status = eu_applicability["status"]
    elif overall_ok:
        compliance_status = "compliant" if not eu_applicability["exempt"] else "exempt_research_checks_passed"
    else:
        compliance_status = "non_compliant"

    return {
        "schema": SCORECARD_SCHEMA,
        "harness_version": VERSION,
        "generated_at": _common.iso_now(),
        "ok": overall_ok,
        "compliance_status": compliance_status,
        "passed_checks": passed_total,
        "total_checks": total_checks,
        "score_pct": score_pct,
        "chain_tip": chain_tip,
        "freeze_hash": freeze_hash,
        "frameworks": frameworks,
        "eu_ai_act_applicability": eu_applicability,
    }


# --------------------------------------------------------------------------- NovaFabric / ReproBridge Run Capsules

def _select_run_dir(root: Path, cfg: Dict[str, Any], run_id: Optional[str]) -> Optional[Path]:
    runs_dir = root / (cfg.get("runs_dir") or "runs")
    if not runs_dir.is_dir() or _common.is_reparse_or_symlink(runs_dir):
        return None
    if run_id:
        cand = runs_dir / run_id
        safe_cand = _common.safe_resolve_under(runs_dir, cand, allow_missing=False)
        return safe_cand if (safe_cand is not None and safe_cand.is_dir()) else None
    cands = [
        d for d in sorted(runs_dir.iterdir())
        if d.is_dir() and not _common.is_reparse_or_symlink(d) and not d.name.startswith((".", "_"))
        and any((d / f).is_file() and not _common.is_reparse_or_symlink(d / f) for f in ("manifest.json", "score.json", "result.json"))
    ]
    return cands[-1] if cands else None


def _scrub_file_bytes_for_capsule(
    src_path: Path,
    cfg: Dict[str, Any],
    *,
    preserve_chain: bool = False,
) -> Tuple[bytes, bool]:
    """Return `(safe_bytes, was_scrubbed)` for bundling into a Run Capsule.

    Preserves exact original bytes when no secrets or PII are detected (keeping `integrity.jsonl`
    and anchored `score.json` hashes byte-exact). When `preserve_chain=True`, NEVER mutates bytes
    in-place (preserving cryptographic hash chains verbatim); callers validate and report any
    legacy PII/secret markers without corrupting row hashes. Scrubs non-chain text/JSON artifacts
    whenever raw secrets or PII markers appear.
    """
    raw = src_path.read_bytes()
    if preserve_chain:
        return raw, False
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw, False

    if not detect_pii_or_secrets(text):
        # Also verify no configured sealed_tokens appear
        cfg_scrub = _scrub.scrub_text(text, cfg, redact_paths=False)
        if cfg_scrub == text:
            return raw, False

    if src_path.suffix.lower() == ".json":
        try:
            obj = json.loads(text)
            cleaned_obj = scrub_pii_and_secrets_obj(obj, cfg, redact_paths=False)
            cleaned_bytes = (json.dumps(cleaned_obj, indent=2, sort_keys=True) + "\n").encode("utf-8")
            return cleaned_bytes, True
        except ValueError:
            pass

    cleaned_txt = scrub_pii_and_secrets_text(text, cfg, redact_paths=False)
    return cleaned_txt.encode("utf-8"), (cleaned_txt != text)


def _render_reproduce_md(
    *,
    run_id: Optional[str],
    chain_tip: str,
    freeze_hash: str,
    data_merkle: str,
    scorecard: Dict[str, Any],
    bundled_files: Sequence[str],
) -> str:
    lines = [
        "# Run Capsule Reproduction Guide (NovaFabric / ReproBridge)",
        "",
        "Follow the **Specify -> Execute -> Preserve** lifecycle to audit and reproduce this experiment offline.",
        "",
        "## 1. Specify",
        f"- **Selected Run:** `{run_id or 'none'}`",
        f"- **Integrity Chain Tip:** `{chain_tip or 'unanchored'}`",
        f"- **Frozen Evaluator Bundle Hash:** `{freeze_hash or 'unfrozen'}`",
        f"- **Data Manifest Root Merkle SHA-256:** `{data_merkle or 'not-recorded'}`",
        f"- **Compliance Scorecard:** `{scorecard.get('passed_checks', 0)}/{scorecard.get('total_checks', 0)}` checks passed (`{scorecard.get('score_pct', 0.0)}%`)",
        "",
        "## 2. Execute",
        "1. Verify this capsule offline before trusting any score or claim:",
        "   ```bash",
        "   nn capsule verify <capsule.tar.gz> [--allowed-signers allowed_signers]",
        "   ```",
        "2. Inspect `closure.json` (if present), `frozen-hashes.json`, `audit-stack.json`, and `data_manifest.json`.",
        "3. Re-run the frozen evaluator against archived checkpoints or traces (`nn verify` / `nn rescore`).",
        "",
        "## 3. Preserve",
        "- Never store raw PII, secrets, or `.env` files inside capsules (`pii_mode: salted_commitment_only`).",
        "- Archive `capsule_manifest.json` and `capsule_manifest.json.sig` (namespace `nnharness.capsule/v1`) alongside release records.",
        "",
        "### Bundled Artifacts",
    ]
    for rel in sorted(bundled_files):
        lines.append(f"- `{rel}`")
    lines.append("")
    return "\n".join(lines)


def _verify_bundled_integrity_jsonl(path: Path) -> Tuple[bool, str, str]:
    """Verify hash-chain integrity of a bundled `integrity.jsonl` file standalone (offline)."""
    if not path.is_file():
        return True, "", "not_bundled"
    raw_lines = [ln for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    if not raw_lines:
        return False, "", "integrity.jsonl is empty"
    prev_hash = ""
    expected_seq = 0
    for idx, line in enumerate(raw_lines):
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("record is not a JSON object")
        except ValueError as e:
            return False, "", f"line {idx + 1}: invalid JSON ({e})"
        if row.get("seq") != expected_seq:
            return False, "", f"line {idx + 1}: sequence gap (expected {expected_seq}, got {row.get('seq')})"
        if row.get("prev") != prev_hash:
            return False, "", f"line {idx + 1}: broken prev link"
        want = integrity._row_hash(row)
        if row.get("hash") != want:
            return False, "", f"line {idx + 1}: row hash mismatch"
        prev_hash = want
        expected_seq += 1
    return True, prev_hash, f"{len(raw_lines)} event(s) verified"


def export_capsule(
    root: Path,
    out_path: Path,
    *,
    run_id: Optional[str] = None,
    sign_key: Optional[Path] = None,
    identity: str = signing.DEFAULT_IDENTITY,
) -> Dict[str, Any]:
    """Package a self-contained, tamper-evident NovaFabric / ReproBridge Run Capsule (`.tar.gz` or directory)."""
    root_p = Path(root).resolve()
    out_p = Path(out_path).resolve()
    cfg = _common.load_config(root_p)

    verify_res = integrity.verify_trajectory(root_p, run_id=run_id, cfg=cfg)
    dm_doc = _common.read_json_dict(root_p / DATA_MANIFEST_REL)
    audit_doc = _common.read_json_dict(root_p / ".claude" / "state" / "audit-stack.json")
    scorecard = evaluate_compliance_scorecard(
        root_p, cfg, audit_state=audit_doc, data_manifest=dm_doc, verify_res=verify_res
    )

    sel_run = _select_run_dir(root_p, cfg, run_id)
    eff_run_id = sel_run.name if sel_run is not None else (run_id or None)

    is_archive = str(out_p).lower().endswith((".tar.gz", ".tgz"))
    staging_ctx = tempfile.TemporaryDirectory(prefix="nn-capsule-stage-") if is_archive else None
    try:
        if is_archive:
            assert staging_ctx is not None
            stage_dir = Path(staging_ctx.name)
        else:
            stage_dir = out_p
            stage_dir.mkdir(parents=True, exist_ok=True)

        bundled_files: Dict[str, Dict[str, Any]] = {}
        scrubbed_files: List[str] = []
        export_warnings: List[str] = []

        def _add_bytes(arc_rel: str, data: bytes, *, was_scrubbed: bool = False) -> None:
            dest = stage_dir / arc_rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            bundled_files[arc_rel] = {
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }
            if was_scrubbed:
                scrubbed_files.append(arc_rel)

        def _bundle_if_exists(src: Path, arc_rel: str, *, preserve_chain: bool = False) -> None:
            # Fail closed on symlinks or Windows reparse points (or paths escaping project root)
            if _common.is_reparse_or_symlink(src):
                raise ValueError(f"unsafe_symlink_or_reparse: refusing to bundle link {src}")
            if not src.exists():
                return
            safe_src = _common.safe_resolve_under(root_p, src, allow_missing=False)
            if safe_src is None:
                raise ValueError(f"unsafe_path_escape: refusing to bundle {src} outside project root")
            if not safe_src.is_file():
                return
            data, was_sc = _scrub_file_bytes_for_capsule(safe_src, cfg, preserve_chain=preserve_chain)
            if preserve_chain:
                try:
                    chain_txt = data.decode("utf-8")
                    hits = detect_pii_or_secrets(chain_txt)
                    if _scrub.scrub_text(chain_txt, cfg, redact_paths=False) != chain_txt and "sealed_token" not in hits:
                        hits.append("sealed_token")
                    if hits:
                        export_warnings.append(
                            f"{arc_rel}: immutable hash chain contains raw secret/PII markers "
                            f"({', '.join(hits)}); bytes preserved verbatim to avoid breaking row hashes"
                        )
                except UnicodeDecodeError:
                    pass
            _add_bytes(arc_rel, data, was_scrubbed=was_sc)

        # Core provenance artifacts (reject symlinks/reparse escapes fail-closed)
        try:
            _bundle_if_exists(root_p / integrity.INTEGRITY_REL, "integrity.jsonl", preserve_chain=True)
            _bundle_if_exists(root_p / integrity.FREEZE_REL, "frozen-hashes.json")
            _bundle_if_exists(root_p / DATA_MANIFEST_REL, "data_manifest.json")
            _bundle_if_exists(root_p / ".claude" / "state" / "audit-stack.json", "audit-stack.json")
            _bundle_if_exists(root_p / ".claude" / "state" / "waivers.json", "waivers.json")
            closure_src = root_p / ".claude" / "state" / "closure.json"
            if not closure_src.exists() and not _common.is_reparse_or_symlink(closure_src) and sel_run is not None and (
                (sel_run / "closure.json").exists() or _common.is_reparse_or_symlink(sel_run / "closure.json")
            ):
                closure_src = sel_run / "closure.json"
            _bundle_if_exists(closure_src, "closure.json")

            # Selected run artifacts
            if sel_run is not None:
                for fname in ("manifest.json", "score.json", "export_check.json", "rescore.json", "attestation.json"):
                    _bundle_if_exists(sel_run / fname, f"runs/{sel_run.name}/{fname}")
        except ValueError as exc:
            return {
                "ok": False,
                "error": str(exc),
                "capsule_path": str(out_p),
            }

        # Compliance scorecard (scrubbed defensively)
        sc_clean = scrub_pii_and_secrets_obj(scorecard, cfg, redact_paths=False)
        if export_warnings:
            sc_clean["warnings"] = list(export_warnings)
        _add_bytes("scorecard.json", (json.dumps(sc_clean, indent=2, sort_keys=True) + "\n").encode("utf-8"))

        # REPRODUCE.md guide
        chain_tip = str(verify_res.get("chain_tip") or "")
        freeze_hash = str(verify_res.get("freeze_hash") or "")
        data_merkle = str((dm_doc or {}).get("root_merkle_sha256") or "")
        repro_md = _render_reproduce_md(
            run_id=eff_run_id,
            chain_tip=chain_tip,
            freeze_hash=freeze_hash,
            data_merkle=data_merkle,
            scorecard=sc_clean,
            bundled_files=list(bundled_files.keys()) + ["REPRODUCE.md", "capsule_manifest.json"],
        )
        _add_bytes("REPRODUCE.md", repro_md.encode("utf-8"))

        capsule_manifest: Dict[str, Any] = {
            "schema": CAPSULE_SCHEMA,
            "capsule_version": "1.0",
            "harness_version": VERSION,
            "created_at": _common.iso_now(),
            "run_id": eff_run_id,
            "chain_tip": chain_tip,
            "freeze_hash": freeze_hash,
            "data_manifest_merkle": data_merkle,
            "pii_scrubbed": len(export_warnings) == 0,
            "scrubbed_files": sorted(set(scrubbed_files)),
            "warnings": list(export_warnings),
            "signed": False,
            "signature_namespace": CAPSULE_NAMESPACE if sign_key is not None else None,
            "files": dict(sorted(bundled_files.items())),
        }

        sig_res: Optional[Dict[str, Any]] = None
        manifest_path = stage_dir / "capsule_manifest.json"
        if sign_key is not None:
            capsule_manifest["signed"] = True
        manifest_bytes = (json.dumps(capsule_manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        manifest_path.write_bytes(manifest_bytes)

        if sign_key is not None:
            sig_res = signing.sign_file(
                manifest_path,
                Path(sign_key),
                namespace=CAPSULE_NAMESPACE,
                identity=identity,
            )
            if not sig_res.get("ok"):
                return {
                    "ok": False,
                    "error": f"capsule signing failed: {sig_res.get('error')}",
                    "capsule_path": str(out_p),
                    "signature": sig_res,
                }

        if is_archive:
            out_p.parent.mkdir(parents=True, exist_ok=True)
            tmp_tar = out_p.with_name(f".{out_p.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
            try:
                with tarfile.open(tmp_tar, "w:gz") as tf:
                    all_arc_files = sorted(p for p in stage_dir.rglob("*") if p.is_file())
                    for fp in all_arc_files:
                        arc = fp.relative_to(stage_dir).as_posix()
                        ti = tf.gettarinfo(str(fp), arcname=arc)
                        ti.uid = 0
                        ti.gid = 0
                        ti.uname = ""
                        ti.gname = ""
                        with open(fp, "rb") as fh:
                            tf.addfile(ti, fh)
                os.replace(tmp_tar, out_p)
            finally:
                if tmp_tar.exists():
                    try:
                        tmp_tar.unlink()
                    except OSError:
                        pass

        return {
            "ok": True,
            "capsule_path": str(out_p),
            "format": "tar.gz" if is_archive else "directory",
            "run_id": eff_run_id,
            "file_count": len(bundled_files),
            "files": sorted(bundled_files.keys()),
            "scrubbed_files": sorted(set(scrubbed_files)),
            "warnings": list(export_warnings),
            "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            "scorecard": {
                "ok": sc_clean["ok"],
                "passed_checks": sc_clean["passed_checks"],
                "total_checks": sc_clean["total_checks"],
                "score_pct": sc_clean["score_pct"],
            },
            "signature": sig_res,
        }
    finally:
        if staging_ctx is not None:
            staging_ctx.cleanup()


def _is_safe_archive_member_name(name: str) -> bool:
    raw = str(name or "").replace("\\", "/")
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        return False
    norm = posixpath.normpath(raw)
    if norm in (".", "..") or norm.startswith("../") or "/../" in f"/{norm}/":
        return False
    return True


def _safe_extract_tar(tar_path: Path, dest_dir: Path) -> Tuple[bool, List[str]]:
    """Extract a `.tar.gz` capsule enforcing tar-slip, symlink, duplicate, member-count, and streaming byte caps."""
    issues: List[str] = []
    dest_root = dest_dir.resolve()
    try:
        with tarfile.open(tar_path, "r:*") as tf:
            members: List[tarfile.TarInfo] = []
            for m in tf:
                members.append(m)
                if len(members) > MAX_CAPSULE_MEMBERS:
                    issues.append(f"too_many_members: archive exceeds MAX_CAPSULE_MEMBERS ({MAX_CAPSULE_MEMBERS})")
                    return False, issues
            seen_norm: Set[str] = set()
            seen_casefold: Set[str] = set()
            declared_total = 0
            for m in members:
                if not _is_safe_archive_member_name(m.name):
                    issues.append(f"tar_slip_rejected: unsafe archive member path {m.name!r}")
                    continue
                if m.issym() or m.islnk() or m.ischr() or m.isblk() or m.isfifo():
                    issues.append(f"unsafe_archive_member_type: refusing special/link member {m.name!r}")
                    continue
                if not (m.isfile() or m.isdir()):
                    issues.append(f"unsafe_archive_member_type: unsupported member {m.name!r}")
                    continue
                norm_m = posixpath.normpath(str(m.name).replace("\\", "/"))
                cf_m = norm_m.casefold()
                if m.isfile():
                    if norm_m in seen_norm or cf_m in seen_casefold:
                        issues.append(f"duplicate_member: archive contains duplicate/colliding entry {m.name!r}")
                        continue
                    seen_norm.add(norm_m)
                    seen_casefold.add(cf_m)
                    if m.size < 0 or m.size > MAX_MEMBER_BYTES:
                        issues.append(f"tar_bomb_member_size: member {m.name!r} declared size {m.size} > {MAX_MEMBER_BYTES}")
                        continue
                    declared_total += m.size
                    if declared_total > MAX_TOTAL_EXTRACTED_BYTES:
                        issues.append(
                            f"tar_bomb_total_size: declared total bytes exceeded MAX_TOTAL_EXTRACTED_BYTES ({MAX_TOTAL_EXTRACTED_BYTES})"
                        )
                        continue
                target = _common.safe_resolve_under(dest_root, Path(norm_m), allow_missing=True)
                if target is None:
                    issues.append(f"tar_slip_rejected: member resolves outside capsule root {m.name!r}")
                    continue
            if issues:
                return False, issues

            actual_total = 0
            for m in members:
                norm_m = posixpath.normpath(str(m.name).replace("\\", "/"))
                target = _common.safe_resolve_under(dest_root, Path(norm_m), allow_missing=True)
                if target is None:
                    issues.append(f"tar_slip_rejected: member resolves outside capsule root {m.name!r}")
                    return False, issues
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif m.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src_f = tf.extractfile(m)
                    if src_f is None:
                        issues.append(f"unreadable_member: {m.name!r}")
                        continue
                    member_read = 0
                    aborted = False
                    with src_f, open(target, "wb") as out_f:
                        while True:
                            chunk = src_f.read(_EXTRACT_CHUNK_BYTES)
                            if not chunk:
                                break
                            member_read += len(chunk)
                            actual_total += len(chunk)
                            if member_read > MAX_MEMBER_BYTES:
                                issues.append(
                                    f"tar_bomb_member_size: member {m.name!r} extracted bytes exceeded {MAX_MEMBER_BYTES}"
                                )
                                aborted = True
                                break
                            if actual_total > MAX_TOTAL_EXTRACTED_BYTES:
                                issues.append(
                                    f"tar_bomb_total_size: cumulative extracted bytes exceeded {MAX_TOTAL_EXTRACTED_BYTES}"
                                )
                                aborted = True
                                break
                            out_f.write(chunk)
                    if aborted:
                        try:
                            target.unlink()
                        except OSError:
                            pass
                        return False, issues
    except (OSError, tarfile.TarError, EOFError, zlib.error) as e:
        issues.append(f"archive_error: {type(e).__name__}: {e}")
    return len(issues) == 0, issues


def verify_capsule(
    capsule_path: Path,
    *,
    allowed_signers: Optional[Path] = None,
    identity: str = signing.DEFAULT_IDENTITY,
) -> Dict[str, Any]:
    """Verify a NovaFabric / ReproBridge Run Capsule 100% offline (hashes, chain, PII/secrets, optional sig)."""
    cap_p = Path(capsule_path).resolve()
    issues: List[str] = []

    if not cap_p.exists():
        return {
            "ok": False,
            "capsule_path": str(cap_p),
            "files_verified": 0,
            "chain_ok": False,
            "pii_clean": False,
            "signature_verified": None,
            "issues": [f"capsule not found: {cap_p}"],
        }

    extract_ctx = tempfile.TemporaryDirectory(prefix="nn-capsule-verify-") if cap_p.is_file() else None
    try:
        if cap_p.is_file():
            assert extract_ctx is not None
            work_dir = Path(extract_ctx.name)
            ex_ok, ex_issues = _safe_extract_tar(cap_p, work_dir)
            if not ex_ok:
                return {
                    "ok": False,
                    "capsule_path": str(cap_p),
                    "files_verified": 0,
                    "chain_ok": False,
                    "pii_clean": False,
                    "signature_verified": None,
                    "issues": ex_issues,
                }
        elif cap_p.is_dir():
            if _common.is_reparse_or_symlink(Path(capsule_path)):
                return {
                    "ok": False,
                    "capsule_path": str(cap_p),
                    "files_verified": 0,
                    "chain_ok": False,
                    "pii_clean": False,
                    "signature_verified": None,
                    "issues": ["unsafe_symlink_or_reparse: refusing symlink/junction capsule directory"],
                }
            work_dir = cap_p
        else:
            return {
                "ok": False,
                "capsule_path": str(cap_p),
                "files_verified": 0,
                "chain_ok": False,
                "pii_clean": False,
                "signature_verified": None,
                "issues": [f"unsupported capsule path: {cap_p}"],
            }

        man_p = work_dir / "capsule_manifest.json"
        if not man_p.is_file():
            return {
                "ok": False,
                "capsule_path": str(cap_p),
                "files_verified": 0,
                "chain_ok": False,
                "pii_clean": False,
                "signature_verified": None,
                "issues": ["missing capsule_manifest.json"],
            }

        try:
            man = json.loads(man_p.read_text(encoding="utf-8"))
            if not isinstance(man, dict):
                raise ValueError("capsule_manifest.json is not a JSON object")
        except (OSError, ValueError) as e:
            return {
                "ok": False,
                "capsule_path": str(cap_p),
                "files_verified": 0,
                "chain_ok": False,
                "pii_clean": False,
                "signature_verified": None,
                "issues": [f"invalid capsule_manifest.json: {e}"],
            }

        if man.get("schema") != CAPSULE_SCHEMA:
            issues.append(f"schema_mismatch: expected {CAPSULE_SCHEMA!r}, got {man.get('schema')!r}")

        files_map = man.get("files")
        if not isinstance(files_map, dict):
            issues.append("invalid capsule_manifest.json: 'files' must be an object")
            files_map = {}

        # 1. Verify exact SHA-256 and byte size for every manifest-listed file (streaming 64 KiB, no symlinks/junctions)
        files_verified = 0
        expected_rel_set = set()
        for rel, meta in sorted(files_map.items()):
            if not _is_safe_archive_member_name(rel):
                issues.append(f"unsafe_manifest_path: {rel!r}")
                continue
            expected_rel_set.add(rel)
            raw_fp = work_dir / rel
            if _common.is_reparse_or_symlink(raw_fp):
                issues.append(f"unsafe_symlink_or_reparse: {rel!r}")
                continue
            fp = _common.safe_resolve_under(work_dir, Path(rel), allow_missing=False)
            if fp is None:
                if raw_fp.exists():
                    issues.append(f"path_escape: {rel!r}")
                else:
                    issues.append(f"missing_file: {rel}")
                continue
            if not fp.is_file():
                issues.append(f"missing_file: {rel}")
                continue
            want_sha = (meta or {}).get("sha256") if isinstance(meta, dict) else None
            want_sz = (meta or {}).get("size") if isinstance(meta, dict) else None
            got_sha = _sha256_file_chunked(fp)
            got_sz = fp.stat().st_size
            if not want_sha or got_sha != want_sha:
                issues.append(f"sha256_mismatch: {rel} (expected {str(want_sha)[:12]}, got {got_sha[:12]})")
            elif want_sz is not None and int(want_sz) != got_sz:
                issues.append(f"size_mismatch: {rel} (expected {want_sz}, got {got_sz})")
            else:
                files_verified += 1

        # Flag any unexpected unlisted files or symlinks/junctions inside the capsule
        meta_allowed = {"capsule_manifest.json", "capsule_manifest.json.sig"}
        safe_disk_files: List[Tuple[str, Path]] = []
        for root_walk, dirs_walk, files_walk in os.walk(work_dir, followlinks=False):
            rw_p = Path(root_walk)
            kept_dirs: List[str] = []
            for dname in sorted(dirs_walk):
                dp = rw_p / dname
                if _common.is_reparse_or_symlink(dp):
                    issues.append(f"unsafe_symlink_or_reparse: {dp.relative_to(work_dir).as_posix()}")
                    continue
                kept_dirs.append(dname)
            dirs_walk[:] = kept_dirs
            for fname in sorted(files_walk):
                disk_p = rw_p / fname
                rel_disk = disk_p.relative_to(work_dir).as_posix()
                if _common.is_reparse_or_symlink(disk_p) or _common.safe_resolve_under(work_dir, Path(rel_disk), allow_missing=False) is None:
                    issues.append(f"unsafe_symlink_or_reparse: {rel_disk}")
                    continue
                safe_disk_files.append((rel_disk, disk_p))
                if rel_disk not in expected_rel_set and rel_disk not in meta_allowed:
                    issues.append(f"unlisted_file: {rel_disk}")

        # 2. Verify bundled integrity.jsonl hash chain
        chain_p = work_dir / "integrity.jsonl"
        chain_ok, chain_tip, chain_detail = _verify_bundled_integrity_jsonl(chain_p)
        if not chain_ok:
            issues.append(f"integrity_chain_invalid: {chain_detail}")
        elif chain_p.is_file() and man.get("chain_tip") and chain_tip != man.get("chain_tip"):
            issues.append(
                f"chain_tip_mismatch: manifest={str(man.get('chain_tip'))[:16]} vs bundled={chain_tip[:16]}"
            )

        # 3. Verify zero raw PII / secret markers across all safe bundled files
        pii_findings: List[str] = []
        for rel_disk, disk_p in safe_disk_files:
            if rel_disk.endswith(_SKIP_PII_SCAN_SUFFIXES):
                continue
            try:
                if disk_p.stat().st_size > MAX_MEMBER_BYTES:
                    issues.append(f"member_too_large: {rel_disk}")
                    continue
                txt = disk_p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            hits = detect_pii_or_secrets(txt)
            if hits:
                pii_findings.append(f"{rel_disk}: {', '.join(hits)}")
                issues.append(f"pii_or_secret_detected ({rel_disk}): {', '.join(hits)}")
        pii_clean = len(pii_findings) == 0

        # 4. Optional Ed25519 signature verification strictly under CAPSULE_NAMESPACE
        sig_verified: Optional[bool] = None
        sig_p = work_dir / "capsule_manifest.json.sig"
        if allowed_signers is not None:
            if not sig_p.is_file():
                sig_verified = False
                issues.append("signature_missing: capsule_manifest.json.sig not found")
            else:
                sres = signing.verify_signature(
                    man_p,
                    sig_p,
                    Path(allowed_signers),
                    identity=identity,
                    namespace=CAPSULE_NAMESPACE,
                )
                sig_verified = bool(sres.get("ok") and sres.get("verified"))
                if not sig_verified:
                    issues.append(f"signature_invalid: {sres.get('error') or 'unverified'}")

        scorecard_doc = _common.read_json_dict(work_dir / "scorecard.json")
        return {
            "ok": len(issues) == 0,
            "capsule_path": str(cap_p),
            "schema": man.get("schema"),
            "run_id": man.get("run_id"),
            "files_verified": files_verified,
            "chain_ok": chain_ok,
            "integrity_chain_ok": chain_ok,
            "chain_tip": chain_tip,
            "pii_clean": pii_clean,
            "signature_verified": sig_verified,
            "scorecard_summary": (
                {
                    "ok": scorecard_doc.get("ok"),
                    "passed_checks": scorecard_doc.get("passed_checks"),
                    "total_checks": scorecard_doc.get("total_checks"),
                    "score_pct": scorecard_doc.get("score_pct"),
                }
                if isinstance(scorecard_doc, dict) else None
            ),
            "issues": issues,
        }
    finally:
        if extract_ctx is not None:
            extract_ctx.cleanup()


# --------------------------------------------------------------------------- CLI entrypoints

def main_data_manifest(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn data-manifest",
        description="Build a PII-safe, order-independent Merkle data manifest (experiments/data_manifest.json).",
    )
    ap.add_argument("--root", default=".", help="Project root directory")
    ap.add_argument(
        "--split",
        action="append",
        required=True,
        help="Dataset split spec NAME=PATH (repeatable, e.g. --split train=data/train.jsonl)",
    )
    ap.add_argument("--data-license", default="unknown", help="Dataset license (distinct from code/weights)")
    ap.add_argument("--model-weight-license", default="unknown", help="Pretrained model weight license")
    ap.add_argument("--code-license", default="unknown", help="Codebase license")
    ap.add_argument("--synthetic-generator", default="", help="Synthetic data generator model/tool name")
    ap.add_argument("--synthetic-prompt-hash", default="", help="SHA-256 of synthetic generation prompt")
    ap.add_argument("--synthetic-terms-url", default="", help="Synthetic data license/terms URL")
    ap.add_argument("--synthetic-share", type=float, default=0.0, help="Fraction of synthetic records [0..1]")
    ap.add_argument("--pii-salt", default=None, help="Optional commitment salt (never stored verbatim)")
    ap.add_argument("--out", default=None, help="Output path (default: <root>/experiments/data_manifest.json)")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    a = ap.parse_args(argv)

    splits: Dict[str, str] = {}
    for item in a.split:
        if "=" not in item:
            ap.error(f"invalid --split value {item!r} (expected NAME=PATH)")
        k, v = item.split("=", 1)
        splits[k.strip()] = v.strip()

    syn_meta: Optional[Dict[str, Any]] = None
    if (
        a.synthetic_generator
        or a.synthetic_prompt_hash
        or a.synthetic_terms_url
        or not _common.is_finite_real(a.synthetic_share)
        or a.synthetic_share != 0.0
    ):
        syn_meta = {
            "generator": a.synthetic_generator,
            "prompt_hash": a.synthetic_prompt_hash,
            "terms_url": a.synthetic_terms_url,
            "share": a.synthetic_share,
        }

    try:
        res = build_data_manifest(
            Path(a.root),
            splits,
            data_license=a.data_license,
            model_weight_license=a.model_weight_license,
            code_license=a.code_license,
            synthetic_meta=syn_meta,
            pii_salt=a.pii_salt,
            out_path=Path(a.out) if a.out else None,
        )
    except Exception as e:  # noqa: BLE001
        err = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        if a.as_json:
            print(json.dumps(err, indent=2))
        else:
            sys.stderr.write(f"error: {err['error']}\n")
        return 1

    if a.as_json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        print(f"data-manifest written: {res['path']} (root_merkle={res['root_merkle_sha256'][:16]})")
    return 0


def main_capsule(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn capsule",
        description="Export and offline-verify NovaFabric / ReproBridge Run Capsules & compliance scorecards.",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_exp = sub.add_parser("export", help="Export a tamper-evident Run Capsule (.tar.gz or directory).")
    p_exp.add_argument("--root", default=".", help="Project root directory")
    p_exp.add_argument("--out", required=True, help="Output capsule .tar.gz path or directory")
    p_exp.add_argument("--run-id", default=None, help="Run ID to bundle (default: latest run)")
    p_exp.add_argument("--sign-key", default=None, help="Optional Ed25519 private key (namespace nnharness.capsule/v1)")
    p_exp.add_argument("--identity", default=signing.DEFAULT_IDENTITY, help="Signer identity")
    p_exp.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    p_ver = sub.add_parser("verify", help="Verify a Run Capsule fully offline.")
    p_ver.add_argument("capsule", help="Path to capsule .tar.gz archive or directory")
    p_ver.add_argument("--allowed-signers", default=None, help="Optional OpenSSH allowed_signers file")
    p_ver.add_argument("--identity", default=signing.DEFAULT_IDENTITY, help="Expected signer identity")
    p_ver.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    p_sc = sub.add_parser("scorecard", help="Evaluate ISO 42001 / OWASP AISVS / HarnessRisk / RH-Detect & EU AI Act (2026/1744) scorecard.")
    p_sc.add_argument("--root", default=".", help="Project root directory")
    p_sc.add_argument("--eu-category", default=None, choices=sorted(EU_AI_ACT_SCHEDULE.keys()), help="EU AI Act (Regulation (EU) 2026/1744) system category")
    p_sc.add_argument("--actor-role", default=None, choices=list(EU_AI_ACT_VALID_ROLES), help="EU AI Act actor role (default: provider)")
    p_sc.add_argument("--market-entry-date", default=None, help="ISO date YYYY-MM-DD when system was placed on market / put into service")
    p_sc.add_argument("--as-of-date", default=None, help="Reference ISO date YYYY-MM-DD for applicability evaluation")
    p_sc.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    a = ap.parse_args(argv)
    if a.cmd == "export":
        res = export_capsule(
            Path(a.root),
            Path(a.out),
            run_id=a.run_id,
            sign_key=Path(a.sign_key) if a.sign_key else None,
            identity=a.identity,
        )
    elif a.cmd == "verify":
        res = verify_capsule(
            Path(a.capsule),
            allowed_signers=Path(a.allowed_signers) if a.allowed_signers else None,
            identity=a.identity,
        )
    elif a.cmd == "scorecard":
        cfg = _common.load_config(Path(a.root))
        eu_overrides: Dict[str, Any] = {}
        if a.eu_category is not None:
            eu_overrides["category"] = a.eu_category
        if a.actor_role is not None:
            eu_overrides["actor_role"] = a.actor_role
        if a.market_entry_date is not None:
            eu_overrides["market_entry_date"] = a.market_entry_date
        if a.as_of_date is not None:
            eu_overrides["as_of_date"] = a.as_of_date
        res = evaluate_compliance_scorecard(Path(a.root), cfg, eu_ai_act=eu_overrides or None)
    else:
        return 2

    if a.as_json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        print(json.dumps(res, sort_keys=True))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main_capsule())
