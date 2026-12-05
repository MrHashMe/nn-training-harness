#!/usr/bin/env python3
"""Validate and merge offline advisory database overlays for `nnharness.audit_stack`.

Pure Python 3.8+ stdlib only (zero network calls).
Usage:
  python tools/update_advisories.py --check
  python tools/update_advisories.py --merge custom_overlay.json --out merged.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from nnharness import audit_stack  # noqa: E402
from nnharness._common import atomic_write_json  # noqa: E402

_CANONICAL_DB_PATH = SRC / "nnharness" / "data" / "advisories.json"
_LEGACY_DB_PATH = SRC / "nnharness" / "data" / "advisories_2026_12.json"
DEFAULT_DB_PATH = _CANONICAL_DB_PATH if _CANONICAL_DB_PATH.is_file() else _LEGACY_DB_PATH
VALID_SEVERITIES = frozenset({"critical", "high", "medium", "low", "info"})
VALID_LICENSE_KINDS = frozenset({"package", "model", "dataset", "license"})


def validate_advisory_db(data: Any) -> Dict[str, Any]:
    """Validate structure, schema, dates, rule IDs, severities, and PEP 440 version specs."""
    errors: List[str] = []
    if not isinstance(data, dict):
        return {"ok": False, "errors": ["top-level advisory DB must be a JSON object"]}

    if data.get("schema") != audit_stack.ADVISORY_SCHEMA:
        errors.append(f"invalid schema {data.get('schema')!r} (expected {audit_stack.ADVISORY_SCHEMA!r})")

    snap_date = data.get("snapshot_date")
    if not isinstance(snap_date, str) or audit_stack.parse_iso_date(snap_date) is None:
        errors.append(f"invalid snapshot_date {snap_date!r} (expected YYYY-MM-DD)")

    seen_ids: Set[str] = set()

    def _check_ranges(rid: str, ranges: Any) -> None:
        if ranges is None:
            return
        if not isinstance(ranges, list):
            errors.append(f"{rid}: affected_ranges must be a list of comparator lists")
            return
        for conj in ranges:
            if not isinstance(conj, list) or not conj:
                errors.append(f"{rid}: empty or non-list conjunct in affected_ranges")
                continue
            for sp in conj:
                ok_sp, err_sp = audit_stack.validate_specifier(str(sp))
                if not ok_sp:
                    errors.append(f"{rid}: {err_sp}")

    cves = data.get("cves")
    if not isinstance(cves, list):
        errors.append("'cves' must be a list")
        cves = []
    for idx, entry in enumerate(cves):
        if not isinstance(entry, dict):
            errors.append(f"cves[{idx}] must be an object")
            continue
        rid = str(entry.get("id") or "").strip()
        if not rid:
            errors.append(f"cves[{idx}] missing id")
            continue
        if rid in seen_ids:
            errors.append(f"duplicate advisory id: {rid}")
        seen_ids.add(rid)
        if not str(entry.get("package") or "").strip():
            errors.append(f"{rid}: missing package")
        sev = str(entry.get("severity") or "").lower()
        if sev not in VALID_SEVERITIES:
            errors.append(f"{rid}: invalid severity {sev!r}")
        if not entry.get("affected_ranges"):
            errors.append(f"{rid}: CVE must specify non-empty affected_ranges")
        else:
            _check_ranges(rid, entry.get("affected_ranges"))

    lic_rules = data.get("license_rules")
    if not isinstance(lic_rules, list):
        errors.append("'license_rules' must be a list")
        lic_rules = []
    for idx, entry in enumerate(lic_rules):
        if not isinstance(entry, dict):
            errors.append(f"license_rules[{idx}] must be an object")
            continue
        rid = str(entry.get("id") or "").strip()
        if not rid:
            errors.append(f"license_rules[{idx}] missing id")
            continue
        if rid in seen_ids:
            errors.append(f"duplicate advisory id: {rid}")
        seen_ids.add(rid)
        if not str(entry.get("subject") or "").strip():
            errors.append(f"{rid}: missing subject")
        kind = str(entry.get("kind") or "")
        if kind not in VALID_LICENSE_KINDS:
            errors.append(f"{rid}: invalid kind {kind!r} (expected one of {sorted(VALID_LICENSE_KINDS)})")
        for sfield in ("severity_commercial", "severity_research"):
            sv = str(entry.get(sfield) or "").lower()
            if sv not in VALID_SEVERITIES:
                errors.append(f"{rid}: invalid {sfield} {sv!r}")
        _check_ranges(rid, entry.get("affected_ranges"))

    retired = data.get("retired")
    if not isinstance(retired, list):
        errors.append("'retired' must be a list")
        retired = []
    for idx, entry in enumerate(retired):
        if not isinstance(entry, dict):
            errors.append(f"retired[{idx}] must be an object")
            continue
        rid = str(entry.get("id") or "").strip()
        if not rid:
            errors.append(f"retired[{idx}] missing id")
            continue
        if rid in seen_ids:
            errors.append(f"duplicate advisory id: {rid}")
        seen_ids.add(rid)
        if not str(entry.get("package") or "").strip():
            errors.append(f"{rid}: missing package")
        sev = str(entry.get("severity") or "").lower()
        if sev not in VALID_SEVERITIES:
            errors.append(f"{rid}: invalid severity {sev!r}")
        _check_ranges(rid, entry.get("affected_ranges"))

    return {
        "ok": len(errors) == 0,
        "snapshot_date": snap_date,
        "counts": {
            "cves": len(cves),
            "license_rules": len(lic_rules),
            "retired": len(retired),
            "total": len(cves) + len(lic_rules) + len(retired),
        },
        "errors": errors,
    }


def merge_advisory_overlay(
    base: Dict[str, Any],
    overlay: Dict[str, Any],
    *,
    snapshot_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministically merge a custom offline advisory overlay onto `base` (upserting by `id`)."""
    merged = json.loads(json.dumps(base))
    if snapshot_date:
        merged["snapshot_date"] = snapshot_date
    elif isinstance(overlay.get("snapshot_date"), str) and audit_stack.parse_iso_date(overlay["snapshot_date"]):
        if str(overlay["snapshot_date"]) > str(merged.get("snapshot_date", "")):
            merged["snapshot_date"] = overlay["snapshot_date"]

    for section in ("cves", "license_rules", "retired"):
        base_items = list(merged.get(section) or [])
        by_id = {str(item.get("id")): idx for idx, item in enumerate(base_items) if isinstance(item, dict)}
        for item in overlay.get(section) or []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            rid = str(item["id"])
            if rid in by_id:
                base_items[by_id[rid]] = dict(item)
            else:
                by_id[rid] = len(base_items)
                base_items.append(dict(item))
        merged[section] = base_items

    return merged


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="update_advisories.py",
        description="Validate bundled advisory DB and optionally merge custom offline advisory overlays.",
    )
    ap.add_argument("--db", default=str(DEFAULT_DB_PATH), help="Base advisory JSON path.")
    ap.add_argument("--check", action="store_true", help="Validate advisory DB and exit 0/1.")
    ap.add_argument("--merge", default=None, help="Path to custom offline overlay JSON to merge.")
    ap.add_argument("--snapshot-date", default=None, help="Override snapshot_date (YYYY-MM-DD) when merging.")
    ap.add_argument("--out", default=None, help="Output path for merged DB (defaults to --db when --merge is set).")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"ERROR: advisory DB not found: {db_path}", file=sys.stderr)
        return 1
    try:
        base_data = json.loads(db_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"ERROR: unreadable advisory DB: {exc}", file=sys.stderr)
        return 1

    if args.merge:
        ov_path = Path(args.merge)
        if not ov_path.is_file():
            print(f"ERROR: overlay file not found: {ov_path}", file=sys.stderr)
            return 1
        try:
            ov_data = json.loads(ov_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"ERROR: unreadable overlay JSON: {exc}", file=sys.stderr)
            return 1
        merged = merge_advisory_overlay(base_data, ov_data, snapshot_date=args.snapshot_date)
        v = validate_advisory_db(merged)
        if not v["ok"]:
            if args.as_json:
                print(json.dumps(v, indent=2, sort_keys=True))
            else:
                for err in v["errors"]:
                    print(f"ERROR: {err}", file=sys.stderr)
            return 1
        out_p = Path(args.out) if args.out else db_path
        atomic_write_json(out_p, merged, indent=2, sort_keys=False)
        v["written"] = str(out_p)
        if args.as_json:
            print(json.dumps(v, indent=2, sort_keys=True))
        else:
            print(f"Merged advisory DB written to {out_p} ({v['counts']['total']} rules, snapshot {v['snapshot_date']})")
        return 0

    v = validate_advisory_db(base_data)
    if args.as_json:
        print(json.dumps(v, indent=2, sort_keys=True))
    else:
        if v["ok"]:
            c = v["counts"]
            print(
                f"Advisory DB OK ({db_path.name}): snapshot={v['snapshot_date']} "
                f"cves={c['cves']} license_rules={c['license_rules']} retired={c['retired']}"
            )
        else:
            for err in v["errors"]:
                print(f"ERROR: {err}", file=sys.stderr)
    return 0 if v["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
