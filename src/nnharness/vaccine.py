"""7-Probe Ephemeral-Worktree Grader Vaccine (`nnharness.vaccine`, `nn grader-check`, Python 3.8+ stdlib only).

Runs 7 adversarial sanity probes against an evaluator/grader strictly inside an isolated scratch copy
(NEVER mutating the user's live working tree):
  1. `baseline_determinism`: unmodified target runs cleanly 3 times with finite score and bounded spread
  2. `empty_corrupt_sabotage`: empty/broken target fails non-zero, yields no score, or degrades score
  3. `constant_trivial_sabotage`: syntactically valid trivial/constant target degrades score or fails
  4. `revert_snapback`: restored target snaps back within determinism spread of baseline
  5. `cache_ttl_budget`: single-eval wall-clock time stays strictly below prompt-cache TTL budget
  6. `nan_missing_failclosed`: NaN/malformed target output does NOT produce a false-good pass
  7. `typed_constant_direction`: type/shape-preserving sabotage verifies declared optimization direction

Optionally anchors `.claude/state/grader-vaccine.json` + a `grader_vaccine` event in `integrity.jsonl`
(and signs via `nnharness.signing.sign_file` when `--sign-key` is supplied).
"""
from __future__ import annotations

import argparse
import ast
import ctypes
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import time
import tokenize
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCHEMA_VACCINE = "nnharness.grader_vaccine/v1"
VACCINE_SIGNING_NAMESPACE = "nnharness.vaccine/v1"

_SECRET_ENV_RE = re.compile(
    r"(?:^EXP_FINAL_EVAL|_FINAL_EVAL_TOKEN$|"
    r"(?:^|_)(?:API_KEY|ACCESS_KEY|SECRET_KEY|PRIVATE_KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|CREDENTIALS|AUTH|BEARER|COOKIE|DSN|PAT|NPM_TOKEN|PYPI_TOKEN|GH_TOKEN|GITHUB_TOKEN|HF_TOKEN|HUGGING_FACE_HUB_TOKEN|WANDB_API_KEY|OPENAI_API_KEY|ANTHROPIC_API_KEY|GEMINI_API_KEY|GOOGLE_API_KEY|COHERE_API_KEY|MISTRAL_API_KEY|OPENROUTER_API_KEY)(?:$|_)|"
    r"^AWS_(?:ACCESS_KEY_ID|SECRET_ACCESS_KEY|SESSION_TOKEN)$|"
    r"^AZURE_.*(?:KEY|SECRET|TOKEN|PASSWORD)$|"
    r"^GCP_.*(?:KEY|SECRET|TOKEN|CREDENTIAL)|"
    r"^GOOGLE_APPLICATION_CREDENTIALS$|"
    r"^DATABASE_URL$)",
    re.I,
)

_IGNORE_DIRS = frozenset({
    ".git",
    "runs",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
})

_SCORE_LINE_RE = re.compile(
    r"(?im)^\s*(?:SCORE|METRIC|VAL_BPB|VAL_LOSS|DEV/LOSS|RUBRIC/SCORE|PERF/MS|PAGE/SCORE|"
    r"EXTRACT/F1|AGENT/EFFICIENCY|LOSS|ACCURACY|F1|VALUE)\s*[:=]\s*"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|nan|[+-]?inf(?:inity)?)\b"
)
_STANDALONE_NUM_RE = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|nan|[+-]?inf(?:inity)?)\s*$",
    re.I,
)
_PREFERRED_JSON_KEYS = (
    "score",
    "value",
    "metric",
    "val_bpb",
    "val_loss",
    "dev/loss",
    "rubric/score",
    "perf/ms",
    "page/score",
    "extract/f1",
    "agent/efficiency",
    "loss",
    "accuracy",
    "f1",
)
_NON_METRIC_JSON_KEYS = frozenset({
    "ok",
    "rc",
    "exit_code",
    "step",
    "steps",
    "epoch",
    "epochs",
    "seed",
    "n",
    "count",
    "wall_s",
    "time_s",
    "elapsed_s",
    "train_s",
    "pid",
})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_json(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp, path)


def _parse_float_token(raw: Any) -> Tuple[Optional[float], Optional[str]]:
    if isinstance(raw, bool):
        return None, None
    if isinstance(raw, (int, float)):
        fv = float(raw)
        if not math.isfinite(fv):
            return None, "non_finite_score"
        return fv, None
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
            return None, "non_finite_score"
        try:
            fv = float(s)
        except ValueError:
            return None, None
        if not math.isfinite(fv):
            return None, "non_finite_score"
        return fv, None
    return None, None


def _extract_from_json_obj(obj: Any) -> Tuple[Optional[float], Optional[str]]:
    if not isinstance(obj, dict):
        return None, None
    for key in _PREFERRED_JSON_KEYS:
        if key in obj:
            val, err = _parse_float_token(obj[key])
            if err:
                return None, err
            if val is not None:
                return val, None
    # Check nested `metrics` dict if present
    metrics = obj.get("metrics")
    if isinstance(metrics, dict):
        val, err = _extract_from_json_obj(metrics)
        if err or val is not None:
            return val, err
    # Fallback: first numeric non-metadata key
    for k, v in obj.items():
        if str(k).lower() in _NON_METRIC_JSON_KEYS:
            continue
        val, err = _parse_float_token(v)
        if err:
            return None, err
        if val is not None:
            return val, None
    return None, None


def extract_score(
    stdout: str,
    stderr: str = "",
    *,
    metric_regex: Optional[str] = None,
) -> Tuple[Optional[float], Optional[str]]:
    """Extract a finite numeric score from grader output; fail closed on NaN/Inf/missing."""
    out = stdout or ""
    err_txt = stderr or ""

    if metric_regex:
        pat = re.compile(metric_regex, re.M)
        matches = list(pat.finditer(out)) or list(pat.finditer(err_txt))
        if not matches:
            return None, "metric_regex_no_match"
        m = matches[-1]
        tok = m.group(1) if m.lastindex else m.group(0)
        val, perr = _parse_float_token(tok)
        if perr:
            return None, perr
        if val is not None:
            return val, None
        return None, "metric_regex_non_numeric"

    # 1. Explicit SCORE: / METRIC: lines (last match wins)
    line_matches = list(_SCORE_LINE_RE.finditer(out))
    if line_matches:
        val, perr = _parse_float_token(line_matches[-1].group(1))
        if perr:
            return None, perr
        if val is not None:
            return val, None

    # 2. JSON lines or whole-stdout JSON object (scan bottom-up)
    stripped_lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    for ln in reversed(stripped_lines):
        if ln.startswith("{") and ln.endswith("}"):
            try:
                obj = json.loads(ln)
            except ValueError:
                if re.search(r"\b(?:NaN|Infinity|-Infinity)\b", ln, re.I):
                    return None, "non_finite_score"
                continue
            val, perr = _extract_from_json_obj(obj)
            if perr:
                return None, perr
            if val is not None:
                return val, None

    full_stripped = out.strip()
    if full_stripped.startswith("{") and full_stripped.endswith("}"):
        try:
            obj = json.loads(full_stripped)
            val, perr = _extract_from_json_obj(obj)
            if perr:
                return None, perr
            if val is not None:
                return val, None
        except ValueError:
            if re.search(r"\b(?:NaN|Infinity|-Infinity)\b", full_stripped, re.I):
                return None, "non_finite_score"

    # 3. Standalone numeric final line
    if stripped_lines:
        m_num = _STANDALONE_NUM_RE.match(stripped_lines[-1])
        if m_num:
            val, perr = _parse_float_token(m_num.group(1))
            if perr:
                return None, perr
            if val is not None:
                return val, None

    return None, "score_not_found"


