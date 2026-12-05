"""Unified zero-dependency programmatic Python SDK & Jupyter rich display (`nnharness.client`).

Provides a clean, typed, pure-stdlib `Client(root=".")` facade unifying runs, SQL-like
queries, multi-seed aggregations, tidy table exports, statistical comparisons, `LoggedModel`
lineage, WAL-SQLite HPO sweeps, immutable prompt versions, OpenTelemetry GenAI trace
waterfalls, and Princeton reliability profiles — with rich inline HTML/SVG `_repr_html_()`
output in Jupyter notebooks.

Python 3.8+, 100% standard library (optional lazy `pandas` / `polars` only inside `.to_dataframe()`).
"""
from __future__ import annotations

import html
from html.parser import HTMLParser
import importlib
import math
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Match, Optional, Sequence, Tuple, Union

from ._common import is_finite_real, is_reparse_or_symlink, load_config_fast, safe_json_loads, safe_resolve_under
from ._scrub import scrub_obj

_MAX_TABLE_FILE_BYTES = 8 * 1024 * 1024


def _esc(val: Any) -> str:
    return html.escape(str(val), quote=True)


_PROMPT_VAR_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")

_SAFE_SVG_TAGS = frozenset({
    "svg", "g", "rect", "circle", "ellipse", "line", "polyline", "polygon",
    "path", "text", "tspan", "title", "desc", "defs", "lineargradient",
    "radialgradient", "stop", "clippath",
})
_SVG_TAG_CASE = {
    "lineargradient": "linearGradient",
    "radialgradient": "radialGradient",
    "clippath": "clipPath",
}
_SVG_DROP_CONTENT_TAGS = frozenset({
    "script", "style", "foreignobject", "iframe", "object", "embed", "noscript",
})
_SAFE_SVG_ATTRS = frozenset({
    "xmlns", "viewbox", "width", "height", "x", "y", "x1", "y1", "x2", "y2",
    "cx", "cy", "r", "rx", "ry", "d", "points", "fill", "fill-opacity",
    "stroke", "stroke-width", "stroke-opacity", "stroke-dasharray",
    "stroke-linecap", "stroke-linejoin", "opacity", "transform",
    "font-family", "font-size", "font-weight", "text-anchor",
    "dominant-baseline", "dx", "dy", "class", "id", "role", "aria-label",
    "offset", "stop-color", "stop-opacity", "preserveaspectratio", "style",
})
_SVG_ATTR_CASE = {
    "viewbox": "viewBox",
    "preserveaspectratio": "preserveAspectRatio",
}
_SAFE_SVG_STYLE_PROPS = frozenset({
    "font-family", "font-size", "font-weight", "background", "background-color",
    "color", "border-radius", "border", "max-width", "display", "margin",
    "padding", "opacity", "fill", "stroke", "stroke-width",
})
_DANGEROUS_URI_RE = re.compile(r"(javascript:|vbscript:|data:|expression\s*\(|url\s*\(|@import)", re.IGNORECASE)
_SVG_FORBIDDEN_HEADER_RE = re.compile(r"<!\s*(doctype|entity)\b", re.IGNORECASE)
_CTRL_WS_RE = re.compile(r"[\x00-\x20\x7f]+")


def _sanitize_svg_style(style_val: str) -> str:
    safe_decls: List[str] = []
    for decl in str(style_val).split(";"):
        if ":" not in decl:
            continue
        prop_raw, val_raw = decl.split(":", 1)
        prop = prop_raw.strip().lower()
        val = val_raw.strip()
        if prop not in _SAFE_SVG_STYLE_PROPS or not val:
            continue
        compact = _CTRL_WS_RE.sub("", val)
        if _DANGEROUS_URI_RE.search(compact) or any(ch in val for ch in ("<", ">", "{", "}", "\\", "/*")):
            continue
        safe_decls.append(f"{prop}:{val}")
    return ";".join(safe_decls)


