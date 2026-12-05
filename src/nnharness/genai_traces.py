"""Pure-stdlib OpenTelemetry GenAI v0.1.0 Hierarchical Trace Logger, OTLP Ingestor & SVG Waterfall (`nnharness.genai_traces`).

Zero runtime dependencies (Python 3.8+ stdlib only).
  - Adheres to CNCF OpenTelemetry GenAI Semantic Conventions v0.1.0 (2026-11-21):
    `gen_ai.operation.name`, `gen_ai.system`, `gen_ai.request.model`, `gen_ai.response.model`,
    `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.request.top_k` (distinct from
    `retrieval.top_k`), `gen_ai.tool.name`, `gen_ai.agent.name`.
  - Thread-safe, collision-free, symlink-safe trace storage (`experiments/genai_traces/<trace_id>.jsonl`)
    scrubbing BOTH secrets/sealed paths (`cfg=load_config_fast(root)`) AND PII (`compliance.scrub_pii_and_secrets_obj`).
  - Batched OTLP/HTTP JSON `ExportTraceServiceRequest` (`POST /v1/traces`) with strict 4 MiB/trace & 2,000-file caps
    and safe integer parsing (never crashing 500 on malformed attributes).
  - GDPR storage-limitation retention helper (`purge_expired_traces`).
  - Renders zero-dep inline SVG trace waterfalls for `nn ui` and Jupyter `_repr_html_()`.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from . import compliance
from ._common import is_finite_real, is_reparse_or_symlink, iso_now, load_config_fast, safe_resolve_under

SCHEMA_GENAI_SPAN = "nnharness.genai_span/v1"
OTEL_GENAI_SCHEMA_VERSION = "0.1.0"
OTEL_GENAI_SCHEMA_URL = "https://opentelemetry.io/schemas/1.29.0"
MAX_OTLP_BATCH_BYTES = 4 * 1024 * 1024
MAX_SPANS_PER_BATCH = 2000
MAX_TRACE_FILE_BYTES = 4 * 1024 * 1024  # 4 MiB per trace file
MAX_TRACE_FILES = 2000

_TRACE_WRITE_LOCK = threading.Lock()

DEFAULT_MODEL_PRICING_USD_PER_1M: Dict[str, Dict[str, float]] = {
    "gpt-5": {"input": 2.5, "output": 10.0},
    "gpt-4o": {"input": 2.5, "output": 10.0},
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
    "claude-sonnet": {"input": 3.0, "output": 15.0},
    "claude-opus": {"input": 15.0, "output": 75.0},
    "gemini-2.5-pro": {"input": 1.25, "output": 10.0},
    "gemini-2.5-flash": {"input": 0.15, "output": 0.60},
}


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if is_finite_real(val) else default
    try:
        s = str(val).strip()
        if not s:
            return default
        return int(s)
    except (TypeError, ValueError):
        try:
            f = float(str(val).strip())
            return int(f) if is_finite_real(f) else default
        except (TypeError, ValueError):
            return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        return float(val) if is_finite_real(val) else default
    try:
        f = float(str(val).strip())
        return f if is_finite_real(f) else default
    except (TypeError, ValueError):
        return default


def _safe_trace_stem(trace_id: str) -> str:
    """Return a filesystem-safe, collision-free stem for `trace_id` (appends hash when sanitized)."""
    raw = str(trace_id or "")
    cleaned = "".join(c for c in raw if c.isalnum() or c in ("-", "_"))
    if cleaned == raw and 1 <= len(cleaned) <= 64:
        return cleaned
    suffix = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    prefix = cleaned[:48] or "trace"
    return f"{prefix}_{suffix}"


def _traces_dir(root: Path) -> Path:
    root_p = Path(root).resolve()
    exp_dir = root_p / "experiments"
    if exp_dir.exists() and is_reparse_or_symlink(exp_dir):
        raise ValueError(f"refusing symlinked experiments directory: {exp_dir}")
    d = exp_dir / "genai_traces"
    if d.exists() and is_reparse_or_symlink(d):
        raise ValueError(f"refusing symlinked genai_traces directory: {d}")
    d.mkdir(parents=True, exist_ok=True)
    resolved = safe_resolve_under(root_p, d, allow_missing=False)
    if resolved is None:
        raise ValueError(f"genai_traces directory escapes root: {d}")
    return resolved


def _safe_trace_path(root: Path, trace_id: str, *, allow_missing: bool) -> Tuple[Path, Path]:
    tdir = _traces_dir(root)
    stem = _safe_trace_stem(trace_id)
    out_p = safe_resolve_under(tdir, Path(f"{stem}.jsonl"), allow_missing=allow_missing)
    if out_p is None or is_reparse_or_symlink(out_p):
        raise ValueError(f"unsafe or symlinked trace file path for trace_id {trace_id!r}")
    return tdir, out_p


def _gen_id(n_hex: int) -> str:
    raw = hashlib.sha256(f"{time.time_ns()}-{os.getpid()}-{os.urandom(8).hex()}".encode("utf-8")).hexdigest()
    return raw[:n_hex]


def estimate_span_cost_usd(
    model: Optional[str],
    input_tokens: int,
    output_tokens: int,
    *,
    pricing_override: Optional[Dict[str, Dict[str, float]]] = None,
) -> Optional[float]:
    if not model:
        return None
    table = dict(DEFAULT_MODEL_PRICING_USD_PER_1M)
    if isinstance(pricing_override, dict):
        for k, v in pricing_override.items():
            if isinstance(v, dict):
                table[str(k)] = {
                    "input": _safe_float(v.get("input", v.get("input_per_1m", 0.0)), 0.0),
                    "output": _safe_float(v.get("output", v.get("output_per_1m", 0.0)), 0.0),
                }
    ml = str(model).lower()
    rates = table.get(model) or table.get(ml)
    if rates is None:
        for k, v in table.items():
            if k.lower() in ml:
                rates = v
                break
    if rates is None:
        return None
    usd = (
        max(0, _safe_int(input_tokens)) * float(rates["input"])
        + max(0, _safe_int(output_tokens)) * float(rates["output"])
    ) / 1_000_000.0
    return round(usd, 6)


def normalize_genai_attributes(
    attrs: Dict[str, Any],
    *,
    cfg: Optional[Dict[str, Any]] = None,
    redact_paths: bool = True,
) -> Dict[str, Any]:
    """Normalize legacy or v0.1.0 OTel GenAI attributes (keeping sampling top_k distinct from retrieval top_k)."""
    out = dict(attrs or {})
    # Upgrade legacy pre-0.1.0 token attributes without double counting
    if "gen_ai.usage.prompt_tokens" in out and "gen_ai.usage.input_tokens" not in out:
        out["gen_ai.usage.input_tokens"] = out["gen_ai.usage.prompt_tokens"]
    if "gen_ai.usage.completion_tokens" in out and "gen_ai.usage.output_tokens" not in out:
        out["gen_ai.usage.output_tokens"] = out["gen_ai.usage.completion_tokens"]
    # Keep sampling top_k vs retrieval top_k strictly distinct per OTel GenAI v0.1.0
    if "top_k" in out and "gen_ai.request.top_k" not in out and "retrieval.top_k" not in out:
        op = str(out.get("gen_ai.operation.name") or "").lower()
        if op in ("retrieval", "retrieve", "search", "rag"):
            out["retrieval.top_k"] = out.pop("top_k")
        else:
            out["gen_ai.request.top_k"] = out.pop("top_k")
    out.setdefault("otel.genai.schema_version", OTEL_GENAI_SCHEMA_VERSION)
    return compliance.scrub_pii_and_secrets_obj(out, cfg=cfg, redact_paths=redact_paths)


def _build_span_record(
    *,
    cfg: Dict[str, Any],
    name: str,
    trace_id: Optional[str] = None,
    span_id: Optional[str] = None,
    parent_span_id: Optional[str] = None,
    operation: str = "chat",
    system: str = "local",
    model: Optional[str] = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    start_ts: Optional[float] = None,
    end_ts: Optional[float] = None,
    status: str = "ok",
    error: Optional[str] = None,
    attributes: Optional[Dict[str, Any]] = None,
    inputs: Optional[Any] = None,
    outputs: Optional[Any] = None,
    run_id: Optional[str] = None,
    pricing_override: Optional[Dict[str, Dict[str, float]]] = None,
) -> Dict[str, Any]:
    now = time.time()
    t0 = float(start_ts) if (start_ts is not None and is_finite_real(start_ts)) else now
    t1 = float(end_ts) if (end_ts is not None and is_finite_real(end_ts)) else max(t0, now)
    tid = str(trace_id or _gen_id(32))
    sid = str(span_id or _gen_id(16))
    in_tok = max(0, _safe_int(input_tokens, 0))
    out_tok = max(0, _safe_int(output_tokens, 0))
    attrs = dict(attributes or {})
    attrs.setdefault("gen_ai.operation.name", str(operation))
    attrs.setdefault("gen_ai.system", str(system))
    if model:
        attrs.setdefault("gen_ai.request.model", str(model))
    if in_tok:
        attrs["gen_ai.usage.input_tokens"] = in_tok
    if out_tok:
        attrs["gen_ai.usage.output_tokens"] = out_tok
    if run_id:
        attrs["nn.run_id"] = str(run_id)
    attrs = normalize_genai_attributes(attrs, cfg=cfg, redact_paths=True)
    eff_model = str(attrs.get("gen_ai.response.model") or attrs.get("gen_ai.request.model") or model or "") or None
    cost_usd = estimate_span_cost_usd(eff_model, in_tok, out_tok, pricing_override=pricing_override)
    return {
        "schema": SCHEMA_GENAI_SPAN,
        "schema_url": OTEL_GENAI_SCHEMA_URL,
        "trace_id": tid,
        "span_id": sid,
        "parent_span_id": str(parent_span_id) if parent_span_id else None,
        "name": compliance.scrub_pii_and_secrets_text(str(name or operation), cfg=cfg, redact_paths=True)[:200],
        "operation": str(attrs.get("gen_ai.operation.name") or operation),
        "system": str(attrs.get("gen_ai.system") or system),
        "model": eff_model,
        "run_id": str(run_id) if run_id else None,
        "start_ts": round(t0, 6),
        "end_ts": round(t1, 6),
        "duration_ms": round(max(0.0, (t1 - t0) * 1000.0), 3),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cost_usd": cost_usd,
        "status": "error" if (status == "error" or error) else "ok",
        "error": compliance.scrub_pii_and_secrets_text(str(error), cfg=cfg, redact_paths=True)[:500] if error else None,
        "attributes": attrs,
        "inputs": compliance.scrub_pii_and_secrets_obj(inputs, cfg=cfg, redact_paths=True) if inputs is not None else None,
        "outputs": compliance.scrub_pii_and_secrets_obj(outputs, cfg=cfg, redact_paths=True) if outputs is not None else None,
        "recorded_at": iso_now(),
    }


def _append_trace_lines_locked(tdir: Path, out_p: Path, lines_bytes: bytes) -> None:
    """Thread-safe bounded append enforcing symlink rejection, 4 MiB/trace cap, and 2,000-file cap."""
    with _TRACE_WRITE_LOCK:
        if is_reparse_or_symlink(out_p):
            raise ValueError(f"refusing symlinked trace file: {out_p}")
        exists = out_p.exists()
        if not exists:
            existing_count = sum(1 for f in tdir.glob("*.jsonl") if not is_reparse_or_symlink(f))
            if existing_count >= MAX_TRACE_FILES:
                raise ValueError(f"max_trace_files_exceeded ({existing_count} >= {MAX_TRACE_FILES})")
            cur_sz = 0
        else:
            cur_sz = out_p.stat().st_size
        if cur_sz + len(lines_bytes) > MAX_TRACE_FILE_BYTES:
            raise ValueError(
                f"trace_file_size_limit_exceeded ({cur_sz + len(lines_bytes)} > {MAX_TRACE_FILE_BYTES})"
            )
        with open(out_p, "ab") as fh:
            fh.write(lines_bytes)


def record_span(
    root: Path,
    *,
    name: str,
    trace_id: Optional[str] = None,
    span_id: Optional[str] = None,
    parent_span_id: Optional[str] = None,
    operation: str = "chat",
    system: str = "local",
    model: Optional[str] = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    start_ts: Optional[float] = None,
    end_ts: Optional[float] = None,
    status: str = "ok",
    error: Optional[str] = None,
    attributes: Optional[Dict[str, Any]] = None,
    inputs: Optional[Any] = None,
    outputs: Optional[Any] = None,
    run_id: Optional[str] = None,
    pricing_override: Optional[Dict[str, Dict[str, float]]] = None,
) -> Dict[str, Any]:
    """Append one scrubbed, cost-attributed GenAI span to `experiments/genai_traces/<trace_id>.jsonl`."""
    root_p = Path(root).resolve()
    cfg = load_config_fast(root_p)
    rec = _build_span_record(
        cfg=cfg,
        name=name,
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        operation=operation,
        system=system,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        start_ts=start_ts,
        end_ts=end_ts,
        status=status,
        error=error,
        attributes=attributes,
        inputs=inputs,
        outputs=outputs,
        run_id=run_id,
        pricing_override=pricing_override,
    )
    tdir, out_p = _safe_trace_path(root_p, str(rec["trace_id"]), allow_missing=True)
    line_bytes = (json.dumps(rec, sort_keys=True) + "\n").encode("utf-8")
    _append_trace_lines_locked(tdir, out_p, line_bytes)
    return rec


class GenAiTracer:
    """Nested context-manager GenAI/agent tracer producing parent-child span trees."""

    def __init__(self, root: Path, *, trace_id: Optional[str] = None, run_id: Optional[str] = None, system: str = "local") -> None:
        self.root = Path(root).resolve()
        self.trace_id = str(trace_id or _gen_id(32))
        self.run_id = run_id
        self.system = system
        self._stack: List[str] = []

    @contextlib.contextmanager
    def span(
        self,
        name: str,
        *,
        operation: str = "chat",
        model: Optional[str] = None,
        attributes: Optional[Dict[str, Any]] = None,
        inputs: Optional[Any] = None,
    ) -> Iterator[Dict[str, Any]]:
        sid = _gen_id(16)
        parent = self._stack[-1] if self._stack else None
        state: Dict[str, Any] = {
            "span_id": sid,
            "parent_span_id": parent,
            "input_tokens": 0,
            "output_tokens": 0,
            "outputs": None,
            "attributes": dict(attributes or {}),
            "status": "ok",
            "error": None,
        }
        self._stack.append(sid)
        t0 = time.time()
        try:
            yield state
        except Exception as exc:
            state["status"] = "error"
            state["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            self._stack.pop()
            record_span(
                self.root,
                name=name,
                trace_id=self.trace_id,
                span_id=sid,
                parent_span_id=parent,
                operation=operation,
                system=self.system,
                model=model,
                input_tokens=_safe_int(state.get("input_tokens"), 0),
                output_tokens=_safe_int(state.get("output_tokens"), 0),
                start_ts=t0,
                end_ts=time.time(),
                status=str(state.get("status") or "ok"),
                error=state.get("error"),
                attributes=state.get("attributes"),
                inputs=inputs,
                outputs=state.get("outputs"),
                run_id=self.run_id,
            )


def _otlp_attr_value(val_obj: Any) -> Any:
    if not isinstance(val_obj, dict):
        return val_obj
    for k in ("stringValue", "boolValue"):
        if k in val_obj:
            return val_obj[k]
    if "intValue" in val_obj:
        return _safe_int(val_obj["intValue"], 0)
    if "doubleValue" in val_obj:
        return _safe_float(val_obj["doubleValue"], 0.0)
    if "arrayValue" in val_obj and isinstance(val_obj["arrayValue"], dict):
        return [_otlp_attr_value(x) for x in (val_obj["arrayValue"].get("values") or [])]
    return val_obj


def ingest_otlp_traces_json(root: Path, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Ingest a standard OTLP/HTTP JSON `ExportTraceServiceRequest` (`resourceSpans`) with batched thread-safe writes.

    Returns an OTLP-compliant response dict (including `partialSuccess` when malformed/over-cap spans are rejected).
    """
    if not isinstance(payload, dict) or "resourceSpans" not in payload:
        return {"ok": False, "error": "expected OTLP ExportTraceServiceRequest with 'resourceSpans'", "accepted": 0, "rejected": 0}
    root_p = Path(root).resolve()
    cfg = load_config_fast(root_p)
    accepted = 0
    rejected = 0
    errors: List[str] = []
    seen_traces: List[str] = []
    batched_by_trace: Dict[str, List[Dict[str, Any]]] = {}

    for rspan in (payload.get("resourceSpans") or []):
        if not isinstance(rspan, dict):
            rejected += 1
            continue
        res_attrs: Dict[str, Any] = {}
        res_obj = rspan.get("resource")
        for kv in ((res_obj.get("attributes") if isinstance(res_obj, dict) else None) or []):
            if isinstance(kv, dict) and kv.get("key"):
                res_attrs[str(kv["key"])] = _otlp_attr_value(kv.get("value"))
        for sspan in (rspan.get("scopeSpans") or []):
            if not isinstance(sspan, dict):
                rejected += 1
                continue
            for sp in (sspan.get("spans") or []):
                if accepted + rejected >= MAX_SPANS_PER_BATCH:
                    rejected += 1
                    continue
                if not isinstance(sp, dict) or not sp.get("name"):
                    rejected += 1
                    errors.append("missing span name")
                    continue
                attrs = dict(res_attrs)
                for kv in (sp.get("attributes") or []):
                    if isinstance(kv, dict) and kv.get("key"):
                        attrs[str(kv["key"])] = _otlp_attr_value(kv.get("value"))
                tid = str(sp.get("traceId") or _gen_id(32))
                sid = str(sp.get("spanId") or _gen_id(16))
                psid = str(sp.get("parentSpanId")) if sp.get("parentSpanId") else None
                start_ns = _safe_int(sp.get("startTimeUnixNano"), 0)
                end_ns = _safe_int(sp.get("endTimeUnixNano"), 0)
                t0 = (start_ns / 1e9) if start_ns > 0 else time.time()
                t1 = (end_ns / 1e9) if end_ns > 0 else t0
                st_raw = sp.get("status")
                st_obj: Dict[str, Any] = st_raw if isinstance(st_raw, dict) else {}
                st_code = st_obj.get("code")
                is_err = st_code in (2, "STATUS_CODE_ERROR", "ERROR")
                in_tok = max(
                    0,
                    _safe_int(
                        attrs.get("gen_ai.usage.input_tokens")
                        if attrs.get("gen_ai.usage.input_tokens") is not None
                        else attrs.get("gen_ai.usage.prompt_tokens"),
                        0,
                    ),
                )
                out_tok = max(
                    0,
                    _safe_int(
                        attrs.get("gen_ai.usage.output_tokens")
                        if attrs.get("gen_ai.usage.output_tokens") is not None
                        else attrs.get("gen_ai.usage.completion_tokens"),
                        0,
                    ),
                )
                rec = _build_span_record(
                    cfg=cfg,
                    name=str(sp["name"]),
                    trace_id=tid,
                    span_id=sid,
                    parent_span_id=psid,
                    operation=str(attrs.get("gen_ai.operation.name") or "span"),
                    system=str(attrs.get("gen_ai.system") or "otlp"),
                    model=str(attrs.get("gen_ai.response.model") or attrs.get("gen_ai.request.model") or "") or None,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    start_ts=t0,
                    end_ts=t1,
                    status="error" if is_err else "ok",
                    error=str(st_obj.get("message") or "") if is_err else None,
                    attributes=attrs,
                    run_id=str(attrs.get("nn.run_id") or "") or None,
                )
                batched_by_trace.setdefault(tid, []).append(rec)

    # Flush each trace_id in ONE thread-safe file open
    for tid, recs in batched_by_trace.items():
        try:
            tdir, out_p = _safe_trace_path(root_p, tid, allow_missing=True)
            chunk_bytes = "".join(json.dumps(r, sort_keys=True) + "\n" for r in recs).encode("utf-8")
            _append_trace_lines_locked(tdir, out_p, chunk_bytes)
            accepted += len(recs)
            if tid not in seen_traces:
                seen_traces.append(tid)
        except (ValueError, OSError) as exc:
            rejected += len(recs)
            errors.append(f"{tid[:24]}: {exc}")

    resp: Dict[str, Any] = {
        "ok": accepted > 0 or rejected == 0,
        "accepted": accepted,
        "rejected": rejected,
        "trace_ids": seen_traces,
    }
    if rejected > 0:
        resp["partialSuccess"] = {
            "rejectedSpans": rejected,
            "errorMessage": "; ".join(errors[:5]) or "malformed spans rejected",
        }
    return resp


