"""Safe pure-stdlib SQL-like experiment query & filter DSL (`nnharness.query`).

Zero `eval()` / zero SQL injection: uses an explicit lexer + bounded recursive-descent parser
inspired by MLflow 3 `search_runs` & Trackio `query`.

Examples:
    metrics.val/loss < 1.8 and state == 'completed' order by metrics.val/loss asc limit 10
    config.lr <= 3e-4 and (tags.arch in ('transformer', 'moe') or name contains 'norm')
    independently_scored == true and constraints_ok != false order by duration_s asc
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ._common import is_finite_real, is_reparse_or_symlink, load_config_fast, safe_json_loads
from ._scrub import scrub_obj

SCHEMA_QUERY_RESULT = "nnharness.query_result/v1"
_MAX_TOKENS = 512
_MAX_DEPTH = 32


class QuerySyntaxError(ValueError):
    """Raised when a query expression is malformed, too deep, or exceeds safety bounds."""


_TOKEN_SPEC: Sequence[Tuple[str, str]] = (
    ("WS", r"[ \t\r\n]+"),
    ("OP2", r"==|!=|<>|<=|>="),
    ("OP1", r"[=<>(),]"),
    ("STRING", r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\""),
    ("NUMBER", r"-?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?"),
    ("IDENT", r"[A-Za-z_][A-Za-z0-9_./:-]*"),
)
_TOKEN_RE = re.compile("|".join(f"(?P<{name}>{pat})" for name, pat in _TOKEN_SPEC))

_KEYWORDS = frozenset({
    "AND", "OR", "NOT", "IN", "CONTAINS", "STARTSWITH", "ENDSWITH",
    "IS", "TRUE", "FALSE", "NULL", "NONE", "ORDER", "BY", "ASC", "DESC", "LIMIT",
})


def _unescape_string(raw: str) -> str:
    body = raw[1:-1]
    out: List[str] = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            out.append({"n": "\n", "t": "\t", "r": "\r"}.get(nxt, nxt))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def tokenize_query(expr: str) -> List[Tuple[str, Any]]:
    if not isinstance(expr, str):
        raise QuerySyntaxError("query expression must be a string")
    if len(expr) > 8192:
        raise QuerySyntaxError("query expression exceeds 8192-character safety limit")
    tokens: List[Tuple[str, Any]] = []
    pos = 0
    n = len(expr)
    while pos < n:
        m = _TOKEN_RE.match(expr, pos)
        if not m:
            raise QuerySyntaxError(f"unexpected character {expr[pos]!r} at offset {pos}")
        kind = m.lastgroup or ""
        text = m.group(0)
        pos = m.end()
        if kind == "WS":
            continue
        if kind == "STRING":
            tokens.append(("LITERAL", _unescape_string(text)))
        elif kind == "NUMBER":
            val = float(text) if ("." in text or "e" in text or "E" in text) else int(text)
            tokens.append(("LITERAL", val))
        elif kind == "IDENT":
            up = text.upper()
            if up in ("TRUE", "FALSE"):
                tokens.append(("LITERAL", up == "TRUE"))
            elif up in ("NULL", "NONE"):
                tokens.append(("LITERAL", None))
            elif up in _KEYWORDS:
                tokens.append((up, up))
            else:
                tokens.append(("IDENT", text))
        else:
            tokens.append((text, text))
        if len(tokens) > _MAX_TOKENS:
            raise QuerySyntaxError(f"query exceeds maximum {_MAX_TOKENS} tokens")
    return tokens


class _Parser:
    def __init__(self, tokens: List[Tuple[str, Any]]) -> None:
        self.tokens = tokens
        self.pos = 0

    def peek(self, offset: int = 0) -> Optional[Tuple[str, Any]]:
        idx = self.pos + offset
        return self.tokens[idx] if idx < len(self.tokens) else None

    def consume(self, expected: Optional[str] = None) -> Tuple[str, Any]:
        tok = self.peek()
        if tok is None:
            raise QuerySyntaxError(f"unexpected end of query (expected {expected or 'token'})")
        if expected is not None and tok[0] != expected:
            raise QuerySyntaxError(f"expected {expected!r}, got {tok[0]!r}")
        self.pos += 1
        return tok

    def parse(self) -> Dict[str, Any]:
        ast_node: Optional[Dict[str, Any]] = None
        order_by: Optional[Tuple[str, str]] = None
        limit: Optional[int] = None

        tok = self.peek()
        if tok is not None and tok[0] not in ("ORDER", "LIMIT"):
            ast_node = self._parse_or(0)

        tok = self.peek()
        if tok is not None and tok[0] == "ORDER":
            self.consume("ORDER")
            self.consume("BY")
            field_tok = self.consume("IDENT")
            direction = "asc"
            nxt = self.peek()
            if nxt is not None and nxt[0] in ("ASC", "DESC"):
                direction = self.consume()[0].lower()
            order_by = (str(field_tok[1]), direction)

        tok = self.peek()
        if tok is not None and tok[0] == "LIMIT":
            self.consume("LIMIT")
            lim_tok = self.consume("LITERAL")
            if not isinstance(lim_tok[1], int) or isinstance(lim_tok[1], bool) or lim_tok[1] < 0:
                raise QuerySyntaxError("LIMIT must be a non-negative integer")
            limit = int(lim_tok[1])

        if self.peek() is not None:
            raise QuerySyntaxError(f"unexpected trailing token {self.peek()!r}")
        return {"filter": ast_node, "order_by": order_by, "limit": limit}

    def _parse_or(self, depth: int) -> Dict[str, Any]:
        if depth > _MAX_DEPTH:
            raise QuerySyntaxError("query nesting exceeds safety depth")
        node = self._parse_and(depth + 1)
        while self.peek() is not None and self.peek()[0] == "OR":  # type: ignore[index]
            self.consume("OR")
            rhs = self._parse_and(depth + 1)
            node = {"kind": "or", "left": node, "right": rhs}
        return node

    def _parse_and(self, depth: int) -> Dict[str, Any]:
        if depth > _MAX_DEPTH:
            raise QuerySyntaxError("query nesting exceeds safety depth")
        node = self._parse_not(depth + 1)
        while self.peek() is not None and self.peek()[0] == "AND":  # type: ignore[index]
            self.consume("AND")
            rhs = self._parse_not(depth + 1)
            node = {"kind": "and", "left": node, "right": rhs}
        return node

    def _parse_not(self, depth: int) -> Dict[str, Any]:
        if depth > _MAX_DEPTH:
            raise QuerySyntaxError("query nesting exceeds safety depth")
        if self.peek() is not None and self.peek()[0] == "NOT":  # type: ignore[index]
            self.consume("NOT")
            return {"kind": "not", "expr": self._parse_not(depth + 1)}
        return self._parse_primary(depth + 1)

    def _parse_primary(self, depth: int) -> Dict[str, Any]:
        if depth > _MAX_DEPTH:
            raise QuerySyntaxError("query nesting exceeds safety depth")
        tok = self.peek()
        if tok is None:
            raise QuerySyntaxError("unexpected end of expression")
        if tok[0] == "(":
            self.consume("(")
            inner = self._parse_or(depth + 1)
            self.consume(")")
            return inner
        if tok[0] != "IDENT":
            raise QuerySyntaxError(f"expected field name, got {tok!r}")
        field = str(self.consume("IDENT")[1])
        op_tok = self.peek()
        if op_tok is None:
            return {"kind": "truthy", "field": field}

        # Support multi-word operators `NOT IN`, `IS NOT`
        op = ""
        if op_tok[0] in ("==", "=", "!=", "<>", "<", "<=", ">", ">=", "IN", "CONTAINS", "STARTSWITH", "ENDSWITH"):
            op = str(self.consume()[0])
            if op == "=":
                op = "=="
            elif op == "<>":
                op = "!="
        elif op_tok[0] == "NOT" and self.peek(1) is not None and self.peek(1)[0] == "IN":  # type: ignore[index]
            self.consume("NOT")
            self.consume("IN")
            op = "NOT IN"
        elif op_tok[0] == "IS":
            self.consume("IS")
            if self.peek() is not None and self.peek()[0] == "NOT":  # type: ignore[index]
                self.consume("NOT")
                op = "IS NOT"
            else:
                op = "IS"
        else:
            return {"kind": "truthy", "field": field}

        if op in ("IN", "NOT IN"):
            self.consume("(")
            vals: List[Any] = []
            if self.peek() is not None and self.peek()[0] != ")":  # type: ignore[index]
                while True:
                    vt = self.consume()
                    if vt[0] not in ("LITERAL", "IDENT"):
                        raise QuerySyntaxError(f"expected literal inside IN list, got {vt!r}")
                    vals.append(vt[1])
                    if self.peek() is not None and self.peek()[0] == ",":  # type: ignore[index]
                        self.consume(",")
                    else:
                        break
            self.consume(")")
            return {"kind": "cmp", "field": field, "op": op, "value": vals}

        val_tok = self.consume()
        if val_tok[0] not in ("LITERAL", "IDENT"):
            raise QuerySyntaxError(f"expected literal value after {op!r}, got {val_tok!r}")
        return {"kind": "cmp", "field": field, "op": op, "value": val_tok[1]}


def parse_query(expr: str) -> Dict[str, Any]:
    """Parse a filter/sort/limit query expression into an AST dict (no `eval()`)."""
    tokens = tokenize_query(expr or "")
    if not tokens:
        return {"filter": None, "order_by": None, "limit": None}
    return _Parser(tokens).parse()


def _lookup_dotted(obj: Dict[str, Any], key: str) -> Any:
    if key in obj:
        return obj[key]
    if "/" in key and key.replace("/", "_") in obj:
        return obj[key.replace("/", "_")]
    if "_" in key and key.replace("_", "/") in obj:
        return obj[key.replace("_", "/")]
    return None


def resolve_field(row: Dict[str, Any], field: str) -> Any:
    """Resolve `metrics.val/loss`, `config.lr`, `tags.arch`, or shorthand fields cleanly."""
    if not isinstance(row, dict):
        return None
    if field in row:
        return row[field]
    aliases = {
        "score": "metric_value",
        "metric": "metric_value",
        "val": "metric_value",
        "vram": "vram_gb",
        "duration": "duration_s",
    }
    if field in aliases and aliases[field] in row:
        return row[aliases[field]]

    if "." in field:
        head, tail = field.split(".", 1)
        if head in ("metrics", "metric", "m"):
            md = row.get("metrics")
            if isinstance(md, dict):
                v = _lookup_dotted(md, tail)
                if v is not None:
                    return v
            if row.get("metric_name") in (tail, tail.replace("_", "/"), tail.replace("/", "_")):
                return row.get("metric_value")
            return None
        if head in ("config", "cfg", "params", "param", "p"):
            cd = row.get("config")
            return _lookup_dotted(cd, tail) if isinstance(cd, dict) else None
        if head in ("tags", "tag", "t"):
            td = row.get("tags")
            return _lookup_dotted(td, tail) if isinstance(td, dict) else None
        # General nested dict walk
        cur: Any = row
        for part in field.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return None
        return cur

    # Shorthand fallback: search metrics -> config -> tags
    for bucket in ("metrics", "config", "tags"):
        bd = row.get(bucket)
        if isinstance(bd, dict):
            v = _lookup_dotted(bd, field)
            if v is not None:
                return v
    return None


def _eval_cmp(lhs: Any, op: str, rhs: Any) -> bool:
    if op == "IS":
        return lhs is rhs if rhs is None or isinstance(rhs, bool) else lhs == rhs
    if op == "IS NOT":
        return not _eval_cmp(lhs, "IS", rhs)
    if op == "IN":
        return any(_eval_cmp(lhs, "==", el) for el in (rhs or ()))
    if op == "NOT IN":
        return not _eval_cmp(lhs, "IN", rhs)
    if op == "CONTAINS":
        if lhs is None:
            return False
        if isinstance(lhs, (list, tuple, set)):
            return rhs in lhs
        return str(rhs).lower() in str(lhs).lower()
    if op == "STARTSWITH":
        return lhs is not None and str(lhs).lower().startswith(str(rhs).lower())
    if op == "ENDSWITH":
        return lhs is not None and str(lhs).lower().endswith(str(rhs).lower())
    if op == "==":
        if is_finite_real(lhs) and is_finite_real(rhs):
            return abs(float(lhs) - float(rhs)) <= 1e-12
        return lhs == rhs
    if op == "!=":
        return not _eval_cmp(lhs, "==", rhs)
    # Ordering ops
    if lhs is None or rhs is None:
        return False
    if is_finite_real(lhs) and is_finite_real(rhs):
        a, b = float(lhs), float(rhs)
    elif isinstance(lhs, str) and isinstance(rhs, str):
        a, b = lhs, rhs  # type: ignore[assignment]
    else:
        return False
    if op == "<":
        return a < b
    if op == "<=":
        return a <= b
    if op == ">":
        return a > b
    if op == ">=":
        return a >= b
    return False


def eval_ast(node: Optional[Dict[str, Any]], row: Dict[str, Any]) -> bool:
    if node is None:
        return True
    kind = node.get("kind")
    if kind == "and":
        return eval_ast(node["left"], row) and eval_ast(node["right"], row)
    if kind == "or":
        return eval_ast(node["left"], row) or eval_ast(node["right"], row)
    if kind == "not":
        return not eval_ast(node["expr"], row)
    if kind == "truthy":
        return bool(resolve_field(row, node["field"]))
    if kind == "cmp":
        return _eval_cmp(resolve_field(row, node["field"]), node["op"], node["value"])
    return False


def _enrich_runs_for_query(root: Path, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Collect read-only run summaries enriched with `config.json` and `result.json`/`heartbeat.json` metrics."""
    from . import mcp_server

    base_runs = mcp_server.collect_runs(root, cfg)
    runs_dir = mcp_server._resolve_runs_dir(root, cfg)
    enriched: List[Dict[str, Any]] = []
    for row in base_runs:
        item = dict(row)
        rid = str(item.get("run_id") or "")
        rdir = runs_dir / rid
        cfg_d: Dict[str, Any] = {}
        metrics_d: Dict[str, Any] = {}
        if rdir.is_dir() and not is_reparse_or_symlink(rdir):
            cp = rdir / "config.json"
            if cp.is_file() and not is_reparse_or_symlink(cp):
                try:
                    loaded = safe_json_loads(cp.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(loaded, dict):
                        cfg_d = loaded
                except (OSError, ValueError):
                    pass
            for mfile in ("result.json", "heartbeat.json", "score.json"):
                mp = rdir / mfile
                if mp.is_file() and not is_reparse_or_symlink(mp):
                    try:
                        loaded = safe_json_loads(mp.read_text(encoding="utf-8", errors="replace"))
                        if isinstance(loaded, dict):
                            src = loaded.get("metrics") or loaded.get("latest") or loaded.get("extra") or {}
                            if isinstance(src, dict):
                                for mk, mv in src.items():
                                    if is_finite_real(mv):
                                        metrics_d[str(mk)] = float(mv)
                            if mfile == "score.json" and is_finite_real(loaded.get("value")) and isinstance(loaded.get("metric"), str):
                                metrics_d[loaded["metric"]] = float(loaded["value"])
                    except (OSError, ValueError):
                        pass
        if item.get("metric_name") and is_finite_real(item.get("metric_value")):
            metrics_d[str(item["metric_name"])] = float(item["metric_value"])
        item["config"] = scrub_obj(cfg_d, cfg=cfg, redact_paths=False)
        item["metrics"] = metrics_d
        if "mfu" in metrics_d and "mfu" not in item:
            item["mfu"] = metrics_d["mfu"]
        enriched.append(item)
    return enriched


def query_runs(
    root: Optional[Path] = None,
    expr: str = "",
    *,
    cfg: Optional[Dict[str, Any]] = None,
    runs: Optional[Sequence[Dict[str, Any]]] = None,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    """Filter, sort, and limit runs using the safe SQL-like query DSL."""
    parsed = parse_query(expr)
    if runs is not None:
        pool = [dict(r) for r in runs if isinstance(r, dict)]
        eff_cfg = cfg or {}
    else:
        rpath = Path(root or ".").resolve()
        eff_cfg = cfg if isinstance(cfg, dict) else load_config_fast(rpath)
        pool = _enrich_runs_for_query(rpath, eff_cfg)

    matched = [r for r in pool if eval_ast(parsed["filter"], r)]

    order_by = parsed["order_by"]
    if order_by is not None:
        ofield, odir = order_by
        reverse = odir == "desc"

        def _sort_key(row: Dict[str, Any]) -> Tuple[int, float, str]:
            val = resolve_field(row, ofield)
            if val is None:
                return (1, 0.0, "")
            if is_finite_real(val):
                fv = float(val)
                return (0, -fv if reverse else fv, "")
            return (0, 0.0, str(val).lower())

        if order_by[1] == "desc" and any(isinstance(resolve_field(r, ofield), str) for r in matched):
            non_null = [r for r in matched if resolve_field(r, ofield) is not None]
            nulls = [r for r in matched if resolve_field(r, ofield) is None]
            non_null.sort(key=lambda r: str(resolve_field(r, ofield)).lower(), reverse=True)
            matched = non_null + nulls
        else:
            matched.sort(key=_sort_key)

    eff_limit = limit if limit is not None else parsed["limit"]
    if eff_limit is not None and eff_limit >= 0:
        matched = matched[: int(eff_limit)]

    return {
        "schema": SCHEMA_QUERY_RESULT,
        "ok": True,
        "expr": expr,
        "total_scanned": len(pool),
        "matched": len(matched),
        "total_matched": len(matched),
        "order_by": list(order_by) if order_by else None,
        "limit": eff_limit,
        "runs": scrub_obj(matched, cfg=eff_cfg, redact_paths=False),
    }


def _format_table(res: Dict[str, Any]) -> str:
    rows = res.get("runs") or []
    hdr = f"Query matched {res['matched']}/{res['total_scanned']} run(s)"
    if res.get("expr"):
        hdr += f" [{res['expr']}]"
    lines = [hdr]
    if not rows:
        return hdr + "\n(no matching runs)"
    lines.append(f"{'RUN_ID':<32} {'STATE':<10} {'METRIC':>12} {'SRC':<9} {'SEED':>5} {'DUR(s)':>8}")
    lines.append("-" * 82)
    for r in rows:
        mv = r.get("metric_value")
        mv_s = f"{float(mv):.5f}" if is_finite_real(mv) else "-"
        dur = r.get("duration_s")
        dur_s = f"{float(dur):.1f}" if is_finite_real(dur) else "-"
        sd = str(r.get("seed")) if r.get("seed") is not None else "-"
        lines.append(
            f"{str(r.get('run_id', ''))[:32]:<32} {str(r.get('state', ''))[:10]:<10} "
            f"{mv_s:>12} {str(r.get('metric_source') or '-')[:9]:<9} {sd:>5} {dur_s:>8}"
        )
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    prog = os.environ.get("NN_PROG") or "nn query"
    ap = argparse.ArgumentParser(
        prog=prog,
        description="Safe SQL-like run filter & sort query DSL (pure stdlib, zero eval).",
    )
    ap.add_argument("expr", nargs="*", help="Filter expression, e.g. \"metrics.val_loss < 1.8 and state == 'completed' order by metric asc limit 10\"")
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--limit", type=int, default=None, help="Override max matching runs returned")
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    args = ap.parse_args(argv)
    expr_str = " ".join(args.expr).strip()
    try:
        res = query_runs(Path(args.root), expr_str, limit=args.limit)
    except QuerySyntaxError as exc:
        err = {"schema": SCHEMA_QUERY_RESULT, "ok": False, "error": str(exc), "expr": expr_str}
        if args.json:
            print(json.dumps(err, indent=2))
        else:
            print(f"query syntax error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(_format_table(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