class _SafeSvgSanitizer(HTMLParser):
    """Strict whitelist SVG sanitizer immune to script/event/URI injection and XXE."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self._stack: List[str] = []
        self._skip_depth: int = 0
        self.saw_svg: bool = False

    def _clean_attrs(self, attrs: List[Tuple[str, Optional[str]]]) -> str:
        out: List[str] = []
        for raw_k, raw_v in attrs:
            k = str(raw_k or "").strip().lower()
            if not k or k.startswith("on") or "href" in k or k not in _SAFE_SVG_ATTRS:
                continue
            val = "" if raw_v is None else str(raw_v)
            if k == "xmlns":
                if val.strip() != "http://www.w3.org/2000/svg":
                    continue
                out.append('xmlns="http://www.w3.org/2000/svg"')
                continue
            if k == "style":
                cleaned_style = _sanitize_svg_style(val)
                if cleaned_style:
                    out.append(f'style="{_esc(cleaned_style)}"')
                continue
            compact = _CTRL_WS_RE.sub("", val)
            if _DANGEROUS_URI_RE.search(compact):
                continue
            canon_k = _SVG_ATTR_CASE.get(k, k)
            out.append(f'{canon_k}="{_esc(val)}"')
        return (" " + " ".join(out)) if out else ""

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = str(tag or "").strip().lower()
        if self._skip_depth > 0:
            if t in _SVG_DROP_CONTENT_TAGS:
                self._skip_depth += 1
            return
        if t in _SVG_DROP_CONTENT_TAGS:
            self._skip_depth = 1
            return
        if t not in _SAFE_SVG_TAGS:
            return
        if t == "svg":
            self.saw_svg = True
        canon_t = _SVG_TAG_CASE.get(t, t)
        self.parts.append(f"<{canon_t}{self._clean_attrs(attrs)}>")
        self._stack.append(canon_t)

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = str(tag or "").strip().lower()
        if self._skip_depth > 0 or t in _SVG_DROP_CONTENT_TAGS or t not in _SAFE_SVG_TAGS:
            return
        if t == "svg":
            self.saw_svg = True
        canon_t = _SVG_TAG_CASE.get(t, t)
        self.parts.append(f"<{canon_t}{self._clean_attrs(attrs)}/>")

    def handle_endtag(self, tag: str) -> None:
        t = str(tag or "").strip().lower()
        if self._skip_depth > 0:
            if t in _SVG_DROP_CONTENT_TAGS:
                self._skip_depth -= 1
            return
        if t not in _SAFE_SVG_TAGS:
            return
        canon_t = _SVG_TAG_CASE.get(t, t)
        if canon_t in self._stack:
            while self._stack:
                top = self._stack.pop()
                self.parts.append(f"</{top}>")
                if top == canon_t:
                    break

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not self._stack:
            return
        self.parts.append(html.escape(data, quote=False))

    def finish(self) -> str:
        while self._stack:
            self.parts.append(f"</{self._stack.pop()}>")
        return "".join(self.parts)


def _sanitize_svg_fragment(raw_svg: Any) -> str:
    """Sanitize an untrusted SVG string using a strict tag/attribute whitelist or escape as `<pre>`."""
    s = str(raw_svg or "").strip()
    if not s:
        return ""
    if _SVG_FORBIDDEN_HEADER_RE.search(s):
        return f"<pre>{_esc(s[:2000])}</pre>"
    parser = _SafeSvgSanitizer()
    try:
        parser.feed(s)
        parser.close()
        cleaned = parser.finish().strip()
    except Exception:  # noqa: BLE001
        return f"<pre>{_esc(s[:2000])}</pre>"
    if not parser.saw_svg or not cleaned:
        return f"<pre>{_esc(s[:2000])}</pre>"
    return cleaned


def _fmt_num(val: Any, digits: int = 5) -> str:
    if not is_finite_real(val):
        return "-"
    return f"{float(val):.{digits}f}"


def _render_sparkline_svg(
    points: Sequence[Sequence[float]],
    *,
    metric_name: str = "metric",
    width: int = 320,
    height: int = 64,
) -> str:
    """Render a zero-dependency pure-SVG sparkline for a metric curve."""
    pts: List[Tuple[float, float]] = []
    for item in points:
        if isinstance(item, (list, tuple)) and len(item) >= 2 and is_finite_real(item[0]) and is_finite_real(item[1]):
            pts.append((float(item[0]), float(item[1])))
    w = max(120, int(width))
    h = max(36, int(height))
    pad_x, pad_top, pad_bot = 8.0, 16.0, 10.0
    plot_w = max(10.0, w - 2.0 * pad_x)
    plot_h = max(10.0, h - pad_top - pad_bot)

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" '
        f'style="background:#0d1117;border-radius:6px;font-family:ui-monospace,monospace;font-size:10px">',
    ]
    if not pts:
        parts.append(
            f'<text x="10" y="{int(h / 2) + 3}" fill="#8b949e">No metric curve points for {_esc(metric_name)}</text>'
        )
        parts.append("</svg>")
        return "".join(parts)

    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    x_min, x_max = min(xs), max(xs)
    y_min, y_max = min(ys), max(ys)
    dx = (x_max - x_min) if x_max > x_min else 1.0
    dy = (y_max - y_min) if y_max > y_min else 0.0

    coords: List[Tuple[float, float]] = []
    for idx, (xv, yv) in enumerate(pts):
        if x_max > x_min:
            px = pad_x + ((xv - x_min) / dx) * plot_w
        else:
            px = pad_x + (idx / float(max(1, len(pts) - 1))) * plot_w if len(pts) > 1 else (pad_x + plot_w * 0.5)
        if dy > 0.0:
            py = pad_top + (1.0 - (yv - y_min) / dy) * plot_h
        else:
            py = pad_top + plot_h * 0.5
        if math.isfinite(px) and math.isfinite(py):
            coords.append((px, py))

    parts.append(
        f'<text x="8" y="11" fill="#8b949e">{_esc(metric_name)} '
        f'min={_fmt_num(y_min, 4)} max={_fmt_num(y_max, 4)} last={_fmt_num(ys[-1], 4)}</text>'
    )
    if len(coords) >= 2:
        poly = " ".join(f"{px:.1f},{py:.1f}" for px, py in coords)
        parts.append(f'<polyline fill="none" stroke="#58a6ff" stroke-width="1.75" points="{poly}"/>')
    if coords:
        lx, ly = coords[-1]
        parts.append(f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="2.8" fill="#3fb950"/>')
    parts.append("</svg>")
    return "".join(parts)


def _to_dataframe_lazy(records: List[Dict[str, Any]], *, backend: str = "auto") -> Any:
    """Lazily construct a pandas or polars DataFrame if installed (zero mandatory deps)."""
    choice = str(backend or "auto").strip().lower()
    if choice not in ("auto", "pandas", "polars"):
        raise ValueError(f"unsupported DataFrame backend {backend!r} (expected 'auto', 'pandas', or 'polars')")
    order = ("pandas", "polars") if choice == "auto" else (choice,)
    for lib_name in order:
        try:
            mod = importlib.import_module(lib_name)
        except ImportError:
            continue
        return mod.DataFrame(records)
    raise ImportError(
        "Optional DataFrame library not installed (checked: "
        + ", ".join(order)
        + "). Install pandas or polars, or call .to_records()."
    )


class RunCollection:
    """Typed collection of experiment runs returned by `Client.runs()` and `Client.query()`."""

    def __init__(
        self,
        root: Path,
        rows: Sequence[Dict[str, Any]],
        *,
        cfg: Optional[Dict[str, Any]] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._root = Path(root).resolve()
        self._rows: List[Dict[str, Any]] = [dict(r) for r in rows if isinstance(r, dict)]
        self._cfg = dict(cfg or {})
        self._meta = dict(meta or {})

    @property
    def meta(self) -> Dict[str, Any]:
        return dict(self._meta)

    def __len__(self) -> int:
        return len(self._rows)

    def __bool__(self) -> bool:
        return bool(self._rows)

    def __iter__(self) -> Iterator[Dict[str, Any]]:
        return iter(self._rows)

    def __getitem__(self, index: Union[int, slice]) -> Any:
        return self._rows[index]

    def __repr__(self) -> str:
        expr = self._meta.get("expr") or ""
        suffix = f" where={expr!r}" if expr else ""
        return f"RunCollection(count={len(self._rows)}{suffix})"

    def handles(self) -> List["RunHandle"]:
        """Return `RunHandle` objects for all runs in this collection."""
        out: List[RunHandle] = []
        for row in self._rows:
            rid = row.get("run_id")
            if isinstance(rid, str) and rid:
                try:
                    out.append(RunHandle(self._root, rid, cfg=self._cfg))
                except (FileNotFoundError, ValueError):
                    continue
        return out

    def to_records(self, *, flat: bool = False) -> List[Dict[str, Any]]:
        """Return run summaries as plain dicts (or flat tidy scalar dicts when `flat=True`)."""
        if not flat:
            return [dict(r) for r in self._rows]
        from .query import flatten_run_record

        return [flatten_run_record(r) for r in self._rows]

    def to_dataframe(self, *, backend: str = "auto", flat: bool = True) -> Any:
        """Convert runs to a `pandas.DataFrame` or `polars.DataFrame` via lazy optional import."""
        return _to_dataframe_lazy(self.to_records(flat=flat), backend=backend)

    def aggregate(self, group_by: Union[str, Sequence[str]], metric: str = "metric_value") -> Dict[str, Any]:
        """Run `GROUP BY` multi-seed aggregation over the runs in this collection."""
        from .query import aggregate_runs

        return aggregate_runs(self._root, group_by, metric, cfg=self._cfg, runs=self._rows)

    def _repr_html_(self) -> str:
        max_show = 50
        shown = self._rows[:max_show]
        expr = str(self._meta.get("expr") or "")
        title = f"nn-training-harness Runs ({len(self._rows)})"
        if expr:
            title += f" &mdash; <code>{_esc(expr)}</code>"
        parts = [
            '<div style="font-family:ui-sans-serif,system-ui,sans-serif;font-size:13px">',
            f'<div style="font-weight:600;margin-bottom:6px">{title}</div>',
        ]
        if not shown:
            parts.append('<div style="color:#6e7781">(no matching runs)</div></div>')
            return "".join(parts)
        parts.append(
            '<table style="border-collapse:collapse;width:100%;font-family:ui-monospace,monospace;font-size:12px">'
            "<thead><tr style='text-align:left;border-bottom:1px solid #d0d7de'>"
            "<th style='padding:4px 8px'>Run ID</th>"
            "<th style='padding:4px 8px'>Name</th>"
            "<th style='padding:4px 8px'>State</th>"
            "<th style='padding:4px 8px'>Metric</th>"
            "<th style='padding:4px 8px'>Source</th>"
            "<th style='padding:4px 8px'>Seed</th>"
            "<th style='padding:4px 8px'>Dur (s)</th>"
            "<th style='padding:4px 8px'>Scored</th>"
            "</tr></thead><tbody>"
        )
        for r in shown:
            m_lbl = _fmt_num(r.get("metric_value"), 5)
            dur_lbl = _fmt_num(r.get("duration_s"), 1)
            seed_lbl = "-" if r.get("seed") is None else str(r.get("seed"))
            scored_lbl = "yes" if r.get("independently_scored") else "no"
            parts.append(
                "<tr style='border-bottom:1px solid #eaeef2'>"
                f"<td style='padding:4px 8px'>{_esc(r.get('run_id', ''))}</td>"
                f"<td style='padding:4px 8px'>{_esc(r.get('name', ''))}</td>"
                f"<td style='padding:4px 8px'>{_esc(r.get('state', ''))}</td>"
                f"<td style='padding:4px 8px'>{_esc(m_lbl)}</td>"
                f"<td style='padding:4px 8px'>{_esc(r.get('metric_source') or '-')}</td>"
                f"<td style='padding:4px 8px'>{_esc(seed_lbl)}</td>"
                f"<td style='padding:4px 8px'>{_esc(dur_lbl)}</td>"
                f"<td style='padding:4px 8px'>{_esc(scored_lbl)}</td>"
                "</tr>"
            )
        parts.append("</tbody></table>")
        if len(self._rows) > max_show:
            parts.append(
                f'<div style="color:#6e7781;margin-top:4px">Showing {max_show} of {len(self._rows)} run(s)</div>'
            )
        parts.append("</div>")
        return "".join(parts)


class ModelCollection(list):
    """List subclass of `LoggedModel` records with `.to_records()`, `.to_dataframe()`, and `_repr_html_()`."""

    def __init__(self, models: Sequence[Dict[str, Any]], *, meta: Optional[Dict[str, Any]] = None) -> None:
        super().__init__([dict(m) for m in models if isinstance(m, dict)])
        self.meta: Dict[str, Any] = dict(meta or {})

    def to_records(self) -> List[Dict[str, Any]]:
        return [dict(m) for m in self]

    def to_dataframe(self, *, backend: str = "auto") -> Any:
        return _to_dataframe_lazy(self.to_records(), backend=backend)

    def _repr_html_(self) -> str:
        parts = [
            '<div style="font-family:ui-sans-serif,system-ui,sans-serif;font-size:13px">',
            f'<div style="font-weight:600;margin-bottom:6px">LoggedModels ({len(self)})</div>',
        ]
        if not self:
            parts.append('<div style="color:#6e7781">(no logged models)</div></div>')
            return "".join(parts)
        parts.append(
            '<table style="border-collapse:collapse;width:100%;font-family:ui-monospace,monospace;font-size:12px">'
            "<thead><tr style='text-align:left;border-bottom:1px solid #d0d7de'>"
            "<th style='padding:4px 8px'>Model ID</th>"
            "<th style='padding:4px 8px'>Run ID</th>"
            "<th style='padding:4px 8px'>Step</th>"
            "<th style='padding:4px 8px'>Metric</th>"
            "<th style='padding:4px 8px'>Verified</th>"
            "<th style='padding:4px 8px'>Prompt</th>"
            "</tr></thead><tbody>"
        )
        for m in self[:50]:
            parts.append(
                "<tr style='border-bottom:1px solid #eaeef2'>"
                f"<td style='padding:4px 8px'>{_esc(m.get('model_id', ''))}</td>"
                f"<td style='padding:4px 8px'>{_esc(m.get('run_id', ''))}</td>"
                f"<td style='padding:4px 8px'>{_esc('-' if m.get('step') is None else m.get('step'))}</td>"
                f"<td style='padding:4px 8px'>{_esc(_fmt_num(m.get('metric_value'), 5))}</td>"
                f"<td style='padding:4px 8px'>{_esc('yes' if m.get('verified') else 'no')}</td>"
                f"<td style='padding:4px 8px'>{_esc(m.get('prompt_ref') or '-')}</td>"
                "</tr>"
            )
        parts.append("</tbody></table></div>")
        return "".join(parts)


class RunHandle:
    """Read-only handle to a single experiment run under `runs/<run_id>/`."""

    def __init__(self, root: Path, run_id: str, *, cfg: Optional[Dict[str, Any]] = None) -> None:
        self._root = Path(root).resolve()
        self._cfg = dict(cfg) if isinstance(cfg, dict) else load_config_fast(self._root)
        rid = str(run_id or "").strip()
        if not rid or "/" in rid or "\\" in rid or ".." in rid or "\x00" in rid or rid.startswith("."):
            raise ValueError(f"invalid run_id: {run_id!r}")
        runs_rel = str(self._cfg.get("runs_dir") or "runs")
        runs_dir = (self._root / runs_rel) if not Path(runs_rel).is_absolute() else Path(runs_rel)
        if is_reparse_or_symlink(runs_dir):
            raise ValueError("runs_dir symlink/reparse point is forbidden")
        cand = runs_dir / rid
        if is_reparse_or_symlink(cand):
            raise ValueError(f"run_id symlink/reparse point is forbidden: {rid!r}")
        resolved = safe_resolve_under(runs_dir, cand, allow_missing=False)
        if resolved is None or not resolved.is_dir():
            raise FileNotFoundError(f"run not found: {rid!r}")
        self.run_id: str = rid
        self.dir: Path = resolved

    def _read_json(self, filename: str) -> Dict[str, Any]:
        p = self.dir / filename
        if not p.is_file() or is_reparse_or_symlink(p):
            return {}
        try:
            obj = safe_json_loads(p.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return {}
        if not isinstance(obj, dict):
            return {}
        cleaned = scrub_obj(obj, cfg=self._cfg, redact_paths=False)
        return cleaned if isinstance(cleaned, dict) else {}

    @property
    def manifest(self) -> Dict[str, Any]:
        return self._read_json("manifest.json")

    @property
    def config(self) -> Dict[str, Any]:
        return self._read_json("config.json")

    @property
    def result(self) -> Dict[str, Any]:
        return self._read_json("result.json")

    @property
    def score(self) -> Dict[str, Any]:
        return self._read_json("score.json")

    @property
    def summary(self) -> Dict[str, Any]:
        from . import mcp_server

        raw = mcp_server._extract_run_summary(self.dir, self._root, self._cfg)
        cleaned = scrub_obj(raw, cfg=self._cfg, redact_paths=False)
        return cleaned if isinstance(cleaned, dict) else {}

    def curve(
        self,
        metric: Optional[str] = None,
        *,
        points: int = 100,
        since_step: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Return downsampled metric curve from `metrics.jsonl`."""
        from . import mcp_server

        keys = [metric] if metric else None
        res = mcp_server.compute_run_curve(
            self._root,
            self._cfg,
            self.run_id,
            keys=keys,
            points=points,
            since_step=since_step,
        )
        ser_raw = res.get("series")
        series: Dict[str, Any] = ser_raw if isinstance(ser_raw, dict) else {}
        if metric and metric not in series:
            alt = metric.replace("_", "/") if "_" in metric else metric.replace("/", "_")
            if alt != metric:
                alt_res = mcp_server.compute_run_curve(
                    self._root,
                    self._cfg,
                    self.run_id,
                    keys=[alt],
                    points=points,
                    since_step=since_step,
                )
                alt_raw = alt_res.get("series")
                alt_series: Dict[str, Any] = alt_raw if isinstance(alt_raw, dict) else {}
                if alt in alt_series:
                    res = alt_res
                    series = alt_series

        chosen_key: Optional[str] = None
        if metric:
            if metric in series:
                chosen_key = metric
            elif series:
                chosen_key = next(iter(series.keys()))
        elif series:
            pref = self.summary.get("metric_name")
            chosen_key = pref if (isinstance(pref, str) and pref in series) else next(iter(series.keys()))

        out = dict(res)
        if chosen_key and chosen_key in series:
            ser = series[chosen_key]
            out["metric"] = chosen_key
            out["points"] = list(ser.get("points") or [])
            out["count"] = int(ser.get("count") or 0)
            out["min"] = ser.get("min")
            out["max"] = ser.get("max")
            out["first"] = ser.get("first")
            out["last"] = ser.get("last")
            out["last20pct_trend"] = ser.get("last20pct_trend")
        else:
            out["metric"] = metric
            out["points"] = []
            out["count"] = 0
        return out

    def tables(self, name: Optional[str] = None) -> Dict[str, List[Dict[str, Any]]]:
        """Load scrubbed structured tables logged under `runs/<run_id>/tables/`."""
        tdir = self.dir / "tables"
        if not tdir.is_dir() or is_reparse_or_symlink(tdir):
            return {}
        out: Dict[str, List[Dict[str, Any]]] = {}
        for fp in sorted(tdir.iterdir(), key=lambda p: p.name):
            if not fp.is_file() or is_reparse_or_symlink(fp):
                continue
            if fp.suffix.lower() not in (".jsonl", ".json"):
                continue
            stem = fp.stem
            if name and stem != name and not stem.startswith(f"{name}_step_"):
                continue
            try:
                if fp.stat().st_size > _MAX_TABLE_FILE_BYTES:
                    continue
                raw_txt = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rows: List[Dict[str, Any]] = []
            if fp.suffix.lower() == ".jsonl":
                for ln in raw_txt.splitlines():
                    s = ln.strip()
                    if not s:
                        continue
                    try:
                        obj = safe_json_loads(s)
                        if isinstance(obj, dict):
                            rows.append(obj)
                    except ValueError:
                        continue
            else:
                try:
                    obj = safe_json_loads(raw_txt)
                    if isinstance(obj, list):
                        rows = [r for r in obj if isinstance(r, dict)]
                    elif isinstance(obj, dict):
                        rows = [obj]
                except ValueError:
                    continue
            out[stem] = scrub_obj(rows, cfg=self._cfg, redact_paths=False)
        return out

    def system_metrics(self, *, max_points: int = 400) -> Dict[str, Any]:
        """Load downsampled hardware/GPU telemetry from `system_metrics.jsonl`."""
        from .sysmetrics import load_system_metrics

        return load_system_metrics(self.dir, max_points=max_points)

    def __repr__(self) -> str:
        return f"RunHandle(run_id={self.run_id!r})"

    def _repr_html_(self) -> str:
        summ = self.summary
        m_name = str(summ.get("metric_name") or "metric")
        try:
            curve = self.curve(m_name if summ.get("metric_name") else None, points=60)
        except Exception:  # noqa: BLE001
            curve = {"metric": m_name, "points": []}
        svg = _render_sparkline_svg(curve.get("points") or [], metric_name=str(curve.get("metric") or m_name))
        scored_badge = "verified" if summ.get("independently_scored") else "trainer"
        return (
            '<div style="font-family:ui-sans-serif,system-ui,sans-serif;border:1px solid #d0d7de;'
            'border-radius:8px;padding:10px 12px;max-width:440px">'
            f'<div style="font-weight:700;font-family:ui-monospace,monospace">{_esc(self.run_id)} '
            f'<span style="font-weight:400;color:#6e7781">({_esc(summ.get("state") or "unknown")})</span></div>'
            '<div style="font-size:12px;margin:4px 0 8px 0;font-family:ui-monospace,monospace">'
            f'{_esc(m_name)}=<b>{_esc(_fmt_num(summ.get("metric_value"), 5))}</b> '
            f'[{_esc(scored_badge)}] &middot; seed={_esc("-" if summ.get("seed") is None else summ.get("seed"))} '
            f'&middot; dur={_esc(_fmt_num(summ.get("duration_s"), 1))}s</div>'
            f"<div>{svg}</div>"
            "</div>"
        )


