"""Code-Enforced Karpathy Occam / Parsimony Ratchet (`nnharness.parsimony`, Python 3.8+, stdlib only).

Measures language-aware functional complexity:
  - Python: exact AST nodes + cyclomatic branches + non-comment LOC, EXCLUDING module/class/function
    docstrings and type annotations so agents cannot game `keep_simpler` by deleting docs or types.
  - Non-Python (`.md`, `.html`, `.txt`, `.js`, `.cu`): non-comment LOC + words + chars.
Applies:
  1. Occam Auto-Keep (`keep_simpler`): statistically tied metrics with strictly lower functional complexity win.
  2. Bloat-Scaled Margin (`reject_bloat`): scale-relative complexity growth raises the required metric
     improvement bar, rejecting micro-gains from bloated rewrites.
"""
from __future__ import annotations

import ast
import math
import re
import statistics
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

_PY_EXTS = frozenset({".py", ".pyi", ".pyw"})
_SLASH_COMMENT_EXTS = frozenset({".c", ".cc", ".cpp", ".h", ".hpp", ".cu", ".cuh", ".js", ".ts", ".jsx", ".tsx", ".css", ".java", ".go", ".rs"})
_HTML_EXTS = frozenset({".html", ".htm", ".xml", ".svg", ".md", ".markdown"})
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_WORD_RE = re.compile(r"\S+")


def _check_finite_vals(vals: Sequence[float], label: str) -> List[float]:
    out: List[float] = []
    for v in vals:
        if isinstance(v, bool):
            raise ValueError(f"{label} contains boolean value: {v!r}")
        fv = float(v)
        if not math.isfinite(fv):
            raise ValueError(f"{label} contains non-finite value: {v!r}")
        out.append(fv)
    return out