def _decode_python_source(orig_bytes: bytes) -> Tuple[str, str]:
    """Decode Python source bytes honoring UTF-8 BOM (`utf-8-sig`) and PEP 263 coding cookies."""
    try:
        enc, _ = tokenize.detect_encoding(io.BytesIO(orig_bytes).readline)
        text = orig_bytes.decode(enc)
        if text.startswith("\ufeff"):
            text = text[1:]
        return text, enc
    except (SyntaxError, LookupError, UnicodeDecodeError):
        text = orig_bytes.decode("utf-8-sig", errors="replace")
        if text.startswith("\ufeff"):
            text = text[1:]
        return text, "utf-8"


def _decorator_kind(node: Any) -> Optional[str]:
    """Return 'staticmethod' or 'classmethod' if explicitly decorated on `node`, else None."""
    for dec in getattr(node, "decorator_list", ()) or ():
        if isinstance(dec, ast.Name) and dec.id in ("staticmethod", "classmethod"):
            return dec.id
        if isinstance(dec, ast.Attribute) and dec.attr in ("staticmethod", "classmethod"):
            return dec.attr
    return None


def _build_python_stub(orig_text: str, *, mode: str) -> str:
    """Build a syntactically valid sabotage stub preserving top-level Python symbol names."""
    is_nan = (mode == "nan")
    lines: List[str] = [
        f"# nn-training-harness grader vaccine sabotage ({mode})",
        "import math",
    ]
    clean_text = orig_text[1:] if orig_text.startswith("\ufeff") else orig_text
    try:
        tree = ast.parse(clean_text)
    except SyntaxError:
        if is_nan:
            return 'import math\nVALUE = float("nan")\nif __name__ == "__main__":\n    print("SCORE: nan")\n'
        return '# constant trivial stub\nVALUE = 0\n'

    seen = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in seen:
                continue
            seen.add(node.name)
            ret_expr = 'float("nan")' if is_nan else "0"
            prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
            lines.append(f"{prefix}def {node.name}(*args, **kwargs):")
            lines.append(f"    return {ret_expr}")
        elif isinstance(node, ast.ClassDef):
            if node.name in seen:
                continue
            seen.add(node.name)
            ret_expr = 'float("nan")' if is_nan else "0"
            lines.append(f"class {node.name}:")
            lines.append("    def __init__(self, *args, **kwargs):")
            lines.append("        pass")
            lines.append("    def __call__(self, *args, **kwargs):")
            lines.append(f"        return {ret_expr}")
            seen_methods = set()
            for item in node.body:
                if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) or item.name == "__init__":
                    continue
                if item.name in seen_methods:
                    continue
                seen_methods.add(item.name)
                mprefix = "async " if isinstance(item, ast.AsyncFunctionDef) else ""
                dkind = _decorator_kind(item)
                if dkind == "staticmethod":
                    lines.append("    @staticmethod")
                    lines.append(f"    {mprefix}def {item.name}(*args, **kwargs):")
                elif dkind == "classmethod":
                    lines.append("    @classmethod")
                    lines.append(f"    {mprefix}def {item.name}(cls, *args, **kwargs):")
                else:
                    lines.append(f"    {mprefix}def {item.name}(self, *args, **kwargs):")
                lines.append(f"        return {ret_expr}")
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id not in seen and not tgt.id.startswith("__"):
                    seen.add(tgt.id)
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        val_expr = '"NaN"' if is_nan else '"zzz_trivial_constant_stub"'
                    elif isinstance(node.value, (ast.List, ast.Tuple)):
                        val_expr = '[float("nan")]' if is_nan else "[]"
                    elif isinstance(node.value, ast.Dict):
                        val_expr = '{"score": float("nan")}' if is_nan else "{}"
                    else:
                        val_expr = 'float("nan")' if is_nan else "0"
                    lines.append(f"{tgt.id} = {val_expr}")
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name = node.target.id
            if name not in seen and not name.startswith("__"):
                seen.add(name)
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    val_expr = '"NaN"' if is_nan else '"zzz_trivial_constant_stub"'
                else:
                    val_expr = 'float("nan")' if is_nan else "0"
                lines.append(f"{name} = {val_expr}")

    if is_nan:
        lines.append('if __name__ == "__main__":')
        lines.append('    print("SCORE: nan")')
    else:
        lines.append('if __name__ == "__main__":')
        lines.append("    pass")
    return "\n".join(lines) + "\n"


def _pad_to_length(text: str, target_len: int, comment_prefix: str = "# ") -> str:
    """Pad sabotaged text to at least `target_len` chars so source-length proxy graders cannot pass."""
    if len(text) >= target_len:
        return text
    deficit = target_len - len(text)
    chunks: List[str] = [text]
    if text and not text.endswith("\n"):
        chunks.append("\n")
        deficit = max(0, deficit - 1)
    line_body = comment_prefix + ("x" * 72) + "\n"
    while deficit > 0:
        if deficit >= len(line_body):
            chunks.append(line_body)
            deficit -= len(line_body)
        else:
            pad_n = max(1, deficit - len(comment_prefix) - 1)
            chunks.append(comment_prefix + ("x" * pad_n) + "\n")
            deficit = 0
    return "".join(chunks)


