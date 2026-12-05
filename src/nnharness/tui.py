"""Pure-Stdlib Live SSH Terminal TUI (`nn top`, Python 3.8+ zero external deps).

Renders a compact, live-refreshing ML experiment control cockpit over
`webui.collect_dashboard_state()` and `webui.collect_runs_payload()`:
  - Header (Project, Protection Level badge, Integrity Chain, Active Campaign, Cache TTL)
  - MFU / HFU / Goodput ASCII meter bars & bottleneck badge
  - Unicode block / ASCII metric sparkline for the active or top run
  - Active & top runs table
  - Active alerts panel
  - Ecosystem Radar status line

Supports `--once` (and automatic single-frame mode on non-TTY pipes/CI) plus
interactive single-keypress controls (`q` quit, `r` refresh, `a` alerts, `d` details)
across POSIX terminals and Windows consoles with zero `curses` dependency.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ._common import is_finite_real
from .version import VERSION

_SPARK_UNICODE = "▁▂▃▄▅▆▇█"
_SPARK_ASCII = "._-=+*#@"

# ANSI escape codes (omitted cleanly when use_color=False)
_C_RESET = "\x1b[0m"
_C_BOLD = "\x1b[1m"
_C_DIM = "\x1b[2m"
_C_RED = "\x1b[31m"
_C_GREEN = "\x1b[32m"
_C_YELLOW = "\x1b[33m"
_C_CYAN = "\x1b[36m"
_C_MAGENTA = "\x1b[35m"


def _paint(text: str, code: str, *, use_color: bool) -> str:
    return f"{code}{text}{_C_RESET}" if use_color and code else text


def _supports_unicode_stdout() -> bool:
    enc = (getattr(sys.stdout, "encoding", None) or "").lower()
    return "utf" in enc


def _ascii_meter(ratio: Optional[float], width: int = 20, *, ascii_only: bool = False) -> str:
    if ratio is None or not is_finite_real(ratio):
        fill_empty = "-" if ascii_only else "░"
        return f"[{fill_empty * width}]   n/a"
    r = max(0.0, min(1.0, float(ratio)))
    filled = int(round(r * width))
    ch_full = "#" if ascii_only else "█"
    ch_empty = "-" if ascii_only else "░"
    return f"[{(ch_full * filled) + (ch_empty * (width - filled))}] {r * 100.0:5.1f}%"


def _render_sparkline(values: Sequence[float], max_width: int = 40, *, ascii_only: bool = False) -> str:
    vals = [float(v) for v in values if is_finite_real(v)]
    if not vals:
        return "(no points)"
    if len(vals) > max_width:
        stride = float(len(vals) - 1) / float(max(1, max_width - 1))
        vals = [vals[int(round(i * stride))] for i in range(max_width)]
    lo = min(vals)
    hi = max(vals)
    glyphs = _SPARK_ASCII if ascii_only else _SPARK_UNICODE
    n_levels = len(glyphs) - 1
    if hi - lo <= 1e-15:
        mid = glyphs[n_levels // 2]
        return mid * len(vals)
    chars: List[str] = []
    for v in vals:
        idx = int(round(((v - lo) / (hi - lo)) * n_levels))
        idx = max(0, min(n_levels, idx))
        chars.append(glyphs[idx])
    return "".join(chars)


def _trunc(text: Any, width: int) -> str:
    s = str(text if text is not None else "-").replace("\r", " ").replace("\n", " ")
    if len(s) <= width:
        return s
    return s[: max(1, width - 1)] + ("~" if width > 1 else "")


def collect_tui_snapshot(root: Path) -> Dict[str, Any]:
    """Collect read-only dashboard, runs, and radar payloads for rendering."""
    from . import webui

    root_p = Path(root).resolve()
    state = webui.collect_dashboard_state(root_p, verify_checkpoints=False)
    runs_payload = webui.collect_runs_payload(root_p, max_curves=8, curve_points=60)
    radar: Dict[str, Any] = {"present": False, "urgent_count": 0, "digest_count": 0, "status": "not_recorded"}
    if hasattr(webui, "collect_radar_payload"):
        try:
            r_doc = webui.collect_radar_payload(root_p)
            if isinstance(r_doc, dict):
                radar = r_doc
        except Exception:  # noqa: BLE001
            pass
    return {
        "ok": True,
        "root": str(root_p),
        "state": state,
        "runs_payload": runs_payload,
        "radar": radar,
    }


def render_frame(
    root: Path,
    *,
    width: int = 100,
    use_color: bool = False,
    ascii_only: bool = False,
    show_all_alerts: bool = False,
    show_details: bool = False,
    refresh_s: float = 2.0,
    snapshot: Optional[Dict[str, Any]] = None,
) -> str:
    """Render a single terminal cockpit frame as a string (pure stdlib, deterministic)."""
    snap = snapshot if snapshot is not None else collect_tui_snapshot(root)
    st = snap.get("state") or {}
    rp = snap.get("runs_payload") or {}
    radar = snap.get("radar") or {}

    w = max(68, int(width))
    rule = ("-" if ascii_only else "─") * w

    proj = str(st.get("project_name") or Path(root).resolve().name)
    prot = st.get("protection") or {}
    integ = st.get("integrity") or {}
    met = st.get("metric") or {}
    tel = st.get("telemetry") or {}
    cp = st.get("cache_pacing") or {}
    alerts = st.get("alerts") or {}
    vb = st.get("val_budget") or {}
    camps = st.get("campaigns") or []

    lvl = prot.get("level", 1)
    tampered = bool(prot.get("tampered") or integ.get("tampered"))
    if tampered:
        prot_badge = _paint(f"[L{lvl} TAMPERED]", _C_BOLD + _C_RED, use_color=use_color)
    elif isinstance(lvl, int) and lvl >= 3:
        prot_badge = _paint(f"[L{lvl}/4 {prot.get('label', 'sandbox')}]", _C_BOLD + _C_GREEN, use_color=use_color)
    else:
        prot_badge = _paint(f"[L{lvl}/4 {prot.get('label', 'local')}]", _C_BOLD + _C_YELLOW, use_color=use_color)

    chain_ok = bool(integ.get("ok"))
    chain_s = _paint("PASS", _C_GREEN, use_color=use_color) if chain_ok else _paint("WARN/UNFROZEN", _C_YELLOW, use_color=use_color)
    tip_s = str(integ.get("chain_tip") or "")[:12] or "none"

    active_camp = camps[0].get("name") if (camps and isinstance(camps[0], dict)) else "none"
    hit_ratio = cp.get("overall_cache_hit_ratio")
    pref_ratio = cp.get("mean_prefix_stable_ratio")
    ttl_breaches = int(cp.get("ttl_breaches") or 0)
    cache_s = (
        f"hit={float(hit_ratio) * 100:.0f}% prefix={float(pref_ratio) * 100:.0f}% ttl_breach={ttl_breaches}"
        if (hit_ratio is not None and pref_ratio is not None and is_finite_real(hit_ratio) and is_finite_real(pref_ratio))
        else (f"hit={float(hit_ratio) * 100:.0f}% ttl_breach={ttl_breaches}" if (hit_ratio is not None and is_finite_real(hit_ratio)) else "idle")
    )

    lines: List[str] = []
    title = _paint(f" nn top (v{VERSION}) ", _C_BOLD + _C_CYAN, use_color=use_color)
    lines.append(f"{title}  Project: {proj}  {prot_badge}  Chain: {chain_s} ({tip_s})")
    lines.append(
        f" Metric: {met.get('name') or 'unconfigured'} ({met.get('direction') or '?'})  |  "
        f"Campaign: {active_camp}  |  Val-Budget: Q={vb.get('queries', 0)} ({vb.get('status', 'low')})  |  "
        f"Cache: {cache_s}"
    )
    lines.append(rule)

    # MFU / HFU / Goodput meter bars
    mfu_v = tel.get("latest_mfu") if tel.get("latest_mfu") is not None else tel.get("mfu_pct")
    hfu_v = tel.get("latest_hfu") if tel.get("latest_hfu") is not None else tel.get("hfu_pct")
    gp_v = tel.get("goodput_ratio") if tel.get("goodput_ratio") is not None else tel.get("goodput_pct")
    bneck = tel.get("bottleneck") or tel.get("goodput_status") or "idle"
    mfu_ratio = (float(mfu_v) / 100.0 if float(mfu_v) > 1.0 else float(mfu_v)) if (mfu_v is not None and is_finite_real(mfu_v)) else None
    hfu_ratio = (float(hfu_v) / 100.0 if float(hfu_v) > 1.0 else float(hfu_v)) if (hfu_v is not None and is_finite_real(hfu_v)) else None
    gp_ratio = (float(gp_v) / 100.0 if float(gp_v) > 1.0 else float(gp_v)) if (gp_v is not None and is_finite_real(gp_v)) else None

    lines.append(_paint("TELEMETRY & THROUGHPUT", _C_BOLD, use_color=use_color) + f"  (bottleneck={bneck}, grad_spikes={tel.get('grad_norm_spike_count', 0)})")
    lines.append(f"  MFU     {_ascii_meter(mfu_ratio, 22, ascii_only=ascii_only)}   Goodput {_ascii_meter(gp_ratio, 22, ascii_only=ascii_only)}")
    if show_details or hfu_ratio is not None:
        lines.append(f"  HFU     {_ascii_meter(hfu_ratio, 22, ascii_only=ascii_only)}   Runs scanned: {tel.get('runs_scanned', 0)}")

    # Curve Sparkline (supports both webui dict {run_id: series_list} and list [{name, points}])
    curves = rp.get("curves")
    lines.append(rule)
    curve_name: Optional[str] = None
    curve_pts: Sequence[Any] = ()
    if isinstance(curves, dict) and curves:
        first_rid = next(iter(curves.keys()))
        raw_series = curves.get(first_rid)
        curve_name = str(first_rid)
        if isinstance(raw_series, dict):
            curve_pts = raw_series.get("points") or raw_series.get("series") or ()
            curve_name = str(raw_series.get("name") or first_rid)
        elif isinstance(raw_series, (list, tuple)):
            curve_pts = raw_series
    elif isinstance(curves, list) and curves and isinstance(curves[0], dict):
        c0 = curves[0]
        curve_name = str(c0.get("name") or c0.get("run_id") or "run")
        curve_pts = c0.get("points") or c0.get("series") or ()

    if curve_name is not None and curve_pts:
        ys: List[float] = []
        for pt in curve_pts:
            if isinstance(pt, dict):
                cand_y = pt.get("value")
                if cand_y is None:
                    cand_y = pt.get("v")
                if cand_y is None:
                    cand_y = pt.get("y")
                if cand_y is not None and is_finite_real(cand_y):
                    ys.append(float(cand_y))
            elif isinstance(pt, (list, tuple)) and len(pt) >= 2 and is_finite_real(pt[1]):
                ys.append(float(pt[1]))
            elif is_finite_real(pt):
                ys.append(float(pt))
        spark = _render_sparkline(ys, max_width=min(48, max(16, w - 42)), ascii_only=ascii_only)
        rng_s = f"min={min(ys):.4g} last={ys[-1]:.4g} max={max(ys):.4g}" if ys else "no finite points"
        lines.append(
            _paint("METRIC CURVE", _C_BOLD, use_color=use_color)
            + f"  [{_trunc(curve_name, 24)}]  {_paint(spark, _C_CYAN, use_color=use_color)}  {rng_s}"
        )
    else:
        lines.append(_paint("METRIC CURVE", _C_BOLD, use_color=use_color) + "  (no metric curves recorded yet)")

    # Runs Table
    runs = rp.get("runs") or []
    lines.append(rule)
    summary = st.get("summary") or {}
    lines.append(
        _paint("RUNS", _C_BOLD, use_color=use_color)
        + f"  total={summary.get('total_runs', len(runs))}  scored={summary.get('independently_scored', 0)}"
    )
    lines.append(f"  {'RUN ID':<24} {'NAME':<16} {'STATE':<11} {'SEED':>5} {'METRIC':>10} {'SRC':<10} {'DUR(s)':>7}")
    max_rows = 12 if show_details else 6
    if not runs:
        lines.append("  (no runs found under runs/)")
    else:
        for r in runs[:max_rows]:
            if not isinstance(r, dict):
                continue
            rid = _trunc(r.get("run_id"), 24)
            rname = _trunc(r.get("name") or "-", 16)
            rstate = str(r.get("state") or "unknown")
            rseed = str(r.get("seed")) if r.get("seed") is not None else "-"
            mval = r.get("metric_value")
            if not is_finite_real(mval) and isinstance(r.get("metric"), dict):
                mval = r["metric"].get("value")
            m_s = f"{float(mval):.5g}" if (mval is not None and is_finite_real(mval)) else "-"
            msrc = _trunc(r.get("score_source") or (r.get("metric") or {}).get("source") or "-", 10)
            dur = r.get("duration_s")
            dur_s = f"{float(dur):.1f}" if (dur is not None and is_finite_real(dur)) else "-"
            st_col = _C_GREEN if rstate == "completed" else (_C_CYAN if rstate == "running" else (_C_RED if rstate in ("failed", "timeout") else ""))
            lines.append(
                f"  {rid:<24} {rname:<16} {_paint(f'{rstate:<11}', st_col, use_color=use_color)} "
                f"{rseed:>5} {m_s:>10} {msrc:<10} {dur_s:>7}"
            )

    # Alerts Panel
    lines.append(rule)
    _al_raw = alerts.get("items")
    if _al_raw is None:
        _al_raw = alerts.get("alerts")
    al_items: List[Any] = list(_al_raw) if isinstance(_al_raw, (list, tuple)) else []
    al_cnt = int(alerts.get("count") or len(al_items))
    al_col = _C_RED if alerts.get("has_critical") else (_C_YELLOW if alerts.get("has_warning") else _C_GREEN)
    lines.append(
        _paint("ALERTS", _C_BOLD, use_color=use_color)
        + f"  {_paint(f'{al_cnt} active', al_col, use_color=use_color)}"
    )
    if not al_items:
        lines.append("  OK: 0 active alerts.")
    else:
        lim_al = 15 if show_all_alerts else 4
        for a in al_items[:lim_al]:
            if not isinstance(a, dict):
                continue
            sev = str(a.get("severity") or "info").upper()
            code = str(a.get("code") or "ALERT")
            msg = _trunc(a.get("message") or "", max(30, w - 24))
            sc = _C_RED if sev == "CRITICAL" else (_C_YELLOW if sev == "WARNING" else _C_DIM)
            lines.append(f"  {_paint(f'[{sev}]', sc, use_color=use_color)} {code}: {msg}")
        if len(al_items) > lim_al:
            lines.append(f"  ... (+{len(al_items) - lim_al} more; press 'a' to expand)")

    # Ecosystem Radar status line
    lines.append(rule)
    has_radar = bool(
        radar.get("available")
        or radar.get("present")
        or radar.get("advisories")
        or radar.get("items")
        or radar.get("stories")
        or radar.get("urgent")
        or radar.get("digest")
    )
    if has_radar:
        urg_raw = radar.get("urgent_count")
        urg = int(
            urg_raw
            if urg_raw is not None
            else len(radar.get("advisories") or radar.get("urgent") or [])
        )
        dig_raw = radar.get("digest_count")
        dig = int(
            dig_raw
            if dig_raw is not None
            else len(radar.get("items") or radar.get("digest") or radar.get("stories") or [])
        )
        gen = radar.get("generated_at") or radar.get("updated_at") or "recorded"
        summ = str(radar.get("summary") or "").strip()
        r_str = f"urgent={urg} digest={dig} updated={gen}" + (f" ({_trunc(summ, 40)})" if summ else "")
    else:
        r_str = "no radar brief recorded yet (run `nn radar check`)"
    lines.append(_paint("ECOSYSTEM RADAR", _C_BOLD + _C_MAGENTA, use_color=use_color) + f"  {r_str}")
    lines.append(rule)
    lines.append(
        _paint(
            f"[q] Quit  [r] Refresh  [a] Alerts({'all' if show_all_alerts else 'top'})  "
            f"[d] Details({'on' if show_details else 'off'})  |  interval={refresh_s:g}s  |  {st.get('timestamp', '')}",
            _C_DIM,
            use_color=use_color,
        )
    )
    return "\n".join(lines) + "\n"


def _read_key_nonblocking(timeout_s: float) -> Optional[str]:
    """Wait up to `timeout_s` for a single keypress (cross-platform Windows msvcrt / POSIX termios+select)."""
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    if os.name == "nt":
        try:
            import msvcrt

            msvcrt_mod: Any = msvcrt
            while time.monotonic() < deadline:
                if msvcrt_mod.kbhit():
                    ch = msvcrt_mod.getwch()
                    return ch.lower() if isinstance(ch, str) else None
                time.sleep(0.05)
        except Exception:  # noqa: BLE001
            time.sleep(max(0.05, float(timeout_s)))
        return None

    import select
    import termios
    import tty

    termios_mod: Any = termios
    tty_mod: Any = tty
    fd = sys.stdin.fileno()
    old_settings = termios_mod.tcgetattr(fd)
    try:
        tty_mod.setcbreak(fd)
        rem = max(0.05, deadline - time.monotonic())
        ready, _, _ = select.select([sys.stdin], [], [], rem)
        if ready:
            ch = sys.stdin.read(1)
            return ch.lower() if ch else None
    except Exception:  # noqa: BLE001
        time.sleep(max(0.05, float(timeout_s)))
    finally:
        try:
            termios_mod.tcsetattr(fd, termios_mod.TCSADRAIN, old_settings)
        except Exception:  # noqa: BLE001
            pass
    return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog=os.environ.get("NN_PROG") or "nn top",
        description="Pure-stdlib live SSH terminal cockpit for nn-training-harness (`nn top`).",
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--once", action="store_true", help="Render a single cockpit frame and exit (CI/pipe friendly)")
    ap.add_argument("--interval", type=float, default=2.0, help="Refresh interval in seconds for live TTY mode (default: 2.0)")
    ap.add_argument("--width", type=int, default=None, help="Override render width in columns")
    ap.add_argument("--no-color", action="store_true", help="Disable ANSI color escape codes")
    ap.add_argument("--ascii", action="store_true", help="Use pure ASCII bars/sparklines instead of Unicode blocks")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit raw cockpit JSON snapshot and exit")
    a = ap.parse_args(argv)

    root = Path(a.root).resolve()
    if a.as_json:
        snap = collect_tui_snapshot(root)
        print(json.dumps(snap, indent=2, sort_keys=True))
        return 0

    is_tty = bool(sys.stdout.isatty() and sys.stdin.isatty())
    term_w = a.width or shutil.get_terminal_size((100, 30)).columns
    use_color = (not a.no_color) and is_tty and not os.environ.get("NO_COLOR")
    ascii_only = bool(a.ascii) or (not _supports_unicode_stdout())
    interval = max(0.25, float(a.interval))

    if a.once or not is_tty:
        frame = render_frame(
            root,
            width=term_w,
            use_color=use_color,
            ascii_only=ascii_only,
            refresh_s=interval,
        )
        sys.stdout.write(frame)
        sys.stdout.flush()
        return 0

    show_all_alerts = False
    show_details = False
    try:
        while True:
            cur_w = a.width or shutil.get_terminal_size((100, 30)).columns
            frame = render_frame(
                root,
                width=cur_w,
                use_color=use_color,
                ascii_only=ascii_only,
                show_all_alerts=show_all_alerts,
                show_details=show_details,
                refresh_s=interval,
            )
            sys.stdout.write("\x1b[2J\x1b[H" + frame)
            sys.stdout.flush()
            key = _read_key_nonblocking(interval)
            if key in ("q", "\x03"):
                break
            if key == "a":
                show_all_alerts = not show_all_alerts
            elif key == "d":
                show_details = not show_details
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
