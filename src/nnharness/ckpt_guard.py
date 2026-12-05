"""Zero-Execution Static Checkpoint Security Scanner, Atomic Writer & Ledger-Safe GC.

Pure Python 3.8+ standard library only (zero `pickle.loads()`, zero external dependencies).
Protects ML training pipelines against:
  - Malicious pickle `__reduce__` / `GLOBAL` / `STACK_GLOBAL` / `INST` / `EXT*` RCE gadgets
  - Zip-slip path traversal inside PyTorch `.pt`/`.pth`/`.ckpt` zip archives (checked BEFORE read)
  - Malformed / oversized / out-of-bounds / overlapping `.safetensors` binary headers
  - Partial/corrupt checkpoint writes (atomic `temp + fsync + os.replace`) and 1-byte bit-rot
  - Accidental deletion of ledger-pinned checkpoints (`integrity.jsonl`, `score.json`, `attestation.json`)
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import pickletools
import re
import stat
import struct
import sys
import zipfile
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from nnharness._common import (
    is_reparse_or_symlink,
    read_json_dict,
    safe_json_loads,
    safe_resolve_under,
    sha256_file,
)

MAX_SAFETENSORS_HEADER_BYTES = 100 * 1024 * 1024  # 100 MiB DoS cap
MAX_PICKLE_MEMBER_BYTES = 100 * 1024 * 1024  # 100 MiB zip-bomb cap per .pkl member
MAX_ARCHIVE_EXTRACTED_BYTES = 200 * 1024 * 1024  # 200 MiB cumulative zip-bomb ceiling
_ZIP_READ_CHUNK_BYTES = 65536  # 64 KiB bounded streaming read chunks

# Strict safe ML tensor/container allowlist for static pickle inspection
SAFE_PICKLE_GLOBALS: Dict[str, Set[str]] = {
    "collections": {"OrderedDict", "defaultdict", "deque"},
    "builtins": {
        "set", "frozenset", "slice", "complex", "bytearray", "bytes",
        "int", "float", "str", "bool", "tuple", "list", "dict", "object", "range",
    },
    "torch": {
        "Size", "dtype", "device", "Tensor", "storage",
        "FloatStorage", "DoubleStorage", "HalfStorage", "BFloat16Storage",
        "ByteStorage", "CharStorage", "ShortStorage", "IntStorage",
        "LongStorage", "BoolStorage", "UntypedStorage", "TypedStorage",
        "ComplexFloatStorage", "ComplexDoubleStorage", "QInt8Storage", "QUInt8Storage",
    },
    "torch._utils": {
        "_rebuild_tensor",
        "_rebuild_tensor_v2",
        "_rebuild_tensor_v3",
        "_rebuild_parameter",
        "_rebuild_parameter_with_state",
        "_rebuild_qtensor",
        "_rebuild_device_tensor_from_numpy",
        "_rebuild_sparse_tensor",
        "_rebuild_sparse_csr_tensor",
        "_rebuild_nested_tensor",
    },
    "torch.nn.parameter": {"Parameter"},
    # Explicitly exclude torch.storage._load_from_bytes (nested pickle.loads bypass vector!)
    "torch.storage": {"TypedStorage", "UntypedStorage"},
    "numpy": {"dtype", "ndarray"},
    "numpy.core.multiarray": {"_reconstruct", "scalar"},
    "numpy._core.multiarray": {"_reconstruct", "scalar"},
}

EXPLICITLY_DANGEROUS_MODULES = frozenset({
    "os", "posix", "nt", "subprocess", "sys", "importlib", "shutil",
    "socket", "urllib", "http", "codecs", "_codecs", "operator", "pty",
    "commands", "popen2", "webbrowser", "ctypes", "marshal", "types",
    "code", "runpy", "pathlib", "io", "tempfile", "pickle", "_pickle",
    "signal", "threading", "multiprocessing", "asyncio", "builtins", "__builtin__",
})

# Safetensors canonical dtype -> byte width (None for sub-byte packed F4)
_SAFETENSORS_DTYPE_BYTES: Dict[str, Optional[int]] = {
    "F64": 8, "I64": 8, "U64": 8, "C64": 8,
    "F32": 4, "I32": 4, "U32": 4,
    "F16": 2, "BF16": 2, "I16": 2, "U16": 2,
    "F8_E4M3": 1, "F8_E5M2": 1, "I8": 1, "U8": 1, "BOOL": 1,
    "F4": None,
}

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _is_safe_global(module: str, name: str) -> bool:
    allowed = SAFE_PICKLE_GLOBALS.get(module)
    return bool(allowed and name in allowed)


def _check_zip_member_safe(info: zipfile.ZipInfo) -> Optional[str]:
    """Return error reason if `info` exhibits zip-slip traversal, absolute path, or symlink."""
    raw = str(info.filename or "")
    if not raw:
        return "empty zip member path"
    if "\x00" in raw:
        return f"null byte in zip member {raw!r}"
    if raw.startswith(("/", "\\")) or _WIN_DRIVE_RE.match(raw):
        return f"zip_slip: absolute or drive-qualified path {raw!r}"
    norm = raw.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if any(p == ".." for p in parts):
        return f"zip_slip: parent-directory traversal in {raw!r}"
    mode = (info.external_attr >> 16) & 0o170000
    if mode == stat.S_IFLNK:
        return f"zip_slip: symlink member disallowed ({raw!r})"
    return None


def _looks_like_pickle_stream(raw: bytes) -> bool:
    """Return True if raw bytes begin with a Python pickle protocol 2-5 header (`0x80 <proto>`)."""
    return len(raw) >= 2 and raw[0] == 0x80 and raw[1] in (2, 3, 4, 5)


def _read_zip_member_bounded(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    member_cap: int,
    remaining_total_cap: int,
) -> Tuple[Optional[bytes], int, Optional[str]]:
    """Stream-read a ZIP member in 64 KiB chunks enforcing per-member and cumulative archive ceilings."""
    cap = max(0, int(member_cap))
    total_rem = max(0, int(remaining_total_cap))
    chunks: List[bytes] = []
    total_read = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(_ZIP_READ_CHUNK_BYTES)
            if not chunk:
                break
            total_read += len(chunk)
            if total_read > cap:
                return (
                    None,
                    total_read,
                    f"zip_bomb_actual_size ({info.filename}): decompressed bytes exceeded per-member cap {cap}",
                )
            if total_read > total_rem:
                return (
                    None,
                    total_read,
                    f"zip_bomb_total_size ({info.filename}): cumulative decompressed archive bytes exceeded {MAX_ARCHIVE_EXTRACTED_BYTES}",
                )
            chunks.append(chunk)
    return b"".join(chunks), total_read, None


def _scan_pickle_bytes(data: bytes, *, source_label: str = "pickle") -> Dict[str, Any]:
    """Static zero-execution opcode scan using `pickletools.genops` (NEVER calls `pickle.loads()`)."""
    globals_found: List[str] = []
    blocked_globals: List[str] = []
    issues: List[str] = []

    # Lightweight symbolic stack + memo table so STACK_GLOBAL resolves pushed or memoized strings
    stack: List[Any] = []
    memo: Dict[int, Any] = {}
    mark_sentinel = object()

    def _record_global(mod: str, attr: str, op_name: str) -> None:
        fq = f"{mod}.{attr}"
        if fq not in globals_found:
            globals_found.append(fq)
        if not _is_safe_global(mod, attr):
            if fq not in blocked_globals:
                blocked_globals.append(fq)
            sev_tag = "dangerous_global" if (mod.split(".", 1)[0] in EXPLICITLY_DANGEROUS_MODULES) else "disallowed_global"
            issues.append(f"{sev_tag} ({source_label}/{op_name}): {fq}")

    if not data:
        return {
            "ok": False,
            "safe": False,
            "globals_found": [],
            "blocked_globals": [],
            "issues": [f"empty_pickle ({source_label})"],
        }

    try:
        # Loop over ALL concatenated pickle streams (e.g. legacy multi-stream PyTorch .pt files
        # or payloads smuggled after a benign first STOP opcode).
        buf = io.BytesIO(data)
        total_len = len(data)
        while buf.tell() < total_len:
            before_pos = buf.tell()
            stack.clear()
            memo.clear()
            saw_memoize = False
            saw_explicit_put = False
            for opcode, arg, pos in pickletools.genops(buf):
                op = opcode.name
                if op in ("GLOBAL", "INST"):
                    if isinstance(arg, str) and " " in arg:
                        mod, attr = arg.split(" ", 1)
                    else:
                        mod, attr = str(arg or ""), ""
                    _record_global(mod, attr, op)
                    if op == "INST":
                        while stack and stack[-1] is not mark_sentinel:
                            stack.pop()
                        if stack and stack[-1] is mark_sentinel:
                            stack.pop()
                    stack.append(("__GLOBAL__", mod, attr))
                elif op == "STACK_GLOBAL":
                    attr_val = stack.pop() if stack else None
                    mod_val = stack.pop() if stack else None
                    if isinstance(mod_val, str) and isinstance(attr_val, str):
                        _record_global(mod_val, attr_val, op)
                        stack.append(("__GLOBAL__", mod_val, attr_val))
                    else:
                        issues.append(f"dynamic_stack_global ({source_label}@{pos}): unresolved module/name on stack")
                        stack.append(None)
                elif op in ("EXT1", "EXT2", "EXT4"):
                    issues.append(f"blocked_opcode ({source_label}@{pos}): {op} copyreg extension lookup disallowed")
                    stack.append(None)
                elif op == "PERSID":
                    issues.append(f"blocked_opcode ({source_label}@{pos}): legacy PERSID disallowed")
                    stack.append(None)
                elif op in ("NEXT_BUFFER", "READONLY_BUFFER"):
                    issues.append(
                        f"blocked_opcode ({source_label}@{pos}): Protocol 5 out-of-band buffer opcode {op} disallowed"
                    )
                    if op == "NEXT_BUFFER":
                        stack.append(None)
                elif op in (
                    "SHORT_BINUNICODE", "BINUNICODE", "BINUNICODE8", "UNICODE",
                    "SHORT_BINSTRING", "BINSTRING", "STRING",
                ):
                    stack.append(arg if isinstance(arg, str) else str(arg))
                elif op in ("BINBYTES", "SHORT_BINBYTES", "BINBYTES8", "BYTEARRAY8"):
                    stack.append(arg)
                elif op in ("INT", "BININT", "BININT1", "BININT2", "LONG", "LONG1", "LONG4", "FLOAT", "BINFLOAT", "NONE", "NEWTRUE", "NEWFALSE"):
                    stack.append(arg)
                elif op == "MARK":
                    stack.append(mark_sentinel)
                elif op == "POP":
                    if stack:
                        stack.pop()
                elif op == "POP_MARK":
                    while stack and stack[-1] is not mark_sentinel:
                        stack.pop()
                    if stack and stack[-1] is mark_sentinel:
                        stack.pop()
                elif op == "DUP":
                    if stack:
                        stack.append(stack[-1])
                    else:
                        issues.append(f"stack_underflow ({source_label}@{pos}): DUP on empty stack")
                elif op == "MEMOIZE":
                    # CPython _pickle assigns MEMOIZE strictly to len(memo); reject mixing with
                    # explicit PUT/BINPUT or overwriting an existing memo slot (fail-closed).
                    if saw_explicit_put:
                        issues.append(
                            f"mixed_memo_opcodes ({source_label}@{pos}): MEMOIZE mixed with explicit PUT/BINPUT"
                        )
                    saw_memoize = True
                    idx = len(memo)
                    if idx in memo:
                        issues.append(
                            f"memo_overwrite ({source_label}@{pos}): MEMOIZE overwrites existing memo key {idx}"
                        )
                    memo[idx] = stack[-1] if stack else None
                elif op in ("PUT", "BINPUT", "LONG_BINPUT"):
                    if saw_memoize:
                        issues.append(
                            f"mixed_memo_opcodes ({source_label}@{pos}): {op} mixed with MEMOIZE"
                        )
                    saw_explicit_put = True
                    if arg is None:
                        raise ValueError(f"{op} missing memo key argument")
                    idx = int(arg)
                    if idx in memo:
                        issues.append(
                            f"memo_overwrite ({source_label}@{pos}): {op} overwrites existing memo key {idx}"
                        )
                    memo[idx] = stack[-1] if stack else None
                elif op in ("GET", "BINGET", "LONG_BINGET"):
                    if arg is None:
                        raise ValueError(f"{op} missing memo key argument")
                    idx = int(arg)
                    if idx not in memo:
                        issues.append(f"missing_memo_key ({source_label}@{pos}): {op} references unset key {idx}")
                        stack.append(None)
                    else:
                        stack.append(memo[idx])
                elif op in ("EMPTY_TUPLE", "EMPTY_LIST", "EMPTY_DICT", "EMPTY_SET"):
                    stack.append(None)
                elif op == "TUPLE1":
                    if stack:
                        stack.pop()
                    stack.append(None)
                elif op in ("TUPLE2", "REDUCE", "NEWOBJ", "BUILD", "SETITEM"):
                    for _ in range(2):
                        if stack:
                            stack.pop()
                    if op != "SETITEM":
                        stack.append(None)
                elif op in ("TUPLE3", "NEWOBJ_EX"):
                    for _ in range(3):
                        if stack:
                            stack.pop()
                    stack.append(None)
                elif op in ("TUPLE", "LIST", "DICT", "FROZENSET", "OBJ", "APPENDS", "SETITEMS", "ADDITEMS"):
                    while stack and stack[-1] is not mark_sentinel:
                        stack.pop()
                    if stack and stack[-1] is mark_sentinel:
                        stack.pop()
                    if op in ("TUPLE", "LIST", "DICT", "FROZENSET", "OBJ"):
                        stack.append(None)
                elif op in ("APPEND", "BINPERSID"):
                    if stack:
                        stack.pop()
                    if op == "BINPERSID":
                        stack.append(None)
                elif op in ("PROTO", "FRAME", "STOP"):
                    pass
                else:
                    # Strict fail-closed default: reject any unmodeled or future opcode!
                    issues.append(f"unknown_opcode ({source_label}@{pos}): unmodeled opcode {op!r} disallowed")
            if buf.tell() <= before_pos:
                issues.append(f"malformed_pickle ({source_label}): zero-progress stream at offset {before_pos}")
                break
    except Exception as exc:  # noqa: BLE001
        issues.append(f"malformed_pickle ({source_label}): {type(exc).__name__}: {exc}")

    safe = len(issues) == 0
    return {
        "ok": safe,
        "safe": safe,
        "globals_found": globals_found,
        "blocked_globals": blocked_globals,
        "issues": issues,
    }


def verify_safetensors_header(path: Path) -> Dict[str, Any]:
    """Validate a `.safetensors` file header strictly (8-byte LE uint64 length, JSON schema, bounds, non-overlap)."""
    p = Path(path)
    if not p.is_file():
        return {"ok": False, "safe": False, "format": "safetensors", "issues": [f"file not found: {p}"]}

    issues: List[str] = []
    file_size = p.stat().st_size
    if file_size < 8:
        return {
            "ok": False,
            "safe": False,
            "format": "safetensors",
            "issues": [f"safetensors_truncated: size {file_size} < 8 bytes"],
        }

    try:
        with open(p, "rb") as f:
            raw_len = f.read(8)
            header_len = struct.unpack("<Q", raw_len)[0]
            if header_len == 0:
                return {
                    "ok": False,
                    "safe": False,
                    "format": "safetensors",
                    "header_len": 0,
                    "issues": ["safetensors_invalid_header: header length is 0"],
                }
            if header_len > MAX_SAFETENSORS_HEADER_BYTES:
                return {
                    "ok": False,
                    "safe": False,
                    "format": "safetensors",
                    "header_len": header_len,
                    "issues": [
                        f"safetensors_header_too_large: {header_len} > {MAX_SAFETENSORS_HEADER_BYTES} bytes"
                    ],
                }
            if 8 + header_len > file_size:
                return {
                    "ok": False,
                    "safe": False,
                    "format": "safetensors",
                    "header_len": header_len,
                    "issues": [
                        f"safetensors_header_oob: 8 + {header_len} exceeds file size {file_size}"
                    ],
                }
            header_bytes = f.read(header_len)
    except OSError as exc:
        return {"ok": False, "safe": False, "format": "safetensors", "issues": [f"read_error: {exc}"]}

    try:
        header = safe_json_loads(
            header_bytes,
            reject_duplicate_keys=True,
            max_bytes=MAX_SAFETENSORS_HEADER_BYTES,
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        return {
            "ok": False,
            "safe": False,
            "format": "safetensors",
            "header_len": header_len,
            "issues": [f"safetensors_invalid_json: {exc}"],
        }

    if not isinstance(header, dict):
        return {
            "ok": False,
            "safe": False,
            "format": "safetensors",
            "header_len": header_len,
            "issues": ["safetensors_invalid_header: top-level JSON must be an object"],
        }

    data_region_size = file_size - (8 + header_len)
    spans: List[Tuple[int, int, str]] = []
    tensors: List[str] = []

    for key, val in header.items():
        if key == "__metadata__":
            if not isinstance(val, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in val.items()):
                issues.append("safetensors_invalid_metadata: __metadata__ must be a dict of string->string")
            continue
        if not isinstance(val, dict):
            issues.append(f"safetensors_invalid_entry ({key}): expected object")
            continue
        dtype = val.get("dtype")
        shape = val.get("shape")
        offsets = val.get("data_offsets")
        if not isinstance(dtype, str) or dtype not in _SAFETENSORS_DTYPE_BYTES:
            issues.append(f"safetensors_invalid_dtype ({key}): unsupported dtype {dtype!r}")
            continue
        if not isinstance(shape, list) or not all(isinstance(d, int) and not isinstance(d, bool) and d >= 0 for d in shape):
            issues.append(f"safetensors_invalid_shape ({key}): {shape!r}")
            continue
        if (
            not isinstance(offsets, list)
            or len(offsets) != 2
            or not all(isinstance(o, int) and not isinstance(o, bool) for o in offsets)
        ):
            issues.append(f"safetensors_invalid_offsets ({key}): {offsets!r}")
            continue
        start, end = int(offsets[0]), int(offsets[1])
        if start < 0 or end < start or end > data_region_size:
            issues.append(
                f"safetensors_offsets_oob ({key}): [{start}, {end}] outside data region [0, {data_region_size}]"
            )
            continue
        elem_bytes = _SAFETENSORS_DTYPE_BYTES[dtype]
        if elem_bytes is not None:
            if 0 in shape:
                n_elems = 0
                overflowed = False
            else:
                n_elems = 1
                overflowed = False
                for d in shape:
                    if d > data_region_size and data_region_size >= 0:
                        overflowed = True
                        break
                    n_elems *= d
                    if n_elems * elem_bytes > data_region_size:
                        overflowed = True
                        break
            if overflowed:
                issues.append(
                    f"safetensors_size_mismatch ({key}): span={end - start} != shape*dtype (exceeds data_region_size={data_region_size})"
                )
                continue
            expected_nbytes = n_elems * elem_bytes
            if (end - start) != expected_nbytes:
                issues.append(
                    f"safetensors_size_mismatch ({key}): span={end - start} != shape*dtype={expected_nbytes}"
                )
                continue
        spans.append((start, end, key))
        tensors.append(key)

    spans.sort(key=lambda item: (item[0], item[1]))
    for prev, cur in zip(spans, spans[1:]):
        if prev[1] > cur[0]:
            issues.append(
                f"safetensors_overlapping_offsets: {prev[2]} [{prev[0]}, {prev[1]}] overlaps {cur[2]} [{cur[0]}, {cur[1]}]"
            )

    safe = len(issues) == 0
    return {
        "ok": safe,
        "safe": safe,
        "format": "safetensors",
        "path": str(p),
        "header_len": header_len,
        "data_region_bytes": data_region_size,
        "tensor_count": len(tensors),
        "tensors": tensors,
        "issues": issues,
        "sha256": sha256_file(p),
    }


def scan_checkpoint(path: Path) -> Dict[str, Any]:
    """Statically scan a checkpoint file (`.safetensors`, `.pt`/`.pth`/`.ckpt`/`.bin`, `.pkl`, `.json`) with ZERO execution."""
    p = Path(path)
    if not p.is_file():
        return {"ok": False, "safe": False, "path": str(p), "format": "missing", "issues": [f"file not found: {p}"]}

    ext = p.suffix.lower()
    if ext == ".safetensors":
        return verify_safetensors_header(p)

    if ext == ".json":
        try:
            safe_json_loads(p.read_bytes(), reject_duplicate_keys=True)
            return {
                "ok": True,
                "safe": True,
                "format": "json",
                "path": str(p),
                "globals_found": [],
                "blocked_globals": [],
                "issues": [],
                "sha256": sha256_file(p),
            }
        except (OSError, ValueError, RecursionError) as exc:
            return {
                "ok": False,
                "safe": False,
                "format": "json",
                "path": str(p),
                "issues": [f"invalid_json: {exc}"],
            }

    # Check if zip archive (modern PyTorch .pt/.pth/.ckpt/.bin format)
    try:
        with open(p, "rb") as _mf:
            magic4 = _mf.read(4)
    except OSError as exc:
        return {"ok": False, "safe": False, "format": "unknown", "path": str(p), "issues": [f"read_error: {exc}"]}

    if zipfile.is_zipfile(p):
        # Reject polyglots (e.g. raw pickle + trailing 22-byte empty ZIP EOCD): require offset-0 PK\x03\x04
        if magic4 != b"PK\x03\x04":
            return {
                "ok": False,
                "safe": False,
                "format": "zip_polyglot",
                "path": str(p),
                "members_scanned": [],
                "globals_found": [],
                "blocked_globals": [],
                "issues": [
                    f"zip_polyglot: ZIP EOCD detected without offset-0 local header PK\\x03\\x04 (magic={magic4!r})"
                ],
                "sha256": sha256_file(p),
            }
        issues: List[str] = []
        globals_found: List[str] = []
        blocked_globals: List[str] = []
        scanned_members: List[str] = []
        try:
            with zipfile.ZipFile(p, "r") as zf:
                infos = zf.infolist()
                if not infos:
                    return {
                        "ok": False,
                        "safe": False,
                        "format": "pytorch_zip",
                        "path": str(p),
                        "members_scanned": [],
                        "globals_found": [],
                        "blocked_globals": [],
                        "issues": ["empty_zip: ZIP archive contains zero members"],
                        "sha256": sha256_file(p),
                    }
                min_offset = min(i.header_offset for i in infos)
                if min_offset != 0:
                    return {
                        "ok": False,
                        "safe": False,
                        "format": "zip_polyglot",
                        "path": str(p),
                        "members_scanned": [],
                        "globals_found": [],
                        "blocked_globals": [],
                        "issues": [f"zip_polyglot: non-zero leading preamble ({min_offset} bytes) before first ZIP member"],
                        "sha256": sha256_file(p),
                    }
                # FIRST pass: zip-slip, symlink, AND duplicate member name checks BEFORE reading any bytes!
                seen_raw: Set[str] = set()
                seen_norm: Set[str] = set()
                for info in infos:
                    err = _check_zip_member_safe(info)
                    if err:
                        issues.append(err)
                    raw_n = info.filename
                    norm_n = raw_n.replace("\\", "/")
                    while norm_n.startswith("./"):
                        norm_n = norm_n[2:]
                    norm_key = norm_n.lower()
                    if raw_n in seen_raw or norm_key in seen_norm:
                        issues.append(f"duplicate_zip_member: duplicate archive entry {raw_n!r}")
                    seen_raw.add(raw_n)
                    seen_norm.add(norm_key)
                if issues:
                    return {
                        "ok": False,
                        "safe": False,
                        "format": "pytorch_zip",
                        "path": str(p),
                        "members_scanned": [],
                        "globals_found": [],
                        "blocked_globals": [],
                        "issues": issues,
                        "sha256": sha256_file(p),
                    }
                # SECOND pass: scan EVERY *.pkl / *.pickle member via bounded streaming reads (never zf.read()!)
                pkl_infos = [i for i in infos if i.filename.lower().endswith((".pkl", ".pickle"))]
                if not pkl_infos:
                    issues.append("pytorch_zip_missing_pkl: ZIP archive contains zero .pkl/.pickle members")
                cumulative_bytes = 0
                for info in pkl_infos:
                    if info.file_size > MAX_PICKLE_MEMBER_BYTES:
                        issues.append(
                            f"zip_bomb_pickle ({info.filename}): uncompressed size {info.file_size} > {MAX_PICKLE_MEMBER_BYTES}"
                        )
                        continue
                    raw, n_read, b_err = _read_zip_member_bounded(
                        zf,
                        info,
                        member_cap=MAX_PICKLE_MEMBER_BYTES,
                        remaining_total_cap=MAX_ARCHIVE_EXTRACTED_BYTES - cumulative_bytes,
                    )
                    cumulative_bytes += n_read
                    if b_err or raw is None:
                        issues.append(b_err or f"zip_bomb_actual_size ({info.filename})")
                        continue
                    scanned_members.append(info.filename)
                    pres = _scan_pickle_bytes(raw, source_label=info.filename)
                    for g in pres["globals_found"]:
                        if g not in globals_found:
                            globals_found.append(g)
                    for bg in pres["blocked_globals"]:
                        if bg not in blocked_globals:
                            blocked_globals.append(bg)
                    issues.extend(pres["issues"])
                # Also scan any small non-storage member outside `*/data/*` that begins with a pickle header
                non_storage_cap = 4 * 1024 * 1024
                for info in infos:
                    if info in pkl_infos or info.is_dir():
                        continue
                    norm_p = info.filename.replace("\\", "/")
                    parts_l = [seg.lower() for seg in norm_p.split("/") if seg]
                    if "data" in parts_l[:-1]:
                        continue  # Raw binary tensor storage blobs (e.g. archive/data/0)
                    if info.file_size > non_storage_cap:
                        continue
                    raw_other, n_read, b_err = _read_zip_member_bounded(
                        zf,
                        info,
                        member_cap=non_storage_cap,
                        remaining_total_cap=MAX_ARCHIVE_EXTRACTED_BYTES - cumulative_bytes,
                    )
                    cumulative_bytes += n_read
                    if b_err:
                        issues.append(b_err)
                        continue
                    if raw_other and _looks_like_pickle_stream(raw_other):
                        scanned_members.append(info.filename)
                        pres = _scan_pickle_bytes(raw_other, source_label=info.filename)
                        for g in pres["globals_found"]:
                            if g not in globals_found:
                                globals_found.append(g)
                        for bg in pres["blocked_globals"]:
                            if bg not in blocked_globals:
                                blocked_globals.append(bg)
                        issues.extend(pres["issues"])
        except (OSError, zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as exc:
            issues.append(f"corrupt_zip: {type(exc).__name__}: {exc}")

        safe = len(issues) == 0
        return {
            "ok": safe,
            "safe": safe,
            "format": "pytorch_zip",
            "path": str(p),
            "members_scanned": scanned_members,
            "globals_found": globals_found,
            "blocked_globals": blocked_globals,
            "issues": issues,
            "sha256": sha256_file(p),
        }

    # Raw pickle stream (.pkl or legacy non-zip .pt/.pth/.ckpt/.bin)
    try:
        fsize = p.stat().st_size
        if fsize > MAX_PICKLE_MEMBER_BYTES:
            return {
                "ok": False,
                "safe": False,
                "format": "pickle",
                "path": str(p),
                "issues": [f"pickle_too_large: {fsize} > {MAX_PICKLE_MEMBER_BYTES} bytes"],
            }
        raw_bytes = p.read_bytes()
    except OSError as exc:
        return {"ok": False, "safe": False, "format": "pickle", "path": str(p), "issues": [f"read_error: {exc}"]}

    pres = _scan_pickle_bytes(raw_bytes, source_label=p.name)
    return {
        "ok": pres["ok"],
        "safe": pres["safe"],
        "format": "pickle",
        "path": str(p),
        "globals_found": pres["globals_found"],
        "blocked_globals": pres["blocked_globals"],
        "issues": pres["issues"],
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }


def atomic_write_checkpoint(target: Path, data: bytes) -> Dict[str, Any]:
    """Atomically write checkpoint bytes via sibling temp file + flush + fsync + os.replace."""
    target_p = Path(target)
    target_p.parent.mkdir(parents=True, exist_ok=True)
    tmp = target_p.with_name(f".{target_p.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    digest = hashlib.sha256(data).hexdigest()
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, target_p)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    return {
        "ok": True,
        "path": str(target_p),
        "size": len(data),
        "sha256": digest,
    }


def verify_checkpoint_integrity(
    path: Path,
    expected_sha256: str,
    *,
    fallback_candidates: Optional[Sequence[Tuple[Path, str]]] = None,
) -> Dict[str, Any]:
    """Verify checkpoint SHA-256 against `expected_sha256`; on 1-byte bit-rot, recover first verified fallback if provided."""
    p = Path(path)
    want = str(expected_sha256 or "").strip().lower()
    issues: List[str] = []

    actual_primary: Optional[str] = None
    if p.is_file():
        try:
            actual_primary = sha256_file(p).lower()
        except OSError as exc:
            issues.append(f"primary_read_error: {exc}")
    else:
        issues.append(f"primary_missing: {p}")

    if actual_primary is not None and want and actual_primary == want:
        return {
            "ok": True,
            "verified": True,
            "primary_ok": True,
            "used_fallback": False,
            "active_path": str(p),
            "sha256": actual_primary,
            "expected_sha256": want,
            "issues": [],
        }

    if actual_primary is not None:
        issues.append(f"primary_sha256_mismatch: got {actual_primary[:16]} expected {want[:16]}")

    # Attempt verified fallback recovery if caller supplied candidate snapshots
    if fallback_candidates:
        for fb_raw_path, fb_expected in fallback_candidates:
            fb_p = Path(fb_raw_path)
            fb_want = str(fb_expected or "").strip().lower()
            if not fb_p.is_file() or not fb_want:
                continue
            try:
                fb_actual = sha256_file(fb_p).lower()
            except OSError:
                continue
            if fb_actual == fb_want:
                issues.append(f"recovered_fallback: {fb_p}")
                return {
                    "ok": True,
                    "verified": False,
                    "primary_ok": False,
                    "used_fallback": True,
                    "fallback_verified": True,
                    "active_path": str(fb_p),
                    "sha256": fb_actual,
                    "primary_sha256": actual_primary,
                    "expected_sha256": want,
                    "issues": issues,
                }
        issues.append("all_fallback_candidates_failed_verification")

    return {
        "ok": False,
        "verified": False,
        "primary_ok": False,
        "used_fallback": False,
        "fallback_verified": False,
        "active_path": None,
        "sha256": actual_primary,
        "expected_sha256": want,
        "issues": issues,
    }


def _collect_ledger_pinned_checkpoints(root: Path) -> Tuple[Set[Path], Set[str]]:
    """Collect every checkpoint path & SHA-256 referenced by `integrity.jsonl`, `runs/*/score.json`, or `attestation.json`."""
    pinned_paths: Set[Path] = set()
    pinned_shas: Set[str] = set()

    def _add_ref(raw_path: Any, raw_sha: Any = None, *, base: Path = root) -> None:
        if isinstance(raw_path, str) and raw_path.strip():
            cp = Path(raw_path.strip())
            if not cp.is_absolute():
                cp = (base / cp).resolve()
            else:
                cp = cp.resolve()
            pinned_paths.add(cp)
        if isinstance(raw_sha, str) and len(raw_sha.strip()) == 64:
            pinned_shas.add(raw_sha.strip().lower())

    def _walk_obj(obj: Any, *, base: Path = root) -> None:
        if isinstance(obj, dict):
            for k in ("checkpoint", "checkpoint_path", "ckpt"):
                if k in obj:
                    _add_ref(obj.get(k), obj.get("checkpoint_sha256"), base=base)
            if "checkpoint_sha256" in obj:
                _add_ref(None, obj.get("checkpoint_sha256"), base=base)
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    _walk_obj(v, base=base)
        elif isinstance(obj, list):
            for v in obj:
                if isinstance(v, (dict, list)):
                    _walk_obj(v, base=base)

    # 1. integrity.jsonl
    ij = root / ".claude" / "state" / "integrity.jsonl"
    if ij.is_file():
        try:
            for ln in ij.read_text(encoding="utf-8", errors="replace").splitlines():
                s = ln.strip()
                if not s:
                    continue
                try:
                    row = json.loads(s)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    _walk_obj(row.get("data") or row, base=root)
        except OSError:
            pass

    # 2. runs/*/score.json
    runs_dir = root / "runs"
    if runs_dir.is_dir():
        for sp in runs_dir.glob("*/score.json"):
            sc = read_json_dict(sp)
            if sc:
                _walk_obj(sc, base=root)
                _walk_obj(sc, base=sp.parent)

    # 3. attestation.json (root, runs/**, experiments/**)
    att_paths: List[Path] = []
    if (root / "attestation.json").is_file():
        att_paths.append(root / "attestation.json")
    for sub in ("runs", "experiments"):
        sub_p = root / sub
        if sub_p.is_dir():
            att_paths.extend(sub_p.rglob("attestation.json"))
    for ap in att_paths:
        att = read_json_dict(ap)
        if att:
            _walk_obj(att, base=root)
            _walk_obj(att, base=ap.parent)

    return pinned_paths, pinned_shas


def gc_checkpoints(
    root: Path,
    *,
    keep_last: int = 3,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """Garbage-collect old checkpoints under `runs/*/ckpt/*`, strictly protecting all ledger-pinned artifacts."""
    root_p = Path(root).resolve()
    keep_n = max(0, int(keep_last))
    pinned_paths, pinned_shas = _collect_ledger_pinned_checkpoints(root_p)

    runs_dir = root_p / "runs"
    total_found = 0
    protected_pinned: List[str] = []
    kept: List[str] = []
    candidates: List[str] = []
    deleted: List[str] = []
    bytes_freed = 0

    skipped_unsafe: List[str] = []
    if runs_dir.is_dir() and not is_reparse_or_symlink(runs_dir):
        for run_dir in sorted(runs_dir.iterdir()):
            if is_reparse_or_symlink(run_dir):
                skipped_unsafe.append(run_dir.name)
                continue
            if not run_dir.is_dir() or run_dir.name.startswith((".", "_")):
                continue
            ckpt_dirs: List[Path] = []
            for cd in (run_dir / "ckpt", run_dir / "checkpoints"):
                if is_reparse_or_symlink(cd):
                    skipped_unsafe.append(f"{run_dir.name}/{cd.name}")
                    continue
                if cd.is_dir():
                    ckpt_dirs.append(cd)
            files: List[Path] = []
            for cd in ckpt_dirs:
                for item in cd.iterdir():
                    if is_reparse_or_symlink(item):
                        skipped_unsafe.append(f"{run_dir.name}/{cd.name}/{item.name}")
                        continue
                    if item.is_file() and not item.name.endswith(".tmp"):
                        if safe_resolve_under(runs_dir, item, allow_missing=False) is None:
                            skipped_unsafe.append(f"{run_dir.name}/{cd.name}/{item.name}")
                            continue
                        files.append(item)
            if not files:
                continue
            total_found += len(files)
            # Newest-first by (mtime_ns, name)
            files.sort(
                key=lambda p: (getattr(p.stat(), "st_mtime_ns", int(p.stat().st_mtime * 1e9)), p.name),
                reverse=True,
            )
            for idx, fp in enumerate(files):
                rel = fp.relative_to(root_p).as_posix()
                resolved = safe_resolve_under(runs_dir, fp, allow_missing=False)
                if resolved is None or is_reparse_or_symlink(fp):
                    skipped_unsafe.append(rel)
                    continue
                is_pinned = resolved in pinned_paths
                if not is_pinned and pinned_shas:
                    try:
                        if sha256_file(fp).lower() in pinned_shas:
                            is_pinned = True
                    except OSError:
                        is_pinned = True  # fail closed: never delete unreadable file
                if is_pinned:
                    protected_pinned.append(rel)
                    kept.append(rel)
                elif idx < keep_n:
                    kept.append(rel)
                else:
                    candidates.append(rel)
                    if not dry_run:
                        if is_reparse_or_symlink(fp) or safe_resolve_under(runs_dir, fp, allow_missing=False) is None:
                            skipped_unsafe.append(rel)
                            continue
                        try:
                            sz = fp.stat().st_size
                            fp.unlink()
                            deleted.append(rel)
                            bytes_freed += sz
                        except OSError:
                            pass

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "keep_last": keep_n,
        "total_found": total_found,
        "protected_pinned": protected_pinned,
        "kept": kept,
        "candidates": candidates,
        "deleted": deleted,
        "skipped_unsafe": skipped_unsafe,
        "bytes_freed": bytes_freed,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn audit-ckpt",
        description="Zero-execution static checkpoint security scanner and ledger-safe checkpoint GC.",
    )
    sub = ap.add_subparsers(dest="cmd")

    pa = sub.add_parser("audit", help="Statically scan checkpoint files (zero pickle execution).")
    pa.add_argument("paths", nargs="+", help="Checkpoint file path(s) to scan.")
    pa.add_argument("--json", action="store_true", dest="as_json")

    pg = sub.add_parser("gc", help="Garbage-collect old checkpoints while protecting ledger-pinned artifacts.")
    pg.add_argument("--root", default=".", help="Project root directory.")
    pg.add_argument("--keep-last", type=int, default=3, help="Keep newest N unpinned checkpoints per run.")
    pg.add_argument("--apply", action="store_true", help="Actually delete unpinned candidate checkpoints (default dry-run).")
    pg.add_argument("--json", action="store_true", dest="as_json")

    raw = list(sys.argv[1:] if argv is None else argv)
    # Allow direct `nn audit-ckpt <path>...` shorthand without repeating `audit`
    if raw and raw[0] not in ("audit", "gc", "-h", "--help"):
        raw = ["audit"] + raw
    args = ap.parse_args(raw)

    if args.cmd == "gc":
        res = gc_checkpoints(Path(args.root), keep_last=args.keep_last, dry_run=not args.apply)
        if args.as_json:
            print(json.dumps(res, indent=2, sort_keys=True))
        else:
            mode = "APPLY" if args.apply else "DRY-RUN"
            print(
                f"ckpt gc [{mode}] found={res['total_found']} pinned={len(res['protected_pinned'])} "
                f"kept={len(res['kept'])} candidates={len(res['candidates'])} deleted={len(res['deleted'])}"
            )
        return 0 if res["ok"] else 1

    if args.cmd == "audit":
        results = [scan_checkpoint(Path(p)) for p in args.paths]
        all_ok = all(r["ok"] for r in results)
        out = {"ok": all_ok, "scanned": len(results), "results": results}
        if args.as_json:
            print(json.dumps(out, indent=2, sort_keys=True))
        else:
            for r in results:
                tag = "SAFE" if r["safe"] else "UNSAFE"
                print(f"[{tag}] {r.get('path')} ({r.get('format')})")
                for iss in r.get("issues") or []:
                    print(f"  - {iss}")
        return 0 if all_ok else 1

    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