def _is_docstring_stmt(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _python_ast_metrics(text: str) -> Dict[str, Any]:
    """Count functional Python AST nodes & cyclomatic branches excluding docstrings and type annotations."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {"syntax_ok": False, "ast_nodes": 0, "cyclomatic_branches": 0, "skip_lines": set()}

    skip_node_ids: Set[int] = set()
    skip_lines: Set[int] = set()

    # 1. Identify docstrings (first statement of Module / ClassDef / FunctionDef / AsyncFunctionDef)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            if body and _is_docstring_stmt(body[0]):
                ds = body[0]
                skip_node_ids.add(id(ds))
                start_ln = getattr(ds, "lineno", None)
                end_ln = getattr(ds, "end_lineno", start_ln)
                if start_ln is not None and end_ln is not None:
                    for ln in range(start_ln, end_ln + 1):
                        skip_lines.add(ln)
        # Skip `from __future__ import annotations` line from inflating LOC/AST
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            and len(node.names) == 1
            and node.names[0].name == "annotations"
        ):
            skip_node_ids.add(id(node))
            imp_ln = getattr(node, "lineno", None)
            if imp_ln is not None:
                skip_lines.add(imp_ln)
        # Skip type annotations on arguments, return values, and annotated assignments
        if isinstance(node, ast.arg) and node.annotation is not None:
            skip_node_ids.add(id(node.annotation))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.returns is not None:
            skip_node_ids.add(id(node.returns))
        elif isinstance(node, ast.AnnAssign):
            if node.annotation is not None:
                skip_node_ids.add(id(node.annotation))
            if node.value is None:
                # Pure type declaration (`x: int`) with no runtime effect
                skip_node_ids.add(id(node))
                start_ln = getattr(node, "lineno", None)
                end_ln = getattr(node, "end_lineno", start_ln)
                if start_ln is not None and end_ln is not None:
                    for ln in range(start_ln, end_ln + 1):
                        skip_lines.add(ln)

    branch_types = (
        ast.If,
        ast.For,
        ast.AsyncFor,
        ast.While,
        ast.ExceptHandler,
        ast.IfExp,
        ast.comprehension,
    )
    nodes = 0
    branches = 0

    def _visit(cur: ast.AST) -> None:
        nonlocal nodes, branches
        if id(cur) in skip_node_ids:
            return
        nodes += 1
        if isinstance(cur, branch_types):
            branches += 1
        elif isinstance(cur, ast.BoolOp):
            branches += max(0, len(cur.values) - 1)
        for child in ast.iter_child_nodes(cur):
            _visit(child)

    _visit(tree)
    return {
        "syntax_ok": True,
        "ast_nodes": nodes,
        "cyclomatic_branches": branches,
        "skip_lines": skip_lines,
    }


_HASH_COMMENT_EXTS = frozenset({".sh", ".bash", ".yaml", ".yml", ".toml"})


def _strip_slash_comments(text: str) -> str:
    """Strip `// ...` and `/* ... */` comments while preserving string literals."""
    out: List[str] = []
    i = 0
    n = len(text)
    state = 0  # 0=code, 1=block_comment, 2=line_comment, 3=dq, 4=sq, 5=backtick
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if state == 0:
            if ch == "/" and nxt == "*":
                state = 1
                out.append(" ")
                i += 2
                continue
            if ch == "/" and nxt == "/":
                state = 2
                i += 2
                continue
            if ch == '"':
                state = 3
                out.append(ch)
                i += 1
                continue
            if ch == "'":
                state = 4
                out.append(ch)
                i += 1
                continue
            if ch == "`":
                state = 5
                out.append(ch)
                i += 1
                continue
            out.append(ch)
            i += 1
        elif state == 1:
            if ch == "*" and nxt == "/":
                state = 0
                i += 2
            else:
                if ch == "\n":
                    out.append("\n")
                i += 1
        elif state == 2:
            if ch == "\n":
                state = 0
                out.append("\n")
            i += 1
        else:
            quote = '"' if state == 3 else ("'" if state == 4 else "`")
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                state = 0
            i += 1
    return "".join(out)


def _strip_non_python_comments(text: str, ext: str) -> str:
    """Strip comments for non-Python files so deleting comments cannot game `words` or `non_comment_loc`."""
    if ext in _HTML_EXTS:
        return _HTML_COMMENT_RE.sub("", text)
    if ext in _SLASH_COMMENT_EXTS:
        return _strip_slash_comments(text)
    if ext in _HASH_COMMENT_EXTS:
        kept: List[str] = []
        for ln in text.splitlines():
            s = ln.lstrip()
            if s.startswith("#"):
                continue
            # Strip inline ` # comment` outside quotes
            in_q: Optional[str] = None
            cut = len(ln)
            for idx, ch in enumerate(ln):
                if in_q is not None:
                    if ch == in_q and (idx == 0 or ln[idx - 1] != "\\"):
                        in_q = None
                elif ch in ('"', "'"):
                    in_q = ch
                elif ch == "#" and (idx == 0 or ln[idx - 1].isspace()):
                    cut = idx
                    break
            kept.append(ln[:cut])
        return "\n".join(kept)
    return text


def _count_non_comment_loc(text: str, ext: str, skip_lines: Optional[Set[int]] = None) -> int:
    cleaned = text if ext in _PY_EXTS else _strip_non_python_comments(text, ext)
    skip = skip_lines or set()
    loc = 0
    for idx, line in enumerate(cleaned.splitlines(), start=1):
        if idx in skip:
            continue
        s = line.strip()
        if not s:
            continue
        if ext in _PY_EXTS and s.startswith("#"):
            continue
        loc += 1
    return loc


def measure_complexity(text: str, *, filename: str = "target.py") -> Dict[str, Any]:
    """Measure language-aware functional complexity of code, prompts, HTML/CSS, or shaders."""
    src = str(text or "")
    ext = Path(filename or "target.py").suffix.lower() or ".py"
    is_py = ext in _PY_EXTS
    chars = len(src)

    if is_py:
        words = len(_WORD_RE.findall(src))
        pym = _python_ast_metrics(src)
        ast_nodes = int(pym["ast_nodes"])
        branches = int(pym["cyclomatic_branches"])
        syntax_ok = bool(pym["syntax_ok"])
        non_comment_loc = _count_non_comment_loc(src, ext, skip_lines=pym.get("skip_lines"))
        if syntax_ok:
            # Pure AST + cyclomatic complexity (excludes LOC so semicolon 1-liner packing has delta == 0)
            score = round(float(ast_nodes) + 3.0 * float(branches), 4)
        else:
            score = round(4.0 * float(non_comment_loc) + 0.5 * float(words), 4)
        return {
            "filename": filename,
            "is_python": True,
            "syntax_ok": syntax_ok,
            "ast_nodes": ast_nodes,
            "cyclomatic_branches": branches,
            "non_comment_loc": non_comment_loc,
            "words": words,
            "chars": chars,
            "score": score,
        }

    cleaned = _strip_non_python_comments(src, ext)
    words = len(_WORD_RE.findall(cleaned))
    non_comment_loc = _count_non_comment_loc(src, ext)
    score = round(float(words) + 2.0 * float(non_comment_loc), 4)
    return {
        "filename": filename,
        "is_python": False,
        "syntax_ok": True,
        "ast_nodes": None,
        "cyclomatic_branches": None,
        "non_comment_loc": non_comment_loc,
        "words": words,
        "chars": chars,
        "score": score,
    }


def compare_complexity(
    base_text: str,
    cand_text: str,
    *,
    filename: str = "target.py",
) -> Dict[str, Any]:
    """Compare baseline vs. candidate functional complexity and report simplification / bloat ratios."""
    base = measure_complexity(base_text, filename=filename)
    cand = measure_complexity(cand_text, filename=filename)
    delta_score = round(float(cand["score"]) - float(base["score"]), 4)
    if base["ast_nodes"] is not None and cand["ast_nodes"] is not None:
        delta_ast_nodes = int(cand["ast_nodes"]) - int(base["ast_nodes"])
        delta_branches = int(cand["cyclomatic_branches"]) - int(base["cyclomatic_branches"])
    else:
        delta_ast_nodes = 0
        delta_branches = 0
    delta_loc = int(cand["non_comment_loc"]) - int(base["non_comment_loc"])
    delta_words = int(cand["words"]) - int(base["words"])
    delta_chars = int(cand["chars"]) - int(base["chars"])
    simpler = bool(cand["syntax_ok"] and delta_score < 0.0)
    bloat_ratio = round(float(cand["score"]) / max(float(base["score"]), 1.0), 6)
    return {
        "filename": filename,
        "base": base,
        "cand": cand,
        "delta_score": delta_score,
        "delta_ast_nodes": delta_ast_nodes,
        "delta_branches": delta_branches,
        "delta_loc": delta_loc,
        "delta_words": delta_words,
        "delta_chars": delta_chars,
        "simpler": simpler,
        "bloat_ratio": bloat_ratio,
    }


def _estimate_diff_se(xa: List[float], xb: List[float], sign: float) -> float:
    na, nb = len(xa), len(xb)
    if na == nb and na >= 2:
        diffs = [sign * (y - x) for x, y in zip(xa, xb)]
        sd = statistics.stdev(diffs)
        if sd > 0.0:
            return sd / math.sqrt(float(na))
    va = statistics.variance(xa) if na > 1 else 0.0
    vb = statistics.variance(xb) if nb > 1 else 0.0
    if va > 0.0 or vb > 0.0:
        return math.sqrt(va / max(1, na) + vb / max(1, nb))
    return 0.0


def parsimony_decision(
    base_vals: Sequence[float],
    cand_vals: Sequence[float],
    *,
    base_text: str,
    cand_text: str,
    direction: str = "minimize",
    base_margin: float = 0.0,
    tie_epsilon: Optional[float] = None,
    bloat_penalty_per_100: Optional[float] = None,
    rel_tie_epsilon: float = 0.005,
    rel_bloat_penalty_per_100: float = 0.002,
    filename: str = "target.py",
    alpha: float = 0.05,
    paired: Optional[bool] = None,
) -> Dict[str, Any]:
    """Apply the code-enforced Karpathy Occam / Parsimony Ratchet to a candidate comparison.

    When `tie_epsilon` / `bloat_penalty_per_100` are omitted (`None`), scales automatically relative to
    `abs(base_mean)` without a floor exceeding tiny non-zero scales. Multi-seed `keep_simpler` promotions
    are gated by formal Student-t TOST non-inferiority (`non_inferior=True`), and syntax-broken Python
    candidates always fail closed (`decision='discard'`).
    """
    if direction not in ("minimize", "maximize"):
        raise ValueError("direction must be 'minimize' or 'maximize'")
    xa = _check_finite_vals(base_vals, "base_vals")
    xb = _check_finite_vals(cand_vals, "cand_vals")
    if not xa or not xb:
        raise ValueError("base_vals and cand_vals must be non-empty")
    bm = float(base_margin)
    if bm < 0.0 or not math.isfinite(bm):
        raise ValueError("base_margin must be finite and >= 0")

    sign = 1.0 if direction == "maximize" else -1.0
    base_mean = statistics.fmean(xa)
    cand_mean = statistics.fmean(xb)
    signed_gain = sign * (cand_mean - base_mean)
    se = _estimate_diff_se(xa, xb, sign)
    abs_base = abs(base_mean)
    # Preserve exact scale-relativity for tiny non-zero scales (e.g. 1e-9 MSE) instead of flooring at 1e-6
    scale_ref = abs_base if abs_base > 0.0 else (se if se > 0.0 else 1e-6)

    if tie_epsilon is None:
        te = float(rel_tie_epsilon) * scale_ref
    else:
        te = float(tie_epsilon)
        if te < 0.0 or not math.isfinite(te):
            raise ValueError("tie_epsilon must be finite and >= 0")

    if bloat_penalty_per_100 is None:
        bp = float(rel_bloat_penalty_per_100) * scale_ref
    else:
        bp = float(bloat_penalty_per_100)
        if bp < 0.0 or not math.isfinite(bp):
            raise ValueError("bloat_penalty_per_100 must be finite and >= 0")

    comp = compare_complexity(base_text, cand_text, filename=filename)
    delta_score = float(comp["delta_score"])
    bloat_surcharge = (delta_score / 100.0) * bp if delta_score > 0.0 else 0.0
    effective_margin = bm + bloat_surcharge
    tost_res: Optional[Dict[str, Any]] = None

    # Fail closed on syntax-broken candidate Python source (RT-P1-22: NEVER keep_simpler on SyntaxError!)
    if not comp["cand"]["syntax_ok"]:
        return {
            "ok": True,
            "decision": "discard",
            "keep": False,
            "reason": "candidate Python source failed syntax check (syntax_ok=False); rejecting fail-closed",
            "direction": direction,
            "signed_gain": round(signed_gain, 8),
            "base_mean": round(base_mean, 8),
            "cand_mean": round(cand_mean, 8),
            "se": round(se, 8),
            "base_margin": round(bm, 8),
            "bloat_surcharge": round(bloat_surcharge, 8),
            "effective_margin": round(effective_margin, 8),
            "tie_epsilon": te,
            "bloat_penalty_per_100": bp,
            "tost": None,
            "complexity": comp,
        }

    # Never classify a statistically significant regression (<-2 * SE) as a tie!
    sig_regression = (se > 0.0 and signed_gain < -2.0 * se)
    if signed_gain < -te or sig_regression:
        decision = "discard"
        keep = False
        if sig_regression and signed_gain >= -te:
            reason = f"metric regressed significantly ({signed_gain:+.6g} < -2*SE={-2.0 * se:.6g})"
        else:
            reason = f"metric regressed ({signed_gain:+.6g} < -{te:g})"
    elif abs(signed_gain) <= te:
        if comp["simpler"]:
            use_paired = (len(xa) == len(xb) and len(xa) >= 2) if paired is None else bool(paired)
            if (len(xa) >= 2 or len(xb) >= 2) and se > 0.0 and te > 0.0:
                from .decide import non_inferiority_test

                tost_res = non_inferiority_test(
                    xa, xb, margin=te, alpha=alpha, paired=use_paired, direction=direction
                )
                if tost_res["non_inferior"]:
                    decision = "keep_simpler"
                    keep = True
                    reason = (
                        f"Occam auto-keep (TOST non-inferior p={tost_res['p_lower']:.4g} < {alpha:g}): "
                        f"metric tied ({signed_gain:+.6g} within +/-{te:g}) while reducing complexity by {delta_score:+.2f}"
                    )
                else:
                    decision = "inconclusive"
                    keep = False
                    reason = (
                        f"Occam auto-keep blocked by TOST non-inferiority gate "
                        f"(p_lower={tost_res['p_lower']:.4g} >= {alpha:g}; noisy panel cannot rule out regression beyond -{te:g})"
                    )
            else:
                decision = "keep_simpler"
                keep = True
                reason = (
                    f"Occam auto-keep: metric tied ({signed_gain:+.6g} within +/-{te:g}) "
                    f"while reducing complexity by {delta_score:+.2f}"
                )
        elif delta_score > 0.0:
            decision = "reject_bloat"
            keep = False
            reason = (
                f"metric tied ({signed_gain:+.6g} within +/-{te:g}) "
                f"while increasing complexity by {delta_score:+.2f}"
            )
        else:
            decision = "inconclusive"
            keep = False
            reason = f"metric tied ({signed_gain:+.6g}) with unchanged complexity"
    else:
        if signed_gain > effective_margin:
            decision = "keep"
            keep = True
            reason = (
                f"gain ({signed_gain:+.6g}) clears complexity-adjusted margin ({effective_margin:.6g})"
            )
        elif delta_score > 0.0:
            decision = "reject_bloat"
            keep = False
            reason = (
                f"gain ({signed_gain:+.6g}) failed bloat-scaled margin ({effective_margin:.6g}; "
                f"base_margin={bm:.6g}, surcharge={bloat_surcharge:.6g}, delta_complexity={delta_score:+.2f})"
            )
        else:
            decision = "inconclusive"
            keep = False
            reason = f"gain ({signed_gain:+.6g}) below required margin ({effective_margin:.6g})"

    return {
        "ok": True,
        "decision": decision,
        "keep": keep,
        "reason": reason,
        "direction": direction,
        "signed_gain": round(signed_gain, 8),
        "base_mean": round(base_mean, 8),
        "cand_mean": round(cand_mean, 8),
        "se": round(se, 8),
        "base_margin": round(bm, 8),
        "bloat_surcharge": round(bloat_surcharge, 8),
        "effective_margin": round(effective_margin, 8),
        "tie_epsilon": te if te < 1e-6 else round(te, 8),
        "bloat_penalty_per_100": bp if bp < 1e-6 else round(bp, 8),
        "tost": tost_res,
        "complexity": comp,
    }
