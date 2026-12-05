"""Safe pure-stdlib SQL-like experiment query, SQLite planner, `GROUP BY` & tidy export (`nnharness.query`).

Zero `eval()` / zero SQL injection: uses an explicit lexer + bounded recursive-descent parser
inspired by MLflow 3 `search_runs` & Trackio `query`.

When `runs/metrics.sqlite` exists and is fresh (or after lazy read-through sync via
`sync_sqlite=True`), indexed queries execute directly via parameterized SQLite (`WHERE`,
`ORDER BY`, `LIMIT`, `OFFSET`) with automatic fallback to disk JSON scan for nested fields or
unindexed runs — preserving 100% read-path parity with JSON ground truth.

Examples:
    metrics.val/loss < 1.8 and state == 'completed' order by metrics.val/loss asc limit 10
    config.lr <= 3e-4 and (tags.arch in ('transformer', 'moe') or name contains 'norm')
    independently_scored == true and constraints_ok != false order by duration_s asc offset 5
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import statistics
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from ._common import is_finite_real, is_reparse_or_symlink, load_config_fast, safe_json_loads
from ._scrub import scrub_obj

SCHEMA_QUERY_RESULT = "nnharness.query_result/v1"
_MAX_TOKENS = 512
_MAX_DEPTH = 32
_FINGERPRINT_FILES = frozenset({"manifest.json", "metrics.jsonl", "score.json", "result.json", "exit.json", "config.json"})
_RUN_MARKER_FILES = frozenset({"manifest.json", "metrics.jsonl", "score.json", "result.json"})
_FAST_STALENESS_DIR_THRESHOLD = 64
_VALID_STALENESS_MODES = frozenset({"auto", "fast", "strict"})

_CORE_EXPORT_COLUMNS: Tuple[str, ...] = (
    "run_id",
    "name",
    "state",
    "seed",
    "metric_name",
    "metric_value",
    "metric_source",
    "independently_scored",
    "trainer_reported_value",
    "discrepancy",
    "constraints_ok",
    "duration_s",
    "vram_gb",
    "commit",
    "source_hash",
    "created_at",
    "created_ts",
    "export_ok",
)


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
    "IS", "TRUE", "FALSE", "NULL", "NONE", "ORDER", "BY", "ASC", "DESC", "LIMIT", "OFFSET",
})

# Indexed SQLite column map: field_name -> (sql_expr, col_type in {"text", "num", "bool"})
_SQL_COLUMN_MAP: Dict[str, Tuple[str, str]] = {
    "run_id": ("r.run_id", "text"),
    "name": ("r.name", "text"),
    "state": ("r.state", "text"),
    "seed": ("r.seed", "num"),
    "metric_name": ("r.metric_name", "text"),
    "metric_value": ("COALESCE(r.verified_score, r.trainer_value)", "num"),
    "score": ("COALESCE(r.verified_score, r.trainer_value)", "num"),
    "metric": ("COALESCE(r.verified_score, r.trainer_value)", "num"),
    "val": ("COALESCE(r.verified_score, r.trainer_value)", "num"),
    "metric_source": (
        "CASE WHEN r.verified_score IS NOT NULL THEN 'evaluator' "
        "WHEN r.trainer_value IS NOT NULL THEN 'trainer' ELSE NULL END",
        "text",
    ),
    "independently_scored": ("r.independently_scored", "bool"),
    "trainer_reported_value": ("r.trainer_value", "num"),
    "trainer_value": ("r.trainer_value", "num"),
    "discrepancy": ("r.discrepancy", "num"),
    "constraints_ok": ("r.constraints_ok", "bool"),
    "duration_s": ("r.duration_s", "num"),
    "duration": ("r.duration_s", "num"),
    "commit": ("r.git_commit", "text"),
    "git_commit": ("r.git_commit", "text"),
    "source_hash": ("r.source_hash", "text"),
    "frozen_hash": ("r.frozen_hash", "text"),
    "created_at": ("r.created_at", "text"),
    "created_ts": ("r.created_ts", "num"),
}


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
        offset: Optional[int] = None

        tok = self.peek()
        if tok is not None and tok[0] not in ("ORDER", "LIMIT", "OFFSET"):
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

        tok = self.peek()
        if tok is not None and tok[0] == "OFFSET":
            self.consume("OFFSET")
            off_tok = self.consume("LITERAL")
            if not isinstance(off_tok[1], int) or isinstance(off_tok[1], bool) or off_tok[1] < 0:
                raise QuerySyntaxError("OFFSET must be a non-negative integer")
            offset = int(off_tok[1])

        if self.peek() is not None:
            raise QuerySyntaxError(f"unexpected trailing token {self.peek()!r}")
        return {"filter": ast_node, "order_by": order_by, "limit": limit, "offset": offset}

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
    """Parse a filter/sort/limit/offset query expression into an AST dict (no `eval()`)."""
    tokens = tokenize_query(expr or "")
    if not tokens:
        return {"filter": None, "order_by": None, "limit": None, "offset": None}
    return _Parser(tokens).parse()


def _parse_sort_arg(sort: Any) -> Optional[Tuple[str, str]]:
    if sort is None:
        return None
    if isinstance(sort, (tuple, list)) and len(sort) == 2:
        f = str(sort[0]).strip()
        d = str(sort[1]).strip().lower()
        if not f or d not in ("asc", "desc"):
            raise QuerySyntaxError(f"invalid sort specification: {sort!r}")
        return (f, d)
    if not isinstance(sort, str):
        raise QuerySyntaxError(f"invalid sort specification: {sort!r}")
    s = sort.strip()
    if not s:
        return None
    if s.startswith("-"):
        f = s[1:].strip()
        if not f:
            raise QuerySyntaxError(f"invalid sort specification: {sort!r}")
        return (f, "desc")
    if s.startswith("+"):
        f = s[1:].strip()
        if not f:
            raise QuerySyntaxError(f"invalid sort specification: {sort!r}")
        return (f, "asc")
    parts = s.split()
    if len(parts) == 1:
        return (parts[0], "asc")
    if len(parts) == 2 and parts[1].lower() in ("asc", "desc"):
        return (parts[0], parts[1].lower())
    raise QuerySyntaxError(f"invalid sort specification: {sort!r}")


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


# ------------------------------------------------------------------ Indexed SQLite Planner

def _compile_ast_to_sql(node: Optional[Dict[str, Any]]) -> Optional[Tuple[str, List[Any]]]:
    """Compile a safe query AST node into parameterized SQLite `(where_sql, params)`.

    Returns `None` if any predicate references an unindexed/nested JSON field or an operator
    whose semantics cannot be matched 100% identically in SQLite.
    """
    if node is None:
        return ("1 = 1", [])
    kind = node.get("kind")
    if kind == "and":
        lhs = _compile_ast_to_sql(node.get("left"))
        rhs = _compile_ast_to_sql(node.get("right"))
        if lhs is None or rhs is None:
            return None
        return (f"({lhs[0]} AND {rhs[0]})", lhs[1] + rhs[1])
    if kind == "or":
        lhs = _compile_ast_to_sql(node.get("left"))
        rhs = _compile_ast_to_sql(node.get("right"))
        if lhs is None or rhs is None:
            return None
        return (f"({lhs[0]} OR {rhs[0]})", lhs[1] + rhs[1])
    if kind == "not":
        inner = _compile_ast_to_sql(node.get("expr"))
        if inner is None:
            return None
        return (f"(NOT COALESCE(({inner[0]}), 0))", inner[1])
    if kind == "truthy":
        spec = _SQL_COLUMN_MAP.get(str(node.get("field") or ""))
        if spec is None:
            return None
        col, ctype = spec
        if ctype == "bool":
            return (f"({col} = 1)", [])
        if ctype == "num":
            return (f"({col} IS NOT NULL AND {col} != 0)", [])
        return (f"({col} IS NOT NULL AND {col} != '')", [])
    if kind == "cmp":
        spec = _SQL_COLUMN_MAP.get(str(node.get("field") or ""))
        if spec is None:
            return None
        col, ctype = spec
        op = str(node.get("op") or "")
        rhs = node.get("value")

        if op in ("IS", "IS NOT"):
            neg = op == "IS NOT"
            if rhs is None:
                return (f"({col} IS NOT NULL)" if neg else f"({col} IS NULL)", [])
            if isinstance(rhs, bool) and ctype == "bool":
                bval: int = 1 if rhs else 0
                return (f"({col} IS NOT ?)" if neg else f"({col} = ?)", [bval])
            return None

        if ctype == "bool":
            if isinstance(rhs, bool) and op in ("==", "!="):
                bval = 1 if rhs else 0
                return (f"({col} = ?)" if op == "==" else f"({col} IS NOT ?)", [bval])
            if rhs is None and op in ("==", "!="):
                return (f"({col} IS NULL)" if op == "==" else f"({col} IS NOT NULL)", [])
            return None

        if ctype == "num":
            if rhs is None and op in ("==", "!="):
                return (f"({col} IS NULL)" if op == "==" else f"({col} IS NOT NULL)", [])
            if op in ("==", "!=") and rhs is not None and is_finite_real(rhs):
                fv = float(rhs)
                if op == "==":
                    return (f"({col} IS NOT NULL AND ABS(CAST({col} AS REAL) - ?) <= 1e-12)", [fv])
                return (f"({col} IS NULL OR ABS(CAST({col} AS REAL) - ?) > 1e-12)", [fv])
            if op in ("<", "<=", ">", ">=") and rhs is not None and is_finite_real(rhs):
                return (f"({col} IS NOT NULL AND CAST({col} AS REAL) {op} ?)", [float(rhs)])
            if op in ("IN", "NOT IN") and isinstance(rhs, list):
                if not rhs:
                    return ("(0 = 1)" if op == "IN" else "(1 = 1)", [])
                if not all(is_finite_real(v) for v in rhs):
                    return None
                ph = ", ".join("?" for _ in rhs)
                vals = [float(v) for v in rhs]
                if op == "IN":
                    return (f"({col} IS NOT NULL AND CAST({col} AS REAL) IN ({ph}))", vals)
                return (f"({col} IS NULL OR CAST({col} AS REAL) NOT IN ({ph}))", vals)
            return None

        # ctype == "text"
        if rhs is None and op in ("==", "!="):
            return (f"({col} IS NULL)" if op == "==" else f"({col} IS NOT NULL)", [])
        if op == "==" and isinstance(rhs, str):
            return (f"({col} = ?)", [rhs])
        if op == "!=" and isinstance(rhs, str):
            return (f"({col} IS NOT ?)", [rhs])
        if op in ("<", "<=", ">", ">=") and isinstance(rhs, str):
            return (f"({col} IS NOT NULL AND {col} {op} ?)", [rhs])
        if op in ("IN", "NOT IN") and isinstance(rhs, list):
            if not rhs:
                return ("(0 = 1)" if op == "IN" else "(1 = 1)", [])
            if not all(isinstance(v, str) for v in rhs):
                return None
            ph = ", ".join("?" for _ in rhs)
            if op == "IN":
                return (f"({col} IN ({ph}))", list(rhs))
            return (f"({col} IS NULL OR {col} NOT IN ({ph}))", list(rhs))
        if op == "CONTAINS" and rhs is not None:
            s = str(rhs)
            if not s:
                return (f"({col} IS NOT NULL)", [])
            return (f"({col} IS NOT NULL AND INSTR(LOWER({col}), LOWER(?)) > 0)", [s])
        if op == "STARTSWITH" and rhs is not None:
            s = str(rhs)
            if not s:
                return (f"({col} IS NOT NULL)", [])
            return (f"({col} IS NOT NULL AND SUBSTR(LOWER({col}), 1, ?) = LOWER(?))", [len(s), s])
        if op == "ENDSWITH" and rhs is not None:
            s = str(rhs)
            if not s:
                return (f"({col} IS NOT NULL)", [])
            return (
                f"({col} IS NOT NULL AND LENGTH({col}) >= ? AND SUBSTR(LOWER({col}), LENGTH({col}) - ? + 1) = LOWER(?))",
                [len(s), len(s), s],
            )
        return None
    return None


def _split_and_conjuncts(node: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if node is None:
        return []
    if node.get("kind") == "and":
        return _split_and_conjuncts(node.get("left")) + _split_and_conjuncts(node.get("right"))
    return [node]


def _compile_order_by_sql(order_by: Optional[Tuple[str, str]]) -> Optional[str]:
    if order_by is None:
        return "r.run_id ASC"
    field, direction = order_by
    spec = _SQL_COLUMN_MAP.get(field)
    if spec is None:
        return None
    col, ctype = spec
    d_sql = "DESC" if direction == "desc" else "ASC"
    if ctype == "text":
        return f"CASE WHEN {col} IS NULL THEN 1 ELSE 0 END ASC, LOWER({col}) {d_sql}, r.run_id ASC"
    return f"CASE WHEN {col} IS NULL THEN 1 ELSE 0 END ASC, {col} {d_sql}, r.run_id ASC"


def _scan_dir_fingerprint_for_query(run_dir: Path) -> Tuple[Optional[Tuple[int, int, int, int, int, int, str]], bool]:
    """Return `(fingerprint_or_None, has_live_heartbeat_or_pid_only)` via a single `os.scandir()` pass."""
    has_marker = False
    has_live_only = False
    has_res_or_exit = False
    has_hb_or_pid = False
    m_sz = m_mt = man_mt = sc_mt = res_mt = ex_mt = cfg_mt = 0
    man_sz = sc_sz = res_sz = ex_sz = cfg_sz = 0
    is_nt = os.name == "nt"
    try:
        with os.scandir(run_dir) as it:
            for e in it:
                name = e.name
                if name in ("heartbeat.json", "pid.json"):
                    has_hb_or_pid = True
                    continue
                if name not in _FINGERPRINT_FILES:
                    continue
                try:
                    if e.is_symlink() or not e.is_file(follow_symlinks=False):
                        continue
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if is_nt and (int(getattr(st, "st_file_attributes", 0) or 0) & 0x0400):
                    continue
                if name in _RUN_MARKER_FILES:
                    has_marker = True
                mt_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
                sz = int(st.st_size)
                if name == "metrics.jsonl":
                    m_sz, m_mt = sz, mt_ns
                elif name == "manifest.json":
                    man_mt, man_sz = mt_ns, sz
                elif name == "score.json":
                    sc_mt, sc_sz = mt_ns, sz
                elif name == "result.json":
                    res_mt, res_sz = mt_ns, sz
                    has_res_or_exit = True
                elif name == "exit.json":
                    ex_mt, ex_sz = mt_ns, sz
                    has_res_or_exit = True
                elif name == "config.json":
                    cfg_mt, cfg_sz = mt_ns, sz
    except OSError:
        return None, True
    if has_hb_or_pid and not has_res_or_exit:
        has_live_only = True
    if not has_marker:
        return None, has_live_only
    return (m_sz, m_mt, man_mt, sc_mt, res_mt, ex_mt, f"{man_sz}:{sc_sz}:{res_sz}:{ex_sz}:{cfg_sz}:{cfg_mt}"), has_live_only


def _hydrate_sqlite_row(
    row: sqlite3.Row,
    runs_dir: Path,
    cfg: Dict[str, Any],
    dir_name: str,
    *,
    has_config_col: bool = False,
) -> Dict[str, Any]:
    """Reconstruct a run dict from SQLite row (projecting `config_json` directly without disk re-reads)."""
    mcfg_raw = cfg.get("metric")
    mcfg: Dict[str, Any] = mcfg_raw if isinstance(mcfg_raw, dict) else {}
    default_m = mcfg.get("name")
    rid = str(row["run_id"])
    rdir = runs_dir / dir_name

    def _loads_dict(raw: Any) -> Dict[str, Any]:
        if not isinstance(raw, str) or not raw:
            return {}
        try:
            obj = safe_json_loads(raw)
            return obj if isinstance(obj, dict) else {}
        except ValueError:
            return {}

    man = _loads_dict(row["manifest_json"])
    res = _loads_dict(row["result_json"])
    sc = _loads_dict(row["score_json"])
    raw_tags = man.get("tags")
    tags_dict = raw_tags if isinstance(raw_tags, dict) else {}

    verified_score = float(row["verified_score"]) if is_finite_real(row["verified_score"]) else None
    trainer_val = float(row["trainer_value"]) if is_finite_real(row["trainer_value"]) else None
    if verified_score is not None:
        metric_val: Optional[float] = verified_score
        metric_src: Optional[str] = "evaluator"
        indep_scored = bool(row["independently_scored"])
    elif trainer_val is not None:
        metric_val = trainer_val
        metric_src = "trainer"
        indep_scored = False
    else:
        metric_val = None
        metric_src = None
        indep_scored = False

    c_ok_raw = row["constraints_ok"]
    constraints_ok: Optional[bool] = (bool(c_ok_raw) if c_ok_raw is not None else None) if verified_score is not None else None
    discrepancy = float(row["discrepancy"]) if is_finite_real(row["discrepancy"]) else None
    if discrepancy is None and verified_score is not None and trainer_val is not None:
        discrepancy = round(verified_score - trainer_val, 8)

    extra_raw = sc.get("extra")
    extra: Dict[str, Any] = extra_raw if isinstance(extra_raw, dict) else {}
    vram_gb = float(extra["vram_gb"]) if is_finite_real(extra.get("vram_gb")) else None
    if vram_gb is None and isinstance(res.get("constraints"), dict) and is_finite_real(res["constraints"].get("vram_gb")):
        vram_gb = float(res["constraints"]["vram_gb"])

    cfg_d: Dict[str, Any] = {}
    raw_cfg_json = row["config_json"] if has_config_col else None
    cfg_projected = isinstance(raw_cfg_json, str) and bool(raw_cfg_json)
    if cfg_projected:
        cfg_d = _loads_dict(raw_cfg_json)

    export_ok: Optional[bool] = None
    metrics_d: Dict[str, Any] = {}
    hb: Dict[str, Any] = {}
    if rdir.is_dir() and not is_reparse_or_symlink(rdir):
        if not cfg_projected and not has_config_col:
            cp = rdir / "config.json"
            if cp.is_file() and not is_reparse_or_symlink(cp):
                try:
                    loaded = safe_json_loads(cp.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(loaded, dict):
                        cfg_d = loaded
                except (OSError, ValueError):
                    pass
        ep = rdir / "export_check.json"
        if ep.is_file() and not is_reparse_or_symlink(ep):
            try:
                loaded_e = safe_json_loads(ep.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded_e, dict):
                    export_ok = bool(loaded_e.get("ok"))
            except (OSError, ValueError):
                pass
        hp = rdir / "heartbeat.json"
        if hp.is_file() and not is_reparse_or_symlink(hp):
            try:
                loaded_h = safe_json_loads(hp.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded_h, dict):
                    hb = loaded_h
            except (OSError, ValueError):
                pass
    for src_doc in (res, hb, sc):
        src = src_doc.get("metrics") or src_doc.get("latest") or src_doc.get("extra") or {}
        if isinstance(src, dict):
            for mk, mv in src.items():
                if is_finite_real(mv):
                    metrics_d[str(mk)] = float(mv)
    if is_finite_real(sc.get("value")) and isinstance(sc.get("metric"), str):
        metrics_d[sc["metric"]] = float(sc["value"])

    m_name = row["metric_name"] or default_m
    if m_name and metric_val is not None and is_finite_real(metric_val):
        metrics_d[str(m_name)] = float(metric_val)

    dur = row["duration_s"]
    created_ts = row["created_ts"]
    if not is_finite_real(created_ts):
        try:
            created_ts = rdir.stat().st_mtime
        except OSError:
            created_ts = 0.0

    item: Dict[str, Any] = {
        "run_id": rid,
        "name": row["name"] or dir_name,
        "state": row["state"] or "unknown",
        "seed": row["seed"],
        "tags": tags_dict,
        "metric_name": m_name,
        "metric_value": metric_val,
        "metric_source": metric_src,
        "independently_scored": indep_scored,
        "trainer_reported_value": trainer_val,
        "discrepancy": discrepancy,
        "constraints_ok": constraints_ok,
        "duration_s": round(float(dur), 3) if is_finite_real(dur) else None,
        "vram_gb": round(float(vram_gb), 3) if (vram_gb is not None and is_finite_real(vram_gb)) else None,
        "commit": row["git_commit"],
        "source_hash": row["source_hash"],
        "created_at": row["created_at"],
        "created_ts": float(created_ts),
        "export_ok": export_ok,
        "visual_artifacts": list(sc.get("visual_artifacts") or []) if isinstance(sc.get("visual_artifacts"), list) else [],
        "config": scrub_obj(cfg_d, cfg=cfg, redact_paths=False),
        "metrics": metrics_d,
    }
    if "mfu" in metrics_d and "mfu" not in item:
        item["mfu"] = metrics_d["mfu"]
    return item


def _lookup_dir_names(conn: sqlite3.Connection, run_ids: Sequence[str]) -> Dict[str, str]:
    """Resolve `run_id -> dir_name` for only the returned page rows (O(K) instead of O(N))."""
    if not run_ids:
        return {}
    out: Dict[str, str] = {}
    # Chunk to stay well under SQLite's parameter limit (999)
    for start in range(0, len(run_ids), 400):
        chunk = list(run_ids[start : start + 400])
        ph = ",".join("?" for _ in chunk)
        sql = f"SELECT run_id, dir_name FROM run_sync_fingerprints WHERE run_id IN ({ph})"  # noqa: S608  # static '?' placeholders
        for r in conn.execute(sql, chunk).fetchall():
            rid_s = str(r["run_id"])
            out[rid_s] = str(r["dir_name"] or rid_s)
    return out


def _try_query_sqlite(
    root: Path,
    cfg: Dict[str, Any],
    parsed: Dict[str, Any],
    order_by: Optional[Tuple[str, str]],
    eff_limit: Optional[int],
    eff_offset: int,
    *,
    sync_sqlite: bool = False,
    staleness_mode: str = "auto",
) -> Optional[Tuple[List[Dict[str, Any]], int, int, str]]:
    """Attempt indexed SQLite read-through execution with O(1) or strict freshness verification.

    Returns `(matched_runs, total_matched, total_scanned, planner_name)` on hit, or `None`
    to fall back seamlessly to disk JSON scanning.
    """
    from . import mcp_server

    runs_dir = mcp_server._resolve_runs_dir(root, cfg)
    if runs_dir is None or not runs_dir.is_dir():
        return None
    db_path = runs_dir / "metrics.sqlite"
    if sync_sqlite:
        try:
            from . import mirrors
            mirrors.sync_project(root, db_path, runs_dir=runs_dir)
        except Exception:  # noqa: BLE001
            return None
    if not db_path.is_file() or is_reparse_or_symlink(db_path):
        return None

    smode = str(staleness_mode or "auto").strip().lower()
    # Measure runs_dir mtime + immediate entries BEFORE opening SQLite (WAL ?mode=ro can touch -shm inside runs_dir)
    is_nt = os.name == "nt"
    try:
        rdir_st = runs_dir.stat()
        rdir_mtime_ns = int(getattr(rdir_st, "st_mtime_ns", int(rdir_st.st_mtime * 1_000_000_000)))
        disk_entries: List[Tuple[str, Path]] = []
        with os.scandir(runs_dir) as it:
            for e in it:
                ename = e.name
                if ename.startswith((".", "_")):
                    continue
                try:
                    if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                        continue
                    if is_nt:
                        st_e = e.stat(follow_symlinks=False)
                        if int(getattr(st_e, "st_file_attributes", 0) or 0) & 0x0400:
                            continue
                except OSError:
                    continue
                disk_entries.append((ename, Path(e.path)))
    except OSError:
        return None
    disk_entries.sort(key=lambda item: item[0])
    disk_dir_count = len(disk_entries)
    disk_names_hash = hashlib.sha256(
        "\n".join(name for name, _ in disk_entries).encode("utf-8", errors="replace")
    ).hexdigest()[:24]
    db_inside_runs_dir = db_path.resolve().parent == runs_dir.resolve()

    conn: Optional[sqlite3.Connection] = None
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row

        total_in_db = int(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])

        # Parity guard: only bail when both verified_score and trainer_value are NULL despite result_json
        edge_row = conn.execute(
            "SELECT 1 FROM runs WHERE verified_score IS NULL AND trainer_value IS NULL AND result_json IS NOT NULL LIMIT 1"
        ).fetchone()
        if edge_row is not None:
            return None

        # Check runs schema for config_json projection
        run_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        has_config_col = "config_json" in run_cols

        # 1. Verify SQLite index freshness: O(1) fast-path via runs_dir mtime_ns + entry count/hash when eligible
        meta_map: Dict[str, str] = {}
        try:
            for k, v in conn.execute("SELECT key, value FROM sync_meta").fetchall():
                meta_map[str(k)] = str(v)
        except sqlite3.Error:
            meta_map = {}

        meta_mtime = meta_map.get("runs_dir_mtime_ns")
        meta_cnt = meta_map.get("runs_dir_entry_count")
        meta_names_hash = meta_map.get("runs_dir_names_hash")
        fast_eligible = (
            smode == "fast"
            or (smode == "auto" and disk_dir_count > _FAST_STALENESS_DIR_THRESHOLD)
        )
        if fast_eligible and meta_cnt == str(disk_dir_count):
            if db_inside_runs_dir:
                # WAL -shm creation/removal inside runs_dir updates runs_dir mtime; verify exact entry set hash
                fast_verified = bool(meta_names_hash is not None and meta_names_hash == disk_names_hash)
            else:
                fast_verified = bool(
                    meta_mtime == str(rdir_mtime_ns)
                    and (meta_names_hash is None or meta_names_hash == disk_names_hash)
                )
        else:
            fast_verified = False

        rid_to_dir: Optional[Dict[str, str]] = None
        if not fast_verified:
            fp_rows = conn.execute(
                "SELECT run_id, metrics_size, metrics_mtime_ns, manifest_mtime_ns, score_mtime_ns, "
                "result_mtime_ns, exit_mtime_ns, meta_sig, dir_name FROM run_sync_fingerprints"
            ).fetchall()
            fp_by_dir: Dict[str, Tuple[str, Tuple[int, int, int, int, int, int, str]]] = {}
            rid_to_dir = {}
            for r in fp_rows:
                rid_s = str(r["run_id"])
                dname_s = str(r["dir_name"] or rid_s)
                fp_by_dir[dname_s] = (
                    rid_s,
                    (
                        int(r["metrics_size"]),
                        int(r["metrics_mtime_ns"]),
                        int(r["manifest_mtime_ns"]),
                        int(r["score_mtime_ns"]),
                        int(r["result_mtime_ns"]),
                        int(r["exit_mtime_ns"]),
                        str(r["meta_sig"] or ""),
                    ),
                )
                rid_to_dir[rid_s] = dname_s

            if total_in_db != len(fp_by_dir):
                return None

            disk_count = 0
            for ename, dpath in disk_entries:
                if is_reparse_or_symlink(dpath):
                    continue
                disk_count += 1
                cached = fp_by_dir.get(ename)
                if cached is None:
                    return None
                cur_fp, has_live_only = _scan_dir_fingerprint_for_query(dpath)
                if has_live_only or cur_fp is None or cur_fp != cached[1]:
                    return None

            if disk_count != total_in_db:
                return None

        # 2. Try full SQL pushdown (WHERE + ORDER BY + LIMIT + OFFSET)
        filt_ast = parsed.get("filter")
        full_where = _compile_ast_to_sql(filt_ast)
        order_sql = _compile_order_by_sql(order_by)
        if has_config_col:
            base_select = (
                "SELECT r.run_id, r.name, r.state, r.seed, r.metric_name, r.trainer_value, "
                "r.verified_score, r.score_status, r.independently_scored, r.constraints_ok, "
                "r.discrepancy, r.duration_s, r.git_commit, r.source_hash, r.created_at, "
                "r.created_ts, r.tags_json, r.config_json, r.manifest_json, r.result_json, r.score_json "
                "FROM runs r"
            )
        else:
            base_select = (
                "SELECT r.run_id, r.name, r.state, r.seed, r.metric_name, r.trainer_value, "
                "r.verified_score, r.score_status, r.independently_scored, r.constraints_ok, "
                "r.discrepancy, r.duration_s, r.git_commit, r.source_hash, r.created_at, "
                "r.created_ts, r.tags_json, NULL AS config_json, r.manifest_json, r.result_json, r.score_json "
                "FROM runs r"
            )
        if full_where is not None and order_sql is not None:
            where_sql, params = full_where
            if eff_limit is not None or eff_offset > 0:
                total_matched = int(
                    conn.execute(f"SELECT COUNT(*) FROM runs r WHERE {where_sql}", params).fetchone()[0]  # noqa: S608
                )
            else:
                total_matched = -1
            sql = f"{base_select} WHERE {where_sql} ORDER BY {order_sql}"  # noqa: S608
            sql_params = list(params)
            if eff_limit is not None and eff_limit >= 0:
                sql += " LIMIT ? OFFSET ?"
                sql_params.extend([int(eff_limit), max(0, int(eff_offset))])
            elif eff_offset > 0:
                sql += " LIMIT -1 OFFSET ?"
                sql_params.append(int(eff_offset))
            rows = conn.execute(sql, sql_params).fetchall()
            if total_matched < 0:
                total_matched = len(rows)
            dir_map = rid_to_dir if rid_to_dir is not None else _lookup_dir_names(conn, [str(r["run_id"]) for r in rows])
            hydrated = [
                _hydrate_sqlite_row(
                    r,
                    runs_dir,
                    cfg,
                    dir_map.get(str(r["run_id"]), str(r["run_id"])),
                    has_config_col=has_config_col,
                )
                for r in rows
            ]
            return hydrated, total_matched, total_in_db, "sqlite_indexed"

        # 3. Hybrid pushdown: push down any top-level indexed AND conjuncts, finish in Python
        conjuncts = _split_and_conjuncts(filt_ast)
        sql_parts: List[str] = []
        sql_params_h: List[Any] = []
        for conj in conjuncts:
            comp = _compile_ast_to_sql(conj)
            if comp is not None:
                sql_parts.append(comp[0])
                sql_params_h.extend(comp[1])
        if sql_parts:
            where_h = " AND ".join(sql_parts)
            rows = conn.execute(f"{base_select} WHERE {where_h} ORDER BY r.run_id ASC", sql_params_h).fetchall()  # noqa: S608
            dir_map = rid_to_dir if rid_to_dir is not None else _lookup_dir_names(conn, [str(r["run_id"]) for r in rows])
            candidates = [
                _hydrate_sqlite_row(
                    r,
                    runs_dir,
                    cfg,
                    dir_map.get(str(r["run_id"]), str(r["run_id"])),
                    has_config_col=has_config_col,
                )
                for r in rows
            ]
            matched_all = [r for r in candidates if eval_ast(filt_ast, r)]
            total_matched = len(matched_all)
            matched = _sort_and_slice(matched_all, order_by, eff_limit, eff_offset)
            return matched, total_matched, total_in_db, "sqlite_hybrid"

        return None
    except (sqlite3.Error, OSError, ValueError):
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _sort_and_slice(
    matched: List[Dict[str, Any]],
    order_by: Optional[Tuple[str, str]],
    eff_limit: Optional[int],
    eff_offset: int,
) -> List[Dict[str, Any]]:
    rows = list(matched)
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

        if odir == "desc" and any(isinstance(resolve_field(r, ofield), str) for r in rows):
            non_null = [r for r in rows if resolve_field(r, ofield) is not None]
            nulls = [r for r in rows if resolve_field(r, ofield) is None]
            non_null.sort(key=lambda r: str(resolve_field(r, ofield)).lower(), reverse=True)
            rows = non_null + nulls
        else:
            rows.sort(key=_sort_key)

    if eff_offset > 0:
        rows = rows[eff_offset:]
    if eff_limit is not None and eff_limit >= 0:
        rows = rows[: int(eff_limit)]
    return rows


def _enrich_runs_for_query(root: Path, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Collect read-only run summaries enriched with `config.json` and `result.json`/`heartbeat.json` metrics."""
    from . import mcp_server

    base_runs = mcp_server.collect_runs(root, cfg)
    runs_dir = mcp_server._resolve_runs_dir(root, cfg)
    enriched: List[Dict[str, Any]] = []
    for row in base_runs:
        item = dict(row)
        rid = str(item.get("run_id") or "")
        rdir = (runs_dir / rid) if runs_dir is not None else (root / "runs" / rid)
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
    where: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    runs: Optional[Sequence[Dict[str, Any]]] = None,
    sort: Optional[Any] = None,
    limit: Optional[int] = None,
    offset: int = 0,
    sync_sqlite: bool = False,
    staleness_mode: str = "auto",
) -> Dict[str, Any]:
    """Filter, sort, slice, and paginate runs using the safe SQL-like query DSL.

    Accepts either positional `expr` or keyword `where`. Uses indexed SQLite when
    `runs/metrics.sqlite` is present and up-to-date (or when `sync_sqlite=True`), with
    automatic fallback to disk JSON scan for nested fields or unindexed runs.
    """
    smode = str(staleness_mode or "auto").strip().lower()
    if smode not in _VALID_STALENESS_MODES:
        raise ValueError(f"unsupported staleness_mode {staleness_mode!r} (expected 'auto', 'fast', or 'strict')")

    eff_expr = where if (where is not None and not expr) else expr
    if where is not None and expr:
        eff_expr = f"({expr}) and ({where})"
    parsed = parse_query(eff_expr or "")

    parsed_sort = _parse_sort_arg(sort)
    order_by = parsed_sort if parsed_sort is not None else parsed["order_by"]
    eff_limit = limit if limit is not None else parsed["limit"]
    eff_offset = max(0, int(offset) if offset else int(parsed.get("offset") or 0))

    planner = "memory"
    if runs is not None:
        pool = [dict(r) for r in runs if isinstance(r, dict)]
        eff_cfg = cfg or {}
        matched_all = [r for r in pool if eval_ast(parsed["filter"], r)]
        total_matched = len(matched_all)
        matched = _sort_and_slice(matched_all, order_by, eff_limit, eff_offset)
        total_scanned = len(pool)
    else:
        rpath = Path(root or ".").resolve()
        eff_cfg = cfg if isinstance(cfg, dict) else load_config_fast(rpath)
        sq_res = _try_query_sqlite(
            rpath,
            eff_cfg,
            parsed,
            order_by,
            eff_limit,
            eff_offset,
            sync_sqlite=sync_sqlite,
            staleness_mode=smode,
        )
        if sq_res is not None:
            matched, total_matched, total_scanned, planner = sq_res
        else:
            pool = _enrich_runs_for_query(rpath, eff_cfg)
            total_scanned = len(pool)
            matched_all = [r for r in pool if eval_ast(parsed["filter"], r)]
            total_matched = len(matched_all)
            matched = _sort_and_slice(matched_all, order_by, eff_limit, eff_offset)
            planner = "disk_json"

    return {
        "schema": SCHEMA_QUERY_RESULT,
        "ok": True,
        "expr": eff_expr or "",
        "planner": planner,
        "total_scanned": total_scanned,
        "matched": len(matched),
        "total_matched": total_matched,
        "order_by": list(order_by) if order_by else None,
        "limit": eff_limit,
        "offset": eff_offset,
        "runs": scrub_obj(matched, cfg=eff_cfg, redact_paths=False),
    }


