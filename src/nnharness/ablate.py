"""Automated Causal Attribution & Leave-One-Out AST Hunk Ablation (`nnharness.ablate`, Opp #25).

Pure Python 3.8+ standard library ONLY (zero external packages).

Groups `git diff -U0 base..cand` edits by file and top-level Python AST symbol so edits inside
one function or class stay atomic, plans Leave-One-Out (LOO) reverse-patch ablations, classifies
each hunk via Student-t TOST non-inferiority (`decide.non_inferiority_test`) into:
  - `ESSENTIAL`         — removing the hunk degrades performance; keep in final PR
  - `PASSENGER_PRUNED`  — removing the hunk is statistically non-inferior within ROPE; prune bloat
  - `HARMFUL_PRUNED`    — removing the hunk strictly improves performance; prune regression
and renders a clean Markdown Attribution Table embeddable into `PR_SUMMARY.md` and `nn card`.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import statistics
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ._common import is_finite_real, safe_git, strip_rel_prefix, unescape_git_path
from .decide import decide_comparison, non_inferiority_test
from .version import VERSION

ABLATION_SCHEMA = "nnharness.ablation/v1"

_SAFE_REV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/~^@-]{0,120}$")
_HUNK_HDR_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
_PY_EXTS = frozenset({".py", ".pyi", ".pyw"})


def _valid_git_rev(rev: str) -> bool:
    s = str(rev or "").strip()
    if not s or s.startswith("-") or ".." in s or "\x00" in s:
        return False
    return bool(_SAFE_REV_RE.match(s))


def _strip_diff_prefix(raw: str) -> str:
    p = strip_rel_prefix(unescape_git_path(raw.strip()))
    if p == "/dev/null":
        return "/dev/null"
    if len(p) >= 2 and p[1] == "/" and p[0] in ("a", "b", "i", "w", "c", "o"):
        p = p[2:]
    return p.lstrip("/")


def _python_top_level_symbols(source_text: str) -> List[Tuple[int, int, str, str]]:
    """Return sorted `(start_line, end_line, symbol_label, kind)` spans for top-level Python AST nodes."""
    try:
        tree = ast.parse(source_text)
    except SyntaxError:
        return []
    spans: List[Tuple[int, int, str, str]] = []
    for node in tree.body:
        start = getattr(node, "lineno", None)
        end = getattr(node, "end_lineno", start)
        if start is None or end is None:
            continue
        decs = getattr(node, "decorator_list", None) or []
        if decs:
            dec_lines = [getattr(d, "lineno", start) for d in decs if getattr(d, "lineno", None) is not None]
            if dec_lines:
                start = min(start, min(dec_lines))
        if isinstance(node, ast.FunctionDef):
            spans.append((int(start), int(end), f"def {node.name}", "function"))
        elif isinstance(node, ast.AsyncFunctionDef):
            spans.append((int(start), int(end), f"async def {node.name}", "function"))
        elif isinstance(node, ast.ClassDef):
            spans.append((int(start), int(end), f"class {node.name}", "class"))
    spans.sort(key=lambda s: (s[0], s[1]))
    return spans


def _symbol_for_span(
    spans: Sequence[Tuple[int, int, str, str]],
    line_start: int,
    line_end: int,
    is_python: bool,
) -> Tuple[str, str]:
    lo = max(1, int(line_start))
    hi = max(lo, int(line_end))
    for s_lo, s_hi, label, kind in spans:
        if lo <= s_hi and hi >= s_lo:
            return label, kind
    if is_python:
        return f"<module>:L{lo}-L{hi}", "module"
    return f"L{lo}-L{hi}", "non_python"


def _parse_raw_file_hunks(diff_text: str) -> List[Dict[str, Any]]:
    """Parse unified diff text into per-file raw hunk dicts."""
    lines = str(diff_text or "").replace("\r\n", "\n").splitlines()
    raw_hunks: List[Dict[str, Any]] = []
    cur_file = ""
    old_file = ""
    new_file = ""
    cur_hunk: Optional[Dict[str, Any]] = None

    def _flush_hunk() -> None:
        nonlocal cur_hunk
        if cur_hunk is not None:
            raw_hunks.append(cur_hunk)
            cur_hunk = None

    for ln in lines:
        if ln.startswith("diff --git "):
            _flush_hunk()
            rest = ln[len("diff --git "):].strip()
            parts = rest.split(" b/", 1)
            if len(parts) == 2:
                old_file = _strip_diff_prefix(parts[0])
                new_file = _strip_diff_prefix("b/" + parts[1])
            else:
                toks = rest.split()
                old_file = _strip_diff_prefix(toks[0]) if toks else ""
                new_file = _strip_diff_prefix(toks[1]) if len(toks) > 1 else old_file
            cur_file = new_file if new_file and new_file != "/dev/null" else old_file
            continue
        if ln.startswith("--- "):
            p = _strip_diff_prefix(ln[4:].split("\t", 1)[0])
            old_file = p
            if not cur_file and p != "/dev/null":
                cur_file = p
            continue
        if ln.startswith("+++ "):
            p = _strip_diff_prefix(ln[4:].split("\t", 1)[0])
            new_file = p
            if p != "/dev/null":
                cur_file = p
            continue
        m = _HUNK_HDR_RE.match(ln)
        if m:
            _flush_hunk()
            o_start = int(m.group(1))
            o_cnt = int(m.group(2)) if m.group(2) is not None else 1
            n_start = int(m.group(3))
            n_cnt = int(m.group(4)) if m.group(4) is not None else 1
            cur_hunk = {
                "file": cur_file or new_file or old_file,
                "old_file": old_file or cur_file,
                "new_file": new_file or cur_file,
                "header": ln,
                "old_start": o_start,
                "old_count": o_cnt,
                "new_start": n_start,
                "new_count": n_cnt,
                "lines": [],
                "added": [],
                "removed": [],
            }
            continue
        if cur_hunk is not None:
            if ln.startswith("+") and not ln.startswith("+++ "):
                cur_hunk["lines"].append(ln)
                cur_hunk["added"].append(ln[1:])
            elif ln.startswith("-") and not ln.startswith("--- "):
                cur_hunk["lines"].append(ln)
                cur_hunk["removed"].append(ln[1:])
            elif ln.startswith(" ") or ln.startswith("\\"):
                cur_hunk["lines"].append(ln)
    _flush_hunk()
    return raw_hunks


def _build_reverse_patch(file_path: str, hunks: Sequence[Dict[str, Any]]) -> str:
    """Build a reverse unified patch reverting `hunks` from candidate back toward base."""
    out: List[str] = [f"--- a/{file_path}", f"+++ b/{file_path}"]
    for h in hunks:
        o_s, o_c = int(h["old_start"]), int(h["old_count"])
        n_s, n_c = int(h["new_start"]), int(h["new_count"])
        out.append(f"@@ -{n_s},{n_c} +{o_s},{o_c} @@")
        for ln in h["lines"]:
            if ln.startswith("+"):
                out.append("-" + ln[1:])
            elif ln.startswith("-"):
                out.append("+" + ln[1:])
            else:
                out.append(ln)
    return "\n".join(out) + "\n"


def parse_diff_hunks(
    diff_text: str,
    *,
    file_sources: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Parse `git diff -U0` into atomic hunk groups keyed by `(file, top-level Python AST symbol)`."""
    raw_hunks = _parse_raw_file_hunks(diff_text)
    if not raw_hunks:
        return []

    sources = file_sources or {}
    sym_cache: Dict[str, List[Tuple[int, int, str, str]]] = {}
    grouped_order: List[Tuple[str, str]] = []
    grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for h in raw_hunks:
        fpath = str(h["file"])
        ext = Path(fpath).suffix.lower()
        is_py = ext in _PY_EXTS
        if is_py and fpath not in sym_cache:
            src = sources.get(fpath)
            sym_cache[fpath] = _python_top_level_symbols(src) if isinstance(src, str) and src else []
        spans = sym_cache.get(fpath, [])
        n_start = int(h["new_start"])
        n_cnt = int(h["new_count"])
        n_end = n_start + max(0, n_cnt - 1) if n_cnt > 0 else max(1, n_start)
        symbol, kind = _symbol_for_span(spans, n_start, n_end, is_py)

        # Keep distinct module-level or non-Python hunks atomic by line span; merge intra-function/class hunks!
        key = (fpath, symbol)
        if key not in grouped:
            grouped_order.append(key)
            grouped[key] = {
                "file": fpath,
                "symbol": symbol,
                "kind": kind,
                "raw_hunks": [],
                "added_lines": 0,
                "removed_lines": 0,
                "old_span": [int(h["old_start"]), int(h["old_start"]) + max(0, int(h["old_count"]) - 1)],
                "new_span": [n_start, n_end],
            }
        g = grouped[key]
        g["raw_hunks"].append(h)
        g["added_lines"] += len(h["added"])
        g["removed_lines"] += len(h["removed"])
        g["old_span"][0] = min(g["old_span"][0], int(h["old_start"]))
        g["old_span"][1] = max(g["old_span"][1], int(h["old_start"]) + max(0, int(h["old_count"]) - 1))
        g["new_span"][0] = min(g["new_span"][0], n_start)
        g["new_span"][1] = max(g["new_span"][1], n_end)

    result: List[Dict[str, Any]] = []
    for idx, key in enumerate(grouped_order, start=1):
        g = grouped[key]
        hid = f"hunk_{idx:02d}"
        fwd_lines = [f"--- a/{g['file']}", f"+++ b/{g['file']}"]
        for rh in g["raw_hunks"]:
            fwd_lines.append(rh["header"])
            fwd_lines.extend(rh["lines"])
        result.append({
            "id": hid,
            "file": g["file"],
            "symbol": g["symbol"],
            "kind": g["kind"],
            "added_lines": g["added_lines"],
            "removed_lines": g["removed_lines"],
            "old_span": g["old_span"],
            "new_span": g["new_span"],
            "raw_hunk_count": len(g["raw_hunks"]),
            "raw_hunks": g["raw_hunks"],
            "patch_text": "\n".join(fwd_lines) + "\n",
            "reverse_patch": _build_reverse_patch(g["file"], g["raw_hunks"]),
        })
    return result