class SweepHandle:
    """Programmatic handle to a WAL-SQLite HPO sweep study."""

    def __init__(self, root: Path, sweep_id: str) -> None:
        self._root = Path(root).resolve()
        self.sweep_id: str = str(sweep_id)

    def ask(self, *, worker_id: str = "local", lease_s: float = 3600.0) -> Dict[str, Any]:
        from .sweep import ask_trial

        return ask_trial(self._root, self.sweep_id, worker_id=worker_id, lease_s=lease_s)

    def tell(
        self,
        trial_number: int,
        value: Optional[float] = None,
        *,
        values: Optional[Sequence[float]] = None,
        state: str = "complete",
        constraints: Optional[Sequence[float]] = None,
        metrics: Optional[Dict[str, Any]] = None,
        run_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        from .sweep import tell_trial

        return tell_trial(
            self._root,
            self.sweep_id,
            trial_number,
            value=value,
            values=values,
            state=state,
            constraints=constraints,
            metrics=metrics,
            run_id=run_id,
        )

    def importance(self, *, baseline_quantile: float = 0.25) -> Dict[str, Any]:
        from .sweep import compute_param_importance

        return compute_param_importance(self._root, self.sweep_id, baseline_quantile=baseline_quantile)

    def status(self) -> Dict[str, Any]:
        from .sweep import get_sweep_status

        return get_sweep_status(self._root, self.sweep_id)

    def __repr__(self) -> str:
        return f"SweepHandle(sweep_id={self.sweep_id!r})"

    def _repr_html_(self) -> str:
        st = self.status()
        best = st.get("best_trial") or {}
        best_val = _fmt_num(best.get("value"), 5) if isinstance(best, dict) else "-"
        imp_svg = ""
        if int(st.get("feasible_complete") or 0) >= 4:
            try:
                imp_svg = str(self.importance().get("svg") or "")
            except Exception:  # noqa: BLE001
                imp_svg = ""
        return (
            '<div style="font-family:ui-sans-serif,system-ui,sans-serif;border:1px solid #d0d7de;'
            'border-radius:8px;padding:10px 12px">'
            f'<div style="font-weight:700;font-family:ui-monospace,monospace">Sweep {_esc(self.sweep_id)} '
            f'<span style="font-weight:400;color:#6e7781">({_esc(st.get("name") or "")})</span></div>'
            '<div style="font-size:12px;margin:4px 0 8px 0;font-family:ui-monospace,monospace">'
            f'trials={int(st.get("total_trials") or 0)} &middot; '
            f'feasible={int(st.get("feasible_complete") or 0)} &middot; '
            f'best {_esc(st.get("metric") or "metric")}={_esc(best_val)}</div>'
            f"<div>{_sanitize_svg_fragment(imp_svg)}</div>"
            "</div>"
        )


class PromptHandle:
    """Resolved immutable prompt version handle with diffing, rendering, and rich HTML display."""

    def __init__(self, root: Path, data: Dict[str, Any]) -> None:
        self._root = Path(root).resolve()
        self._data: Dict[str, Any] = dict(data)

    @property
    def name(self) -> str:
        return str(self._data.get("name") or "")

    @property
    def version(self) -> int:
        return int(self._data.get("version") or 0)

    @property
    def sha256(self) -> str:
        return str(self._data.get("sha256") or "")

    @property
    def template(self) -> str:
        return str(self._data.get("template") or "")

    @property
    def resolved_ref(self) -> str:
        return str(self._data.get("resolved_ref") or f"{self.name}@v{self.version}")

    @property
    def aliases(self) -> List[str]:
        return list(self._data.get("aliases") or [])

    @property
    def variables(self) -> List[str]:
        return list(self._data.get("variables") or [])

    def to_dict(self) -> Dict[str, Any]:
        return dict(self._data)

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def keys(self) -> Any:
        return self._data.keys()

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __contains__(self, key: object) -> bool:
        return key in self._data

    def render(self, **variables: Any) -> str:
        """Render template placeholders in a single regex pass (prevents sequential substitution injection)."""
        if not variables:
            return self.template

        def _replace(match: Match[str]) -> str:
            key = match.group(1)
            if key in variables:
                return str(variables[key])
            return match.group(0)

        return _PROMPT_VAR_RE.sub(_replace, self.template)

    def diff(self, other_ref: str) -> Dict[str, Any]:
        from .prompts import diff_prompts

        return diff_prompts(self._root, self.resolved_ref, other_ref)

    def __repr__(self) -> str:
        return f"PromptHandle(ref={self.resolved_ref!r}, sha256={self.sha256[:12]!r})"

    def _repr_html_(self) -> str:
        al_str = ", ".join(f"@{a}" for a in self.aliases) or "none"
        return (
            '<div style="font-family:ui-sans-serif,system-ui,sans-serif;border:1px solid #d0d7de;'
            'border-radius:8px;padding:10px 12px;max-width:680px">'
            f'<div style="font-weight:700;font-family:ui-monospace,monospace">{_esc(self.resolved_ref)} '
            f'<span style="font-weight:400;color:#6e7781">sha256:{_esc(self.sha256[:12])} &middot; aliases:{_esc(al_str)}</span></div>'
            f'<pre style="margin:8px 0 0 0;padding:8px;background:#0d1117;color:#c9d1d9;border-radius:6px;'
            f'overflow:auto;font-size:12px">{_esc(self.template[:2000])}</pre>'
            "</div>"
        )


class TraceHandle:
    """Handle to a GenAI hierarchical trace with inline SVG waterfall `_repr_html_()`."""

    def __init__(self, data: Dict[str, Any]) -> None:
        self._data: Dict[str, Any] = dict(data)

    @property
    def trace_id(self) -> str:
        return str(self._data.get("trace_id") or "")

    @property
    def spans(self) -> List[Dict[str, Any]]:
        return list(self._data.get("spans") or [])

    @property
    def span_count(self) -> int:
        return int(self._data.get("span_count") or len(self.spans))

    @property
    def error_count(self) -> int:
        return int(self._data.get("error_count") or 0)

    @property
    def input_tokens(self) -> int:
        return int(self._data.get("input_tokens") or 0)

    @property
    def output_tokens(self) -> int:
        return int(self._data.get("output_tokens") or 0)

    @property
    def total_tokens(self) -> int:
        return int(self._data.get("total_tokens") or (self.input_tokens + self.output_tokens))

    @property
    def cost_usd(self) -> Optional[float]:
        c = self._data.get("cost_usd")
        return float(c) if (c is not None and is_finite_real(c)) else None

    @property
    def duration_ms(self) -> float:
        d = self._data.get("duration_ms")
        return float(d) if (d is not None and is_finite_real(d)) else 0.0

    @property
    def waterfall_svg(self) -> str:
        return str(self._data.get("waterfall_svg") or "")

    def to_dict(self) -> Dict[str, Any]:
        return dict(self._data)

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def keys(self) -> Any:
        return self._data.keys()

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __contains__(self, key: object) -> bool:
        return key in self._data

    def __repr__(self) -> str:
        return f"TraceHandle(trace_id={self.trace_id!r}, spans={self.span_count}, duration_ms={self.duration_ms:.1f})"

    def _repr_html_(self) -> str:
        cost_s = f"${self.cost_usd:.5f}" if self.cost_usd is not None else "-"
        return (
            '<div style="font-family:ui-sans-serif,system-ui,sans-serif;border:1px solid #d0d7de;'
            'border-radius:8px;padding:10px 12px">'
            f'<div style="font-weight:700;font-family:ui-monospace,monospace">Trace {_esc(self.trace_id)}</div>'
            '<div style="font-size:12px;margin:4px 0 8px 0;font-family:ui-monospace,monospace">'
            f"spans={self.span_count} &middot; errors={self.error_count} &middot; "
            f"tokens={self.total_tokens} &middot; duration={self.duration_ms:.1f}ms &middot; "
            f"cost={_esc(cost_s)}</div>"
            f"<div>{_sanitize_svg_fragment(self.waterfall_svg)}</div>"
            "</div>"
        )


def _normalize_run_ids(ref: Union[str, RunHandle, Sequence[Union[str, RunHandle]]]) -> Union[str, List[str]]:
    if isinstance(ref, RunHandle):
        return ref.run_id
    if isinstance(ref, str):
        return ref
    out: List[str] = []
    for item in ref:
        out.append(item.run_id if isinstance(item, RunHandle) else str(item))
    return out


class Client:
    """Unified zero-dependency programmatic SDK facade for an `nn-training-harness` project."""

    def __init__(self, root: Union[str, Path] = ".", *, cfg: Optional[Dict[str, Any]] = None) -> None:
        self.root: Path = Path(root).resolve()
        self._cfg_override: Optional[Dict[str, Any]] = dict(cfg) if isinstance(cfg, dict) else None

    @property
    def cfg(self) -> Dict[str, Any]:
        if self._cfg_override is not None:
            return dict(self._cfg_override)
        return load_config_fast(self.root)

    def runs(
        self,
        where: Optional[str] = None,
        sort: Optional[Any] = None,
        limit: int = 100,
        *,
        offset: int = 0,
        sync_sqlite: bool = False,
        staleness_mode: str = "auto",
    ) -> RunCollection:
        """List/filter runs into a `RunCollection` with `.to_records()`, `.to_dataframe()`, and `_repr_html_()`."""
        from .query import query_runs

        eff_cfg = self.cfg
        res = query_runs(
            self.root,
            where=where,
            cfg=eff_cfg,
            sort=sort,
            limit=limit,
            offset=offset,
            sync_sqlite=sync_sqlite,
            staleness_mode=staleness_mode,
        )
        return RunCollection(
            self.root,
            res.get("runs") or [],
            cfg=eff_cfg,
            meta={k: v for k, v in res.items() if k != "runs"},
        )

    def iter_runs(
        self,
        where: Optional[str] = None,
        batch_size: int = 250,
        *,
        sort: Optional[Any] = None,
        sync_sqlite: bool = False,
        staleness_mode: str = "auto",
    ) -> Iterator[Dict[str, Any]]:
        """Stream matching run records in bounded pages (memory-safe for 50k+ run projects)."""
        from .query import query_runs

        eff_batch = max(1, int(batch_size))
        eff_cfg = self.cfg
        offset = 0
        do_sync = bool(sync_sqlite)
        while True:
            res = query_runs(
                self.root,
                where=where,
                cfg=eff_cfg,
                sort=sort,
                limit=eff_batch,
                offset=offset,
                sync_sqlite=do_sync,
                staleness_mode=staleness_mode,
            )
            do_sync = False
            batch = res.get("runs") or []
            if not batch:
                break
            for row in batch:
                yield row
            offset += len(batch)
            total_matched = res.get("total_matched")
            if isinstance(total_matched, int) and offset >= total_matched:
                break
            if len(batch) < eff_batch:
                break

    def start_run(
        self,
        name: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        *,
        project: Optional[str] = None,
        tags: Optional[Sequence[str]] = None,
        group: Optional[str] = None,
        notes: Optional[str] = None,
        metric: Optional[str] = None,
        mode: str = "offline",
        reinit: bool = False,
        **kwargs: Any,
    ) -> Any:
        """Start a local tracked training run under this client's project root via `wandb_shim.init`."""
        from . import wandb_shim

        target_dir = kwargs.pop("dir", self.root)
        return wandb_shim.init(
            project=project,
            name=name,
            config=config,
            tags=tags,
            dir=target_dir,
            mode=mode,
            reinit=reinit,
            notes=notes,
            group=group,
            metric=metric,
            **kwargs,
        )

    def query(
        self,
        where: str = "",
        *,
        sort: Optional[Any] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        sync_sqlite: bool = False,
        staleness_mode: str = "auto",
    ) -> RunCollection:
        """Query runs with the safe SQL-like DSL and return a `RunCollection`."""
        from .query import query_runs

        eff_cfg = self.cfg
        res = query_runs(
            self.root,
            where=where,
            cfg=eff_cfg,
            sort=sort,
            limit=limit,
            offset=offset,
            sync_sqlite=sync_sqlite,
            staleness_mode=staleness_mode,
        )
        return RunCollection(
            self.root,
            res.get("runs") or [],
            cfg=eff_cfg,
            meta={k: v for k, v in res.items() if k != "runs"},
        )

    def run(self, run_id: str) -> RunHandle:
        """Return a `RunHandle` for inspecting a single run's artifacts, curves, tables, and telemetry."""
        return RunHandle(self.root, run_id, cfg=self.cfg)

    def aggregate(
        self,
        group_by: Union[str, Sequence[str]],
        metric: str = "metric_value",
        where: Optional[str] = None,
        *,
        sync_sqlite: bool = False,
    ) -> Dict[str, Any]:
        """Run `GROUP BY` multi-seed aggregation (`count`, `min`, `max`, `mean`, `sd`, `ci95`)."""
        from .query import aggregate_runs

        return aggregate_runs(self.root, group_by, metric, where=where, cfg=self.cfg, sync_sqlite=sync_sqlite)

    def export(
        self,
        fmt: str = "csv",
        where: Optional[str] = None,
        out_path: Optional[Union[str, Path]] = None,
        *,
        sync_sqlite: bool = False,
    ) -> Dict[str, Any]:
        """Export flat tidy run records as CSV or JSONL ready for DuckDB/Parquet/Polars/pandas."""
        from .query import export_runs_table

        return export_runs_table(
            self.root,
            fmt=fmt,
            where=where,
            out_path=out_path,
            cfg=self.cfg,
            sync_sqlite=sync_sqlite,
        )

    def compare(
        self,
        run_a: Union[str, RunHandle, Sequence[Union[str, RunHandle]]],
        run_b: Union[str, RunHandle, Sequence[Union[str, RunHandle]]],
        *,
        alpha: float = 0.05,
        tried: int = 1,
        paired: Optional[bool] = None,
        direction: Optional[str] = None,
        robust_scale: bool = False,
        min_margin: float = 0.0,
        use_evalue: bool = False,
    ) -> Dict[str, Any]:
        """Run statistical comparison between two runs or multi-seed run panels."""
        from . import mcp_server

        args: Dict[str, Any] = {
            "a": _normalize_run_ids(run_a),
            "b": _normalize_run_ids(run_b),
            "alpha": alpha,
            "tried": tried,
            "robust_scale": robust_scale,
            "min_margin": min_margin,
            "use_evalue": use_evalue,
        }
        if paired is not None:
            args["paired"] = paired
        if direction is not None:
            args["direction"] = direction
        return mcp_server._tool_nn_compare_runs(self.root, self.cfg, args)

    def models(
        self,
        limit: int = 50,
        *,
        run_id: Optional[str] = None,
        verified_only: bool = False,
        compute_missing_digests: bool = False,
    ) -> ModelCollection:
        """List `LoggedModel` checkpoints with persisted SHA-256, scores, export parity, and prompt lineage."""
        from .models import collect_logged_models

        res = collect_logged_models(
            self.root,
            cfg=self.cfg,
            run_id=run_id,
            verified_only=verified_only,
            limit=limit,
            compute_missing_digests=compute_missing_digests,
        )
        return ModelCollection(
            res.get("models") or [],
            meta={k: v for k, v in res.items() if k != "models"},
        )

    def sweeps(self) -> List[Dict[str, Any]]:
        """List WAL-SQLite HPO sweeps (strictly read-only when no sweep DB exists)."""
        if not (self.root / ".claude" / "state" / "sweeps.sqlite").is_file():
            return []
        from .sweep import list_sweeps

        return list_sweeps(self.root)

    def sweep(self, sweep_id: str) -> SweepHandle:
        """Return a `SweepHandle` exposing `.ask()`, `.tell()`, `.importance()`, and `.status()`."""
        return SweepHandle(self.root, sweep_id)

    def create_sweep(
        self,
        spec: Dict[str, Any],
        *,
        name: Optional[str] = None,
        sweep_id: Optional[str] = None,
    ) -> SweepHandle:
        """Create a validated WAL-SQLite sweep study and return its `SweepHandle`."""
        from .sweep import create_sweep

        res = create_sweep(self.root, spec, name=name, sweep_id=sweep_id)
        return SweepHandle(self.root, str(res["sweep_id"]))

    def prompts(self) -> List[Dict[str, Any]]:
        """List registered immutable prompts and aliases (strictly read-only)."""
        if not (self.root / "experiments" / "prompts").is_dir():
            return []
        from .prompts import list_prompts

        return list_prompts(self.root)

    def prompt(self, ref: str) -> PromptHandle:
        """Resolve `name@alias`, `name@vN`, `name@latest`, or `name` to a `PromptHandle`."""
        from .prompts import resolve_prompt

        return PromptHandle(self.root, resolve_prompt(self.root, ref))

    def commit_prompt(
        self,
        name: str,
        template: str,
        *,
        author: str = "local",
        message: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        aliases: Optional[Sequence[str]] = None,
    ) -> PromptHandle:
        """Commit an immutable SHA-256 prompt version and return its `PromptHandle`."""
        from .prompts import commit_prompt, resolve_prompt

        res = commit_prompt(
            self.root,
            name,
            template,
            author=author,
            message=message,
            metadata=metadata,
            aliases=aliases,
        )
        ref = f"{res['name']}@v{res['version']}"
        return PromptHandle(self.root, resolve_prompt(self.root, ref))

    def traces(self, limit: int = 50, *, run_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """List GenAI trace summaries (strictly read-only)."""
        if not (self.root / "experiments" / "genai_traces").is_dir():
            return []
        from .genai_traces import list_traces

        return list_traces(self.root, limit=limit, run_id=run_id)

    def trace(self, trace_id: str) -> TraceHandle:
        """Load a GenAI trace as a `TraceHandle` with inline SVG waterfall `_repr_html_()` (read-only when absent)."""
        from .genai_traces import load_trace, render_waterfall_svg

        tdir = self.root / "experiments" / "genai_traces"
        if not tdir.is_dir() or is_reparse_or_symlink(tdir):
            tid_s = str(trace_id)
            return TraceHandle({
                "trace_id": tid_s,
                "span_count": 0,
                "error_count": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "cost_usd": None,
                "duration_ms": 0.0,
                "truncated": False,
                "spans": [],
                "waterfall_svg": render_waterfall_svg([], title=f"Trace {tid_s[:12]}"),
            })
        return TraceHandle(load_trace(self.root, trace_id))

    def reliability(self, trials: Sequence[Dict[str, Any]], *, subject: str = "agent") -> Dict[str, Any]:
        """Compute the 4-dimension / 12-metric Princeton Reliability Profile over trial dicts."""
        from .reliability import compute_reliability_profile

        return compute_reliability_profile(trials, subject=subject)

    def __repr__(self) -> str:
        return f"Client(root={str(self.root)!r})"


__all__ = [
    "Client",
    "RunCollection",
    "RunHandle",
    "ModelCollection",
    "SweepHandle",
    "PromptHandle",
    "TraceHandle",
]