def _read_trace_spans_bounded(path: Path) -> Tuple[List[Dict[str, Any]], bool]:
    """Read at most `MAX_TRACE_FILE_BYTES` from a non-symlink trace JSONL file."""
    if not path.is_file() or is_reparse_or_symlink(path):
        return [], False
    truncated = False
    with open(path, "rb") as fh:
        raw = fh.read(MAX_TRACE_FILE_BYTES + 1)
    if len(raw) > MAX_TRACE_FILE_BYTES:
        raw = raw[:MAX_TRACE_FILE_BYTES]
        truncated = True
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if truncated and lines:
        lines = lines[:-1]
    spans: List[Dict[str, Any]] = []
    for line in lines:
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                spans.append(obj)
        except ValueError:
            continue
    return spans, truncated


def load_trace(root: Path, trace_id: str, *, render_svg: bool = True) -> Dict[str, Any]:
    """Load all spans for `trace_id` (bounded <= 4 MiB, symlink-safe), compute rollup, and optionally render SVG."""
    tdir = _traces_dir(root)
    stem = _safe_trace_stem(trace_id)
    p = safe_resolve_under(tdir, Path(f"{stem}.jsonl"), allow_missing=True)
    spans: List[Dict[str, Any]] = []
    truncated = False
    if p is not None and p.is_file() and not is_reparse_or_symlink(p):
        spans, truncated = _read_trace_spans_bounded(p)
    spans.sort(key=lambda sp: (_safe_float(sp.get("start_ts"), 0.0), str(sp.get("span_id") or "")))
    tot_in = sum(_safe_int(sp.get("input_tokens"), 0) for sp in spans)
    tot_out = sum(_safe_int(sp.get("output_tokens"), 0) for sp in spans)
    costs = [_safe_float(sp["cost_usd"], 0.0) for sp in spans if isinstance(sp.get("cost_usd"), (int, float)) and not isinstance(sp.get("cost_usd"), bool)]
    errs = [sp for sp in spans if sp.get("status") == "error"]
    dur_ms = 0.0
    if spans:
        t_min = min(_safe_float(sp.get("start_ts"), 0.0) for sp in spans)
        t_max = max(_safe_float(sp.get("end_ts"), 0.0) for sp in spans)
        dur_ms = round(max(0.0, (t_max - t_min) * 1000.0), 3)
    res: Dict[str, Any] = {
        "trace_id": trace_id,
        "span_count": len(spans),
        "error_count": len(errs),
        "input_tokens": tot_in,
        "output_tokens": tot_out,
        "total_tokens": tot_in + tot_out,
        "cost_usd": round(sum(costs), 6) if costs else None,
        "duration_ms": dur_ms,
        "truncated": truncated,
        "spans": spans,
    }
    if render_svg:
        res["waterfall_svg"] = render_waterfall_svg(spans, title=f"Trace {str(trace_id)[:12]}")
    return res