def apply_reverse_hunk_to_text(cand_text: str, hunk: Dict[str, Any]) -> str:
    """Revert ONLY the raw hunks in `hunk` from `cand_text` in pure Python (bottom-up line splice)."""
    had_trailing_nl = cand_text.endswith("\n")
    lines = cand_text.replace("\r\n", "\n").splitlines()
    raw_hunks = sorted(
        list(hunk.get("raw_hunks") or ()),
        key=lambda rh: (int(rh.get("new_start", 0)), int(rh.get("new_count", 0))),
        reverse=True,
    )
    for rh in raw_hunks:
        n_start = int(rh["new_start"])
        n_cnt = int(rh["new_count"])
        removed_from_base = list(rh.get("removed") or ())
        if n_cnt == 0:
            # Pure deletion in candidate occurred right after 1-based line `n_start`
            ins_pos = max(0, min(len(lines), n_start))
            lines[ins_pos:ins_pos] = removed_from_base
        else:
            start_idx = max(0, n_start - 1)
            end_idx = min(len(lines), start_idx + n_cnt)
            lines[start_idx:end_idx] = removed_from_base
    out = "\n".join(lines)
    if had_trailing_nl and lines:
        out += "\n"
    return out


def plan_loo_ablations(repo: Path, base_sha: str, cand_sha: str) -> Dict[str, Any]:
    """Build Leave-One-Out AST hunk ablation plan between `base_sha` and `cand_sha` in `repo`."""
    repo_p = Path(repo).resolve()
    b_s = str(base_sha or "").strip()
    c_s = str(cand_sha or "").strip()
    if not _valid_git_rev(b_s) or not _valid_git_rev(c_s):
        return {
            "schema": ABLATION_SCHEMA,
            "harness_version": VERSION,
            "ok": False,
            "error": f"invalid git revision(s): base_sha={base_sha!r}, cand_sha={cand_sha!r}",
            "n_hunks": 0,
            "hunks": [],
            "ablations": [],
        }

    rc, diff_out, err = safe_git(
        repo_p,
        "-c", "core.quotepath=false",
        "-c", "diff.noprefix=false",
        "-c", "diff.mnemonicPrefix=false",
        "diff", "--no-color", "-U0", f"{b_s}..{c_s}", "--",
        timeout=20.0,
    )
    if rc != 0:
        return {
            "schema": ABLATION_SCHEMA,
            "harness_version": VERSION,
            "ok": False,
            "error": f"git diff failed (rc={rc}): {(err or '').strip()[:300]}",
            "n_hunks": 0,
            "hunks": [],
            "ablations": [],
        }

    raw_preview = _parse_raw_file_hunks(diff_out)
    py_files = sorted({h["file"] for h in raw_preview if Path(h["file"]).suffix.lower() in _PY_EXTS})
    file_sources: Dict[str, str] = {}
    for rel in py_files:
        rc_s, src_out, _ = safe_git(repo_p, "show", f"{c_s}:{rel}", timeout=10.0)
        if rc_s == 0 and src_out:
            file_sources[rel] = src_out
        else:
            rc_b, b_out, _ = safe_git(repo_p, "show", f"{b_s}:{rel}", timeout=10.0)
            if rc_b == 0 and b_out:
                file_sources[rel] = b_out

    hunks = parse_diff_hunks(diff_out, file_sources=file_sources)
    ablations: List[Dict[str, Any]] = []
    for h in hunks:
        ablations.append({
            "ablation_id": f"loo_{h['id']}",
            "dropped_hunk_id": h["id"],
            "file": h["file"],
            "symbol": h["symbol"],
            "kind": h["kind"],
            "added_lines": h["added_lines"],
            "removed_lines": h["removed_lines"],
            "reverse_patch": h["reverse_patch"],
        })

    return {
        "schema": ABLATION_SCHEMA,
        "harness_version": VERSION,
        "ok": True,
        "repo": str(repo_p),
        "base_sha": b_s,
        "cand_sha": c_s,
        "n_hunks": len(hunks),
        "hunks": hunks,
        "ablations": ablations,
    }