def _student_t_ci95(values: Sequence[float]) -> Optional[List[float]]:
    if not values:
        return None
    if len(values) == 1:
        v = round(float(values[0]), 6)
        return [v, v]
    from .decide import t_quant

    mu = statistics.fmean(values)
    sd = statistics.stdev(values)
    crit = float(t_quant(0.025, len(values) - 1))
    half = crit * (sd / math.sqrt(float(len(values))))
    return [round(mu - half, 6), round(mu + half, 6)]


def aggregate_runs(
    root: Optional[Path],
    group_by: Union[str, Sequence[str]],
    metric: str = "metric_value",
    where: Optional[str] = None,
    *,
    cfg: Optional[Dict[str, Any]] = None,
    runs: Optional[Sequence[Dict[str, Any]]] = None,
    sync_sqlite: bool = False,
    staleness_mode: str = "auto",
) -> Dict[str, Any]:
    """GROUP BY multi-seed aggregation (`count`, `min`, `max`, `mean`, `sd`, `ci95`)."""
    if isinstance(group_by, str):
        group_fields = [g.strip() for g in group_by.split(",") if g.strip()]
    else:
        group_fields = [str(g).strip() for g in (group_by or ()) if str(g).strip()]
    if not group_fields:
        raise ValueError("group_by must specify at least one field name")

    qres = query_runs(root, where=where, cfg=cfg, runs=runs, sync_sqlite=sync_sqlite, staleness_mode=staleness_mode)
    rows = list(qres.get("runs") or [])

    buckets: Dict[Tuple[str, ...], Dict[str, Any]] = {}
    for row in rows:
        raw_vals = [resolve_field(row, f) for f in group_fields]
        # Canonical hashable key (handles dicts/lists/None cleanly)
        key_sig = tuple(json.dumps(v, sort_keys=True, default=str) for v in raw_vals)
        b = buckets.get(key_sig)
        if b is None:
            b = {
                "key_vals": raw_vals,
                "rows": [],
                "values": [],
                "seeds": [],
                "run_ids": [],
            }
            buckets[key_sig] = b
        b["rows"].append(row)
        rid = row.get("run_id")
        if rid is not None:
            b["run_ids"].append(str(rid))
        sd_val = row.get("seed")
        if sd_val is not None and sd_val not in b["seeds"]:
            b["seeds"].append(sd_val)
        mval = resolve_field(row, metric)
        if is_finite_real(mval):
            b["values"].append(float(mval))

    groups: List[Dict[str, Any]] = []
    for key_sig in sorted(buckets.keys()):
        b = buckets[key_sig]
        vals: List[float] = b["values"]
        cnt = len(vals)
        mean_v = round(statistics.fmean(vals), 6) if cnt >= 1 else None
        sd_v = round(statistics.stdev(vals), 6) if cnt >= 2 else (0.0 if cnt == 1 else None)
        ci95 = _student_t_ci95(vals)
        key_map = dict(zip(group_fields, b["key_vals"]))
        groups.append({
            "group": b["key_vals"][0] if len(group_fields) == 1 else key_map,
            "key": key_map,
            "count": cnt,
            "total_runs": len(b["rows"]),
            "min": round(min(vals), 6) if cnt >= 1 else None,
            "max": round(max(vals), 6) if cnt >= 1 else None,
            "mean": mean_v,
            "sd": sd_v,
            "ci95": ci95,
            "seeds": sorted(b["seeds"], key=lambda x: str(x)),
            "run_ids": sorted(b["run_ids"]),
        })

    return {
        "schema": SCHEMA_QUERY_RESULT,
        "ok": True,
        "group_by": group_fields,
        "metric": metric,
        "where": where or "",
        "total_runs": len(rows),
        "group_count": len(groups),
        "groups": groups,
    }


