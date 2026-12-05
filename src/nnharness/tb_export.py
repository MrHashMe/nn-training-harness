"""Pure-stdlib TensorBoard `.tfevents` binary writer and strict verifier (Python 3.8+, zero external deps).

Produces standard TFRecord + Protobuf wire-format TensorBoard event files (`brain.Event:2`)
using exact Castagnoli CRC32C framing (`0x82F63B78`, RFC 3720 / iSCSI check vector `0xE3069283`)
without importing `tensorflow`, `tensorboard`, or `protobuf`:
  - Per-run scalar metric progressions streamed from `runs/*/metrics.jsonl`
  - Independent evaluation score events (`eval/score`) from `runs/*/score.json`
  - Campaign progression scalars (`campaign/round_metric`, `campaign/best_metric`,
    `campaign/cumulative_usd`, `campaign/keep_rate`) and TensorBoard Text plugin Markdown cards
    (`campaign/round_summary`) from `experiments/loop/*/{state.json,ledger.jsonl}`
  - Automatic secret & sealed-path redaction via `nnharness._scrub.scrub_text`
  - Strict round-trip verifier (`verify_tfevents_file`) checking both length and payload masked
    CRC32C checksums and decoding Event/Summary/TensorProto wire fields
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import struct
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from ._common import (
    is_finite_num as _is_finite_num,
    is_reparse_or_symlink as _is_reparse_or_symlink,
    load_config_fast as _load_config_fast,
    read_json_dict as _read_json_dict,
)
from ._scrub import scrub_text as _scrub_text

SCHEMA_TB_EXPORT = "nnharness.tb_export/v1"

# Castagnoli CRC32C reflected polynomial (0x1EDC6F41 reflected -> 0x82F63B78)
_CRC32C_POLY = 0x82F63B78
_CRC32C_MASK_DELTA = 0xA282EAD8
_FLOAT32_MAX = 3.4028234663852886e38
_MAX_TFRECORD_PAYLOAD_BYTES = 128 * 1024 * 1024

_RESERVED_METRIC_KEYS = frozenset({
    "t",
    "ts",
    "step",
    "epoch",
    "batch_id",
    "timing_split",
    "per_rank_step_ms",
})
_RUN_MARKER_FILES = frozenset({"manifest.json", "metrics.jsonl", "score.json", "result.json"})
_SAFE_DIR_RE = re.compile(r"[^A-Za-z0-9._-]+")
_KEEP_STATUSES = frozenset({"keep", "kept"})


def _build_crc32c_table() -> Tuple[int, ...]:
    table: List[int] = []
    for i in range(256):
        c = i
        for _ in range(8):
            if c & 1:
                c = (c >> 1) ^ _CRC32C_POLY
            else:
                c >>= 1
        table.append(c & 0xFFFFFFFF)
    return tuple(table)


_CRC32C_TABLE: Tuple[int, ...] = _build_crc32c_table()


def crc32c(data: bytes) -> int:
    """Compute exact Castagnoli CRC32C checksum (RFC 3720 check: crc32c(b'123456789') == 0xE3069283)."""
    c = 0xFFFFFFFF
    tbl = _CRC32C_TABLE
    for b in data:
        c = tbl[(c ^ b) & 0xFF] ^ (c >> 8)
    return (c ^ 0xFFFFFFFF) & 0xFFFFFFFF


def masked_crc32c(data: bytes) -> int:
    """Compute TensorFlow / TFRecord masked CRC32C checksum."""
    c = crc32c(data)
    return (((c >> 15) | ((c << 17) & 0xFFFFFFFF)) + _CRC32C_MASK_DELTA) & 0xFFFFFFFF


def pack_tfrecord(payload: bytes) -> bytes:
    """Frame a raw protobuf payload into a single TFRecord record with length & data masked CRC32C."""
    len_bytes = struct.pack("<Q", len(payload))
    return (
        struct.pack("<QI", len(payload), masked_crc32c(len_bytes))
        + payload
        + struct.pack("<I", masked_crc32c(payload))
    )


# ------------------------------------------------------------------ Minimal Protobuf Wire Encoder


def _encode_varint(n: int) -> bytes:
    """Encode an integer as protobuf base-128 varint (two's complement 64-bit if negative)."""
    val = int(n)
    if val < 0:
        val &= 0xFFFFFFFFFFFFFFFF
    out = bytearray()
    while True:
        byte = val & 0x7F
        val >>= 7
        if val:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _encode_key(field_number: int, wire_type: int) -> bytes:
    return _encode_varint((field_number << 3) | wire_type)


def _encode_double(field_number: int, value: float) -> bytes:
    return _encode_key(field_number, 1) + struct.pack("<d", float(value))


def _encode_float(field_number: int, value: float) -> bytes:
    return _encode_key(field_number, 5) + struct.pack("<f", float(value))


def _encode_int64(field_number: int, value: int) -> bytes:
    return _encode_key(field_number, 0) + _encode_varint(int(value))


def _encode_bytes(field_number: int, data: bytes) -> bytes:
    return _encode_key(field_number, 2) + _encode_varint(len(data)) + data


def _encode_string(field_number: int, text: str) -> bytes:
    return _encode_bytes(field_number, str(text).encode("utf-8"))


def _safe_wall_time(wall_time: float) -> float:
    try:
        wt = float(wall_time)
    except (TypeError, ValueError):
        return 0.0
    return wt if math.isfinite(wt) else 0.0


def _safe_step(step: int) -> int:
    try:
        st = int(step)
    except (TypeError, ValueError):
        return 0
    return st if st >= 0 else 0


def _encode_event_file_version(wall_time: float, version: str = "brain.Event:2") -> bytes:
    """Encode TensorBoard Event header: Event{wall_time=1 (<d), file_version=3 (utf8)}."""
    return _encode_double(1, _safe_wall_time(wall_time)) + _encode_string(3, str(version))


def _encode_scalar_event(
    wall_time: float,
    step: int,
    scalars: Sequence[Tuple[str, float]],
) -> bytes:
    """Encode TensorBoard Event with Summary scalar values (skips NaN/Inf/float32-overflow safely)."""
    value_chunks: List[bytes] = []
    for raw_tag, raw_val in scalars:
        tag = str(raw_tag or "").strip()
        if not tag or not _is_finite_num(raw_val):
            continue
        fval = float(raw_val)
        if abs(fval) > _FLOAT32_MAX:
            continue
        val_msg = _encode_string(1, tag) + _encode_float(2, fval)
        value_chunks.append(_encode_bytes(1, val_msg))
    if not value_chunks:
        return b""
    summary_msg = b"".join(value_chunks)
    return (
        _encode_double(1, _safe_wall_time(wall_time))
        + _encode_int64(2, _safe_step(step))
        + _encode_bytes(5, summary_msg)
    )


def _encode_text_event(
    wall_time: float,
    step: int,
    tag: str,
    text: str,
) -> bytes:
    """Encode TensorBoard Text plugin Event with TensorProto(DT_STRING=7) and SummaryMetadata('text')."""
    clean_tag = str(tag or "").strip()
    if not clean_tag:
        return b""
    # TensorProto: dtype=1 (7 = DT_STRING), tensor_shape=2 (empty rank-0 TensorShapeProto), string_val=8
    tensor_proto = (
        _encode_int64(1, 7)
        + _encode_bytes(2, b"")
        + _encode_string(8, str(text))
    )
    # SummaryMetadata: plugin_data=1 (PluginData{plugin_name=1 ("text")})
    plugin_data = _encode_string(1, "text")
    summary_metadata = _encode_bytes(1, plugin_data)
    # Summary.Value: tag=1, tensor=8, metadata=9
    value_msg = (
        _encode_string(1, clean_tag)
        + _encode_bytes(8, tensor_proto)
        + _encode_bytes(9, summary_metadata)
    )
    summary_msg = _encode_bytes(1, value_msg)
    return (
        _encode_double(1, _safe_wall_time(wall_time))
        + _encode_int64(2, _safe_step(step))
        + _encode_bytes(5, summary_msg)
    )


# ------------------------------------------------------------------ Minimal Protobuf Wire Decoder & Verifier


def _decode_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    """Decode unsigned protobuf varint starting at `pos`; return `(value, next_pos)`."""
    n = len(buf)
    result = 0
    shift = 0
    while pos < n:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift >= 70:
            raise ValueError("Malformed protobuf varint (>10 bytes)")
    raise ValueError("Truncated protobuf varint")


def _iter_proto_fields(buf: bytes) -> Iterator[Tuple[int, int, Any]]:
    """Iterate `(field_number, wire_type, raw_value)` tuples from a serialized protobuf message."""
    pos = 0
    n = len(buf)
    while pos < n:
        key, pos = _decode_varint(buf, pos)
        field_num = key >> 3
        wire_type = key & 0x07
        if field_num <= 0:
            raise ValueError(f"Invalid protobuf field number {field_num}")
        if wire_type == 0:
            val, pos = _decode_varint(buf, pos)
            yield field_num, wire_type, val
        elif wire_type == 1:
            if pos + 8 > n:
                raise ValueError("Truncated 64-bit protobuf field")
            yield field_num, wire_type, buf[pos : pos + 8]
            pos += 8
        elif wire_type == 2:
            length, pos = _decode_varint(buf, pos)
            if length < 0 or pos + length > n:
                raise ValueError("Truncated length-delimited protobuf field")
            yield field_num, wire_type, buf[pos : pos + length]
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                raise ValueError("Truncated 32-bit protobuf field")
            yield field_num, wire_type, buf[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire_type}")


def _decode_summary_value(buf: bytes) -> Dict[str, Any]:
    tag: Optional[str] = None
    simple_value: Optional[float] = None
    tensor_dtype: Optional[int] = None
    tensor_strings: List[str] = []
    plugin_name: Optional[str] = None

    for fnum, wtype, raw in _iter_proto_fields(buf):
        if fnum == 1 and wtype == 2:
            tag = bytes(raw).decode("utf-8")
        elif fnum == 2 and wtype == 5:
            simple_value = float(struct.unpack("<f", raw)[0])
        elif fnum == 8 and wtype == 2:
            for tfnum, twtype, traw in _iter_proto_fields(raw):
                if tfnum == 1 and twtype == 0:
                    tensor_dtype = int(traw)
                elif tfnum == 8 and twtype == 2:
                    tensor_strings.append(bytes(traw).decode("utf-8"))
        elif fnum == 9 and wtype == 2:
            for mfnum, mwtype, mraw in _iter_proto_fields(raw):
                if mfnum == 1 and mwtype == 2:
                    for pfnum, pwtype, praw in _iter_proto_fields(mraw):
                        if pfnum == 1 and pwtype == 2:
                            plugin_name = bytes(praw).decode("utf-8")

    return {
        "tag": tag,
        "simple_value": simple_value,
        "tensor_dtype": tensor_dtype,
        "tensor_strings": tensor_strings,
        "plugin_name": plugin_name,
    }


def _decode_event_message(payload: bytes) -> Dict[str, Any]:
    wall_time: Optional[float] = None
    step: Optional[int] = None
    file_version: Optional[str] = None
    values: List[Dict[str, Any]] = []

    for fnum, wtype, raw in _iter_proto_fields(payload):
        if fnum == 1 and wtype == 1:
            wall_time = float(struct.unpack("<d", raw)[0])
        elif fnum == 2 and wtype == 0:
            step = int(raw)
        elif fnum == 3 and wtype == 2:
            file_version = bytes(raw).decode("utf-8")
        elif fnum == 5 and wtype == 2:
            for sfnum, swtype, sraw in _iter_proto_fields(raw):
                if sfnum == 1 and swtype == 2:
                    values.append(_decode_summary_value(sraw))

    return {
        "wall_time": wall_time,
        "step": step,
        "file_version": file_version,
        "values": values,
    }


def verify_tfevents_file(path: Path) -> Dict[str, Any]:
    """Strictly verify TFRecord framing, length & data masked CRC32C, and protobuf Event wire fields."""
    p = Path(path)

    def _err(msg: str, *, records: int = 0, crc_errors: int = 0) -> Dict[str, Any]:
        return {
            "ok": False,
            "path": str(p),
            "records": records,
            "file_version": None,
            "scalar_events": 0,
            "text_events": 0,
            "scalar_tags": [],
            "text_tags": [],
            "scalars": [],
            "texts": [],
            "crc_errors": crc_errors,
            "errors": [msg],
            "error": msg,
        }

    if _is_reparse_or_symlink(p):
        return _err(f"Refusing symlink/reparse point tfevents file: {p}")
    if not p.is_file():
        return _err(f"tfevents file not found: {p}")

    records = 0
    crc_errors = 0
    errors: List[str] = []
    file_version: Optional[str] = None
    scalar_tags: Set[str] = set()
    text_tags: Set[str] = set()
    scalars: List[Dict[str, Any]] = []
    texts: List[Dict[str, Any]] = []

    try:
        with open(p, "rb") as f:
            while True:
                hdr = f.read(12)
                if not hdr:
                    break
                if len(hdr) < 12:
                    errors.append(f"Truncated TFRecord header at record {records} ({len(hdr)} bytes)")
                    break
                payload_len, expected_len_crc = struct.unpack("<QI", hdr)
                actual_len_crc = masked_crc32c(hdr[:8])
                if actual_len_crc != expected_len_crc:
                    crc_errors += 1
                    errors.append(
                        f"Length CRC32C mismatch at record {records}: "
                        f"expected 0x{expected_len_crc:08x}, got 0x{actual_len_crc:08x}"
                    )
                    break
                if payload_len > _MAX_TFRECORD_PAYLOAD_BYTES:
                    errors.append(f"TFRecord payload length {payload_len} exceeds safety limit at record {records}")
                    break
                payload = f.read(payload_len)
                if len(payload) != payload_len:
                    errors.append(
                        f"Truncated TFRecord payload at record {records}: "
                        f"expected {payload_len} bytes, got {len(payload)}"
                    )
                    break
                footer = f.read(4)
                if len(footer) != 4:
                    errors.append(f"Truncated TFRecord data CRC footer at record {records}")
                    break
                (expected_data_crc,) = struct.unpack("<I", footer)
                actual_data_crc = masked_crc32c(payload)
                if actual_data_crc != expected_data_crc:
                    crc_errors += 1
                    errors.append(
                        f"Data CRC32C mismatch at record {records}: "
                        f"expected 0x{expected_data_crc:08x}, got 0x{actual_data_crc:08x}"
                    )
                    break

                try:
                    ev = _decode_event_message(payload)
                except (ValueError, UnicodeDecodeError, struct.error) as exc:
                    errors.append(f"Invalid protobuf Event at record {records}: {exc}")
                    break

                records += 1
                if ev["file_version"] is not None and file_version is None:
                    file_version = str(ev["file_version"])
                ev_step = ev["step"] if ev["step"] is not None else 0
                ev_wt = ev["wall_time"]
                for val in ev["values"]:
                    tag = val.get("tag")
                    if not tag:
                        continue
                    if val.get("simple_value") is not None:
                        scalar_tags.add(str(tag))
                        scalars.append({
                            "step": int(ev_step),
                            "wall_time": ev_wt,
                            "tag": str(tag),
                            "value": float(val["simple_value"]),
                        })
                    elif val.get("tensor_strings"):
                        text_tags.add(str(tag))
                        texts.append({
                            "step": int(ev_step),
                            "wall_time": ev_wt,
                            "tag": str(tag),
                            "plugin": val.get("plugin_name"),
                            "dtype": val.get("tensor_dtype"),
                            "text": "\n".join(val["tensor_strings"]),
                        })
    except OSError as exc:
        return _err(f"Could not read tfevents file: {exc}", records=records, crc_errors=crc_errors)

    if records == 0 and not errors:
        errors.append("Empty tfevents file (0 TFRecord frames)")

    ok = len(errors) == 0 and crc_errors == 0 and records > 0
    return {
        "ok": ok,
        "path": str(p),
        "records": records,
        "file_version": file_version,
        "scalar_events": len(scalars),
        "text_events": len(texts),
        "scalar_tags": sorted(scalar_tags),
        "text_tags": sorted(text_tags),
        "scalars": scalars,
        "texts": texts,
        "crc_errors": crc_errors,
        "errors": errors,
        "error": errors[0] if errors else None,
    }


# ------------------------------------------------------------------ Run & Campaign Export Helpers


def _scrub(text: str, cfg: Dict[str, Any], do_scrub: bool) -> str:
    raw = str(text or "")
    if not raw or not do_scrub:
        return raw
    return _scrub_text(raw, cfg, redact_paths=True)


def _safe_dir_component(raw: str, cfg: Dict[str, Any], do_scrub: bool, fallback: str) -> str:
    cleaned = _scrub(raw, cfg, do_scrub)
    cleaned = _SAFE_DIR_RE.sub("_", cleaned).strip("._")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned[:120]


def _read_json_safe(path: Path) -> Dict[str, Any]:
    if _is_reparse_or_symlink(path) or not path.is_file():
        return {}
    return _read_json_dict(path) or {}


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """Atomically write binary `.tfevents` file via sibling temp + fsync + Windows-safe os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if _is_reparse_or_symlink(target.parent):
        raise ValueError(f"Refusing symlink/reparse point directory: {target.parent}")
    if target.exists() and _is_reparse_or_symlink(target):
        raise ValueError(f"Refusing symlink/reparse point output file: {target}")
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    replaced = False
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        for attempt in range(20):
            try:
                os.replace(tmp, target)
                replaced = True
                break
            except PermissionError:
                if attempt + 1 >= 20:
                    raise
                time.sleep(0.025)
    finally:
        if not replaced:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass


def _extract_score_value(sc: Dict[str, Any]) -> Tuple[Optional[str], Optional[float]]:
    if not isinstance(sc, dict) or not sc:
        return None, None
    metric_raw = sc.get("metric")
    metric_name: Optional[str] = None
    raw_val: Any = None
    if isinstance(metric_raw, dict):
        if metric_raw.get("name") is not None:
            metric_name = str(metric_raw.get("name"))
        raw_val = metric_raw.get("value")
    else:
        if metric_raw is not None:
            metric_name = str(metric_raw)
        raw_val = sc.get("value")
        if raw_val is None and _is_finite_num(sc.get("score")):
            raw_val = sc.get("score")
    if _is_finite_num(raw_val):
        return metric_name, float(raw_val)
    return metric_name, None


def _iter_safe_subdirs(parent: Path) -> List[Path]:
    if not parent.is_dir() or _is_reparse_or_symlink(parent):
        return []
    out: List[Path] = []
    try:
        with os.scandir(parent) as it:
            for e in it:
                if e.name.startswith((".", "_")):
                    continue
                ep = Path(e.path)
                try:
                    if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if _is_reparse_or_symlink(ep):
                    continue
                out.append(ep)
    except OSError:
        return []
    out.sort(key=lambda p: p.name)
    return out


def _is_run_dir(d: Path) -> bool:
    return any((d / f).is_file() and not _is_reparse_or_symlink(d / f) for f in _RUN_MARKER_FILES)


def _export_single_run(
    run_dir: Path,
    logdir: Path,
    ts_int: int,
    cfg: Dict[str, Any],
    do_scrub: bool,
) -> Optional[Tuple[Path, int]]:
    man = _read_json_safe(run_dir / "manifest.json")
    sc = _read_json_safe(run_dir / "score.json")
    raw_run_id = str(man.get("run_id") or sc.get("run_id") or run_dir.name)
    safe_rid = _safe_dir_component(raw_run_id, cfg, do_scrub, fallback=f"run_{ts_int}")

    now_f = float(ts_int)
    created_ts = float(man["created_ts"]) if _is_finite_num(man.get("created_ts")) else now_f
    records: List[bytes] = [pack_tfrecord(_encode_event_file_version(created_ts, "brain.Event:2"))]
    last_step = 0
    last_ts = created_ts
    has_data = False

    metrics_p = run_dir / "metrics.jsonl"
    if metrics_p.is_file() and not _is_reparse_or_symlink(metrics_p):
        try:
            with open(metrics_p, "r", encoding="utf-8", errors="replace") as f:
                for idx, line in enumerate(f):
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        row = json.loads(s)
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    raw_step = row.get("step")
                    step = _safe_step(int(raw_step)) if (raw_step is not None and _is_finite_num(raw_step)) else idx
                    ts_raw = row.get("t") if row.get("t") is not None else row.get("ts")
                    wt = float(ts_raw) if (ts_raw is not None and _is_finite_num(ts_raw)) else last_ts
                    scalars: List[Tuple[str, float]] = []
                    for k, v in sorted(row.items()):
                        if k in _RESERVED_METRIC_KEYS:
                            continue
                        if not _is_finite_num(v):
                            continue
                        tag = _scrub(str(k), cfg, do_scrub)
                        if tag:
                            scalars.append((tag, float(v)))
                    if scalars:
                        ev = _encode_scalar_event(wt, step, scalars)
                        if ev:
                            records.append(pack_tfrecord(ev))
                            has_data = True
                            if step > last_step:
                                last_step = step
                            last_ts = wt
        except OSError:
            pass

    sc_metric_name, sc_val = _extract_score_value(sc)
    if sc_val is not None:
        eval_scalars: List[Tuple[str, float]] = [("eval/score", sc_val)]
        if sc_metric_name:
            clean_m = _scrub(sc_metric_name, cfg, do_scrub).strip("/")
            if clean_m and clean_m != "score":
                eval_scalars.append((f"eval/{clean_m}", sc_val))
        ev_score = _encode_scalar_event(last_ts, last_step, eval_scalars)
        if ev_score:
            records.append(pack_tfrecord(ev_score))
            has_data = True

    if not has_data:
        return None

    out_dir = logdir / safe_rid
    if out_dir.exists() and _is_reparse_or_symlink(out_dir):
        return None
    out_file = out_dir / f"events.out.tfevents.{ts_int}.nnharness"
    _atomic_write_bytes(out_file, b"".join(records))
    return out_file, len(records)


def _extract_e_value(raw: Any) -> Optional[float]:
    if _is_finite_num(raw):
        return float(raw)
    if isinstance(raw, dict):
        for k in ("e_value", "value"):
            if _is_finite_num(raw.get(k)):
                return float(raw[k])
    return None


def _extract_p_value(row: Dict[str, Any]) -> Optional[float]:
    for k in ("p_value", "p"):
        if _is_finite_num(row.get(k)):
            return float(row[k])
    for blk_k in ("stats", "e_value", "decision_stats"):
        blk = row.get(blk_k)
        if isinstance(blk, dict):
            for k in ("p_value", "p"):
                if _is_finite_num(blk.get(k)):
                    return float(blk[k])
    return None


def _extract_round_metric(
    row: Dict[str, Any],
    runs_dir: Path,
) -> Optional[float]:
    for k in ("metric_value", "mean", "score", "cand_mean", "value"):
        if _is_finite_num(row.get(k)):
            return float(row[k])
    scores_obj = row.get("scores")
    if isinstance(scores_obj, dict):
        vals = [float(v) for v in scores_obj.values() if _is_finite_num(v)]
        if vals:
            return sum(vals) / float(len(vals))
    run_ids: List[str] = []
    for rk in ("run_ids", "runs"):
        raw_r = row.get(rk)
        if isinstance(raw_r, list):
            run_ids.extend(str(r) for r in raw_r if r)
    if row.get("run_id"):
        run_ids.append(str(row["run_id"]))
    if run_ids and runs_dir.is_dir() and not _is_reparse_or_symlink(runs_dir):
        sc_vals: List[float] = []
        for rid in run_ids:
            if "/" in rid or "\\" in rid or ".." in rid:
                continue
            rdir = runs_dir / rid
            if _is_reparse_or_symlink(rdir):
                continue
            _, sv = _extract_score_value(_read_json_safe(rdir / "score.json"))
            if sv is not None:
                sc_vals.append(sv)
        if sc_vals:
            return sum(sc_vals) / float(len(sc_vals))
    return None


def _format_round_markdown_card(
    *,
    campaign: str,
    it: int,
    verdict: str,
    hypothesis: str,
    metric_name: str,
    metric_value: Optional[float],
    delta: Optional[float],
    best_so_far: Optional[float],
    p_value: Optional[float],
    e_value: Optional[float],
    agent: Optional[str],
    model: Optional[str],
    usd: float,
    cfg: Dict[str, Any],
    do_scrub: bool,
) -> str:
    lines: List[str] = [
        f"### Round #{it} — **{verdict.upper()}** (`{campaign}`)",
        "",
        f"- **Hypothesis:** {hypothesis or '(none recorded)'}",
    ]
    if metric_value is not None:
        m_part = f"`{metric_name}` = `{metric_value:.6g}`"
        if delta is not None:
            m_part += f" (delta `{delta:+.6g}`)"
        if best_so_far is not None:
            m_part += f" | best `{best_so_far:.6g}`"
        lines.append(f"- **Metric:** {m_part}")
    elif delta is not None:
        lines.append(f"- **Delta:** `{delta:+.6g}`")

    stat_parts: List[str] = []
    if p_value is not None:
        stat_parts.append(f"p={p_value:.4g}")
    if e_value is not None:
        stat_parts.append(f"e={e_value:.4g}")
    if stat_parts:
        lines.append(f"- **Stats:** {', '.join(stat_parts)}")

    actor_parts: List[str] = []
    if agent:
        actor_parts.append(f"agent=`{agent}`")
    if model:
        actor_parts.append(f"model=`{model}`")
    actor_parts.append(f"cost=`${usd:.4f}`")
    lines.append(f"- **Execution:** {', '.join(actor_parts)}")

    return _scrub("\n".join(lines), cfg, do_scrub)


def _is_campaign_round_row(row: Dict[str, Any]) -> bool:
    rtype = row.get("type")
    if rtype is not None:
        return str(rtype).strip().lower() in ("iteration", "round")
    return any(
        k in row
        for k in ("iter", "round", "status", "decision", "verdict", "score", "mean", "value", "metric_value", "hypothesis")
    )


def _export_single_campaign(
    camp_dir: Path,
    runs_dir: Path,
    logdir: Path,
    ts_int: int,
    cfg: Dict[str, Any],
    do_scrub: bool,
) -> Optional[Tuple[Path, int]]:
    st = _read_json_safe(camp_dir / "state.json")
    ledger_p = camp_dir / "ledger.jsonl"
    if _is_reparse_or_symlink(ledger_p) or not ledger_p.is_file():
        return None

    _dm_raw = cfg.get("metric")
    default_metric_cfg: Dict[str, Any] = _dm_raw if isinstance(_dm_raw, dict) else {}
    metric_name = _scrub(str(st.get("metric") or default_metric_cfg.get("name") or "score"), cfg, do_scrub)
    direction = str(st.get("direction") or default_metric_cfg.get("direction") or "minimize").strip().lower()
    if direction not in ("minimize", "maximize"):
        direction = "minimize"

    best_metric: Optional[float] = None
    for bk in ("start_mean", "baseline_score"):
        if _is_finite_num(st.get(bk)):
            best_metric = float(st[bk])
            break

    safe_cname = _safe_dir_component(camp_dir.name, cfg, do_scrub, fallback=f"camp_{ts_int}")
    display_cname = _scrub(camp_dir.name, cfg, do_scrub)

    now_f = float(ts_int)
    records: List[bytes] = [pack_tfrecord(_encode_event_file_version(now_f, "brain.Event:2"))]
    cum_usd = 0.0
    keep_count = 0
    round_count = 0

    try:
        with open(ledger_p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    row = json.loads(s)
                except ValueError:
                    continue
                if not isinstance(row, dict) or not _is_campaign_round_row(row):
                    continue

                round_count += 1
                raw_it = row.get("iter") if row.get("iter") is not None else row.get("round")
                it = _safe_step(int(raw_it)) if (raw_it is not None and _is_finite_num(raw_it)) else round_count

                status = str(row.get("status") or row.get("decision") or row.get("verdict") or "unknown").strip().lower()
                if status in _KEEP_STATUSES:
                    keep_count += 1

                metric_val = _extract_round_metric(row, runs_dir)
                delta_val: Optional[float] = float(row["delta"]) if _is_finite_num(row.get("delta")) else None
                if delta_val is None and metric_val is not None and best_metric is not None:
                    sign = 1.0 if direction == "maximize" else -1.0
                    delta_val = sign * (metric_val - best_metric)

                if _is_finite_num(row.get("best_so_far")):
                    best_metric = float(row["best_so_far"])
                elif metric_val is not None and status in _KEEP_STATUSES:
                    if best_metric is None:
                        best_metric = metric_val
                    elif direction == "maximize":
                        best_metric = max(best_metric, metric_val)
                    else:
                        best_metric = min(best_metric, metric_val)

                raw_usd = row.get("usd") if row.get("usd") is not None else row.get("cost_usd")
                usd = max(0.0, float(raw_usd)) if (raw_usd is not None and _is_finite_num(raw_usd)) else 0.0
                cum_usd += usd
                keep_rate = keep_count / float(round_count)

                wt = now_f + float(round_count)
                scalars: List[Tuple[str, float]] = [
                    ("campaign/cumulative_usd", cum_usd),
                    ("campaign/keep_rate", keep_rate),
                ]
                if metric_val is not None:
                    scalars.append(("campaign/round_metric", metric_val))
                if best_metric is not None:
                    scalars.append(("campaign/best_metric", best_metric))

                ev_sc = _encode_scalar_event(wt, it, scalars)
                if ev_sc:
                    records.append(pack_tfrecord(ev_sc))

                raw_hyp = str(
                    row.get("hypothesis")
                    or row.get("title")
                    or row.get("note")
                    or row.get("why")
                    or ""
                )
                hyp = _scrub(raw_hyp, cfg, do_scrub)
                agent_raw = row.get("agent") or row.get("routed_agent") or st.get("agent")
                model_raw = row.get("model") or row.get("routed_model") or st.get("model")
                card_md = _format_round_markdown_card(
                    campaign=display_cname,
                    it=it,
                    verdict=status,
                    hypothesis=hyp,
                    metric_name=metric_name,
                    metric_value=metric_val,
                    delta=delta_val,
                    best_so_far=best_metric,
                    p_value=_extract_p_value(row),
                    e_value=_extract_e_value(row.get("e_value")),
                    agent=_scrub(str(agent_raw), cfg, do_scrub) if agent_raw else None,
                    model=_scrub(str(model_raw), cfg, do_scrub) if model_raw else None,
                    usd=usd,
                    cfg=cfg,
                    do_scrub=do_scrub,
                )
                ev_txt = _encode_text_event(wt, it, "campaign/round_summary", card_md)
                if ev_txt:
                    records.append(pack_tfrecord(ev_txt))
    except OSError:
        return None

    if round_count == 0:
        return None

    out_dir = logdir / f"campaign_{safe_cname}"
    if out_dir.exists() and _is_reparse_or_symlink(out_dir):
        return None
    out_file = out_dir / f"events.out.tfevents.{ts_int}.nnharness"
    _atomic_write_bytes(out_file, b"".join(records))
    return out_file, len(records)


def export_to_tensorboard(
    root: Path,
    logdir: Path,
    *,
    include_campaigns: bool = True,
    scrub: bool = True,
) -> Dict[str, Any]:
    """Export runs and (optionally) campaign rounds into pure-stdlib TensorBoard `.tfevents` files."""
    root_raw = Path(root)
    if _is_reparse_or_symlink(root_raw):
        return {
            "schema": SCHEMA_TB_EXPORT,
            "ok": False,
            "logdir": str(logdir),
            "run_files": 0,
            "campaign_files": 0,
            "total_events": 0,
            "files": [],
            "error": f"Refusing symlink/reparse point root directory: {root_raw}",
        }
    root_p = root_raw.resolve()

    logdir_raw = Path(logdir)
    if not logdir_raw.is_absolute():
        logdir_raw = root_p / logdir_raw
    if _is_reparse_or_symlink(logdir_raw):
        return {
            "schema": SCHEMA_TB_EXPORT,
            "ok": False,
            "logdir": str(logdir_raw),
            "run_files": 0,
            "campaign_files": 0,
            "total_events": 0,
            "files": [],
            "error": f"Refusing symlink/reparse point logdir: {logdir_raw}",
        }
    if logdir_raw.exists() and not logdir_raw.is_dir():
        return {
            "schema": SCHEMA_TB_EXPORT,
            "ok": False,
            "logdir": str(logdir_raw),
            "run_files": 0,
            "campaign_files": 0,
            "total_events": 0,
            "files": [],
            "error": f"logdir exists and is not a directory: {logdir_raw}",
        }

    cfg = _load_config_fast(root_p)
    runs_rel = str(cfg.get("runs_dir") or "runs")
    runs_dir = Path(runs_rel) if Path(runs_rel).is_absolute() else (root_p / runs_rel)

    logdir_raw.mkdir(parents=True, exist_ok=True)
    logdir_p = logdir_raw.resolve()
    ts_int = int(time.time())

    run_file_paths: List[str] = []
    campaign_file_paths: List[str] = []
    total_events = 0

    for rdir in _iter_safe_subdirs(runs_dir):
        if not _is_run_dir(rdir):
            continue
        exported = _export_single_run(rdir, logdir_p, ts_int, cfg, bool(scrub))
        if exported is not None:
            fpath, n_ev = exported
            run_file_paths.append(str(fpath))
            total_events += n_ev

    if include_campaigns:
        loop_root = root_p / "experiments" / "loop"
        if not _is_reparse_or_symlink(root_p / "experiments") and not _is_reparse_or_symlink(loop_root):
            for cdir in _iter_safe_subdirs(loop_root):
                exported_c = _export_single_campaign(cdir, runs_dir, logdir_p, ts_int, cfg, bool(scrub))
                if exported_c is not None:
                    fpath, n_ev = exported_c
                    campaign_file_paths.append(str(fpath))
                    total_events += n_ev

    all_files = run_file_paths + campaign_file_paths
    return {
        "schema": SCHEMA_TB_EXPORT,
        "ok": True,
        "root": str(root_p),
        "logdir": str(logdir_p),
        "scrubbed": bool(scrub),
        "include_campaigns": bool(include_campaigns),
        "run_files": len(run_file_paths),
        "campaign_files": len(campaign_file_paths),
        "total_events": total_events,
        "files": all_files,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Pure-stdlib TensorBoard .tfevents exporter and verifier (zero external deps)."
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--logdir", default=None, help="Output TensorBoard logdir path")
    ap.add_argument("--no-campaigns", action="store_true", help="Exclude experiments/loop/* campaigns")
    ap.add_argument("--no-scrub", action="store_true", help="Disable secret/path scrubbing (not recommended)")
    ap.add_argument("--verify", default=None, help="Verify an existing .tfevents file instead of exporting")
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    a = ap.parse_args(argv)

    if a.verify:
        res = verify_tfevents_file(Path(a.verify))
    else:
        if not a.logdir:
            res = {"schema": SCHEMA_TB_EXPORT, "ok": False, "error": "--logdir is required when not using --verify"}
        else:
            res = export_to_tensorboard(
                Path(a.root),
                Path(a.logdir),
                include_campaigns=not bool(a.no_campaigns),
                scrub=not bool(a.no_scrub),
            )

    if a.json:
        print(json.dumps(res, indent=2))
    else:
        if res.get("ok"):
            if a.verify:
                print(
                    f"tfevents VERIFIED: {res['path']} "
                    f"(records={res['records']}, scalars={res['scalar_events']}, texts={res['text_events']})"
                )
            else:
                print(
                    f"Exported TensorBoard .tfevents -> {res['logdir']} "
                    f"(runs={res['run_files']}, campaigns={res['campaign_files']}, events={res['total_events']})"
                )
        else:
            sys.stderr.write(f"tb_export failed: {res.get('error')}\n")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