def render_attribution_markdown(report: Dict[str, Any]) -> str:
    """Render a concise Markdown Attribution Table embeddable into `PR_SUMMARY.md` and `nn card`."""
    rows = report.get("attributions") or []
    direction = str(report.get("direction") or "maximize")
    full_mean = report.get("full_mean")
    lines: List[str] = [
        "### Causal Leave-One-Out Hunk Attribution",
        "",
        f"Full candidate mean (`{direction}`): `{full_mean}` | "
        f"ROPE: `±{report.get('rope')}` | "
        f"Essential: **{report.get('essential_count', 0)}**, "
        f"Passenger (pruned): **{report.get('passenger_count', 0)}**, "
        f"Harmful (pruned): **{report.get('harmful_count', 0)}**",
        "",
        "| Hunk | File | Symbol | Ablated Mean | Effect on Full | TOST p_lower | Verdict |",
        "| --- | --- | --- | ---: | ---: | ---: | --- |",
    ]
    for r in rows:
        eff = r.get("hunk_contribution")
        eff_s = f"{float(eff):+.6g}" if is_finite_real(eff) else "n/a"
        am = r.get("ablation_mean")
        am_s = f"{float(am):.6g}" if is_finite_real(am) else "n/a"
        pl = r.get("tost_p_lower")
        pl_s = f"{float(pl):.4g}" if is_finite_real(pl) else "n/a"
        lines.append(
            f"| `{r.get('hunk_id')}` | `{r.get('file', '')}` | `{r.get('symbol', '')}` "
            f"| {am_s} | {eff_s} | {pl_s} | **{r.get('verdict')}** |"
        )
    return "\n".join(lines) + "\n"