def _flatten_mapping(prefix: str, obj: Dict[str, Any], out: Dict[str, Any], depth: int = 0) -> None:
    for k in sorted(obj.keys()):
        v = obj[k]
        col = f"{prefix}.{k}"
        if isinstance(v, dict) and depth < 4:
            _flatten_mapping(col, v, out, depth + 1)
        elif isinstance(v, (list, tuple, dict)):
            out[col] = json.dumps(v, sort_keys=True, default=str)
        else:
            out[col] = v


def flatten_run_record(row: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a nested run dict into a flat tidy scalar record ready for CSV/Parquet/DuckDB/Polars."""
    flat: Dict[str, Any] = {c: row.get(c) for c in _CORE_EXPORT_COLUMNS}
    for bucket in ("config", "metrics", "tags"):
        sub = row.get(bucket)
        if isinstance(sub, dict):
            _flatten_mapping(bucket, sub, flat)
    return flat


def export_runs_table(
    root: Optional[Path],
    fmt: str = "csv",
    where: Optional[str] = None,
    out_path: Optional[Union[str, Path]] = None,
    *,
    cfg: Optional[Dict[str, Any]] = None,
    runs: Optional[Sequence[Dict[str, Any]]] = None,
    sync_sqlite: bool = False,
    staleness_mode: str = "auto",
) -> Dict[str, Any]:
    """Emit flat tidy run records as CSV or JSONL ready for DuckDB, Parquet, Polars, or pandas."""
    norm_fmt = str(fmt or "csv").strip().lower()
    if norm_fmt not in ("csv", "jsonl"):
        raise ValueError(f"unsupported export format {fmt!r} (expected 'csv' or 'jsonl')")

    qres = query_runs(root, where=where, cfg=cfg, runs=runs, sync_sqlite=sync_sqlite, staleness_mode=staleness_mode)
    raw_runs = list(qres.get("runs") or [])

    raw_flats = [flatten_run_record(r) for r in raw_runs]
    extra_cols = sorted(
        {k for rec in raw_flats for k in rec.keys() if k not in _CORE_EXPORT_COLUMNS}
    )
    columns = list(_CORE_EXPORT_COLUMNS) + extra_cols
    flat_rows = [{c: rec.get(c) for c in columns} for rec in raw_flats]

    if norm_fmt == "csv":
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=columns, lineterminator="\n", extrasaction="ignore")
        writer.writeheader()
        for rec in flat_rows:
            writer.writerow({c: ("" if rec.get(c) is None else rec.get(c)) for c in columns})
        content = buf.getvalue()
    else:
        lines = [json.dumps(rec, sort_keys=True, default=str) for rec in flat_rows]
        content = ("\n".join(lines) + "\n") if lines else ""

    resolved_out: Optional[str] = None
    if out_path is not None:
        out_p = Path(out_path)
        if not out_p.is_absolute() and root is not None:
            out_p = (Path(root).resolve() / out_p).resolve()
        else:
            out_p = out_p.resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        with open(out_p, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        resolved_out = str(out_p)

    return {
        "ok": True,
        "format": norm_fmt,
        "columns": columns,
        "row_count": len(flat_rows),
        "out_path": resolved_out,
        "content": content,
        "rows": flat_rows,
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
        description="Safe SQL-like run filter, GROUP BY aggregation & tidy export DSL (pure stdlib, zero eval).",
    )
    ap.add_argument(
        "expr",
        nargs="*",
        help="Filter expression, e.g. \"metrics.val_loss < 1.8 and state == 'completed' order by metric asc limit 10\"",
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--limit", type=int, default=None, help="Override max matching runs returned")
    ap.add_argument("--offset", type=int, default=0, help="Skip first N matching runs")
    ap.add_argument("--group-by", default=None, help="Comma-separated field(s) to GROUP BY for multi-seed aggregation")
    ap.add_argument("--metric", default="metric_value", help="Metric field for --group-by aggregation (default: metric_value)")
    ap.add_argument("--export", choices=("csv", "jsonl"), default=None, help="Export matching runs as flat tidy csv or jsonl")
    ap.add_argument("--out", default=None, help="Output file path for --export")
    ap.add_argument("--sync-sqlite", action="store_true", help="Lazily sync runs/ into runs/metrics.sqlite before querying")
    ap.add_argument(
        "--staleness-mode",
        choices=("auto", "fast", "strict"),
        default="auto",
        help="SQLite freshness check mode: auto (O(1) for >64 dirs), fast (O(1) mtime+count), or strict (per-run scan)",
    )
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    args = ap.parse_args(argv)
    expr_str = " ".join(args.expr).strip()
    try:
        if args.group_by:
            res = aggregate_runs(
                Path(args.root),
                args.group_by,
                args.metric,
                where=expr_str or None,
                sync_sqlite=args.sync_sqlite,
                staleness_mode=args.staleness_mode,
            )
            print(json.dumps(res, indent=2))
            return 0
        if args.export:
            eres = export_runs_table(
                Path(args.root),
                fmt=args.export,
                where=expr_str or None,
                out_path=args.out,
                sync_sqlite=args.sync_sqlite,
                staleness_mode=args.staleness_mode,
            )
            if args.json:
                print(json.dumps({k: v for k, v in eres.items() if k != "rows"}, indent=2))
            elif args.out:
                print(f"Exported {eres['row_count']} row(s) to {eres['out_path']}")
            else:
                sys.stdout.write(eres["content"])
            return 0
        res = query_runs(
            Path(args.root),
            expr_str,
            limit=args.limit,
            offset=args.offset,
            sync_sqlite=args.sync_sqlite,
            staleness_mode=args.staleness_mode,
        )
    except (QuerySyntaxError, ValueError) as exc:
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
