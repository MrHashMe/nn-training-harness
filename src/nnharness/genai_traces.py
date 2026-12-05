"""Pure-stdlib OpenTelemetry GenAI v0.1.0 Hierarchical Trace Logger, OTLP Ingestor & SVG Waterfall (`nnharness.genai_traces`).

Zero runtime dependencies (Python 3.8+ stdlib only).
  - Adheres to CNCF OpenTelemetry GenAI Semantic Conventions v0.1.0 (2026-11-21):
    `gen_ai.operation.name`, `gen_ai.system`, `gen_ai.request.model`, `gen_ai.response.model`,
    `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.request.top_k` (distinct from
    `retrieval.top_k`), `gen_ai.tool.name`, `gen_ai.agent.name`.
  - Hierarchical parent-child trace storage (`experiments/genai_traces/<trace_id>.jsonl`), scrubbed via `_scrub`.
  - Offline model pricing USD cost attribution per span & per trace.
  - Accepts OTLP/HTTP JSON `ExportTraceServiceRequest` (`POST /v1/traces`) with strict size bounds & partial-success reporting.
  - Renders zero-dep inline SVG trace waterfalls for `nn ui` and Jupyter `_repr_html_()`.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence

from ._common import is_finite_real, iso_now
from ._scrub import scrub_obj, scrub_text

SCHEMA_GENAI_SPAN = "nnharness.genai_span/v1"
OTEL_GENAI_SCHEMA_VERSION = "0.1.0"
OTEL_GENAI_SCHEMA_URL = "https://opentelemetry.io/schemas/1.29.0"
MAX_OTLP_BATCH_BYTES = 4 * 1024 * 1024
MAX_SPANS_PER_BATCH = 2000

DEFAULT_MODEL_PRICING_USD_PER_1M: Dict[str, Dict[str, float]] = {
    "gpt-5": {"input": 2.5, "output": 10.0},
    "gpt-4o": {"input": 2.5, "output": 10.0},
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
    "claude-sonnet": {"input": 3.0, "output": 15.0},
    "claude-opus": {"input": 15.0, "output": 75.0},
    "gemini-2.5-pro": {"input": 1.25, "output": 10.0},
    "gemini-2.5-flash": {"input": 0.15, "output": 0.60},
}


def _traces_dir(root: Path) -> Path:
    d = Path(root).resolve() / "experiments" / "genai_traces"
    d.mkdir(parents=True, exist_ok=True)
    return d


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
                    "input": float(v.get("input", v.get("input_per_1m", 0.0))),
                    "output": float(v.get("output", v.get("output_per_1m", 0.0))),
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
    usd = (max(0, int(input_tokens)) * float(rates["input"]) + max(0, int(output_tokens)) * float(rates["output"])) / 1_000_000.0
    return round(usd, 6)


def normalize_genai_attributes(attrs: Dict[str, Any]) -> Dict[str, Any]:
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
    return scrub_obj(out, cfg={}, redact_paths=False)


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
    now = time.time()
    t0 = float(start_ts) if (start_ts is not None and is_finite_real(start_ts)) else now
    t1 = float(end_ts) if (end_ts is not None and is_finite_real(end_ts)) else max(t0, now)
    tid = str(trace_id or _gen_id(32))
    sid = str(span_id or _gen_id(16))
    in_tok = max(0, int(input_tokens or 0))
    out_tok = max(0, int(output_tokens or 0))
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
    attrs = normalize_genai_attributes(attrs)
    eff_model = str(attrs.get("gen_ai.response.model") or attrs.get("gen_ai.request.model") or model or "") or None
    cost_usd = estimate_span_cost_usd(eff_model, in_tok, out_tok, pricing_override=pricing_override)
    rec: Dict[str, Any] = {
        "schema": SCHEMA_GENAI_SPAN,
        "schema_url": OTEL_GENAI_SCHEMA_URL,
        "trace_id": tid,
        "span_id": sid,
        "parent_span_id": str(parent_span_id) if parent_span_id else None,
        "name": scrub_text(str(name or operation), cfg={}, redact_paths=False)[:200],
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
        "error": scrub_text(str(error), cfg={}, redact_paths=False)[:500] if error else None,
        "attributes": attrs,
        "inputs": scrub_obj(inputs, cfg={}, redact_paths=False) if inputs is not None else None,
        "outputs": scrub_obj(outputs, cfg={}, redact_paths=False) if outputs is not None else None,
        "recorded_at": iso_now(),
    }
    safe_tid = "".join(c for c in tid if c.isalnum() or c in ("-", "_"))[:64] or "trace"
    out_p = _traces_dir(root) / f"{safe_tid}.jsonl"
    with open(out_p, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(rec, sort_keys=True) + "\n")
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
                input_tokens=int(state.get("input_tokens") or 0),
                output_tokens=int(state.get("output_tokens") or 0),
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
        try:
            return int(val_obj["intValue"])
        except (TypeError, ValueError):
            return 0
    if "doubleValue" in val_obj:
        try:
            return float(val_obj["doubleValue"])
        except (TypeError, ValueError):
            return 0.0
    if "arrayValue" in val_obj and isinstance(val_obj["arrayValue"], dict):
        return [_otlp_attr_value(x) for x in (val_obj["arrayValue"].get("values") or [])]
    return val_obj


def ingest_otlp_traces_json(root: Path, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Ingest a standard OTLP/HTTP JSON `ExportTraceServiceRequest` (`resourceSpans`) locally.

    Returns an OTLP-compliant response dict (including `partialSuccess` when malformed spans are rejected).
    """
    if not isinstance(payload, dict) or "resourceSpans" not in payload:
        return {"ok": False, "error": "expected OTLP ExportTraceServiceRequest with 'resourceSpans'", "accepted": 0, "rejected": 0}
    accepted = 0
    rejected = 0
    errors: List[str] = []
    seen_traces: List[str] = []
    for rspan in (payload.get("resourceSpans") or []):
        if not isinstance(rspan, dict):
            rejected += 1
            continue
        res_attrs: Dict[str, Any] = {}
        for kv in ((rspan.get("resource") or {}).get("attributes") or []):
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
                try:
                    t0 = int(sp.get("startTimeUnixNano") or 0) / 1e9 if sp.get("startTimeUnixNano") else time.time()
                    t1 = int(sp.get("endTimeUnixNano") or 0) / 1e9 if sp.get("endTimeUnixNano") else t0
                except (TypeError, ValueError):
                    t0 = t1 = time.time()
                st_raw = sp.get("status")
                st_obj: Dict[str, Any] = st_raw if isinstance(st_raw, dict) else {}
                st_code = st_obj.get("code")
                is_err = st_code in (2, "STATUS_CODE_ERROR", "ERROR")
                in_tok = int(attrs.get("gen_ai.usage.input_tokens") or attrs.get("gen_ai.usage.prompt_tokens") or 0)
                out_tok = int(attrs.get("gen_ai.usage.output_tokens") or attrs.get("gen_ai.usage.completion_tokens") or 0)
                record_span(
                    root,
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
                accepted += 1
                if tid not in seen_traces:
                    seen_traces.append(tid)
    resp: Dict[str, Any] = {"ok": accepted > 0 or rejected == 0, "accepted": accepted, "rejected": rejected, "trace_ids": seen_traces}
    if rejected > 0:
        resp["partialSuccess"] = {"rejectedSpans": rejected, "errorMessage": "; ".join(errors[:5]) or "malformed spans rejected"}
    return resp


def load_trace(root: Path, trace_id: str) -> Dict[str, Any]:
    """Load all spans for `trace_id`, compute rollup cost/tokens/duration, and render SVG waterfall."""
    safe_tid = "".join(c for c in str(trace_id) if c.isalnum() or c in ("-", "_"))[:64]
    p = _traces_dir(root) / f"{safe_tid}.jsonl"
    spans: List[Dict[str, Any]] = []
    if p.is_file():
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    spans.append(obj)
            except ValueError:
                continue
    spans.sort(key=lambda sp: (float(sp.get("start_ts") or 0.0), str(sp.get("span_id") or "")))
    tot_in = sum(int(sp.get("input_tokens") or 0) for sp in spans)
    tot_out = sum(int(sp.get("output_tokens") or 0) for sp in spans)
    costs = [float(sp["cost_usd"]) for sp in spans if isinstance(sp.get("cost_usd"), (int, float))]
    errs = [sp for sp in spans if sp.get("status") == "error"]
    dur_ms = 0.0
    if spans:
        t_min = min(float(sp.get("start_ts") or 0.0) for sp in spans)
        t_max = max(float(sp.get("end_ts") or 0.0) for sp in spans)
        dur_ms = round(max(0.0, (t_max - t_min) * 1000.0), 3)
    return {
        "trace_id": trace_id,
        "span_count": len(spans),
        "error_count": len(errs),
        "input_tokens": tot_in,
        "output_tokens": tot_out,
        "total_tokens": tot_in + tot_out,
        "cost_usd": round(sum(costs), 6) if costs else None,
        "duration_ms": dur_ms,
        "spans": spans,
        "waterfall_svg": render_waterfall_svg(spans, title=f"Trace {trace_id[:12]}"),
    }


def list_traces(root: Path, *, limit: int = 50, run_id: Optional[str] = None) -> List[Dict[str, Any]]:
    d = _traces_dir(root)
    files = sorted(d.glob("*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True)
    out: List[Dict[str, Any]] = []
    for f in files:
        if len(out) >= max(1, int(limit)):
            break
        tr = load_trace(root, f.stem)
        if run_id and not any(sp.get("run_id") == run_id for sp in tr["spans"]):
            continue
        out.append({k: v for k, v in tr.items() if k not in ("spans", "waterfall_svg")})
    return out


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
    t_min = min(float(sp.get("start_ts") or 0.0) for sp in rows)
    t_max = max(float(sp.get("end_ts") or t_min) for sp in rows)
    span_t = max(1e-6, t_max - t_min)
    bar_x0, bar_w = 240, 320
    for idx, sp in enumerate(rows):
        y = top_pad + idx * row_h
        indent = _depth(sp) * 10
        x = bar_x0 + int(((float(sp.get("start_ts") or t_min) - t_min) / span_t) * bar_w)
        bw = max(4, int(((float(sp.get("end_ts") or t_min) - float(sp.get("start_ts") or t_min)) / span_t) * bar_w))
        color = "#f85149" if sp.get("status") == "error" else ("#a371f7" if sp.get("operation") == "tool" else "#58a6ff")
        lbl = str(sp.get("name") or sp.get("operation") or "span")[:24]
        dur = float(sp.get("duration_ms") or 0.0)
        toks = int(sp.get("input_tokens") or 0) + int(sp.get("output_tokens") or 0)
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
    "estimate_span_cost_usd",
    "normalize_genai_attributes",
    "record_span",
    "GenAiTracer",
    "ingest_otlp_traces_json",
    "load_trace",
    "list_traces",
    "render_waterfall_svg",
]