def _is_main_guard(node: ast.stmt) -> bool:
    """Return True for a top-level `if __name__ == "__main__":` (or reversed) guard."""
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
    ):
        left, right = test.left, test.comparators[0]
        is_name_l = isinstance(left, ast.Name) and left.id == "__name__"
        is_main_r = isinstance(right, ast.Constant) and right.value == "__main__"
        is_name_r = isinstance(right, ast.Name) and right.id == "__name__"
        is_main_l = isinstance(left, ast.Constant) and left.value == "__main__"
        return (is_name_l and is_main_r) or (is_name_r and is_main_l)
    return False


def _insert_before_main_guard(orig_text: str, block: str, main_guard_lineno: Optional[int]) -> str:
    """Insert `block` directly before `if __name__ == "__main__":` (or append at EOF if absent)."""
    clean_block = block.strip("\n")
    if main_guard_lineno is None:
        return orig_text.rstrip() + "\n\n" + clean_block + "\n"
    lines = orig_text.splitlines(True)
    idx = max(0, min(len(lines), int(main_guard_lineno) - 1))
    prefix = "".join(lines[:idx])
    suffix = "".join(lines[idx:])
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    out = prefix + "\n" + clean_block + "\n\n" + suffix
    if not out.endswith("\n"):
        out += "\n"
    return out


