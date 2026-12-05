"""Live crypto-shreddable off-chain GDPR Art. 17 payload store (`nnharness.gdpr_vault`).

Pure Python 3.8+ standard library (zero third-party dependencies).

Design (Off-Chain Crypto-Shredding + Append-Only Zero-PII Integrity Ledger):
  - Raw subject payloads and 128-bit salts live strictly off-chain under
    `<root>/.claude/state/pii_vault/<subject_hash>/<record_id>.json`
    (POSIX `0o700` dirs / `0o600` files; strict `safe_resolve_under` containment and
    symlink/Windows-reparse-point rejection).
  - Subject identifiers are domain-separated SHA-256 hashed (`hash_subject_id`) so no raw
    `subject_id`, payload, or `salt_hex` ever appears in filenames or `.claude/state/integrity.jsonl`.
  - `.claude/state/integrity.jsonl` anchors ONLY zero-PII `"gdpr_commitment"` hashes and
    `"gdpr_erasure"` tombstones so Right to Erasure (GDPR Art. 17) crypto-shreds the off-chain
    record + salt and purges matching traces WITHOUT mutating or breaking the hash chain.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import compliance, integrity
from ._common import (
    is_reparse_or_symlink,
    iso_now,
    load_config_fast,
    safe_json_loads,
    safe_resolve_under,
)
from .version import VERSION

SCHEMA_GDPR_RECORD = "nnharness.gdpr_record/v1"
SCHEMA_GDPR_AUDIT = "nnharness.gdpr_audit/v1"

VAULT_REL = ".claude/state/pii_vault"
MAX_RECORD_BYTES = 16 * 1024 * 1024  # 16 MiB ceiling for vault JSON reads
MAX_TRACE_SCAN_BYTES = 16 * 1024 * 1024  # 16 MiB ceiling for trace file scans

_SUBJECT_HASH_DOMAIN = b"nn-gdpr-subject-v1\x00"
_RECORD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SUBJECT_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def hash_subject_id(subject_id: str) -> str:
    """Return domain-separated SHA-256 hex digest for `subject_id` (rejects empty/non-str)."""
    if not isinstance(subject_id, str) or not subject_id.strip():
        raise ValueError("subject_id must be a non-empty string")
    return hashlib.sha256(_SUBJECT_HASH_DOMAIN + subject_id.strip().encode("utf-8")).hexdigest()


def _validate_record_id(record_id: Optional[str], *, allow_generate: bool) -> str:
    if record_id is None:
        if allow_generate:
            return f"rec-{secrets.token_hex(6)}"
        raise ValueError("record_id is required")
    if not isinstance(record_id, str):
        raise ValueError("record_id must be a string")
    rid = record_id.strip()
    if (
        not rid
        or "\x00" in rid
        or "/" in rid
        or "\\" in rid
        or ".." in rid
        or not _RECORD_ID_RE.fullmatch(rid)
    ):
        raise ValueError(
            f"invalid record_id {record_id!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$ without '..'"
        )
    return rid


def _validate_category(category: str) -> str:
    raw = str(category if category is not None else "trace").strip()
    cleaned = compliance.scrub_pii_and_secrets_text(raw).strip()[:64]
    return cleaned or "trace"


def _chmod_posix(path: Path, mode: int) -> None:
    if os.name != "nt":
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _fsync_dir_posix(dir_path: Path) -> None:
    if os.name == "nt":
        return
    o_dir = getattr(os, "O_DIRECTORY", 0)
    fd = -1
    try:
        fd = os.open(str(dir_path), os.O_RDONLY | o_dir)
        os.fsync(fd)
    except OSError:
        pass
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _vault_root(root: Path, *, create: bool = False) -> Path:
    """Resolve `<root>/.claude/state/pii_vault`, rejecting symlinks/reparse points on every ancestor."""
    root_p = Path(root).resolve()
    claude_dir = root_p / ".claude"
    state_dir = claude_dir / "state"
    vault_dir = state_dir / "pii_vault"

    for anc in (claude_dir, state_dir, vault_dir):
        if anc.exists() and is_reparse_or_symlink(anc):
            raise ValueError(f"refusing symlink or reparse point in vault path: {anc}")

    if create:
        state_dir.mkdir(parents=True, exist_ok=True)
        if is_reparse_or_symlink(claude_dir) or is_reparse_or_symlink(state_dir):
            raise ValueError(f"refusing symlink or reparse point in state path: {state_dir}")
        vault_dir.mkdir(parents=True, exist_ok=True)
        _chmod_posix(vault_dir, 0o700)

    resolved = safe_resolve_under(root_p, Path(VAULT_REL), allow_missing=not create)
    if resolved is None or is_reparse_or_symlink(resolved):
        raise ValueError(f"pii_vault path escapes root or is a symlink/reparse point: {vault_dir}")
    return resolved


def _subject_dir(vault_dir: Path, subject_hash: str, *, create: bool = False) -> Path:
    if not isinstance(subject_hash, str) or not _SUBJECT_HASH_RE.fullmatch(subject_hash):
        raise ValueError(f"invalid subject_hash: {subject_hash!r}")
    sdir = vault_dir / subject_hash
    if sdir.exists() and is_reparse_or_symlink(sdir):
        raise ValueError(f"refusing symlink or reparse point subject directory: {sdir}")
    if create:
        sdir.mkdir(parents=True, exist_ok=True)
        _chmod_posix(sdir, 0o700)
    resolved = safe_resolve_under(vault_dir, Path(subject_hash), allow_missing=not create)
    if resolved is None or is_reparse_or_symlink(resolved):
        raise ValueError(f"subject directory escapes vault or is a symlink/reparse point: {sdir}")
    return resolved


def _record_path(subj_dir: Path, record_id: str, *, allow_missing: bool) -> Path:
    fname = f"{record_id}.json"
    cand = subj_dir / fname
    if cand.exists() and is_reparse_or_symlink(cand):
        raise ValueError(f"refusing symlink or reparse point record file: {cand}")
    resolved = safe_resolve_under(subj_dir, Path(fname), allow_missing=allow_missing)
    if resolved is None or is_reparse_or_symlink(resolved):
        raise ValueError(f"record path escapes subject directory or is a symlink/reparse point: {cand}")
    return resolved


def _atomic_write_bytes(
    target: Path,
    data: bytes,
    *,
    private: bool = False,
    tries: int = 20,
    sleep_s: float = 0.025,
) -> None:
    """Atomically write bytes via sibling temp file + fsync + Windows-safe bounded os.replace()."""
    if target.exists() and is_reparse_or_symlink(target):
        raise ValueError(f"refusing atomic write over symlink/reparse point: {target}")
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    replaced = False
    try:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | int(getattr(os, "O_BINARY", 0))
        mode = 0o600 if private else 0o644
        fd = os.open(str(tmp), flags, mode)
        try:
            fh = os.fdopen(fd, "wb")
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        with fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if private:
            _chmod_posix(tmp, 0o600)
        max_tries = max(1, int(tries))
        for attempt in range(max_tries):
            try:
                os.replace(tmp, target)
                replaced = True
                break
            except PermissionError:
                if attempt + 1 >= max_tries:
                    raise
                time.sleep(float(sleep_s))
        if private:
            _chmod_posix(target, 0o600)
        _fsync_dir_posix(target.parent)
    finally:
        if not replaced:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass


def _atomic_write_private_json(target: Path, obj: Any) -> None:
    raw = (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    _atomic_write_bytes(target, raw, private=True)


def _crypto_shred_file(fp: Path) -> None:
    """Overwrite a regular file in-place with zero bytes + flush + fsync BEFORE unlinking."""
    if is_reparse_or_symlink(fp):
        raise ValueError(f"refusing to crypto-shred symlink or reparse point: {fp}")
    try:
        st_size = fp.stat().st_size
    except FileNotFoundError:
        return
    if st_size > 0:
        for attempt in range(2):
            try:
                with open(fp, "r+b") as fh:
                    fh.seek(0)
                    remaining = st_size
                    zero_block = b"\x00" * min(65536, remaining)
                    while remaining > 0:
                        n = min(len(zero_block), remaining)
                        fh.write(zero_block[:n])
                        remaining -= n
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
                break
            except PermissionError:
                if attempt == 0:
                    try:
                        os.chmod(fp, 0o600)
                    except OSError:
                        raise
                else:
                    raise
    fp.unlink()
    _fsync_dir_posix(fp.parent)


def _read_bounded_bytes(path: Path, max_bytes: int) -> Tuple[Optional[bytes], bool]:
    """Read up to `max_bytes` from a non-symlink regular file. Returns `(bytes_or_None, too_large)`."""
    if not path.is_file() or is_reparse_or_symlink(path):
        return None, False
    try:
        st = path.stat()
    except OSError:
        return None, False
    if st.st_size > max_bytes:
        return None, True
    try:
        with open(path, "rb") as fh:
            data = fh.read(max_bytes + 1)
    except OSError:
        return None, False
    if len(data) > max_bytes:
        return None, True
    return data, False


def _scan_gdpr_integrity_events(root: Path) -> Tuple[
    Dict[Tuple[str, str], Dict[str, Any]],
    Dict[Tuple[str, str], Dict[str, Any]],
    Dict[str, int],
    Set[str],
    List[str],
    str,
]:
    """Scan `.claude/state/integrity.jsonl` for GDPR commitments and erasures in chronological order.

    Returns:
      - `active_commitments`: `(subject_hash, record_id) -> {"commitment_sha256", "category", "seq"}`
      - `erased_commitments`: `(subject_hash, record_id) -> {"commitment_sha256", "category", "seq", "erased_seq"}`
      - `latest_erasure_seq`: `subject_hash -> latest gdpr_erasure seq`
      - `erased_subjects`: set of `subject_hash` values whose latest GDPR state is erased (no active records)
      - `event_issues`: structural or PII hygiene issues observed inside integrity.jsonl GDPR rows
      - `raw_chain_text`: raw UTF-8 text of integrity.jsonl (for zero-salt leakage scan)
    """
    chain_path = root / integrity.INTEGRITY_REL
    active: Dict[Tuple[str, str], Dict[str, Any]] = {}
    erased_recs: Dict[Tuple[str, str], Dict[str, Any]] = {}
    latest_erasure_seq: Dict[str, int] = {}
    erased_subjects: Set[str] = set()
    event_issues: List[str] = []

    if is_reparse_or_symlink(chain_path):
        event_issues.append(f"{integrity.INTEGRITY_REL} is a symlink or reparse point")
        return active, erased_recs, latest_erasure_seq, erased_subjects, event_issues, ""
    if not chain_path.is_file():
        return active, erased_recs, latest_erasure_seq, erased_subjects, event_issues, ""

    try:
        raw_text = chain_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        event_issues.append(f"unreadable {integrity.INTEGRITY_REL}: {exc}")
        return active, erased_recs, latest_erasure_seq, erased_subjects, event_issues, ""

    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        s = raw_line.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        ev_kind = row.get("event")
        if ev_kind not in ("gdpr_commitment", "gdpr_erasure"):
            continue
        data = row.get("data")
        if not isinstance(data, dict):
            event_issues.append(f"line {line_no}: {ev_kind} event missing data object")
            continue

        for forbidden_key in ("salt_hex", "payload", "subject_id"):
            if forbidden_key in data:
                event_issues.append(
                    f"line {line_no}: {ev_kind} event in integrity.jsonl contains forbidden field {forbidden_key!r}"
                )
        pii_hits = compliance.detect_pii_or_secrets(json.dumps(data, sort_keys=True, ensure_ascii=False))
        if pii_hits:
            event_issues.append(
                f"line {line_no}: {ev_kind} event in integrity.jsonl contains raw PII/secret markers: {', '.join(pii_hits)}"
            )

        sh = data.get("subject_hash")
        seq_val = row.get("seq")
        seq_int = int(seq_val) if isinstance(seq_val, int) and not isinstance(seq_val, bool) else line_no
        if not isinstance(sh, str) or not _SUBJECT_HASH_RE.fullmatch(sh):
            event_issues.append(f"line {line_no}: {ev_kind} event has invalid subject_hash")
            continue

        if ev_kind == "gdpr_commitment":
            rid = data.get("record_id")
            comm = data.get("commitment_sha256")
            if not isinstance(rid, str) or not _RECORD_ID_RE.fullmatch(rid):
                event_issues.append(f"line {line_no}: gdpr_commitment has invalid record_id")
                continue
            if not isinstance(comm, str) or len(comm.strip()) != 64:
                event_issues.append(f"line {line_no}: gdpr_commitment has invalid commitment_sha256")
                continue
            key = (sh, rid)
            active[key] = {
                "subject_hash": sh,
                "record_id": rid,
                "category": str(data.get("category") or "trace"),
                "commitment_sha256": comm.strip().lower(),
                "seq": seq_int,
            }
            erased_recs.pop(key, None)
            erased_subjects.discard(sh)
        elif ev_kind == "gdpr_erasure":
            latest_erasure_seq[sh] = seq_int
            erased_subjects.add(sh)
            to_move = [k for k in active if k[0] == sh]
            for k in to_move:
                rec_info = dict(active.pop(k))
                rec_info["erased_seq"] = seq_int
                erased_recs[k] = rec_info

    return active, erased_recs, latest_erasure_seq, erased_subjects, event_issues, raw_text


def store_subject_payload(
    root: Path,
    subject_id: str,
    payload: Any,
    *,
    category: str = "trace",
    record_id: Optional[str] = None,
    lock_fn: Any = None,
) -> Dict[str, Any]:
    """Store a crypto-shreddable subject payload off-chain and anchor its salted commitment in `integrity.jsonl`."""
    root_p = Path(root).resolve()
    sh = hash_subject_id(subject_id)
    rid = _validate_record_id(record_id, allow_generate=True)
    cat = _validate_category(category)

    comm = compliance.make_salted_commitment(payload)
    vault_dir = _vault_root(root_p, create=True)
    subj_dir = _subject_dir(vault_dir, sh, create=True)
    rec_path = _record_path(subj_dir, rid, allow_missing=True)

    record: Dict[str, Any] = {
        "schema": SCHEMA_GDPR_RECORD,
        "harness_version": VERSION,
        "subject_hash": sh,
        "record_id": rid,
        "category": cat,
        "salt_hex": comm["salt_hex"],
        "commitment_sha256": comm["commitment_sha256"],
        "payload": payload,
        "created_at": iso_now(),
    }
    _atomic_write_private_json(rec_path, record)

    ev = integrity.append_integrity_event(
        root_p,
        "gdpr_commitment",
        {
            "subject_hash": sh,
            "record_id": rid,
            "category": cat,
            "commitment_sha256": comm["commitment_sha256"],
        },
        lock_fn=lock_fn,
    )
    return {
        "ok": True,
        "subject_hash": sh,
        "record_id": rid,
        "category": cat,
        "commitment_sha256": comm["commitment_sha256"],
        "integrity_seq": ev["seq"],
    }


def verify_subject_record(root: Path, subject_id: str, record_id: str) -> Dict[str, Any]:
    """Verify an off-chain GDPR vault record against its anchored commitment and erasure status."""
    root_p = Path(root).resolve()
    sh = hash_subject_id(subject_id)
    rid = _validate_record_id(record_id, allow_generate=False)

    vault_dir = _vault_root(root_p, create=False)
    subj_dir = _subject_dir(vault_dir, sh, create=False)
    rec_path = _record_path(subj_dir, rid, allow_missing=True)
    file_exists = rec_path.exists()

    active, erased_recs, latest_erasure_seq, erased_subjects, _, _ = _scan_gdpr_integrity_events(root_p)
    key = (sh, rid)

    if key in erased_recs or (key not in active and (sh in erased_subjects or sh in latest_erasure_seq)):
        erased_info = erased_recs.get(key)
        return {
            "ok": not file_exists,
            "status": "erased",
            "subject_hash": sh,
            "record_id": rid,
            "raw_present": file_exists,
            "commitment_sha256": erased_info.get("commitment_sha256") if erased_info else None,
            "erased_seq": (
                erased_info.get("erased_seq") if erased_info else latest_erasure_seq.get(sh)
            ),
        }

    if key not in active:
        return {
            "ok": False,
            "status": "unanchored" if file_exists else "not_found",
            "subject_hash": sh,
            "record_id": rid,
            "raw_present": file_exists,
        }

    anchored = active[key]
    anchored_comm = str(anchored["commitment_sha256"])
    if not rec_path.is_file():
        return {
            "ok": False,
            "status": "missing",
            "subject_hash": sh,
            "record_id": rid,
            "category": anchored.get("category"),
            "commitment_sha256": anchored_comm,
            "raw_present": False,
        }

    raw_bytes, too_large = _read_bounded_bytes(rec_path, MAX_RECORD_BYTES)
    if too_large or raw_bytes is None:
        return {
            "ok": False,
            "status": "tampered",
            "subject_hash": sh,
            "record_id": rid,
            "category": anchored.get("category"),
            "commitment_sha256": anchored_comm,
            "raw_present": True,
            "error": "record unreadable or exceeds size ceiling",
        }
    try:
        rec = safe_json_loads(raw_bytes)
    except ValueError as exc:
        return {
            "ok": False,
            "status": "tampered",
            "subject_hash": sh,
            "record_id": rid,
            "category": anchored.get("category"),
            "commitment_sha256": anchored_comm,
            "raw_present": True,
            "error": str(exc),
        }

    if not isinstance(rec, dict):
        return {
            "ok": False,
            "status": "tampered",
            "subject_hash": sh,
            "record_id": rid,
            "category": anchored.get("category"),
            "commitment_sha256": anchored_comm,
            "raw_present": True,
            "error": "record is not a JSON object",
        }

    matched = (
        rec.get("subject_hash") == sh
        and rec.get("record_id") == rid
        and str(rec.get("commitment_sha256") or "").strip().lower() == anchored_comm
        and isinstance(rec.get("salt_hex"), str)
        and compliance.verify_salted_commitment(rec.get("payload"), str(rec.get("salt_hex") or ""), anchored_comm)
    )
    return {
        "ok": matched,
        "status": "verified" if matched else "tampered",
        "subject_hash": sh,
        "record_id": rid,
        "category": anchored.get("category"),
        "commitment_sha256": anchored_comm,
        "raw_present": True,
    }


def _text_matches_subject(text: str, raw_subject: str, subject_hash: str) -> bool:
    if raw_subject in text or subject_hash in text:
        return True
    return False


def _obj_matches_subject(obj: Any, raw_subject: str, subject_hash: str) -> bool:
    try:
        serialized = json.dumps(obj, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        serialized = str(obj)
    return _text_matches_subject(serialized, raw_subject, subject_hash)


def _purge_jsonl_trace(fp: Path, raw_subject: str, subject_hash: str) -> int:
    raw_bytes, too_large = _read_bounded_bytes(fp, MAX_TRACE_SCAN_BYTES)
    if too_large or raw_bytes is None:
        return 0
    text = raw_bytes.decode("utf-8", errors="replace")
    lines = text.splitlines()
    kept: List[str] = []
    removed = 0
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        hit = _text_matches_subject(line, raw_subject, subject_hash)
        if not hit:
            try:
                parsed = json.loads(stripped)
                hit = _obj_matches_subject(parsed, raw_subject, subject_hash)
            except ValueError:
                pass
        if hit:
            removed += 1
        else:
            kept.append(line)
    if removed == 0:
        return 0
    if not kept:
        _crypto_shred_file(fp)
    else:
        _atomic_write_bytes(fp, ("\n".join(kept) + "\n").encode("utf-8"), private=False)
    return removed


def _purge_json_trace(fp: Path, raw_subject: str, subject_hash: str) -> int:
    raw_bytes, too_large = _read_bounded_bytes(fp, MAX_TRACE_SCAN_BYTES)
    if too_large or raw_bytes is None:
        return 0
    text = raw_bytes.decode("utf-8", errors="replace")
    parsed: Any = None
    parsed_ok = False
    try:
        parsed = safe_json_loads(raw_bytes)
        parsed_ok = True
    except ValueError:
        pass

    hit = _text_matches_subject(text, raw_subject, subject_hash)
    if not hit and parsed_ok:
        hit = _obj_matches_subject(parsed, raw_subject, subject_hash)
    if not hit:
        return 0

    if parsed_ok and isinstance(parsed, list):
        kept_items = [item for item in parsed if not _obj_matches_subject(item, raw_subject, subject_hash)]
        removed = len(parsed) - len(kept_items)
        if removed <= 0:
            _crypto_shred_file(fp)
            return 1
        if not kept_items:
            _crypto_shred_file(fp)
        else:
            out_bytes = (json.dumps(kept_items, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
            _atomic_write_bytes(fp, out_bytes, private=False)
        return removed

    if parsed_ok and isinstance(parsed, dict):
        # If top-level fields outside a `spans`/`records` list are clean, redact only matching entries.
        for list_key in ("spans", "records", "entries", "events"):
            lst = parsed.get(list_key)
            if isinstance(lst, list):
                rest = {k: v for k, v in parsed.items() if k != list_key}
                if not _obj_matches_subject(rest, raw_subject, subject_hash):
                    kept_lst = [item for item in lst if not _obj_matches_subject(item, raw_subject, subject_hash)]
                    removed = len(lst) - len(kept_lst)
                    if removed > 0:
                        if not kept_lst:
                            _crypto_shred_file(fp)
                        else:
                            updated = dict(parsed)
                            updated[list_key] = kept_lst
                            out_bytes = (
                                json.dumps(updated, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
                            ).encode("utf-8")
                            _atomic_write_bytes(fp, out_bytes, private=False)
                        return removed
        _crypto_shred_file(fp)
        return 1

    _crypto_shred_file(fp)
    return 1


def _collect_trace_candidates(root_p: Path) -> List[Path]:
    """Collect bounded, non-symlink trace files under `experiments/genai_traces/` and `experiments/traces/`."""
    exp_dir = root_p / "experiments"
    if not exp_dir.is_dir() or is_reparse_or_symlink(exp_dir):
        return []
    candidates: List[Path] = []
    seen: Set[Path] = set()

    def _add_file(base_dir: Path, fp: Path) -> None:
        if is_reparse_or_symlink(fp) or not fp.is_file():
            return
        res = safe_resolve_under(base_dir, fp, allow_missing=False)
        if res is None or is_reparse_or_symlink(res) or res in seen:
            return
        seen.add(res)
        candidates.append(res)

    genai_dir = exp_dir / "genai_traces"
    if genai_dir.is_dir() and not is_reparse_or_symlink(genai_dir):
        genai_res = safe_resolve_under(root_p, genai_dir, allow_missing=False)
        if genai_res is not None:
            for pat in ("*.json", "*.jsonl"):
                for fp in sorted(genai_res.glob(pat)):
                    _add_file(genai_res, fp)

    traces_dir = exp_dir / "traces"
    if traces_dir.is_dir() and not is_reparse_or_symlink(traces_dir):
        traces_res = safe_resolve_under(root_p, traces_dir, allow_missing=False)
        if traces_res is not None:
            for pat in ("*.jsonl", "*.json"):
                for fp in sorted(traces_res.glob(pat)):
                    _add_file(traces_res, fp)
            # Also scan one-level campaign trace subdirectories (`experiments/traces/<campaign>/iter_*.json|*.jsonl`)
            try:
                entries = sorted(os.scandir(traces_res), key=lambda e: e.name)
            except OSError:
                entries = []
            for entry in entries:
                sub_p = Path(entry.path)
                if is_reparse_or_symlink(sub_p) or not entry.is_dir(follow_symlinks=False):
                    continue
                sub_res = safe_resolve_under(traces_res, sub_p, allow_missing=False)
                if sub_res is None:
                    continue
                for pat in ("*.jsonl", "*.json"):
                    for fp in sorted(sub_res.glob(pat)):
                        _add_file(sub_res, fp)

    return candidates


def _purge_subject_traces(root_p: Path, raw_subject: str, subject_hash: str) -> int:
    purged = 0
    for fp in _collect_trace_candidates(root_p):
        suf = fp.suffix.lower()
        if suf == ".jsonl":
            purged += _purge_jsonl_trace(fp, raw_subject, subject_hash)
        elif suf == ".json":
            purged += _purge_json_trace(fp, raw_subject, subject_hash)
    return purged


def erase_subject(
    root: Path,
    subject_id: str,
    *,
    reason: str = "gdpr_art17_request",
    purge_traces: bool = True,
    lock_fn: Any = None,
) -> Dict[str, Any]:
    """Crypto-shred all off-chain vault records for `subject_id`, purge matching traces, and anchor a zero-PII tombstone."""
    root_p = Path(root).resolve()
    sh = hash_subject_id(subject_id)
    raw_subject = subject_id.strip()

    erased_records = 0
    vault_dir = _vault_root(root_p, create=False)
    if vault_dir.is_dir():
        subj_dir = _subject_dir(vault_dir, sh, create=False)
        if subj_dir.exists():
            if not subj_dir.is_dir() or is_reparse_or_symlink(subj_dir):
                raise ValueError(f"refusing non-directory or symlinked subject vault path: {subj_dir}")
            # Walk bottom-up rejecting any symlink/reparse point before shredding and unlinking
            files_to_shred: List[Path] = []
            dirs_to_remove: List[Path] = []

            def _collect_shred(cur: Path) -> None:
                if is_reparse_or_symlink(cur):
                    raise ValueError(f"refusing symlink or reparse point inside subject vault: {cur}")
                if safe_resolve_under(subj_dir, cur, allow_missing=False) is None:
                    raise ValueError(f"subject vault entry escaped containment: {cur}")
                with os.scandir(cur) as it:
                    entries = sorted(it, key=lambda e: e.name)
                for entry in entries:
                    ep = Path(entry.path)
                    if is_reparse_or_symlink(ep):
                        raise ValueError(f"refusing symlink or reparse point inside subject vault: {ep}")
                    if safe_resolve_under(subj_dir, ep, allow_missing=False) is None:
                        raise ValueError(f"subject vault entry escaped containment: {ep}")
                    if entry.is_dir(follow_symlinks=False):
                        _collect_shred(ep)
                        dirs_to_remove.append(ep)
                    elif entry.is_file(follow_symlinks=False):
                        files_to_shred.append(ep)
                    else:
                        raise ValueError(f"refusing special filesystem entry in subject vault: {ep}")

            _collect_shred(subj_dir)
            for fp in files_to_shred:
                _crypto_shred_file(fp)
                erased_records += 1
            for d in dirs_to_remove:
                d.rmdir()
            subj_dir.rmdir()
            _fsync_dir_posix(vault_dir)

    traces_purged = _purge_subject_traces(root_p, raw_subject, sh) if purge_traces else 0

    clean_reason = str(reason or "gdpr_art17_request").replace(raw_subject, "[REDACTED_SUBJECT]")
    clean_reason = compliance.scrub_pii_and_secrets_text(clean_reason).strip()[:160] or "gdpr_art17_request"

    ev = integrity.append_integrity_event(
        root_p,
        "gdpr_erasure",
        {
            "subject_hash": sh,
            "erased_records": erased_records,
            "traces_purged": traces_purged,
            "reason": clean_reason,
        },
        lock_fn=lock_fn,
    )

    cfg = load_config_fast(root_p)
    v = integrity.verify_integrity(root_p, cfg)
    return {
        "ok": True,
        "subject_hash": sh,
        "erased_records": erased_records,
        "traces_purged": traces_purged,
        "reason": clean_reason,
        "integrity_seq": ev["seq"],
        "integrity_chain_ok": bool(v.get("ok")),
        "at": iso_now(),
    }


def audit_vault(root: Path) -> Dict[str, Any]:
    """Audit GDPR Art. 17 off-chain vault records, erasures, zero-salt chain hygiene, and integrity chain."""
    root_p = Path(root).resolve()
    issues: List[str] = []

    active, erased_recs, latest_erasure_seq, erased_subjects, event_issues, raw_chain_text = (
        _scan_gdpr_integrity_events(root_p)
    )
    issues.extend(event_issues)

    # 3a. Verify zero `"salt_hex"` key literals appear anywhere inside integrity.jsonl
    if raw_chain_text and '"salt_hex"' in raw_chain_text:
        issues.append("integrity.jsonl contains forbidden 'salt_hex' marker")

    # Check vault root safety without creating directories
    vault_dir_raw = root_p / VAULT_REL
    vault_safe = True
    vault_dir: Optional[Path] = None
    try:
        vault_dir = _vault_root(root_p, create=False)
    except ValueError as exc:
        vault_safe = False
        issues.append(str(exc))

    # Collect any on-chain salt leaks from all existing files in pii_vault and detect symlinks
    observed_salts: Set[str] = set()
    if vault_safe and vault_dir is not None and vault_dir.is_dir():
        try:
            subj_entries = sorted(os.scandir(vault_dir), key=lambda e: e.name)
        except OSError as exc:
            issues.append(f"unreadable pii_vault directory: {exc}")
            subj_entries = []
        for s_entry in subj_entries:
            sp = Path(s_entry.path)
            if is_reparse_or_symlink(sp):
                issues.append(f"symlink or reparse point detected in pii_vault: {s_entry.name}")
                continue
            if not s_entry.is_dir(follow_symlinks=False):
                continue
            try:
                rec_entries = sorted(os.scandir(sp), key=lambda e: e.name)
            except OSError:
                continue
            for r_entry in rec_entries:
                rp = Path(r_entry.path)
                if is_reparse_or_symlink(rp):
                    issues.append(f"symlink or reparse point detected in pii_vault/{s_entry.name}/{r_entry.name}")
                    continue
                if r_entry.is_file(follow_symlinks=False) and r_entry.name.endswith(".json"):
                    raw_b, too_large = _read_bounded_bytes(rp, MAX_RECORD_BYTES)
                    if raw_b is not None and not too_large:
                        try:
                            obj = safe_json_loads(raw_b)
                            if isinstance(obj, dict):
                                sh_val = obj.get("salt_hex")
                                if isinstance(sh_val, str) and len(sh_val.strip()) >= 32:
                                    observed_salts.add(sh_val.strip().lower())
                        except ValueError:
                            pass

    # 3b. Verify zero raw off-chain salt_hex values appear inside integrity.jsonl
    if raw_chain_text and observed_salts:
        chain_lower = raw_chain_text.lower()
        for salt_val in sorted(observed_salts):
            if salt_val in chain_lower:
                issues.append(f"raw off-chain salt_hex leaked into {integrity.INTEGRITY_REL}")
                break

    # 1. Verify every active (non-erased) commitment has a valid off-chain file passing verify_salted_commitment()
    verified_records = 0
    for (sh, rid), info in sorted(active.items()):
        if not vault_safe or vault_dir is None:
            issues.append(f"active record {sh[:12]}/{rid}: vault root unsafe")
            continue
        try:
            sdir = _subject_dir(vault_dir, sh, create=False)
            rp = _record_path(sdir, rid, allow_missing=True)
        except ValueError as exc:
            issues.append(f"active record {sh[:12]}/{rid}: {exc}")
            continue
        if not rp.is_file():
            issues.append(f"active record {sh[:12]}/{rid}: off-chain file missing")
            continue
        raw_b, too_large = _read_bounded_bytes(rp, MAX_RECORD_BYTES)
        if too_large or raw_b is None:
            issues.append(f"active record {sh[:12]}/{rid}: unreadable or exceeds size ceiling")
            continue
        try:
            rec = safe_json_loads(raw_b)
        except ValueError as exc:
            issues.append(f"active record {sh[:12]}/{rid}: corrupt JSON ({exc})")
            continue
        if not isinstance(rec, dict):
            issues.append(f"active record {sh[:12]}/{rid}: record is not a JSON object")
            continue
        anchored_comm = str(info["commitment_sha256"])
        salt_hex = rec.get("salt_hex")
        if (
            rec.get("subject_hash") == sh
            and rec.get("record_id") == rid
            and str(rec.get("commitment_sha256") or "").strip().lower() == anchored_comm
            and isinstance(salt_hex, str)
            and compliance.verify_salted_commitment(rec.get("payload"), salt_hex, anchored_comm)
        ):
            verified_records += 1
        else:
            issues.append(f"active record {sh[:12]}/{rid}: salted commitment verification failed")

    # 2. Verify every erased subject_hash has 0 files remaining under pii_vault/<subject_hash>/
    if vault_safe and vault_dir is not None:
        for sh in sorted(erased_subjects):
            sdir_cand = vault_dir / sh
            if is_reparse_or_symlink(sdir_cand):
                issues.append(f"erased subject {sh[:12]}: subject path is a symlink or reparse point")
                continue
            if sdir_cand.exists():
                remaining = 0
                if sdir_cand.is_dir():
                    for _, _, fnames in os.walk(sdir_cand, followlinks=False):
                        remaining += len(fnames)
                else:
                    remaining = 1
                if remaining > 0:
                    issues.append(
                        f"erased subject {sh[:12]} still has {remaining} file(s) under {VAULT_REL}/{sh}"
                    )
        # Also verify individually erased records (even if subject later re-enrolled a new record) are gone
        for (sh, rid) in sorted(erased_recs.keys()):
            rp_cand = vault_dir / sh / f"{rid}.json"
            if rp_cand.exists() or is_reparse_or_symlink(rp_cand):
                issues.append(f"erased record {sh[:12]}/{rid} still present on disk under {VAULT_REL}")
    elif erased_subjects or erased_recs:
        issues.append(f"cannot verify erased subjects: unsafe vault path {vault_dir_raw}")

    # 4. Verify integrity chain via integrity.verify_integrity(root, cfg)
    cfg = load_config_fast(root_p)
    vi = integrity.verify_integrity(root_p, cfg)
    integrity_chain_ok = bool(vi.get("ok"))
    if not integrity_chain_ok:
        for vi_issue in (vi.get("issues") or ["integrity verification failed"]):
            issues.append(f"integrity: {vi_issue}")

    all_erased_subjects = set(erased_subjects) | set(latest_erasure_seq.keys())
    active_count = len(active)
    ok = (len(issues) == 0) and integrity_chain_ok and (verified_records == active_count)
    return {
        "schema": SCHEMA_GDPR_AUDIT,
        "harness_version": VERSION,
        "ok": ok,
        "active_records": active_count,
        "verified_records": verified_records,
        "erased_subjects": len(all_erased_subjects),
        "integrity_chain_ok": integrity_chain_ok,
        "issues": issues,
        "checked_at": iso_now(),
    }


def _add_common_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", dest="sub_root", default=None, help="Project root directory")
    parser.add_argument("--json", dest="sub_json", action="store_true", help="Emit JSON output")


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint for `nn gdpr` (`store`, `verify`, `erase`, `audit`)."""
    ap = argparse.ArgumentParser(
        prog="nn gdpr",
        description="GDPR Art. 17 crypto-shreddable off-chain PII payload vault & zero-PII ledger audit.",
    )
    ap.add_argument("--root", default=None, help="Project root directory (default: .)")
    ap.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")
    sub = ap.add_subparsers(dest="subcmd")

    p_store = sub.add_parser("store", help="Store a subject payload off-chain and anchor a salted commitment.")
    _add_common_cli_args(p_store)
    p_store.add_argument("--subject", required=True, help="Raw subject identifier (hashed before storage)")
    p_store.add_argument("--payload-json", default=None, help="Inline JSON payload string")
    p_store.add_argument("--payload-file", default=None, help="Path to a UTF-8 JSON payload file")
    p_store.add_argument("--category", default="trace", help="Record category label (default: trace)")
    p_store.add_argument("--record-id", default=None, help="Optional record ID (default: auto rec-<12hex>)")

    p_verify = sub.add_parser("verify", help="Verify an off-chain subject record against integrity.jsonl.")
    _add_common_cli_args(p_verify)
    p_verify.add_argument("--subject", required=True, help="Raw subject identifier")
    p_verify.add_argument("--record-id", required=True, help="Record ID to verify")

    p_erase = sub.add_parser("erase", help="Crypto-shred all vault records & matching traces for a subject.")
    _add_common_cli_args(p_erase)
    p_erase.add_argument("--subject", required=True, help="Raw subject identifier to erase")
    p_erase.add_argument("--reason", default="gdpr_art17_request", help="Zero-PII erasure reason label")
    p_erase.add_argument(
        "--no-purge-traces",
        action="store_true",
        help="Do not scan/purge experiments/genai_traces and experiments/traces",
    )

    p_audit = sub.add_parser("audit", help="Audit vault commitments, erasures, salt hygiene, and integrity chain.")
    _add_common_cli_args(p_audit)

    args = ap.parse_args(list(argv) if argv is not None else None)
    if not args.subcmd:
        ap.print_help()
        return 2

    root_arg = getattr(args, "sub_root", None) or args.root or "."
    root_p = Path(root_arg).resolve()
    try:
        if args.subcmd == "store":
            if bool(args.payload_json is not None) == bool(args.payload_file is not None):
                raise ValueError("provide exactly one of --payload-json or --payload-file")
            if args.payload_json is not None:
                payload = safe_json_loads(args.payload_json, max_bytes=MAX_RECORD_BYTES)
            else:
                pf = Path(args.payload_file)
                if is_reparse_or_symlink(pf):
                    raise ValueError(f"refusing symlinked payload file: {pf}")
                raw_b, too_large = _read_bounded_bytes(pf, MAX_RECORD_BYTES)
                if too_large:
                    raise ValueError(f"payload file exceeds {MAX_RECORD_BYTES} bytes: {pf}")
                if raw_b is None:
                    raise FileNotFoundError(f"payload file not found: {pf}")
                payload = safe_json_loads(raw_b, max_bytes=MAX_RECORD_BYTES)
            out = store_subject_payload(
                root_p,
                args.subject,
                payload,
                category=args.category,
                record_id=args.record_id,
            )
        elif args.subcmd == "verify":
            out = verify_subject_record(root_p, args.subject, args.record_id)
        elif args.subcmd == "erase":
            out = erase_subject(
                root_p,
                args.subject,
                reason=args.reason,
                purge_traces=not bool(args.no_purge_traces),
            )
        elif args.subcmd == "audit":
            out = audit_vault(root_p)
        else:
            ap.print_help()
            return 2
    except (ValueError, FileNotFoundError, OSError, RuntimeError) as exc:
        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    print(json.dumps(out, indent=2, sort_keys=True, ensure_ascii=False))
    return 0 if out.get("ok") else 1


__all__ = [
    "SCHEMA_GDPR_RECORD",
    "SCHEMA_GDPR_AUDIT",
    "VAULT_REL",
    "MAX_RECORD_BYTES",
    "MAX_TRACE_SCAN_BYTES",
    "hash_subject_id",
    "store_subject_payload",
    "verify_subject_record",
    "erase_subject",
    "audit_vault",
    "main",
]


if __name__ == "__main__":
    sys.exit(main())
