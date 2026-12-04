"""Code-Enforced Karpathy Occam / Parsimony Ratchet (`nnharness.parsimony`, Python 3.8+, stdlib only).

Measures language-aware complexity (exact Python AST nodes + cyclomatic branches + non-comment LOC,
or non-comment LOC + words + chars for Markdown/HTML/text/C/CUDA/JS) and applies:
1. Occam Auto-Keep (`keep_simpler`): statistically tied metrics with strictly lower complexity win.
2. Bloat-Scaled Margin (`reject_bloat`): complexity growth raises the required metric improvement
   bar, rejecting micro-gains from bloated rewrites.
"""
from __future__ import annotations

import ast
import math
import re
import statistics
from pathlib import Path
from typing import Any, Dict, List, Sequence

_PY_EXTS = frozenset({".py", ".pyi", ".pyw"})
_SLASH_COMMENT_EXTS = frozenset({".c", ".cc", ".cpp", ".h", ".hpp", ".cu", ".cuh", ".js", ".ts", ".jsx", ".tsx", ".css", ".java", ".go", ".rs"})
_HTML_EXTS = frozenset({".html", ".htm", ".xml", ".svg", ".md", ".markdown"})
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_WORD_RE = re.compile(r"\S+")


def _check_finite_vals(vals: Sequence[float], label: str) -> List[float]:
    out: List[float] = []
    for v in vals:
        fv = float(v)
        if not math.isfinite(fv):
            raise ValueError(f"{label} contains non-finite value: {v!r}")
        out.append(fv)
    return out


def _count_non_comment_loc(text: str, ext: str) -> int:
    cleaned = text
    if ext in _HTML_EXTS:
        cleaned = _HTML_COMMENT_RE.sub("", cleaned)
    elif ext in _SLASH_COMMENT_EXTS:
        cleaned = _BLOCK_COMMENT_RE.sub("", cleaned)

    loc = 0
    for line in cleaned.splitlines():
        s = line.strip()
        if not s:
            continue
        if ext in _PY_EXTS or ext in (".sh", ".bash", ".yaml", ".yml", ".toml"):
            if s.startswith("#"):
                continue
        elif ext in _SLASH_COMMENT_EXTS:
            if s.startswith("//"):
                continue
        loc += 1
    return loc


def _python_ast_metrics(text: str) -> Dict[str, Any]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {"syntax_ok": False, "ast_nodes": 0, "cyclomatic_branches": 0}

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
    for node in ast.walk(tree):
        nodes += 1
        if isinstance(node, branch_types):
            branches += 1
        elif isinstance(node, ast.BoolOp):
            branches += max(0, len(node.values) - 1)
    return {"syntax_ok": True, "ast_nodes": nodes, "cyclomatic_branches": branches}


def measure_complexity(text: str, *, filename: str = "target.py") -> Dict[str, Any]:
    """Measure language-aware structural complexity of code, prompts, HTML/CSS, or shaders."""
    src = str(text or "")
    ext = Path(filename or "target.py").suffix.lower() or ".py"
    is_py = ext in _PY_EXTS
    non_comment_loc = _count_non_comment_loc(src, ext)
    words = len(_WORD_RE.findall(src))
    chars = len(src)

    if is_py:
        pym = _python_ast_metrics(src)
        ast_nodes = int(pym["ast_nodes"])
        branches = int(pym["cyclomatic_branches"])
        syntax_ok = bool(pym["syntax_ok"])
        if syntax_ok:
            score = round(float(ast_nodes) + 3.0 * float(branches) + 0.5 * float(non_comment_loc), 4)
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
    """Compare baseline vs. candidate complexity and report simplification / bloat ratios."""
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
    simpler = bool(delta_score < 0.0)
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


def parsimony_decision(
    base_vals: Sequence[float],
    cand_vals: Sequence[float],
    *,
    base_text: str,
    cand_text: str,
    direction: str = "minimize",
    base_margin: float = 0.0,
    tie_epsilon: float = 0.005,
    bloat_penalty_per_100: float = 0.002,
    filename: str = "target.py",
) -> Dict[str, Any]:
    """Apply the code-enforced Karpathy Occam / Parsimony Ratchet to a candidate comparison.

    Decisions:
      - `keep_simpler`: statistically/practically tied (`|gain| <= tie_epsilon`) AND simpler (`delta_score < 0`)
      - `keep`: positive gain exceeding complexity-adjusted margin (`base_margin + bloat_surcharge`)
      - `reject_bloat`: complexity grew (`delta_score > 0`) and gain failed to justify bloat surcharge
      - `discard`: clear regression (`gain < -tie_epsilon`)
      - `inconclusive`: non-regressing without meeting keep or simplification criteria
    """
    if direction not in ("minimize", "maximize"):
        raise ValueError("direction must be 'minimize' or 'maximize'")
    xa = _check_finite_vals(base_vals, "base_vals")
    xb = _check_finite_vals(cand_vals, "cand_vals")
    if not xa or not xb:
        raise ValueError("base_vals and cand_vals must be non-empty")
    bm = float(base_margin)
    te = float(tie_epsilon)
    bp = float(bloat_penalty_per_100)
    if bm < 0.0 or not math.isfinite(bm):
        raise ValueError("base_margin must be finite and >= 0")
    if te < 0.0 or not math.isfinite(te):
        raise ValueError("tie_epsilon must be finite and >= 0")
    if bp < 0.0 or not math.isfinite(bp):
        raise ValueError("bloat_penalty_per_100 must be finite and >= 0")

    sign = 1.0 if direction == "maximize" else -1.0
    base_mean = statistics.fmean(xa)
    cand_mean = statistics.fmean(xb)
    signed_gain = sign * (cand_mean - base_mean)

    comp = compare_complexity(base_text, cand_text, filename=filename)
    delta_score = float(comp["delta_score"])
    bloat_surcharge = (delta_score / 100.0) * bp if delta_score > 0.0 else 0.0
    effective_margin = bm + bloat_surcharge

    if signed_gain < -te:
        decision = "discard"
        keep = False
        reason = f"metric regressed ({signed_gain:+.6g} < -{te:g})"
    elif abs(signed_gain) <= te:
        if comp["simpler"]:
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
        "base_margin": round(bm, 8),
        "bloat_surcharge": round(bloat_surcharge, 8),
        "effective_margin": round(effective_margin, 8),
        "tie_epsilon": te,
        "bloat_penalty_per_100": bp,
        "complexity": comp,
    }