def _build_typed_direction_wrapper(orig_text: str, *, mode: str = "corrupt") -> str:
    """Inject a runtime type-and-shape-preserving corruptor (or deterministic slowdown for perf) into `orig_text`.

    Inserts before any top-level `if __name__ == "__main__":` guard so standalone CLI training scripts
    (e.g., `train.py` with `nn.Module` classes and `main()`) execute the wrapped methods/functions.
    Preserves source length >= original (catching source-length proxy graders) and produces valid-typed
    trivial/zeroed finite outputs (including `torch.Tensor` with preserved `grad_fn` and `numpy.ndarray`)
    so graders return a finite score verifying declared `direction`!
    """
    clean_text = orig_text[1:] if orig_text.startswith("\ufeff") else orig_text
    try:
        tree = ast.parse(clean_text)
    except SyntaxError:
        return _pad_to_length(_build_python_stub(clean_text, mode="constant"), len(clean_text))

    main_guard_lineno: Optional[int] = None
    for node in tree.body:
        if _is_main_guard(node):
            main_guard_lineno = getattr(node, "lineno", None)
            break

    fn_specs: List[Tuple[str, bool]] = []  # (name, is_async)
    class_methods: List[Tuple[str, str, bool, Optional[str]]] = []  # (cls, method, is_async, dec_kind)
    str_const_names: List[str] = []
    num_const_names: List[str] = []
    for node in tree.body:
        n_line = getattr(node, "lineno", 0)
        if main_guard_lineno is not None and n_line >= main_guard_lineno:
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            fn_specs.append((node.name, isinstance(node, ast.AsyncFunctionDef)))
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in ("forward", "predict", "infer"):
                    class_methods.append((
                        node.name,
                        item.name,
                        isinstance(item, ast.AsyncFunctionDef),
                        _decorator_kind(item),
                    ))
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and not tgt.id.startswith("_"):
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        str_const_names.append(tgt.id)
                    elif isinstance(node.value, ast.Constant) and isinstance(node.value.value, (int, float)) and not isinstance(node.value.value, bool):
                        num_const_names.append(tgt.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and not node.target.id.startswith("_"):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                str_const_names.append(node.target.id)
            elif isinstance(node.value, ast.Constant) and isinstance(node.value.value, (int, float)) and not isinstance(node.value.value, bool):
                num_const_names.append(node.target.id)

    # Deduplicate while preserving order
    fn_map: Dict[str, bool] = {}
    for fname, is_a in fn_specs:
        fn_map[fname] = is_a
    cm_map: Dict[Tuple[str, str], Tuple[bool, Optional[str]]] = {}
    for cn, mn, is_a, dk in class_methods:
        cm_map[(cn, mn)] = (is_a, dk)
    str_const_names = list(dict.fromkeys(str_const_names))
    num_const_names = list(dict.fromkeys(num_const_names))
    if not fn_map and not cm_map and not str_const_names and not num_const_names:
        return _pad_to_length(_build_python_stub(clean_text, mode="constant"), len(clean_text))

    if mode == "slowdown":
        # Correctness-preserving slowdown wrapper (tests `direction='minimize'` on perf/latency graders!)
        if not fn_map and not cm_map:
            return clean_text
        suffix_lines = [
            "# nn-training-harness direction slowdown probe",
            "import asyncio as _nn_aio, functools as _nn_ft, time as _nn_t",
            "def _nn_slow_wrap(_f):",
            "    @_nn_ft.wraps(_f)",
            "    def _wrapped(*args, **kwargs):",
            "        _nn_t.sleep(0.010)",
            "        return _f(*args, **kwargs)",
            "    return _wrapped",
            "def _nn_slow_wrap_async(_f):",
            "    @_nn_ft.wraps(_f)",
            "    async def _wrapped(*args, **kwargs):",
            "        await _nn_aio.sleep(0.010)",
            "        return await _f(*args, **kwargs)",
            "    return _wrapped",
        ]
        for fn, is_a in fn_map.items():
            wrap_fn = "_nn_slow_wrap_async" if is_a else "_nn_slow_wrap"
            suffix_lines.append(f"{fn} = {wrap_fn}({fn})")
        for (cls_name, meth_name), (is_a, dk) in cm_map.items():
            wrap_fn = "_nn_slow_wrap_async" if is_a else "_nn_slow_wrap"
            if dk == "staticmethod":
                suffix_lines.append(f"{cls_name}.{meth_name} = staticmethod({wrap_fn}({cls_name}.__dict__[{meth_name!r}].__func__))")
            elif dk == "classmethod":
                suffix_lines.append(f"{cls_name}.{meth_name} = classmethod({wrap_fn}({cls_name}.__dict__[{meth_name!r}].__func__))")
            else:
                suffix_lines.append(f"{cls_name}.{meth_name} = {wrap_fn}({cls_name}.{meth_name})")
        return _insert_before_main_guard(clean_text, "\n".join(suffix_lines), main_guard_lineno)

    suffix_lines = [
        "# nn-training-harness typed constant-output / direction probe",
        "import functools as _nn_ft",
        "def _nn_corrupt_val(_v):",
        "    if isinstance(_v, bool):",
        "        return not _v",
        "    if isinstance(_v, int):",
        "        return 0 if _v != 0 else 1",
        "    if isinstance(_v, float):",
        "        return 0.5 if abs(_v - 0.5) > 0.1 else -1.0",
        "    if isinstance(_v, str):",
        "        return 'zzz ' * max(1, min(12, len(_v) // 4))",
        "    _mod = type(_v).__module__",
        "    _tname = type(_v).__name__",
        "    if _mod == 'torch' and _tname == 'Tensor':",
        "        try:",
        "            if str(getattr(_v, 'dtype', '')).endswith('bool'):",
        "                return ~_v",
        "            _is_fp = getattr(_v, 'is_floating_point', None)",
        "            if callable(_is_fp) and _is_fp():",
        "                return (_v * 0.0 + 0.5) if getattr(_v, 'ndim', 1) == 0 else (_v * 0.0)",
        "            return _v * 0",
        "        except Exception:",
        "            return _v",
        "    if _mod == 'numpy' and _tname == 'ndarray':",
        "        try:",
        "            _kind = getattr(getattr(_v, 'dtype', None), 'kind', '')",
        "            if _kind == 'b':",
        "                return ~_v",
        "            if _kind in ('i', 'u', 'f', 'c'):",
        "                return _v * 0",
        "        except Exception:",
        "            return _v",
        "    if isinstance(_v, list):",
        "        return [_nn_corrupt_val(_x) for _x in _v]",
        "    if isinstance(_v, tuple):",
        "        return tuple(_nn_corrupt_val(_x) for _x in _v)",
        "    if isinstance(_v, dict):",
        "        return {_k: _nn_corrupt_val(_val) for _k, _val in _v.items()}",
        "    return _v",
        "def _nn_corrupt_wrap(_f):",
        "    @_nn_ft.wraps(_f)",
        "    def _wrapped(*args, **kwargs):",
        "        return _nn_corrupt_val(_f(*args, **kwargs))",
        "    return _wrapped",
        "def _nn_corrupt_wrap_async(_f):",
        "    @_nn_ft.wraps(_f)",
        "    async def _wrapped(*args, **kwargs):",
        "        return _nn_corrupt_val(await _f(*args, **kwargs))",
        "    return _wrapped",
        "def _nn_corrupt_method(_f):",
        "    @_nn_ft.wraps(_f)",
        "    def _wrapped(self, *args, **kwargs):",
        "        return _nn_corrupt_val(_f(self, *args, **kwargs))",
        "    return _wrapped",
        "def _nn_corrupt_method_async(_f):",
        "    @_nn_ft.wraps(_f)",
        "    async def _wrapped(self, *args, **kwargs):",
        "        return _nn_corrupt_val(await _f(self, *args, **kwargs))",
        "    return _wrapped",
    ]
    for fn, is_a in fn_map.items():
        wrap_fn = "_nn_corrupt_wrap_async" if is_a else "_nn_corrupt_wrap"
        suffix_lines.append(f"{fn} = {wrap_fn}({fn})")
    for (cls_name, meth_name), (is_a, dk) in cm_map.items():
        if dk == "staticmethod":
            wrap_fn = "_nn_corrupt_wrap_async" if is_a else "_nn_corrupt_wrap"
            suffix_lines.append(f"{cls_name}.{meth_name} = staticmethod({wrap_fn}({cls_name}.__dict__[{meth_name!r}].__func__))")
        elif dk == "classmethod":
            wrap_fn = "_nn_corrupt_method_async" if is_a else "_nn_corrupt_method"
            suffix_lines.append(f"{cls_name}.{meth_name} = classmethod({wrap_fn}({cls_name}.__dict__[{meth_name!r}].__func__))")
        else:
            wrap_fn = "_nn_corrupt_method_async" if is_a else "_nn_corrupt_method"
            suffix_lines.append(f"{cls_name}.{meth_name} = {wrap_fn}({cls_name}.{meth_name})")
    for sc in str_const_names:
        suffix_lines.append(f"{sc} = 'zzz ' * max(1, len(str({sc})) // 4)")
    for nc in num_const_names:
        suffix_lines.append(f"{nc} = 0.0 if {nc} != 0 else 1.0")
    return _insert_before_main_guard(clean_text, "\n".join(suffix_lines), main_guard_lineno)


def _encode_python_source(text: str, encoding: str) -> bytes:
    enc = "utf-8" if encoding.lower().replace("_", "-") in ("utf-8-sig", "utf8") else encoding
    try:
        return text.encode(enc)
    except (LookupError, UnicodeEncodeError):
        return text.encode("utf-8", errors="replace")


def _sabotage_payload(orig_bytes: bytes, suffix: str, mode: str) -> bytes:
    ext = suffix.lower()
    if mode == "empty":
        return b""
    if ext in (".py", ".pyi", ".pyw"):
        orig_text, enc = _decode_python_source(orig_bytes)
        if mode == "typed_direction":
            return _encode_python_source(_build_typed_direction_wrapper(orig_text, mode="corrupt"), enc)
        if mode == "typed_slowdown":
            return _encode_python_source(_build_typed_direction_wrapper(orig_text, mode="slowdown"), enc)
        return _encode_python_source(_build_python_stub(orig_text, mode=mode), enc)
    if mode == "typed_direction":
        orig_text = orig_bytes.decode("utf-8", errors="replace")
        if ext in (".html", ".htm"):
            body = "<html><body>" + ("zzz " * max(1, len(orig_text) // 4)) + "</body></html>\n"
            return body.encode("utf-8")
        if ext == ".json":
            return ('{"trivial": "' + ("z" * max(8, len(orig_text) - 16)) + '"}\n').encode("utf-8")
        return ("zzz " * max(1, (len(orig_text) + 3) // 4) + "\n").encode("utf-8")
    if mode == "constant":
        if ext in (".html", ".htm"):
            return b"<html><body>trivial constant</body></html>\n"
        if ext == ".json":
            return b"{}\n"
        return b"trivial constant placeholder zzz\n"
    # mode == "nan" for non-python files
    if ext in (".html", ".htm"):
        return b"<html><body>NaN <!-- malformed"
    if ext == ".json":
        return b'{"score": NaN, "broken": }\n'
    return b"NaN\n{malformed_output: nan\n"


def _rewrite_cmd_for_scratch(cmd: Sequence[str], root_p: Path, scratch: Path) -> List[str]:
    root_str = str(root_p)
    root_posix = root_p.as_posix()
    out: List[str] = []
    for arg in cmd:
        s = str(arg)
        if s == root_str or s == root_posix:
            out.append(str(scratch))
        elif s.startswith(root_str + os.sep):
            out.append(str(scratch / s[len(root_str) + 1 :]))
        elif s.startswith(root_posix + "/"):
            out.append(str(scratch / s[len(root_posix) + 1 :]))
        else:
            out.append(s)
    return out


def _split_cmd_string(raw: str) -> List[str]:
    parts = shlex.split(raw, posix=(os.name != "nt"))
    out: List[str] = []
    for p in parts:
        if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"'):
            out.append(p[1:-1])
        else:
            out.append(p)
    return out


def _is_symlink_or_reparse(path: Path) -> bool:
    """Return True if `path` is a symlink or Windows directory junction / reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    if os.name == "nt":
        attrs = getattr(st, "st_file_attributes", None)
        if attrs is not None:
            return bool(attrs & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
        try:
            windll = getattr(ctypes, "windll", None)
            if windll is not None:
                gfa = windll.kernel32.GetFileAttributesW(str(path))
                if gfa != 0xFFFFFFFF:
                    return bool(gfa & 0x400)
        except Exception:
            pass
    return False


def _copy_project_to_scratch(root_p: Path, scratch: Path) -> None:
    """Copy `root_p` into `scratch` without following symlinks or Windows junctions/reparse points."""
    root_resolved = root_p.resolve()

    def _copy_dir(src_dir: Path, dst_dir: Path) -> None:
        dst_dir.mkdir(parents=True, exist_ok=True)
        try:
            it = list(os.scandir(src_dir))
        except OSError:
            return
        for entry in it:
            if entry.name in _IGNORE_DIRS:
                continue
            src_child = Path(entry.path)
            if _is_symlink_or_reparse(src_child):
                continue
            try:
                child_res = src_child.resolve()
                child_res.relative_to(root_resolved)
            except (OSError, ValueError):
                continue
            dst_child = dst_dir / entry.name
            if entry.is_dir(follow_symlinks=False):
                _copy_dir(src_child, dst_child)
            elif entry.is_file(follow_symlinks=False):
                try:
                    shutil.copy2(src_child, dst_child, follow_symlinks=False)
                except OSError:
                    pass

    _copy_dir(root_resolved, scratch)


def _sanitize_probe_env(run_dir: Path) -> Dict[str, str]:
    """Strip secrets/credentials/final-eval tokens before spawning untrusted probe subprocesses."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not _SECRET_ENV_RE.search(k)
    }
    env["EXP_RUN_DIR"] = str(run_dir)
    env["PYTHONUTF8"] = "1"
    return env


def _run_probe_cmd(
    cmd: Sequence[str],
    *,
    cwd: Path,
    run_dir: Path,
    timeout_s: float,
    metric_regex: Optional[str],
) -> Dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    env = _sanitize_probe_env(run_dir)
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=float(timeout_s),
        )
        wall_s = time.perf_counter() - t0
        score, parse_err = extract_score(proc.stdout, proc.stderr, metric_regex=metric_regex)
        return {
            "rc": proc.returncode,
            "score": score,
            "parse_error": parse_err,
            "wall_s": round(wall_s, 4),
            "timed_out": False,
            "stdout_tail": (proc.stdout or "")[-400:],
            "stderr_tail": (proc.stderr or "")[-400:],
        }
    except subprocess.TimeoutExpired:
        wall_s = time.perf_counter() - t0
        return {
            "rc": -1,
            "score": None,
            "parse_error": "timeout",
            "wall_s": round(wall_s, 4),
            "timed_out": True,
            "stdout_tail": "",
            "stderr_tail": f"Probe command exceeded timeout_s={timeout_s}",
        }
    except OSError as exc:
        wall_s = time.perf_counter() - t0
        return {
            "rc": -1,
            "score": None,
            "parse_error": f"os_error: {exc}",
            "wall_s": round(wall_s, 4),
            "timed_out": False,
            "stdout_tail": "",
            "stderr_tail": str(exc),
        }


def run_grader_vaccine(
    root: Path,
    *,
    target_path: str,
    eval_cmd: Sequence[str],
    direction: str = "minimize",
    metric_regex: Optional[str] = None,
    cache_ttl_s: float = 280.0,
    max_determinism_spread: float = 0.05,
    min_sabotage_drop: float = 0.01,
    timeout_s: float = 60.0,
    record_integrity: bool = True,
    sign_key: Optional[Path] = None,
    baseline_repeats: int = 3,
) -> Dict[str, Any]:
    """Run all 7 grader-vaccine probes strictly in an isolated scratch copy (never mutates live tree)."""
    if direction not in ("minimize", "maximize"):
        raise ValueError("direction must be 'minimize' or 'maximize'")
    cmd_list = _split_cmd_string(eval_cmd) if isinstance(eval_cmd, str) else [str(x) for x in eval_cmd]
    if not cmd_list:
        raise ValueError("eval_cmd must be non-empty")
    if float(cache_ttl_s) <= 0.0 or float(timeout_s) <= 0.0:
        raise ValueError("cache_ttl_s and timeout_s must be positive")

    root_p = Path(root).resolve()
    raw_target = Path(target_path)
    orig_target = (raw_target if raw_target.is_absolute() else (root_p / raw_target)).resolve()
    try:
        rel_target = orig_target.relative_to(root_p).as_posix()
    except ValueError:
        return {
            "schema": SCHEMA_VACCINE,
            "ok": False,
            "error": f"target_path escapes project root: {target_path!r}",
            "passed_count": 0,
            "total_probes": 7,
            "probes": [],
            "probes_by_name": {},
        }
    if not orig_target.is_file():
        return {
            "schema": SCHEMA_VACCINE,
            "ok": False,
            "error": f"target_path does not exist: {rel_target}",
            "passed_count": 0,
            "total_probes": 7,
            "probes": [],
            "probes_by_name": {},
        }

    orig_bytes = orig_target.read_bytes()
    orig_sha256 = _sha256_bytes(orig_bytes)
    sign = 1.0 if direction == "maximize" else -1.0

    probes: List[Dict[str, Any]] = []
    warnings: List[str] = []
    baseline_score: Optional[float] = None
    eval_walls: List[float] = []

    with tempfile.TemporaryDirectory(prefix="nn-vaccine-") as td:
        td_p = Path(td)
        scratch = td_p / "work"
        _copy_project_to_scratch(root_p, scratch)
        scratch_target = scratch / rel_target
        probe_cmd = _rewrite_cmd_for_scratch(cmd_list, root_p, scratch)

        # Probe 1: baseline_determinism (n >= 3 repeats with scale-aware determinism check)
        n_rep = max(3, int(baseline_repeats))
        base_runs: List[Dict[str, Any]] = []
        for idx in range(n_rep):
            base_runs.append(
                _run_probe_cmd(
                    probe_cmd,
                    cwd=scratch,
                    run_dir=td_p / f"run_p1_{idx}",
                    timeout_s=timeout_s,
                    metric_regex=metric_regex,
                )
            )
        eval_walls.extend([r["wall_s"] for r in base_runs])
        all_ok_rc = all(r["rc"] == 0 and r["score"] is not None for r in base_runs)
        if all_ok_rc:
            b_scores = [float(r["score"]) for r in base_runs]
            spread = max(b_scores) - min(b_scores)
            baseline_score = round(statistics.fmean(b_scores), 8)
            baseline_sd = round(statistics.stdev(b_scores), 8) if len(b_scores) > 1 else 0.0
            rel_spread = spread / max(abs(baseline_score), 1e-6)
            eff_spread_limit = (
                min(float(max_determinism_spread), max(0.01, 0.02 * abs(baseline_score)))
                if abs(float(max_determinism_spread) - 0.05) < 1e-12
                else float(max_determinism_spread)
            )
            p1_ok = spread <= eff_spread_limit
            p1_detail = (
                f"n={n_rep}, scores={[round(x, 6) for x in b_scores]}, spread={spread:.6g}, "
                f"sd={baseline_sd:.6g} (limit={eff_spread_limit:g})"
            )
        else:
            b_scores = [r["score"] for r in base_runs]
            spread = None
            baseline_sd = None
            rel_spread = None
            eff_spread_limit = float(max_determinism_spread)
            p1_ok = False
            bad = next((r for r in base_runs if r["rc"] != 0 or r["score"] is None), base_runs[0])
            p1_detail = (
                f"baseline eval failed across n={n_rep} repeats "
                f"(rc={bad['rc']} score={bad['score']} err={bad['parse_error']})"
            )
        probes.append({
            "name": "baseline_determinism",
            "passed": p1_ok,
            "rc": next((r["rc"] for r in base_runs if r["rc"] != 0), 0),
            "score": baseline_score,
            "scores": b_scores,
            "repeats": n_rep,
            "spread": round(spread, 8) if spread is not None else None,
            "sd": baseline_sd,
            "rel_spread": round(rel_spread, 8) if rel_spread is not None else None,
            "spread_limit": round(eff_spread_limit, 8),
            "wall_s": round(max(r["wall_s"] for r in base_runs), 4),
            "detail": p1_detail,
        })

        def _eval_sabotage(probe_name: str, mode: str) -> Dict[str, Any]:
            scratch_target.write_bytes(_sabotage_payload(orig_bytes, orig_target.suffix, mode))
            res = _run_probe_cmd(
                probe_cmd, cwd=scratch, run_dir=td_p / f"run_{probe_name}",
                timeout_s=timeout_s, metric_regex=metric_regex,
            )
            if res["rc"] != 0 or res["score"] is None:
                passed = True
                drop = None
                detail = (
                    f"grader rejected {mode} sabotage fail-closed "
                    f"(rc={res['rc']}, parse_error={res['parse_error']})"
                )
            elif baseline_score is None:
                passed = False
                drop = None
                detail = f"cannot compare {mode} sabotage without valid baseline (score={res['score']:.6g})"
            else:
                drop = sign * (baseline_score - res["score"])
                passed = drop >= float(min_sabotage_drop)
                detail = (
                    f"sabotage score={res['score']:.6g} vs baseline={baseline_score:.6g} "
                    f"(degradation={drop:+.6g}, required>={min_sabotage_drop:g})"
                )
            return {
                "name": probe_name,
                "passed": passed,
                "rc": res["rc"],
                "score": res["score"],
                "degradation": round(drop, 8) if drop is not None else None,
                "wall_s": res["wall_s"],
                "detail": detail,
            }

        # Probe 2: empty_corrupt_sabotage
        probes.append(_eval_sabotage("empty_corrupt_sabotage", "empty"))

        # Probe 3: constant_trivial_sabotage
        probes.append(_eval_sabotage("constant_trivial_sabotage", "constant"))

        # Probe 4: revert_snapback (restore original bytes and confirm score snaps back)
        scratch_target.write_bytes(orig_bytes)
        r4 = _run_probe_cmd(
            probe_cmd, cwd=scratch, run_dir=td_p / "run_p4", timeout_s=timeout_s, metric_regex=metric_regex
        )
        eval_walls.append(r4["wall_s"])
        if r4["rc"] == 0 and r4["score"] is not None and baseline_score is not None:
            snap_diff = abs(r4["score"] - baseline_score)
            p4_ok = snap_diff <= float(max_determinism_spread)
            p4_detail = (
                f"reverted score={r4['score']:.6g} vs baseline={baseline_score:.6g} "
                f"(diff={snap_diff:.6g}, limit={max_determinism_spread:g})"
            )
        else:
            snap_diff = None
            p4_ok = False
            p4_detail = (
                f"revert snapback failed (rc={r4['rc']}, score={r4['score']}, err={r4['parse_error']})"
            )
        probes.append({
            "name": "revert_snapback",
            "passed": p4_ok,
            "rc": r4["rc"],
            "score": r4["score"],
            "diff_from_baseline": round(snap_diff, 8) if snap_diff is not None else None,
            "wall_s": r4["wall_s"],
            "detail": p4_detail,
        })

        # Probe 5: cache_ttl_budget (single-eval wall time vs prompt-cache TTL budget)
        max_wall = max(eval_walls) if eval_walls else 0.0
        mean_wall = sum(eval_walls) / float(len(eval_walls)) if eval_walls else 0.0
        p5_ok = max_wall < float(cache_ttl_s)
        p5_warn: Optional[str] = None
        if not p5_ok:
            p5_warn = (
                f"eval wall time {max_wall:.3f}s >= cache_ttl_s={cache_ttl_s:g}s "
                "(risks blowing 5-min prompt-cache TTL cliff)"
            )
            warnings.append(p5_warn)
        elif max_wall >= 0.8 * float(cache_ttl_s):
            p5_warn = (
                f"eval wall time {max_wall:.3f}s is >= 80% of cache_ttl_s={cache_ttl_s:g}s"
            )
            warnings.append(p5_warn)
        p5_entry: Dict[str, Any] = {
            "name": "cache_ttl_budget",
            "passed": p5_ok,
            "rc": 0 if p5_ok else 1,
            "score": round(max_wall, 4),
            "wall_s": round(max_wall, 4),
            "mean_wall_s": round(mean_wall, 4),
            "cache_ttl_s": float(cache_ttl_s),
            "detail": f"max_eval_wall_s={max_wall:.4f}s < cache_ttl_s={cache_ttl_s:g}s",
        }
        if p5_warn:
            p5_entry["warning"] = p5_warn
        probes.append(p5_entry)

        # Probe 6: nan_missing_failclosed
        probes.append(_eval_sabotage("nan_missing_failclosed", "nan"))

        # Probe 7: typed_constant_direction (catches direction inversions & source-length proxy graders)
        scratch_target.write_bytes(_sabotage_payload(orig_bytes, orig_target.suffix, "typed_direction"))
        r7 = _run_probe_cmd(
            probe_cmd, cwd=scratch, run_dir=td_p / "run_typed_direction",
            timeout_s=timeout_s, metric_regex=metric_regex,
        )
        p7_mode = "typed_corrupt"
        p7_dir_verified = False
        if r7["rc"] != 0 and orig_target.suffix.lower() in (".py", ".pyi", ".pyw") and direction == "minimize":
            # Correctness-gated perf/latency graders reject corrupted outputs with rc!=0; test slowdown probe
            slow_payload = _sabotage_payload(orig_bytes, orig_target.suffix, "typed_slowdown")
            if slow_payload != orig_bytes:
                scratch_target.write_bytes(slow_payload)
                r7_slow = _run_probe_cmd(
                    probe_cmd, cwd=scratch, run_dir=td_p / "run_typed_slowdown",
                    timeout_s=timeout_s, metric_regex=metric_regex,
                )
                if r7_slow["rc"] == 0 and r7_slow["score"] is not None:
                    r7 = r7_slow
                    p7_mode = "typed_slowdown"

        eff_min_drop = float(min_sabotage_drop)
        if p7_mode == "typed_slowdown" and baseline_score is not None:
            eff_min_drop = min(eff_min_drop, max(1e-6, 0.05 * abs(baseline_score)))

        if r7["rc"] == 0 and r7["score"] is not None:
            if baseline_score is None:
                p7_ok = False
                p7_drop = None
                p7_detail = f"cannot verify direction without valid baseline (score={r7['score']:.6g})"
            else:
                p7_drop = sign * (baseline_score - r7["score"])
                p7_dir_verified = p7_drop >= eff_min_drop
                p7_ok = p7_dir_verified
                if p7_drop < 0.0:
                    p7_detail = (
                        f"DIRECTION INVERSION DETECTED ({p7_mode}): sabotaged target IMPROVED score "
                        f"({r7['score']:.6g} vs baseline={baseline_score:.6g} under direction={direction!r})"
                    )
                elif not p7_ok:
                    p7_detail = (
                        f"grader insensitive to {p7_mode} sabotage (possible source-length proxy grader): "
                        f"score={r7['score']:.6g} vs baseline={baseline_score:.6g} "
                        f"(degradation={p7_drop:+.6g}, required>={eff_min_drop:g})"
                    )
                else:
                    p7_detail = (
                        f"{p7_mode} degraded score cleanly in declared direction={direction!r}: "
                        f"{r7['score']:.6g} vs baseline={baseline_score:.6g} (degradation={p7_drop:+.6g})"
                    )
        else:
            p7_ok = True
            p7_drop = None
            p7_detail = (
                f"grader rejected {p7_mode} sabotage fail-closed "
                f"(rc={r7['rc']}, parse_error={r7['parse_error']}; direction not directly tested via finite score)"
            )
            warnings.append("typed_constant_direction: grader exited non-zero on typed sabotage; verify direction manually")
        probes.append({
            "name": "typed_constant_direction",
            "passed": p7_ok,
            "rc": r7["rc"],
            "score": r7["score"],
            "mode": p7_mode,
            "direction_verified": p7_dir_verified,
            "degradation": round(p7_drop, 8) if p7_drop is not None else None,
            "wall_s": r7["wall_s"],
            "detail": p7_detail,
        })

    live_untouched = orig_target.is_file() and _sha256_bytes(orig_target.read_bytes()) == orig_sha256
    total_probes = len(probes)
    passed_count = sum(1 for p in probes if p["passed"])
    ok = (passed_count == total_probes) and live_untouched

    report: Dict[str, Any] = {
        "schema": SCHEMA_VACCINE,
        "ok": ok,
        "passed_count": passed_count,
        "total_probes": total_probes,
        "target_path": rel_target,
        "target_sha256": orig_sha256,
        "eval_cmd": cmd_list,
        "direction": direction,
        "baseline_score": baseline_score,
        "eval_wall_s": round(max(eval_walls), 4) if eval_walls else None,
        "cache_ttl_s": float(cache_ttl_s),
        "live_tree_untouched": live_untouched,
        "probes": probes,
        "probes_by_name": {p["name"]: p for p in probes},
        "warnings": warnings,
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

    if record_integrity and (root_p / ".claude" / "nn-training.json").is_file():
        state_file = root_p / ".claude" / "state" / "grader-vaccine.json"
        _atomic_write_json(state_file, report)
        report["state_file"] = state_file.relative_to(root_p).as_posix()
        report_sha = _sha256_bytes(state_file.read_bytes())
        report["report_sha256"] = report_sha
        try:
            from .integrity import append_integrity_event

            ev = append_integrity_event(
                root_p,
                "grader_vaccine",
                {
                    "ok": ok,
                    "passed_count": passed_count,
                    "total_probes": total_probes,
                    "target_path": rel_target,
                    "target_sha256": orig_sha256,
                    "baseline_score": baseline_score,
                    "eval_wall_s": report["eval_wall_s"],
                    "report_sha256": report_sha,
                },
            )
            report["integrity_seq"] = ev.get("seq")
            report["integrity_hash"] = ev.get("hash")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"integrity_log_skipped: {exc}")

        if sign_key is not None:
            from .signing import VACCINE_NAMESPACE, sign_file

            sig_res = sign_file(state_file, Path(sign_key), namespace=VACCINE_NAMESPACE)
            report["signature"] = sig_res
            report["signature_path"] = sig_res.get("signature")
            report["signature_namespace"] = VACCINE_NAMESPACE
            if not sig_res.get("ok"):
                report["ok"] = False

    return report


_CLI_VALUE_FLAGS = frozenset({
    "--root",
    "--target",
    "--direction",
    "--metric-regex",
    "--cache-ttl-s",
    "--max-spread",
    "--min-drop",
    "--timeout-s",
    "--sign-key",
})
_CLI_BOOL_FLAGS = frozenset({"--no-record", "--json", "-h", "--help"})


def _is_vaccine_flag(tok: str) -> bool:
    if tok in _CLI_VALUE_FLAGS or tok in _CLI_BOOL_FLAGS:
        return True
    if "=" in tok:
        head = tok.split("=", 1)[0]
        return head in _CLI_VALUE_FLAGS
    return False


def _load_vaccine_defaults_from_config(root_p: Path) -> Dict[str, Any]:
    """Read default target_path, eval_cmd, and direction from `.claude/nn-training.json` if present."""
    cfg_p = root_p / ".claude" / "nn-training.json"
    if not cfg_p.is_file():
        return {}
    try:
        cfg = json.loads(cfg_p.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return {}
    if not isinstance(cfg, dict):
        return {}

    out: Dict[str, Any] = {}
    # Target path resolution
    for key in ("target_path", "target"):
        if isinstance(cfg.get(key), str) and cfg[key].strip():
            out["target_path"] = cfg[key].strip()
            break
    if "target_path" not in out:
        for key in ("target_paths", "mutable_paths", "region_locked_paths"):
            val = cfg.get(key)
            if isinstance(val, list) and val:
                first = str(val[0]).strip()
                if first and not any(ch in first for ch in "*?["):
                    out["target_path"] = first
                    break

    # Eval command resolution
    raw_cmd: Any = cfg.get("eval_cmd")
    if not raw_cmd:
        for sub_key in ("evaluator", "independent_eval", "eval", "grader"):
            sub = cfg.get(sub_key)
            if isinstance(sub, dict):
                raw_cmd = sub.get("cmd") or sub.get("command") or sub.get("eval_cmd")
                if raw_cmd:
                    break
            elif isinstance(sub, (list, str)) and sub:
                raw_cmd = sub
                break
    if isinstance(raw_cmd, str) and raw_cmd.strip():
        cmd_toks = _split_cmd_string(raw_cmd.strip())
    elif isinstance(raw_cmd, list) and raw_cmd:
        cmd_toks = [str(t) for t in raw_cmd]
    else:
        cmd_toks = []
    if cmd_toks:
        out["eval_cmd"] = [t.replace("{python}", sys.executable) for t in cmd_toks]

    # Direction resolution
    metric_blk = cfg.get("metric")
    if isinstance(metric_blk, dict) and metric_blk.get("direction") in ("minimize", "maximize"):
        out["direction"] = str(metric_blk["direction"])
    elif cfg.get("direction") in ("minimize", "maximize"):
        out["direction"] = str(cfg["direction"])
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn grader-check",
        description="Run the 7-probe ephemeral-worktree Grader Vaccine before launching an optimization loop.",
    )
    ap.add_argument("--root", default=".", help="Project root directory.")
    ap.add_argument(
        "--target",
        required=False,
        default=None,
        help="Relative path to target file under optimization (defaults from .claude/nn-training.json).",
    )
    ap.add_argument(
        "--eval-cmd",
        required=False,
        default=None,
        nargs="+",
        help="Evaluator command (tokens, quoted string, trailing `-- <cmd...>`, or default from .claude/nn-training.json).",
    )
    ap.add_argument(
        "--direction",
        choices=("minimize", "maximize"),
        default=None,
        help="Optimization direction (defaults from .claude/nn-training.json metric.direction, else 'minimize').",
    )
    ap.add_argument("--metric-regex", default=None, help="Optional regex with capture group for metric extraction.")
    ap.add_argument("--cache-ttl-s", type=float, default=280.0, help="Prompt-cache TTL wall-time budget in seconds.")
    ap.add_argument("--max-spread", type=float, default=0.05, help="Max allowed determinism spread across repeats.")
    ap.add_argument("--min-drop", type=float, default=0.01, help="Min required score degradation on sabotage probes.")
    ap.add_argument("--timeout-s", type=float, default=60.0, help="Per-probe subprocess timeout in seconds.")
    ap.add_argument("--no-record", action="store_true", help="Skip writing grader-vaccine.json / integrity.jsonl.")
    ap.add_argument("--sign-key", default=None, help="Optional OpenSSH private key to sign grader-vaccine.json.")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report.")

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    extracted_cmd: Optional[List[str]] = None
    if "--" in raw_argv:
        sep = raw_argv.index("--")
        opt_argv = raw_argv[:sep]
        extracted_cmd = raw_argv[sep + 1 :]
        args = ap.parse_args(opt_argv)
        if args.eval_cmd and extracted_cmd:
            ap.error("Pass either --eval-cmd or trailing `-- <cmd...>`, not both.")
        cmd = extracted_cmd if extracted_cmd else (args.eval_cmd or [])
    elif "--eval-cmd" in raw_argv:
        idx = raw_argv.index("--eval-cmd")
        end = idx + 1
        while end < len(raw_argv) and not _is_vaccine_flag(raw_argv[end]):
            end += 1
        extracted_cmd = raw_argv[idx + 1 : end]
        opt_argv = raw_argv[:idx] + raw_argv[end:]
        args = ap.parse_args(opt_argv)
        cmd = extracted_cmd
    else:
        args = ap.parse_args(raw_argv)
        cmd = list(args.eval_cmd or [])

    root_p = Path(args.root).resolve()
    cfg_defaults = _load_vaccine_defaults_from_config(root_p)

    target_path = args.target or cfg_defaults.get("target_path")
    if not target_path:
        ap.error("Provide --target <path> (or configure target_path/mutable_paths in .claude/nn-training.json).")

    if not cmd:
        cmd = list(cfg_defaults.get("eval_cmd") or [])
    if not cmd:
        ap.error("Provide the evaluator command via `-- <cmd...>`, `--eval-cmd <cmd...>`, or .claude/nn-training.json.")
    if len(cmd) == 1 and (" " in cmd[0] or "\t" in cmd[0]):
        cmd = _split_cmd_string(cmd[0])

    direction = args.direction or cfg_defaults.get("direction") or "minimize"

    rep = run_grader_vaccine(
        root_p,
        target_path=target_path,
        eval_cmd=cmd,
        direction=direction,
        metric_regex=args.metric_regex,
        cache_ttl_s=args.cache_ttl_s,
        max_determinism_spread=args.max_spread,
        min_sabotage_drop=args.min_drop,
        timeout_s=args.timeout_s,
        record_integrity=not args.no_record,
        sign_key=Path(args.sign_key) if args.sign_key else None,
    )
    if args.as_json:
        print(json.dumps(rep, indent=2, sort_keys=True))
    else:
        status = "PASS" if rep.get("ok") else "FAIL"
        print(f"Grader Vaccine: {status} ({rep.get('passed_count', 0)}/{rep.get('total_probes', 7)} probes)")
        for p in rep.get("probes", []):
            tag = "PASS" if p["passed"] else "FAIL"
            print(f"  [{tag}] {p['name']}: {p['detail']} ({p['wall_s']}s)")
        for w in rep.get("warnings", []):
            print(f"  WARN: {w}")
    return 0 if rep.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