def evaluate_ablation_results(
    full_scores: Sequence[float],
    hunk_ablations: Sequence[Dict[str, Any]],
    *,
    direction: str = "maximize",
    rope: Optional[float] = None,
    alpha: float = 0.05,
    paired: bool = True,
) -> Dict[str, Any]:
    """Classify each LOO hunk ablation into `ESSENTIAL`, `PASSENGER_PRUNED`, or `HARMFUL_PRUNED` via TOST."""
    d = str(direction or "maximize").strip().lower()
    if d not in ("maximize", "minimize"):
        raise ValueError("direction must be 'maximize' or 'minimize'")
    if not (0.0 < float(alpha) < 0.5):
        raise ValueError("alpha must lie strictly in (0, 0.5)")

    f_vals: List[float] = []
    for x in full_scores:
        if not is_finite_real(x):
            raise ValueError(f"full_scores must contain finite real numbers, got {x!r}")
        f_vals.append(float(x))
    if not f_vals:
        raise ValueError("full_scores must be non-empty")

    full_mean = statistics.fmean(f_vals)
    sign = 1.0 if d == "maximize" else -1.0
    if rope is None:
        abs_m = abs(full_mean)
        eff_rope = (0.005 * abs_m) if abs_m > 0.0 else 1e-4
    else:
        if not is_finite_real(rope) or float(rope) <= 0.0:
            raise ValueError(f"rope must be finite and > 0, got {rope!r}")
        eff_rope = float(rope)

    attributions: List[Dict[str, Any]] = []
    keep_ids: List[str] = []
    prune_ids: List[str] = []
    essential_cnt = 0
    passenger_cnt = 0
    harmful_cnt = 0

    for idx, item in enumerate(hunk_ablations):
        if not isinstance(item, dict):
            continue
        hid = str(item.get("hunk_id") or item.get("dropped_hunk_id") or item.get("id") or f"hunk_{idx + 1:02d}")
        raw_scores = item.get("scores") or []
        a_vals = [float(v) for v in raw_scores if is_finite_real(v)]
        if not a_vals:
            attributions.append({
                "hunk_id": hid,
                "file": str(item.get("file") or ""),
                "symbol": str(item.get("symbol") or ""),
                "verdict": "ESSENTIAL",
                "reason": "no valid ablation scores provided; retaining fail-closed",
                "ablation_mean": None,
                "hunk_contribution": None,
                "tost_p_lower": None,
            })
            keep_ids.append(hid)
            essential_cnt += 1
            continue

        abl_mean = statistics.fmean(a_vals)
        # Positive `gain_without_hunk` => removing hunk IMPROVED performance => hunk was HARMFUL
        # Positive `hunk_contribution` => full beat ablation => hunk HELPED
        gain_without_hunk = sign * (abl_mean - full_mean)
        hunk_contribution = -gain_without_hunk
        use_paired = bool(paired and len(f_vals) == len(a_vals) and len(f_vals) >= 2)

        ni = non_inferiority_test(
            f_vals, a_vals, margin=eff_rope, alpha=alpha, paired=use_paired, direction=d
        )
        comp = decide_comparison(
            f_vals, a_vals, direction=d, alpha=alpha, paired=use_paired
        )

        # Classification:
        # 1. HARMFUL_PRUNED: dropping hunk yields a genuine improvement (> eff_rope and statistically better or zero-var)
        ablation_beats_full = (
            gain_without_hunk > eff_rope
            and (comp.get("better") == "b" or (ni["se"] == 0.0 and gain_without_hunk > eff_rope))
        )
        if ablation_beats_full:
            verdict = "HARMFUL_PRUNED"
            reason = (
                f"removing hunk improved score by {gain_without_hunk:+.6g} (> rope={eff_rope:g}); "
                "pruning regression"
            )
            prune_ids.append(hid)
            harmful_cnt += 1
        elif ni["non_inferior"]:
            verdict = "PASSENGER_PRUNED"
            reason = (
                f"ablation is non-inferior to full (TOST p_lower={ni['p_lower']:.4g} < {alpha:g}, "
                f"contribution={hunk_contribution:+.6g}); pruning passenger code"
            )
            prune_ids.append(hid)
            passenger_cnt += 1
        else:
            verdict = "ESSENTIAL"
            reason = (
                f"removing hunk degraded or risked regressing score beyond -{eff_rope:g} "
                f"(contribution={hunk_contribution:+.6g}, TOST p_lower={ni['p_lower']:.4g}); retaining"
            )
            keep_ids.append(hid)
            essential_cnt += 1

        attributions.append({
            "hunk_id": hid,
            "file": str(item.get("file") or ""),
            "symbol": str(item.get("symbol") or ""),
            "ablation_mean": round(abl_mean, 6),
            "gain_without_hunk": round(gain_without_hunk, 6),
            "hunk_contribution": round(hunk_contribution, 6),
            "tost_p_lower": ni["p_lower"],
            "tost_non_inferior": ni["non_inferior"],
            "tost_ci_90": ni["ci_90"],
            "verdict": verdict,
            "reason": reason,
        })

    report: Dict[str, Any] = {
        "schema": ABLATION_SCHEMA,
        "harness_version": VERSION,
        "ok": True,
        "direction": d,
        "alpha": float(alpha),
        "rope": round(eff_rope, 8),
        "full_mean": round(full_mean, 6),
        "n_hunks": len(attributions),
        "essential_count": essential_cnt,
        "passenger_count": passenger_cnt,
        "harmful_count": harmful_cnt,
        "keep_hunk_ids": keep_ids,
        "prune_hunk_ids": prune_ids,
        "attributions": attributions,
    }
    report["markdown_table"] = render_attribution_markdown(report)
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(
        prog="nn ablate",
        description="Automated Causal Attribution & Leave-One-Out AST Hunk Ablation (Opp #25).",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Parse git diff into AST-grouped LOO hunk ablations.")
    p_plan.add_argument("--repo", default=".", help="Git repository root.")
    p_plan.add_argument("--base", required=True, help="Baseline git commit SHA/ref.")
    p_plan.add_argument("--cand", required=True, help="Candidate git commit SHA/ref.")
    p_plan.add_argument("--json", action="store_true")

    p_eval = sub.add_parser("eval", help="Classify LOO ablation scores via TOST non-inferiority.")
    p_eval.add_argument("--results", required=True, help="JSON file with {full_scores, hunk_ablations, direction?}.")
    p_eval.add_argument("--direction", choices=("maximize", "minimize"), default=None)
    p_eval.add_argument("--rope", type=float, default=None)
    p_eval.add_argument("--alpha", type=float, default=0.05)
    p_eval.add_argument("--unpaired", action="store_true")
    p_eval.add_argument("--markdown", action="store_true", help="Print Markdown attribution table instead of JSON.")
    p_eval.add_argument("--json", action="store_true")

    args = ap.parse_args(raw)
    try:
        if args.cmd == "plan":
            out = plan_loo_ablations(Path(args.repo), args.base, args.cand)
            print(json.dumps(out, indent=2, sort_keys=True))
            return 0 if out.get("ok") else 1

        payload = json.loads(Path(args.results).read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("results file must be a JSON object")
        direction = args.direction or str(payload.get("direction") or "maximize")
        out = evaluate_ablation_results(
            payload.get("full_scores") or [],
            payload.get("hunk_ablations") or [],
            direction=direction,
            rope=args.rope if args.rope is not None else payload.get("rope"),
            alpha=args.alpha,
            paired=not args.unpaired,
        )
        if args.markdown and not args.json:
            print(out["markdown_table"])
        else:
            print(json.dumps(out, indent=2, sort_keys=True))
        return 0 if out.get("ok") else 1
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        sys.stderr.write(f"nn ablate: {exc}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main())