def list_traces(root: Path, *, limit: int = 50, run_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """List recent traces with summary rollups only (does NOT render `waterfall_svg`)."""
    d = _traces_dir(root)
    files: List[Path] = []
    for f in d.glob("*.jsonl"):
        if is_reparse_or_symlink(f) or safe_resolve_under(d, f, allow_missing=False) is None:
            continue
        files.append(f)
    files.sort(key=lambda x: x.stat().st_mtime, reverse=True)
    out: List[Dict[str, Any]] = []
    for f in files:
        if len(out) >= max(1, int(limit)):
            break
        tr = load_trace(root, f.stem, render_svg=False)
        if run_id and not any(sp.get("run_id") == run_id for sp in tr["spans"]):
            continue
        summary = {k: v for k, v in tr.items() if k not in ("spans", "waterfall_svg")}
        if tr["spans"] and tr["spans"][0].get("trace_id"):
            summary["trace_id"] = str(tr["spans"][0]["trace_id"])
        out.append(summary)
    return out


def purge_expired_traces(
    root: Path,
    *,
    max_age_days: float = 30.0,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """GDPR Art. 5(1)(e) storage-limitation helper: delete trace files older than `max_age_days`."""
    if isinstance(max_age_days, bool) or float(max_age_days) < 0.0:
        raise ValueError(f"max_age_days must be non-negative, got {max_age_days!r}")
    max_age_s = float(max_age_days) * 86400.0
    tdir = _traces_dir(root)
    now = time.time()
    purged: List[str] = []
    kept = 0
    with _TRACE_WRITE_LOCK:
        for f in sorted(tdir.glob("*.jsonl")):
            if is_reparse_or_symlink(f) or safe_resolve_under(tdir, f, allow_missing=False) is None:
                continue
            try:
                age_s = now - f.stat().st_mtime
            except OSError:
                continue
            if age_s > max_age_s:
                purged.append(f.stem)
                if not dry_run:
                    try:
                        f.unlink()
                    except OSError:
                        pass
            else:
                kept += 1
    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "max_age_days": float(max_age_days),
        "purged_count": len(purged),
        "purged_traces": purged,
        "kept_count": kept,
        "at": iso_now(),
    }


def render_waterfall_svg(spans: Sequence[Dict[str, Any]], *, title: str = "GenAI Trace Waterfall") -> str:
    """Zero-dep inline SVG parent-child waterfall chart for `nn ui` and notebooks."""
    rows = list(spans)[:40]
    w, row_h, top_pad = 660, 24, 34
    h = top_pad + max(1, len(rows)) * row_h + 14

    def _esc(s: str) -> str:
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" style="font-family:ui-monospace,monospace;font-size:11px;background:#0d1117;color:#c9d1d9;border-radius:8px">',
        f'<text x="12" y="21" fill="#e6edf3" font-weight="700">{_esc(title)}</text>',
    ]
    if not rows:
        parts.append('<text x="12" y="50" fill="#8b949e">No GenAI spans recorded yet.</text></svg>')
        return "\n".join(parts)
    by_id = {str(sp.get("span_id") or ""): sp for sp in rows}

    def _depth(sp: Dict[str, Any]) -> int:
        d_i, cur, seen = 0, sp.get("parent_span_id"), set()
        while cur and cur in by_id and cur not in seen and d_i < 6:
            seen.add(cur)
            d_i += 1
            cur = by_id[cur].get("parent_span_id")
        return d_i

    t_min = min(_safe_float(sp.get("start_ts"), 0.0) for sp in rows)
    t_max = max(_safe_float(sp.get("end_ts"), t_min) for sp in rows)
    span_t = max(1e-6, t_max - t_min)
    bar_x0, bar_w = 240, 320
    for idx, sp in enumerate(rows):
        y = top_pad + idx * row_h
        indent = _depth(sp) * 10
        x = bar_x0 + int(((_safe_float(sp.get("start_ts"), t_min) - t_min) / span_t) * bar_w)
        bw = max(4, int(((_safe_float(sp.get("end_ts"), t_min) - _safe_float(sp.get("start_ts"), t_min)) / span_t) * bar_w))
        color = "#f85149" if sp.get("status") == "error" else ("#a371f7" if sp.get("operation") == "tool" else "#58a6ff")
        lbl = str(sp.get("name") or sp.get("operation") or "span")[:24]
        dur = _safe_float(sp.get("duration_ms"), 0.0)
        toks = _safe_int(sp.get("input_tokens"), 0) + _safe_int(sp.get("output_tokens"), 0)
        parts.append(f'<text x="{12 + indent}" y="{y + 15}" fill="#c9d1d9">{_esc(lbl)}</text>')
        parts.append(f'<rect x="{bar_x0}" y="{y + 4}" width="{bar_w}" height="12" rx="2" fill="#161b22"/>')
        parts.append(f'<rect x="{x}" y="{y + 4}" width="{min(bw, bar_x0 + bar_w - x)}" height="12" rx="2" fill="{color}"/>')
        parts.append(f'<text x="{bar_x0 + bar_w + 8}" y="{y + 15}" fill="#8b949e">{dur:.0f}ms {toks}t</text>')
    parts.append("</svg>")
    return "\n".join(parts)


__all__ = [
    "SCHEMA_GENAI_SPAN",
    "OTEL_GENAI_SCHEMA_VERSION",
    "OTEL_GENAI_SCHEMA_URL",
    "MAX_TRACE_FILE_BYTES",
    "MAX_TRACE_FILES",
    "estimate_span_cost_usd",
    "normalize_genai_attributes",
    "record_span",
    "GenAiTracer",
    "ingest_otlp_traces_json",
    "load_trace",
    "list_traces",
    "purge_expired_traces",
    "render_waterfall_svg",
]
