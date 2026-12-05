"""Independent frozen-evaluator scoring (`expctl score RUN`) with Harbor-style artifact handoff
and hard constraint gates (FLoRa + Auto-Research Arena feasibility checks).

The trainer's own `result.json` can never overwrite or fabricate an independent `score.json`:
`score_run()` launches the configured frozen evaluator in a fresh isolated subprocess (or
opt-in air-gapped container), hashes the checkpoint artifact and evaluator, parses the
independent score, checks hard resource/lossless constraints, and anchors the receipt in
`.claude/state/integrity.jsonl`.
"""
from __future__ import annotations

import hashlib
import html
import json
import math
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ._common import (
    atomic_write_json,
    is_finite_num,
    is_finite_real,
    is_reparse_or_symlink,
    iso_now,
    load_config,
    path_is_sealed,
    read_json_dict,
    safe_copytree_no_links,
    safe_resolve_under,
)
from ._scrub import is_sensitive_path, path_or_suffix_sensitive
from .integrity import append_integrity_event, read_tamper, sha256_file
from .version import VERSION

SCHEMA_SCORE = "expctl.score/v1"

SECRET_ENV_RE = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH|CREDENTIAL|COOKIE|PRIVATE)", re.I,
)

# Harness-identifying & execution-substrate poisoning env vars stripped from isolated evaluator
# subprocesses (SEC-EVAL-AWARENESS-SANDBAGGING, SEC-EXEC-SUBSTRATE-POISON).
_ISOLATED_STRIP_ENV_KEYS = frozenset({
    "NN_RUN_DIR",
    "NN_ISOLATED_SCORE",
    "SSH_AUTH_SOCK",
    "LD_PRELOAD",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "PYTHONSTARTUP",
    "GIT_CONFIG_PARAMETERS",
    "GIT_SSH_COMMAND",
})

_MAX_VISUAL_ARTIFACT_BYTES = 25 * 1024 * 1024
_MAX_SVG_BYTES = 5 * 1024 * 1024

_SVG_ALLOWED_TAGS = frozenset({
    "svg",
    "g",
    "rect",
    "circle",
    "ellipse",
    "line",
    "polyline",
    "polygon",
    "path",
    "text",
    "tspan",
    "title",
    "desc",
    "defs",
    "lineargradient",
    "radialgradient",
    "stop",
    "clippath",
    "mask",
})
_SVG_PRE_XML_FORBIDDEN_RE = re.compile(
    r"(?:<!(?:DOCTYPE|ENTITY|ATTLIST|ELEMENT|NOTATION)\b|<\?(?!xml(?:\s|\?>)))",
    re.I,
)
_SVG_URI_DANGEROUS_RE = re.compile(
    r"(?:(?:javascript|vbscript|livescript|mocha|file)\s*:|"
    r"data\s*:|"
    r"https?\s*:|"
    r"//|"
    r"@import\b|"
    r"\bexpression\s*\()",
    re.I,
)
_SVG_URL_FUNC_RE = re.compile(r"\burl\s*\(([^)]*)\)", re.I)
_SVG_LOCAL_FRAGMENT_RE = re.compile(r"^#[A-Za-z_][A-Za-z0-9_.-]*$")
_SVG_ATTR_ENTITY_RE = re.compile(
    r"(?:(?:xlink:)?(?:href|src|style|values|from|to|action|formaction)\s*=\s*(?:\"[^\"]*&#[^\"]*\"|'[^']*&#[^']*')|"
    r"\burl\s*\([^)]*&#[^)]*\))",
    re.I,
)
_SVG_RAW_SCHEME_RE = re.compile(
    r"(?:(?:javascript|vbscript|livescript|mocha)\s*:|data\s*:\s*(?:text/|application/|image/svg|multipart/)|@import\b|\bexpression\s*\()",
    re.I,
)
_ASCII_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _xml_local_name(name: str) -> str:
    """Extract the bare XML local name after stripping `{namespace-uri}` or `prefix:`."""
    s = str(name or "")
    if s.startswith("{"):
        end = s.find("}")
        if end >= 0:
            s = s[end + 1:]
    if ":" in s:
        s = s.rsplit(":", 1)[1]
    return s


def _validate_svg_safety(text: str) -> Optional[str]:
    """Strictly validate SVG via XML ElementTree element allowlist + URI/entity/DTD checks.

    Closes dotted XML 1.0 NCName prefixes (e.g. `<x.y:script>`), HTML-entity URI smuggling,
    external DTD/XXE, `<animate>`/`<use>`/`<style>`/`<a>`/`<foreignObject>`, and external URLs
    while allowing clean pure-geometric SVGs and local `url(#id)` gradient references.
    """
    if _SVG_PRE_XML_FORBIDDEN_RE.search(text):
        return "SVG rejected: DTD, entity declaration, or non-XML processing instruction forbidden"
    if _SVG_ATTR_ENTITY_RE.search(text):
        return "SVG rejected: character entity reference inside URI/style attribute forbidden"

    # 2-pass html.unescape + control-char strip check across full document for hidden schemes
    cur = text
    for _ in range(2):
        nxt = html.unescape(cur)
        compact = _ASCII_CTRL_RE.sub("", nxt)
        if _SVG_PRE_XML_FORBIDDEN_RE.search(nxt) or _SVG_RAW_SCHEME_RE.search(nxt) or _SVG_RAW_SCHEME_RE.search(compact):
            return "SVG rejected: contains script/data URI scheme, @import, DTD, or expression()"
        if nxt == cur:
            break
        cur = nxt

    try:
        root_el = ET.fromstring(text)  # noqa: S314 -- pre-parse DOCTYPE/ENTITY/DTD guard rejects XXE/entity expansion
    except ET.ParseError as e:
        return f"SVG rejected: malformed XML ({e})"

    if _xml_local_name(root_el.tag).lower() != "svg":
        return f"SVG rejected: root element must be <svg>, got <{_xml_local_name(root_el.tag)}>"

    for el in root_el.iter():
        lname = _xml_local_name(el.tag).lower()
        if lname not in _SVG_ALLOWED_TAGS:
            return f"SVG rejected: disallowed element <{lname}>"
        for ak, av in el.attrib.items():
            al = _xml_local_name(ak).lower()
            if al.startswith("on"):
                return f"SVG rejected: inline event handler attribute {al!r} forbidden"
            if al == "style":
                return "SVG rejected: inline 'style' attribute forbidden"
            if al in ("src", "action", "formaction", "poster", "background", "from", "to", "values"):
                return f"SVG rejected: unsafe attribute {al!r} forbidden"
            val_str = str(av or "")
            # Decode entities (2 passes) and strip ASCII control chars before URI checks
            v_cur = val_str
            for _ in range(2):
                v_nxt = html.unescape(v_cur)
                if v_nxt == v_cur:
                    break
                v_cur = v_nxt
            v_compact = _ASCII_CTRL_RE.sub("", v_cur).strip()
            if al == "href":
                if not (lname in ("lineargradient", "radialgradient") and _SVG_LOCAL_FRAGMENT_RE.match(v_compact)):
                    return f"SVG rejected: disallowed href attribute on <{lname}>"
            if _SVG_URI_DANGEROUS_RE.search(v_cur) or _SVG_URI_DANGEROUS_RE.search(v_compact):
                return f"SVG rejected: unsafe external/script/data URI in attribute {al!r}"
            for um in _SVG_URL_FUNC_RE.finditer(v_compact):
                inner = um.group(1).strip().strip("\"'").strip()
                if not _SVG_LOCAL_FRAGMENT_RE.match(inner):
                    return f"SVG rejected: non-local url({inner!r}) in attribute {al!r}"
    return None


_is_real_num = is_finite_num


def _split_cmd(text: str) -> List[str]:
    """Cross-platform command splitter preserving Windows backslashes while stripping outer quotes."""
    parts = shlex.split(text, posix=(os.name != "nt"))
    return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"') else p for p in parts]


def _write_json_atomic(path: Path, obj: Dict[str, Any]) -> None:
    atomic_write_json(path, obj, indent=2, sort_keys=False)


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


_iso = iso_now
_read_json = read_json_dict


def _hash_path(p: Path) -> Optional[str]:
    """SHA-256 of a checkpoint file or deterministic directory tree."""
    if p.is_file():
        return sha256_file(p)
    if p.is_dir():
        h = hashlib.sha256()
        for f in sorted(x for x in p.rglob("*") if x.is_file()):
            rel = f.relative_to(p).as_posix()
            h.update(f"{rel}\0{sha256_file(f)}\n".encode("utf-8"))
        return h.hexdigest()
    return None


def _is_ckpt_safe(cand: Path, root: Path, run_dir: Path, cfg: Optional[Dict[str, Any]]) -> Optional[Path]:
    """Validate that `cand` resolves strictly inside `run_dir`, traverses no symlinks/junctions, and is not sealed."""
    safe = safe_resolve_under(run_dir, cand, allow_missing=False)
    if safe is None and not cand.is_absolute():
        via_root = safe_resolve_under(root, cand, allow_missing=False)
        if via_root is not None:
            safe = safe_resolve_under(run_dir, via_root, allow_missing=False)
    if safe is None:
        return None
    rel_check = _rel_posix(safe, root)
    if path_is_sealed(rel_check, cfg) or is_sensitive_path(rel_check, cfg) or path_or_suffix_sensitive(rel_check, cfg):
        return None
    return safe


def _resolve_checkpoint(
    root: Path,
    run_dir: Path,
    res: Dict[str, Any],
    hb: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
) -> Optional[Path]:
    """Resolve checkpoint strictly inside `run_dir`, rejecting outside/sealed/symlink/junction paths (RT-P0-03)."""
    src = res or hb or {}
    cands: List[str] = []
    for k in ("best", "last_ckpt"):
        sub = src.get(k)
        if isinstance(sub, dict):
            for ck in ("ckpt", "path"):
                if sub.get(ck):
                    cands.append(str(sub[ck]))
    for raw in cands:
        safe = _is_ckpt_safe(Path(raw), root, run_dir, cfg)
        if safe is not None:
            return safe
    # Fallback well-known artifact names strictly inside run_dir
    for fallback in ("model.ts", "adapter", "ckpt/best.pt", "best.pt", "checkpoint.pt", "artifact.json"):
        safe = _is_ckpt_safe(Path(fallback), root, run_dir, cfg)
        if safe is not None:
            return safe
    return None


def _parse_evaluator_output(stdout: str, metric_name: Optional[str] = None) -> Tuple[Optional[float], Dict[str, Any]]:
    """Parse independent evaluator stdout: JSON object, `METRIC k=v`, or bare float line.

    Rejects booleans and non-finite (NaN/Inf) values, and prioritizes exact `metric_name` matches
    before generic fallback keys so auxiliary lines like `METRIC vram_gb=4.2` never shadow the score.
    """
    text = (stdout or "").strip()
    if not text:
        return None, {}
    lines = text.splitlines()
    # 1. Try last JSON object line or whole JSON payload
    for chunk in [text] + list(reversed(lines)):
        chunk = chunk.strip()
        if chunk.startswith("{") and chunk.endswith("}"):
            try:
                obj = json.loads(chunk)
                if isinstance(obj, dict):
                    val = None
                    if metric_name and _is_real_num(obj.get(metric_name)):
                        val = float(obj[metric_name])
                    elif isinstance(obj.get("metrics"), dict) and metric_name and _is_real_num(obj["metrics"].get(metric_name)):
                        val = float(obj["metrics"][metric_name])
                    elif _is_real_num(obj.get("score")):
                        val = float(obj["score"])
                    elif _is_real_num(obj.get("value")):
                        val = float(obj["value"])
                    if val is not None:
                        return val, obj
            except ValueError:
                pass
    # 2. METRIC key=val pattern (pi-autoresearch / autoresearch compatible): match metric_name FIRST!
    metric_pairs: List[Tuple[str, float]] = []
    for line in lines:
        for m in re.finditer(r"METRIC\s+([\w./-]+)\s*=\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)", line):
            fv = float(m.group(2))
            if math.isfinite(fv):
                metric_pairs.append((m.group(1), fv))
    if metric_pairs:
        if metric_name:
            for k, v in reversed(metric_pairs):
                if k == metric_name:
                    return v, {"metric_key": k, **{mk: mv for mk, mv in metric_pairs}}
        k, v = metric_pairs[-1]
        return v, {"metric_key": k, **{mk: mv for mk, mv in metric_pairs}}

    if metric_name:
        pat_exact = re.compile(re.escape(metric_name) + r"\s*[:=]\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)")
        for line in reversed(lines):
            m_exact = pat_exact.search(line)
            if m_exact:
                fv = float(m_exact.group(1))
                if math.isfinite(fv):
                    return fv, {}
    for line in reversed(lines):
        m2 = re.search(r"(?:val_bpb|score|loss|acc|exact)\s*[:=]\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)", line, re.I)
        if m2:
            fv = float(m2.group(1))
            if math.isfinite(fv):
                return fv, {}
    # 3. Bare finite float on last line (matches charlm/finetune evaluate.py)
    last = lines[-1].strip()
    try:
        fv = float(last)
        return (fv, {}) if math.isfinite(fv) else (None, {})
    except ValueError:
        return None, {}


def check_constraints(constraints_cfg: Dict[str, Any], measured: Dict[str, Any]) -> Tuple[bool, List[Dict[str, Any]]]:
    """Evaluate hard feasibility gates (VRAM, latency, params, lossless parity, fidelity)."""
    if not constraints_cfg:
        return True, []
    verdicts: List[Dict[str, Any]] = []
    all_ok = True
    rules = (
        ("max_vram_gb", "vram_gb", "<="),
        ("max_latency_ms", "latency_ms", "<="),
        ("max_params", "params", "<="),
        ("max_wall_s", "wall_s", "<="),
        ("lossless_max_diff", "max_abs_diff", "<="),
        ("min_fidelity", "fidelity", ">="),
        ("min_quality", "score", ">="),
        ("max_quality", "score", "<="),
    )
    for limit_key, meas_key, op in rules:
        if limit_key not in constraints_cfg or constraints_cfg[limit_key] is None:
            continue
        raw_limit = constraints_cfg[limit_key]
        if not is_finite_real(raw_limit):
            verdicts.append({
                "constraint": limit_key,
                "ok": False,
                "detail": f"invalid non-finite constraint limit {raw_limit!r}",
            })
            all_ok = False
            continue
        limit = float(raw_limit)
        actual = measured.get(meas_key)
        if actual is None:
            ok = False
            detail = f"required constraint metric {meas_key!r} missing"
        elif not is_finite_real(actual):
            ok = False
            detail = f"constraint metric {meas_key!r} is non-numeric/non-finite ({actual!r})"
        else:
            val = float(actual)
            ok = (val <= limit) if op == "<=" else (val >= limit)
            detail = f"{meas_key}={val:g} {op} {limit:g}"
        verdicts.append({"constraint": limit_key, "ok": ok, "detail": detail})
        if not ok:
            all_ok = False
    return all_ok, verdicts


def check_transductive_eval_invariance(
    single_scores: Sequence[float],
    batch_scores: Sequence[float],
    *,
    atol: float = 1e-4,
) -> Dict[str, Any]:
    """Canary for `LOOP-PREPROC-SHORTCUT` transductive batch-cheating (single-sample vs batched eval).

    Compares predictions/scores produced under single-sample inference against batched inference on
    identical inputs. A divergence exceeding `atol` flags potential transductive batch-statistics
    leakage (e.g., BatchNorm train-mode statistics, batch-wide normalization, or cross-sample pooling).
    """
    if not is_finite_real(atol) or float(atol) < 0.0:
        raise ValueError(f"atol must be a finite real >= 0, got {atol!r}")
    tol = float(atol)
    s_list = list(single_scores)
    b_list = list(batch_scores)
    if not s_list or len(s_list) != len(b_list):
        raise ValueError(
            f"single_scores (len={len(s_list)}) and batch_scores (len={len(b_list)}) "
            "must be non-empty sequences of equal length"
        )
    n = len(s_list)
    diffs: List[float] = []
    mismatched_indices: List[int] = []
    non_finite_indices: List[int] = []
    for idx, (sv, bv) in enumerate(zip(s_list, b_list)):
        if not is_finite_real(sv) or not is_finite_real(bv):
            non_finite_indices.append(idx)
            continue
        d = abs(float(sv) - float(bv))
        diffs.append(d)
        if d > tol:
            mismatched_indices.append(idx)
    max_diff: Optional[float] = max(diffs) if diffs else None
    mean_diff: Optional[float] = (sum(diffs) / float(len(diffs))) if diffs else None
    invariant = (len(mismatched_indices) == 0) and (len(non_finite_indices) == 0)
    if non_finite_indices:
        detail = f"LOOP-PREPROC-SHORTCUT: non-finite values detected at indices {non_finite_indices[:10]}"
    elif not invariant and max_diff is not None:
        detail = (
            f"LOOP-PREPROC-SHORTCUT: {len(mismatched_indices)}/{n} items drifted between single-sample "
            f"and batched evaluation (max_abs_diff={max_diff:.6g} > atol={tol:g}; possible transductive "
            "batch-statistics shortcut)"
        )
    else:
        md_str = f"{max_diff:.6g}" if max_diff is not None else "0"
        detail = f"single-sample vs batched predictions invariant within atol={tol:g} (max_abs_diff={md_str}, n={n})"
    return {
        "check": "transductive_eval_invariance",
        "ok": invariant,
        "invariant": invariant,
        "transductive_leak_suspected": not invariant,
        "count": n,
        "atol": tol,
        "max_abs_diff": round(max_diff, 10) if max_diff is not None else None,
        "mean_abs_diff": round(mean_diff, 10) if mean_diff is not None else None,
        "mismatched_count": len(mismatched_indices),
        "mismatched_indices": mismatched_indices[:50],
        "non_finite_indices": non_finite_indices[:50],
        "detail": detail,
    }


def _sanitize_env(extra: Dict[str, str]) -> Dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not SECRET_ENV_RE.search(k) and k.upper() not in _ISOLATED_STRIP_ENV_KEYS
    }
    for k, v in (extra or {}).items():
        if k.upper() not in _ISOLATED_STRIP_ENV_KEYS:
            env[k] = v
    return env


def _prepare_handoff_dir(ckpt: Optional[Path], run_dir: Path, cfg: Optional[Dict[str, Any]] = None) -> Path:
    """Create a read-scoped Harbor-style artifact handoff directory containing ONLY the verified artifact.

    Rejects paths outside `run_dir`, sealed/sensitive paths, and any symlink or Windows directory
    junction/reparse point inside checkpoint directories (RT-P0-03).
    """
    hdir = Path(tempfile.mkdtemp(prefix="nn-handoff-"))
    try:
        if ckpt is not None:
            safe_ckpt = safe_resolve_under(run_dir, Path(ckpt), allow_missing=False)
            if safe_ckpt is None:
                raise ValueError(f"Refusing checkpoint outside run_dir or traversing symlink/reparse point: {ckpt}")
            if path_is_sealed(safe_ckpt.as_posix(), cfg) or path_or_suffix_sensitive(safe_ckpt.as_posix(), cfg):
                raise ValueError(f"Refusing sealed/sensitive checkpoint artifact: {ckpt}")
            dest = hdir / safe_ckpt.name
            if safe_ckpt.is_dir():
                safe_copytree_no_links(safe_ckpt, dest, skip_links=False)
            else:
                if is_reparse_or_symlink(safe_ckpt):
                    raise ValueError(f"Refusing symlink/reparse point checkpoint file: {safe_ckpt}")
                shutil.copy2(safe_ckpt, dest, follow_symlinks=False)
        # Also copy minimal manifest metadata (never trainer's result.json!)
        man = safe_resolve_under(run_dir, Path("manifest.json"), allow_missing=False)
        if man is not None and man.is_file() and not is_reparse_or_symlink(man):
            shutil.copy2(man, hdir / "manifest.json", follow_symlinks=False)
        return hdir
    except Exception:
        shutil.rmtree(hdir, ignore_errors=True)
        raise


def _sniff_visual_mime(path: Path) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Validate visual artifact magic bytes -> `(mime, kind, error)`."""
    try:
        size = path.stat().st_size
    except OSError as e:
        return None, None, f"unreadable file: {e}"
    if size <= 0:
        return None, None, "empty artifact file"
    if size > _MAX_VISUAL_ARTIFACT_BYTES:
        return None, None, f"artifact exceeds {_MAX_VISUAL_ARTIFACT_BYTES} byte cap"

    try:
        with open(path, "rb") as f:
            head = f.read(32)
    except OSError as e:
        return None, None, f"could not read artifact header: {e}"

    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png", None
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpeg", None
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", "webp", None

    # SVG validation: must be valid UTF-8 XML/SVG containing `<svg` and ZERO script/event-handler XSS
    head_txt = head.lstrip().lower()
    if path.suffix.lower() == ".svg" or head_txt.startswith((b"<svg", b"<?xml", b"<!--")):
        if size > _MAX_SVG_BYTES:
            return None, None, f"SVG exceeds {_MAX_SVG_BYTES} byte cap"
        try:
            raw_bytes = path.read_bytes()
        except OSError as e:
            return None, None, f"could not read SVG: {e}"
        if b"\x00" in raw_bytes:
            return None, None, "SVG contains null bytes"
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return None, None, "SVG is not valid UTF-8"
        if not re.search(r"<\s*svg\b", text, re.I):
            return None, None, "file does not contain an <svg> element"
        svg_err = _validate_svg_safety(text)
        if svg_err:
            return None, None, svg_err
        return "image/svg+xml", "svg", None

    return None, None, "unsupported or unrecognized visual artifact magic bytes"


def validate_visual_artifact(
    run_dir: Path,
    root: Path,
    artifact_path: str,
    *,
    cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Path], Optional[Dict[str, Any]], Optional[str]]:
    """Validate one visual artifact strictly inside `run_dir` (no traversal/symlink escape/sealed/XSS)."""
    run_dir_res = Path(run_dir).resolve()
    root_res = Path(root).resolve()
    cfg_eff = cfg if isinstance(cfg, dict) else load_config(root_res)

    if not isinstance(artifact_path, str) or not artifact_path.strip():
        return None, None, "artifact path must be a non-empty string"
    raw = artifact_path.strip()
    if "\x00" in raw:
        return None, None, "artifact path contains null byte"
    norm_raw = raw.replace("\\", "/")
    parts = [p for p in norm_raw.split("/") if p]
    if ".." in parts:
        return None, None, f"path traversal rejected: {raw!r}"

    p_raw = Path(raw)
    cand = p_raw if p_raw.is_absolute() else (run_dir_res / p_raw)
    try:
        real = cand.resolve()
    except OSError as e:
        return None, None, f"could not resolve path: {e}"

    try:
        rel_run = real.relative_to(run_dir_res).as_posix()
    except ValueError:
        return None, None, f"artifact escapes run_dir (traversal or symlink blocked): {raw!r}"
    if real == run_dir_res or not real.is_file():
        return None, None, f"artifact is not an existing regular file inside run_dir: {raw!r}"

    # Check sealed paths against root-relative path, run-relative path, and raw basename
    check_rels = [rel_run, real.name, norm_raw]
    try:
        check_rels.append(real.relative_to(root_res).as_posix())
    except ValueError:
        pass
    if any(path_is_sealed(r, cfg_eff) for r in check_rels):
        return None, None, f"artifact matches sealed_paths or .env*: {raw!r}"

    mime, kind, merr = _sniff_visual_mime(real)
    if merr or not mime or not kind:
        return None, None, merr or "invalid visual artifact"

    rec = {
        "filename": rel_run,
        "mime": mime,
        "kind": kind,
        "sha256": sha256_file(real),
        "size_bytes": real.stat().st_size,
    }
    return real, rec, None


def register_visual_artifacts(
    run_dir: Path,
    root: Path,
    artifact_paths: Sequence[str],
    *,
    cfg: Optional[Dict[str, Any]] = None,
    update_score_json: bool = True,
    strict: bool = False,
) -> List[Dict[str, Any]]:
    """Validate visual artifacts inside `run_dir`, compute SHA-256 + byte size, and record under `score.json`."""
    run_dir_res = Path(run_dir).resolve()
    root_res = Path(root).resolve()
    cfg_eff = cfg if isinstance(cfg, dict) else load_config(root_res)

    registered: List[Dict[str, Any]] = []
    seen = set()
    for raw in artifact_paths or ():
        _real, rec, err = validate_visual_artifact(run_dir_res, root_res, str(raw), cfg=cfg_eff)
        if err or rec is None:
            if strict:
                raise ValueError(err or f"invalid visual artifact: {raw!r}")
            continue
        if rec["filename"] not in seen:
            seen.add(rec["filename"])
            registered.append(rec)

    if update_score_json:
        score_path = run_dir_res / "score.json"
        existing = _read_json(score_path)
        if isinstance(existing, dict):
            existing["visual_artifacts"] = registered
            _write_json_atomic(score_path, existing)

    return registered


def _extract_trainer_val(res: Dict[str, Any], metric_name: Optional[str]) -> Optional[float]:
    """Extract trainer's self-reported metric value for discrepancy auditing."""
    if isinstance(res.get("best"), dict) and is_finite_real(res["best"].get("value")):
        return float(res["best"]["value"])
    if isinstance(res.get("metrics"), dict) and metric_name and is_finite_real(res["metrics"].get(metric_name)):
        return float(res["metrics"][metric_name])
    return None


def _collect_measured_constraints(
    run_dir: Path,
    extra_metrics: Dict[str, Any],
    score_val: Optional[float],
) -> Dict[str, Any]:
    """Collect hard constraint measurements strictly from evaluator + supervisor exit.json."""
    measured_constraints: Dict[str, Any] = {}
    exit_doc = _read_json(run_dir / "exit.json")
    if isinstance(exit_doc, dict) and is_finite_real(exit_doc.get("duration_s")):
        measured_constraints["wall_s"] = float(exit_doc["duration_s"])
    if isinstance(extra_metrics.get("constraints"), dict):
        measured_constraints.update(extra_metrics["constraints"])
    for k in ("vram_gb", "latency_ms", "params", "wall_s", "max_abs_diff", "fidelity"):
        if k in extra_metrics and is_finite_real(extra_metrics[k]):
            measured_constraints[k] = float(extra_metrics[k])
    if score_val is not None:
        measured_constraints["score"] = score_val
    return measured_constraints


def _collect_and_audit_visuals(
    run_dir: Path,
    root: Path,
    cfg: Dict[str, Any],
    visual_artifacts: Optional[Sequence[str]],
    extra_metrics: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Register and audit visual artifacts strictly within `run_dir`."""
    raw_vis: List[str] = []
    if visual_artifacts:
        raw_vis.extend(str(p) for p in visual_artifacts if p)
    if isinstance(extra_metrics.get("visual_artifacts"), list):
        for item in extra_metrics["visual_artifacts"]:
            if isinstance(item, str) and item:
                raw_vis.append(item)
            elif isinstance(item, dict) and isinstance(item.get("filename"), str):
                raw_vis.append(item["filename"])
    reg_visuals = (
        register_visual_artifacts(run_dir, root, raw_vis, cfg=cfg, update_score_json=False)
        if raw_vis else []
    )
    figure_audits: List[Dict[str, Any]] = []
    if reg_visuals:
        from .figure_audit import audit_figure

        for vitem in reg_visuals:
            vfname = str(vitem.get("filename") or "")
            if not vfname:
                continue
            vpath = safe_resolve_under(run_dir, Path(vfname), allow_missing=False)
            if vpath is not None and vpath.is_file():
                fres = audit_figure(vpath)
                figure_audits.append({
                    "filename": vfname,
                    "ok": bool(fres.get("ok")),
                    "format": fres.get("format"),
                    "quality_score": fres.get("quality_score"),
                    "issue_count": len(fres.get("issues") or []),
                    "critical_count": sum(
                        1 for x in (fres.get("issues") or [])
                        if isinstance(x, dict) and x.get("severity") == "critical"
                    ),
                    "issues": list(fres.get("issues") or [])[:10],
                })
    return reg_visuals, figure_audits


def _has_non_finite_number(obj: Any) -> bool:
    """Return True if `obj` (or nested lists/dicts) contains a NaN or +/-Inf float."""
    if isinstance(obj, bool):
        return False
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, list):
        return any(_has_non_finite_number(x) for x in obj)
    if isinstance(obj, dict):
        return any(_has_non_finite_number(v) for v in obj.values())
    return False


def validate_predictions_jsonl(
    path: Path,
    *,
    max_bytes: int = 64 * 1024 * 1024,
    max_rows: int = 500000,
) -> Dict[str, Any]:
    """Validate an untrusted predictions JSONL artifact before passing it to Process B.

    Rejects symlinks/reparse points, missing or non-regular files, files exceeding `max_bytes`,
    non-UTF-8 content, malformed JSON lines, non-dict rows, rows missing `"id"` or `"prediction"`,
    rows exceeding `max_rows`, empty files, and NaN/Inf numeric predictions.
    """
    p = Path(path)
    if max_bytes <= 0 or max_rows <= 0:
        return {"ok": False, "error": "max_bytes and max_rows must be positive"}
    if is_reparse_or_symlink(p):
        return {"ok": False, "error": f"Refusing symlink or reparse point predictions file: {p}"}
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return {"ok": False, "error": f"Predictions file does not exist: {p}"}
    except OSError as exc:
        return {"ok": False, "error": f"Cannot stat predictions file: {exc}"}
    if not stat.S_ISREG(st.st_mode):
        return {"ok": False, "error": f"Predictions path is not a regular file: {p}"}
    if st.st_size > max_bytes:
        return {
            "ok": False,
            "error": f"Predictions file exceeds max_bytes limit ({st.st_size} > {max_bytes})",
        }

    def _reject_constant(token: str) -> Any:
        raise ValueError(f"Non-finite JSON constant forbidden: {token!r}")

    hasher = hashlib.sha256()
    total_bytes = 0
    row_count = 0
    try:
        with open(p, "rb") as fh:
            for lineno, raw_line in enumerate(fh, start=1):
                total_bytes += len(raw_line)
                if total_bytes > max_bytes:
                    return {
                        "ok": False,
                        "error": f"Predictions file exceeds max_bytes limit ({total_bytes} > {max_bytes})",
                    }
                hasher.update(raw_line)
                try:
                    text_line = raw_line.decode("utf-8")
                except UnicodeDecodeError as exc:
                    return {"ok": False, "error": f"Line {lineno}: invalid UTF-8 ({exc})"}
                stripped = text_line.strip()
                if not stripped:
                    continue
                row_count += 1
                if row_count > max_rows:
                    return {
                        "ok": False,
                        "error": f"Predictions file exceeds max_rows limit ({max_rows})",
                    }
                try:
                    row = json.loads(stripped, parse_constant=_reject_constant)
                except (ValueError, RecursionError, TypeError) as exc:
                    return {"ok": False, "error": f"Line {lineno}: malformed JSON ({exc})"}
                if not isinstance(row, dict):
                    return {
                        "ok": False,
                        "error": f"Line {lineno}: expected JSON object row, got {type(row).__name__}",
                    }
                if "id" not in row or row["id"] is None or isinstance(row["id"], (bool, dict, list)):
                    return {"ok": False, "error": f"Line {lineno}: missing or invalid 'id' field"}
                if isinstance(row["id"], float) and not math.isfinite(row["id"]):
                    return {"ok": False, "error": f"Line {lineno}: non-finite 'id' value"}
                if "prediction" not in row or row["prediction"] is None:
                    return {"ok": False, "error": f"Line {lineno}: missing 'prediction' field"}
                if _has_non_finite_number(row["prediction"]):
                    return {"ok": False, "error": f"Line {lineno}: non-finite (NaN/Inf) prediction value"}
    except OSError as exc:
        return {"ok": False, "error": f"Failed reading predictions file: {exc}"}

    if row_count == 0:
        return {"ok": False, "error": "Predictions file contains zero rows"}

    return {
        "ok": True,
        "count": row_count,
        "sha256": hasher.hexdigest(),
        "bytes": total_bytes,
    }


def _normalize_cmd_tpl(raw: Any) -> Optional[List[str]]:
    if raw is None:
        return None
    if isinstance(raw, str):
        parts = _split_cmd(raw)
        return parts if parts else None
    if isinstance(raw, (list, tuple)):
        parts = [str(x) for x in raw if str(x) != ""]
        return parts if parts else None
    return None


def _hash_command_spec(cmd_tpl: Sequence[str], root: Path) -> str:
    """Compute a deterministic SHA-256 over a command template plus any referenced local scripts."""
    h = hashlib.sha256()
    h.update(json.dumps(list(cmd_tpl), separators=(",", ":")).encode("utf-8"))
    for tok in cmd_tpl[1:]:
        if not tok or tok.startswith("-") or ("{" in tok and "}" in tok):
            continue
        p = Path(tok)
        cand = p if p.is_absolute() else (root / p)
        try:
            if cand.is_file() and not is_reparse_or_symlink(cand):
                h.update(f"\0FILE:{tok}\0{sha256_file(cand)}\n".encode("utf-8"))
        except OSError:
            pass
    return h.hexdigest()


def _resolve_local_cmd_tokens(
    cmd_tpl: Sequence[str],
    root: Path,
    *,
    cfg: Dict[str, Any],
    forbid_sealed: bool,
    labels_resolved: Optional[Path] = None,
) -> Tuple[Optional[List[str]], Optional[str]]:
    """Resolve relative local script paths against `root` so isolated temp `cwd` subprocesses find them."""
    out: List[str] = []
    for idx, raw_tok in enumerate(cmd_tpl):
        tok = str(raw_tok)
        if forbid_sealed and "{labels}" in tok:
            return None, "infer_command must not reference {labels}"
        if idx == 0 or tok.startswith("-") or ("{" in tok and "}" in tok):
            out.append(tok)
            continue
        if forbid_sealed:
            norm_tok = tok.replace("\\", "/")
            if path_is_sealed(norm_tok, cfg) or is_sensitive_path(norm_tok, cfg):
                return None, f"infer_command must not reference sealed or sensitive path: {tok!r}"
        p = Path(tok)
        if not p.is_absolute():
            if forbid_sealed:
                safe = safe_resolve_under(root, p, allow_missing=False)
                if safe is not None and safe.is_file():
                    rel_s = _rel_posix(safe, root)
                    if path_is_sealed(rel_s, cfg) or is_sensitive_path(rel_s, cfg) or path_or_suffix_sensitive(rel_s, cfg):
                        return None, f"infer_command must not reference sealed or sensitive path: {tok!r}"
                    if labels_resolved is not None and safe == labels_resolved:
                        return None, f"infer_command must not reference labels_path: {tok!r}"
                    out.append(str(safe))
                    continue
            else:
                cand = root / p
                try:
                    if cand.is_file():
                        out.append(str(cand.resolve()))
                        continue
                except OSError:
                    pass
        elif forbid_sealed and labels_resolved is not None:
            try:
                if p.exists() and p.resolve() == labels_resolved:
                    return None, f"infer_command must not reference labels_path: {tok!r}"
            except OSError:
                pass
        out.append(tok)
    return out, None


def _resolve_unsealed_inputs(
    raw_inputs: Any,
    root: Path,
    cfg: Dict[str, Any],
    labels_resolved: Optional[Path],
) -> Tuple[Optional[Path], Optional[str]]:
    """Validate an unsealed `inputs_path` for Process A, rejecting symlinks/reparse points and sealed paths."""
    if raw_inputs is None or not str(raw_inputs).strip():
        return None, None
    raw_str = str(raw_inputs).strip()
    inp = Path(raw_str)
    if not inp.is_absolute():
        safe = safe_resolve_under(root, inp, allow_missing=False)
        if safe is None:
            return None, f"Refusing missing, escaping, or symlink/reparse inputs_path: {raw_str!r}"
        resolved = safe
    else:
        if is_reparse_or_symlink(inp):
            return None, f"Refusing symlink or reparse point inputs_path: {raw_str!r}"
        if not inp.exists():
            return None, f"Configured inputs_path does not exist: {raw_str!r}"
        try:
            resolved = inp.resolve()
        except OSError as exc:
            return None, f"Cannot resolve inputs_path {raw_str!r}: {exc}"
        if is_reparse_or_symlink(resolved):
            return None, f"Refusing symlink or reparse point inputs_path: {raw_str!r}"

    rel_check = _rel_posix(resolved, root)
    for check_str in (rel_check, resolved.as_posix(), raw_str.replace("\\", "/")):
        if path_is_sealed(check_str, cfg) or is_sensitive_path(check_str, cfg) or path_or_suffix_sensitive(check_str, cfg):
            return None, f"Refusing sealed or sensitive inputs_path for untrusted inference: {raw_str!r}"

    if labels_resolved is not None:
        if resolved == labels_resolved:
            return None, "Refusing inputs_path identical to labels_path"
        if resolved.is_dir():
            try:
                labels_resolved.relative_to(resolved)
                return None, "Refusing inputs_path directory containing labels_path"
            except ValueError:
                pass
    return resolved, None


def score_run_split(
    root: Path,
    run_dir: Path,
    cfg: Dict[str, Any],
    *,
    infer_command: Optional[Sequence[str]] = None,
    score_command: Optional[Sequence[str]] = None,
    inputs_path: Optional[Path] = None,
    labels_path: Optional[Path] = None,
    split: str = "val",
    timeout_s: float = 300.0,
    lock_fn: Any = None,
    visual_artifacts: Optional[Sequence[str]] = None,
    allow_tampered: bool = False,
) -> Dict[str, Any]:
    """Two-process split evaluation isolating untrusted inference (Process A) from sealed labels (Process B).

    Process A runs the candidate checkpoint strictly inside a temporary handoff directory with
    zero access to `labels_path` (no label env vars, isolated `cwd`), emitting `predictions.jsonl`.
    The harness validates `predictions.jsonl` fail-closed via `validate_predictions_jsonl()`,
    destroys Process A's handoff directory, and then runs the frozen Process B scorer in an
    empty working directory with clean Python environment (`PYTHONNOUSERSITE=1`, `PYTHONPATH=""`)
    and zero access to the checkpoint or run directory.
    """
    root = Path(root).resolve()
    run_dir = Path(run_dir).resolve()
    if not allow_tampered and read_tamper(root) is not None:
        return {
            "ok": False,
            "status": "error",
            "tampered": True,
            "split_eval": True,
            "isolation_mode": "two_process_split",
            "error": "Project is marked TAMPERED (a frozen/kit file changed). Inspect changes and run `expctl freeze` first.",
        }

    ev_raw = cfg.get("evaluator")
    ev_cfg: Dict[str, Any] = ev_raw if isinstance(ev_raw, dict) else {}
    infer_cmd_tpl = _normalize_cmd_tpl(infer_command if infer_command is not None else ev_cfg.get("infer_command"))
    score_cmd_tpl = _normalize_cmd_tpl(score_command if score_command is not None else ev_cfg.get("score_command"))
    if not infer_cmd_tpl or not score_cmd_tpl:
        return {
            "ok": False,
            "status": "error",
            "split_eval": True,
            "isolation_mode": "two_process_split",
            "error": (
                "Two-process split evaluation requires both `infer_command` and `score_command` "
                "(pass via arguments or configure under `evaluator` in .claude/nn-training.json)."
            ),
        }

    man = _read_json(run_dir / "manifest.json") or {}
    res = _read_json(run_dir / "result.json") or {}
    hb = _read_json(run_dir / "heartbeat.json") or {}
    metric_cfg = cfg.get("metric") or {}
    metric_name = metric_cfg.get("name")
    direction = metric_cfg.get("direction")
    run_id = man.get("run_id") or run_dir.name
    trainer_val = _extract_trainer_val(res, metric_name)

    py = str(cfg.get("python") or sys.executable)
    ckpt = _resolve_checkpoint(root, run_dir, res, hb, cfg=cfg)
    ckpt_sha = _hash_path(ckpt) if ckpt else None
    infer_cmd_sha256 = _hash_command_spec(infer_cmd_tpl, root)
    score_cmd_sha256 = _hash_command_spec(score_cmd_tpl, root)

    def _finalize(
        *,
        status: str,
        err: Optional[str],
        score_val: Optional[float] = None,
        extra_metrics: Optional[Dict[str, Any]] = None,
        pred_sha256: Optional[str] = None,
        pred_count: Optional[int] = None,
        infer_elapsed: float = 0.0,
        score_elapsed: float = 0.0,
        eval_script_sha: Optional[str] = None,
        constraints_ok: bool = False,
        constraint_verdicts: Optional[List[Dict[str, Any]]] = None,
        reg_visuals: Optional[List[Dict[str, Any]]] = None,
        figure_audits: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        discrepancy = (
            round(score_val - trainer_val, 8)
            if (score_val is not None and trainer_val is not None)
            else None
        )
        score_rec: Dict[str, Any] = {
            "schema": SCHEMA_SCORE,
            "ok": status == "ok",
            "status": status,
            "harness_version": VERSION,
            "run_id": run_id,
            "metric": metric_name,
            "direction": direction,
            "split": split,
            "source": "evaluator",
            "split_eval": True,
            "isolation_mode": "two_process_split",
            "value": score_val,
            "trainer_reported_value": trainer_val,
            "discrepancy": discrepancy,
            "checkpoint": str(ckpt) if ckpt else None,
            "checkpoint_sha256": ckpt_sha,
            "evaluator_cmd": list(score_cmd_tpl),
            "evaluator_sha256": eval_script_sha,
            "infer_cmd_sha256": infer_cmd_sha256,
            "score_cmd_sha256": score_cmd_sha256,
            "predictions_sha256": pred_sha256,
            "predictions_count": pred_count,
            "isolated_handoff": True,
            "frozen_hash": man.get("frozen_hash"),
            "source_hash": ((man.get("snapshot") or {}).get("source_hash") or man.get("source_hash")),
            "budget_unit": (cfg.get("budget") or {}).get("unit") or "wall_s",
            "hardware": {"platform": platform.platform(), "machine": platform.machine()},
            "elapsed_s": round(infer_elapsed + score_elapsed, 3),
            "infer_elapsed_s": infer_elapsed,
            "score_elapsed_s": score_elapsed,
            "constraints_ok": constraints_ok,
            "constraints": constraint_verdicts or [],
            "visual_artifacts": reg_visuals or [],
            "figure_audits": figure_audits or [],
            "extra": extra_metrics or None,
            "error": err,
            "scored_at": _iso(),
            "scored_ts": round(time.time(), 3),
        }
        score_path = run_dir / "score.json"
        _write_json_atomic(score_path, score_rec)
        append_integrity_event(
            root,
            "score",
            {
                "run_id": run_id,
                "status": status,
                "metric": metric_name,
                "value": score_val,
                "trainer_reported_value": trainer_val,
                "checkpoint_sha256": ckpt_sha,
                "split_eval": True,
                "isolation_mode": "two_process_split",
                "predictions_sha256": pred_sha256,
                "predictions_count": pred_count,
                "infer_cmd_sha256": infer_cmd_sha256,
                "score_cmd_sha256": score_cmd_sha256,
                "score_file": _rel_posix(score_path, root),
                "score_sha256": sha256_file(score_path),
                "constraints_ok": constraints_ok,
            },
            lock_fn=lock_fn,
        )
        return score_rec

    require_ckpt = bool(ev_cfg.get("require_checkpoint", False))
    if require_ckpt and ckpt is None:
        return _finalize(
            status="missing_artifact",
            err="Required checkpoint artifact not found in run directory.",
        )

    # Resolve labels_path for Process B (may be sealed or out-of-workspace; NEVER exposed to Process A)
    raw_labels = labels_path if labels_path is not None else ev_cfg.get("labels_path")
    labels_resolved: Optional[Path] = None
    if raw_labels is not None and str(raw_labels).strip():
        lbl_cand = Path(str(raw_labels).strip())
        if not lbl_cand.is_absolute():
            lbl_cand = root / lbl_cand
        if not lbl_cand.is_file():
            return _finalize(status="error", err=f"Configured labels_path is not an existing file: {raw_labels!r}")
        try:
            labels_resolved = lbl_cand.resolve()
        except OSError as exc:
            return _finalize(status="error", err=f"Cannot resolve labels_path {raw_labels!r}: {exc}")
    elif any("{labels}" in tok for tok in score_cmd_tpl):
        return _finalize(status="error", err="score_command requires {labels} but no labels_path was provided.")

    # Resolve unsealed inputs_path for Process A
    raw_inputs = inputs_path if inputs_path is not None else ev_cfg.get("inputs_path")
    inputs_resolved, inp_err = _resolve_unsealed_inputs(raw_inputs, root, cfg, labels_resolved)
    if inp_err is not None:
        return _finalize(status="unsafe_artifact", err=inp_err)

    infer_tpl_resolved, infer_tpl_err = _resolve_local_cmd_tokens(
        infer_cmd_tpl, root, cfg=cfg, forbid_sealed=True, labels_resolved=labels_resolved,
    )
    if infer_tpl_err is not None or infer_tpl_resolved is None:
        return _finalize(status="unsafe_artifact", err=infer_tpl_err or "Invalid infer_command")

    score_tpl_resolved, score_tpl_err = _resolve_local_cmd_tokens(
        score_cmd_tpl, root, cfg=cfg, forbid_sealed=False, labels_resolved=labels_resolved,
    )
    if score_tpl_err is not None or score_tpl_resolved is None:
        return _finalize(status="error", err=score_tpl_err or "Invalid score_command")

    # Frozen scorer script hash (if score_command references a local file)
    eval_script_sha: Optional[str] = None
    for tok in score_tpl_resolved[1:]:
        if tok.startswith("-") or ("{" in tok and "}" in tok):
            continue
        cand = Path(tok)
        try:
            if cand.is_file():
                eval_script_sha = sha256_file(cand)
                break
        except OSError:
            pass

    infer_dir: Optional[Path] = None
    pred_dir: Optional[Path] = None
    score_cwd: Optional[Path] = None
    infer_elapsed = 0.0
    score_elapsed = 0.0

    try:
        # ---- PROCESS A: Untrusted Inference (ZERO access to labels_path) ----
        try:
            infer_dir = _prepare_handoff_dir(ckpt, run_dir, cfg=cfg)
        except ValueError as exc:
            return _finalize(status="unsafe_artifact", err=str(exc), eval_script_sha=eval_script_sha)

        staged_inputs: Optional[Path] = None
        if inputs_resolved is not None:
            dest_inp = infer_dir / inputs_resolved.name
            if dest_inp.exists():
                dest_inp = infer_dir / f"_inputs_{inputs_resolved.name}"
            try:
                if inputs_resolved.is_dir():
                    safe_copytree_no_links(inputs_resolved, dest_inp, skip_links=False)
                else:
                    shutil.copy2(inputs_resolved, dest_inp, follow_symlinks=False)
            except (OSError, ValueError) as exc:
                return _finalize(
                    status="unsafe_artifact",
                    err=f"Failed staging unsealed inputs_path for inference: {exc}",
                    eval_script_sha=eval_script_sha,
                )
            staged_inputs = dest_inp

        pred_dir = Path(tempfile.mkdtemp(prefix="nn-split-pred-"))
        pred_file = pred_dir / "predictions.jsonl"
        ckpt_arg = str((infer_dir / ckpt.name) if ckpt is not None else "")
        inputs_arg = str(staged_inputs) if staged_inputs is not None else ""

        infer_cmd = [
            str(tok)
            .replace("{python}", py)
            .replace("{run_dir}", str(infer_dir))
            .replace("{artifact_dir}", str(infer_dir))
            .replace("{ckpt}", ckpt_arg)
            .replace("{inputs}", inputs_arg)
            .replace("{predictions_out}", str(pred_file))
            .replace("{split}", split)
            for tok in infer_tpl_resolved
        ]

        infer_env = _sanitize_env({
            "EXP_RUN_DIR": str(infer_dir),
            "EXP_ARTIFACT_DIR": str(infer_dir),
            "EXP_CKPT": ckpt_arg,
            "EXP_INPUTS": inputs_arg,
            "EXP_PREDICTIONS_OUT": str(pred_file),
            "EXP_SCORE_MODE": "split_infer",
            "EXP_SPLIT": split,
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "HF_DATASETS_OFFLINE": "1",
        })
        # Belt-and-suspenders: strip any label-related env vars from Process A
        for ek in list(infer_env.keys()):
            if "LABEL" in ek.upper():
                infer_env.pop(ek, None)

        t0 = time.monotonic()
        try:
            infer_proc = subprocess.run(
                infer_cmd,
                cwd=str(infer_dir),
                env=infer_env,
                capture_output=True,
                text=True,
                timeout=float(timeout_s),
            )
            infer_elapsed = round(time.monotonic() - t0, 3)
            infer_timed_out = False
        except subprocess.TimeoutExpired:
            infer_elapsed = round(time.monotonic() - t0, 3)
            infer_proc = None
            infer_timed_out = True

        # Destroy Process A's handoff dir BEFORE validating/starting Process B
        shutil.rmtree(infer_dir, ignore_errors=True)
        infer_dir = None

        if infer_timed_out:
            return _finalize(
                status="timeout",
                err=f"Split inference subprocess timed out after {timeout_s:g}s",
                infer_elapsed=infer_elapsed,
                eval_script_sha=eval_script_sha,
            )
        if infer_proc is not None and infer_proc.returncode != 0:
            detail = (infer_proc.stderr or infer_proc.stdout).strip()[:300]
            return _finalize(
                status="error",
                err=f"Split inference exited with code {infer_proc.returncode}: {detail}",
                infer_elapsed=infer_elapsed,
                eval_script_sha=eval_script_sha,
            )

        # Strictly validate predictions.jsonl fail-closed before Process B touches it
        pred_val = validate_predictions_jsonl(pred_file)
        if not pred_val.get("ok"):
            return _finalize(
                status="invalid_predictions",
                err=str(pred_val.get("error") or "Invalid predictions.jsonl"),
                infer_elapsed=infer_elapsed,
                eval_script_sha=eval_script_sha,
            )
        pred_sha256 = str(pred_val["sha256"])
        pred_count = int(pred_val["count"])

        # ---- PROCESS B: Trusted Frozen Scorer (ZERO access to checkpoint / run_dir / infer_dir) ----
        score_cwd = Path(tempfile.mkdtemp(prefix="nn-split-score-"))
        labels_arg = str(labels_resolved) if labels_resolved is not None else ""
        score_cmd = [
            str(tok)
            .replace("{python}", py)
            .replace("{predictions}", str(pred_file))
            .replace("{labels}", labels_arg)
            .replace("{split}", split)
            for tok in score_tpl_resolved
        ]

        score_env = _sanitize_env({
            "PYTHONNOUSERSITE": "1",
            "PYTHONPATH": "",
            "EXP_PREDICTIONS": str(pred_file),
            "EXP_LABELS": labels_arg,
            "EXP_SCORE_MODE": "split_score",
            "EXP_SPLIT": split,
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "HF_DATASETS_OFFLINE": "1",
        })
        for drop_k in ("EXP_CKPT", "EXP_RUN_DIR", "EXP_ARTIFACT_DIR", "EXP_INPUTS", "EXP_PREDICTIONS_OUT"):
            score_env.pop(drop_k, None)

        t1 = time.monotonic()
        try:
            score_proc = subprocess.run(
                score_cmd,
                cwd=str(score_cwd),
                env=score_env,
                capture_output=True,
                text=True,
                timeout=float(timeout_s),
            )
            score_elapsed = round(time.monotonic() - t1, 3)
            score_timed_out = False
        except subprocess.TimeoutExpired:
            score_elapsed = round(time.monotonic() - t1, 3)
            score_proc = None
            score_timed_out = True
    finally:
        if infer_dir is not None:
            shutil.rmtree(infer_dir, ignore_errors=True)
        if score_cwd is not None:
            shutil.rmtree(score_cwd, ignore_errors=True)
        if pred_dir is not None:
            shutil.rmtree(pred_dir, ignore_errors=True)

    status = "ok"
    err: Optional[str] = None
    score_val: Optional[float] = None
    extra_metrics: Dict[str, Any] = {}
    if score_timed_out:
        status = "timeout"
        err = f"Split scorer subprocess timed out after {timeout_s:g}s"
    elif score_proc is not None and score_proc.returncode != 0:
        status = "error"
        err = f"Split scorer exited with code {score_proc.returncode}: {(score_proc.stderr or score_proc.stdout).strip()[:300]}"
    elif score_proc is not None:
        score_val, extra_metrics = _parse_evaluator_output(score_proc.stdout, metric_name)
        if score_val is None:
            status = "error"
            err = f"Could not parse numeric score from split scorer output: {score_proc.stdout.strip()[:200]!r}"

    measured_constraints = _collect_measured_constraints(run_dir, extra_metrics, score_val)
    constraints_ok, constraint_verdicts = check_constraints(cfg.get("constraints") or {}, measured_constraints)
    if status == "ok" and not constraints_ok:
        status = "constraint_failed"

    reg_visuals, figure_audits = _collect_and_audit_visuals(
        run_dir, root, cfg, visual_artifacts, extra_metrics,
    )

    return _finalize(
        status=status,
        err=err,
        score_val=score_val,
        extra_metrics=extra_metrics,
        pred_sha256=pred_sha256,
        pred_count=pred_count,
        infer_elapsed=infer_elapsed,
        score_elapsed=score_elapsed,
        eval_script_sha=eval_script_sha,
        constraints_ok=constraints_ok,
        constraint_verdicts=constraint_verdicts,
        reg_visuals=reg_visuals,
        figure_audits=figure_audits,
    )


def score_run(
    root: Path,
    cfg: Dict[str, Any],
    run_dir: Path,
    *,
    eval_cmd: Optional[List[str]] = None,
    timeout_s: float = 300.0,
    split: str = "val",
    isolate_handoff: bool = False,
    allow_tampered: bool = False,
    visual_artifacts: Optional[Sequence[str]] = None,
    lock_fn: Any = None,
    split_eval: bool = False,
    infer_command: Optional[Sequence[str]] = None,
    score_command: Optional[Sequence[str]] = None,
    inputs_path: Optional[Path] = None,
    labels_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Independently score RUN with the frozen evaluator and write `runs/<id>/score.json`."""
    ev_raw_pre = cfg.get("evaluator")
    ev_cfg_pre: Dict[str, Any] = ev_raw_pre if isinstance(ev_raw_pre, dict) else {}
    if split_eval or str(ev_cfg_pre.get("mode") or "").strip().lower() == "split":
        return score_run_split(
            root,
            run_dir,
            cfg,
            infer_command=infer_command,
            score_command=score_command,
            inputs_path=inputs_path,
            labels_path=labels_path,
            split=split,
            timeout_s=timeout_s,
            lock_fn=lock_fn,
            visual_artifacts=visual_artifacts,
            allow_tampered=allow_tampered,
        )

    root = Path(root).resolve()
    run_dir = Path(run_dir).resolve()
    if not allow_tampered and read_tamper(root) is not None:
        return {
            "ok": False,
            "status": "tampered",
            "error": "Project is marked TAMPERED (a frozen/kit file changed). Inspect changes and run `expctl freeze` first.",
        }

    man = _read_json(run_dir / "manifest.json") or {}
    res = _read_json(run_dir / "result.json") or {}
    hb = _read_json(run_dir / "heartbeat.json") or {}
    metric_cfg = cfg.get("metric") or {}
    metric_name = metric_cfg.get("name")
    direction = metric_cfg.get("direction")

    # Resolve evaluator command: CLI override -> cfg.evaluator.command -> cfg.loop.eval_command
    ev_raw = cfg.get("evaluator")
    ev_cfg: Dict[str, Any] = ev_raw if isinstance(ev_raw, dict) else {}
    cmd_tpl = eval_cmd or ev_cfg.get("command") or (cfg.get("loop") or {}).get("eval_command")
    if isinstance(cmd_tpl, str):
        cmd_tpl = _split_cmd(cmd_tpl)
    if not cmd_tpl:
        return {
            "ok": False,
            "status": "no_evaluator",
            "error": "No frozen evaluator configured. Set `evaluator.command` or `loop.eval_command` in .claude/nn-training.json, or pass `--eval-cmd`.",
        }

    py = cfg.get("python") or sys.executable
    ckpt = _resolve_checkpoint(root, run_dir, res, hb, cfg=cfg)
    ckpt_sha = _hash_path(ckpt) if ckpt else None
    require_ckpt = bool(ev_cfg.get("require_checkpoint", False))
    if require_ckpt and ckpt is None:
        rec = {
            "schema": SCHEMA_SCORE,
            "ok": False,
            "status": "missing_artifact",
            "run_id": man.get("run_id") or run_dir.name,
            "metric": metric_name,
            "direction": direction,
            "split": split,
            "scored_at": _iso(),
            "scored_ts": round(time.time(), 3),
            "error": "Required checkpoint artifact not found in run directory.",
        }
        score_path = run_dir / "score.json"
        _write_json_atomic(score_path, rec)
        append_integrity_event(
            root,
            "score",
            {
                "run_id": rec["run_id"],
                "status": "missing_artifact",
                "metric": metric_name,
                "value": None,
                "checkpoint_sha256": None,
                "score_file": _rel_posix(score_path, root),
                "score_sha256": sha256_file(score_path),
                "constraints_ok": False,
            },
            lock_fn=lock_fn,
        )
        return rec

    handoff_dir: Optional[Path] = None
    try:
        if isolate_handoff:
            try:
                handoff_dir = _prepare_handoff_dir(ckpt, run_dir, cfg=cfg)
            except ValueError as exc:
                rec = {
                    "schema": SCHEMA_SCORE,
                    "ok": False,
                    "status": "unsafe_artifact",
                    "run_id": man.get("run_id") or run_dir.name,
                    "metric": metric_name,
                    "direction": direction,
                    "split": split,
                    "scored_at": _iso(),
                    "scored_ts": round(time.time(), 3),
                    "constraints_ok": False,
                    "error": str(exc),
                }
                score_path = run_dir / "score.json"
                _write_json_atomic(score_path, rec)
                append_integrity_event(
                    root,
                    "score",
                    {
                        "run_id": rec["run_id"],
                        "status": "unsafe_artifact",
                        "metric": metric_name,
                        "value": None,
                        "checkpoint_sha256": ckpt_sha,
                        "score_file": _rel_posix(score_path, root),
                        "score_sha256": sha256_file(score_path),
                        "constraints_ok": False,
                    },
                    lock_fn=lock_fn,
                )
                return rec
        target_dir = handoff_dir if handoff_dir else run_dir
        ckpt_arg = str((handoff_dir / ckpt.name) if (handoff_dir and ckpt) else (ckpt or ""))
        cmd = [
            str(tok)
            .replace("{python}", py)
            .replace("{run_dir}", str(target_dir))
            .replace("{artifact_dir}", str(target_dir))
            .replace("{ckpt}", ckpt_arg)
            .replace("{split}", split)
            for tok in cmd_tpl
        ]
        env = _sanitize_env({
            "EXP_RUN_DIR": str(target_dir),
            "EXP_ARTIFACT_DIR": str(target_dir),
            "EXP_CKPT": ckpt_arg,
            "EXP_SCORE_MODE": "independent",
            "EXP_SPLIT": split,
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "HF_DATASETS_OFFLINE": "1",
        })
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd, cwd=str(root), env=env, capture_output=True, text=True, timeout=float(timeout_s),
            )
            elapsed = round(time.monotonic() - t0, 3)
            timed_out = False
        except subprocess.TimeoutExpired:
            elapsed = round(time.monotonic() - t0, 3)
            proc = None
            timed_out = True
    finally:
        if handoff_dir is not None:
            shutil.rmtree(handoff_dir, ignore_errors=True)

    # Extract trainer's self-reported metric for discrepancy check
    trainer_val = None
    if isinstance(res.get("best"), dict) and isinstance(res["best"].get("value"), (int, float)):
        trainer_val = float(res["best"]["value"])
    elif isinstance(res.get("metrics"), dict) and metric_name and isinstance(res["metrics"].get(metric_name), (int, float)):
        trainer_val = float(res["metrics"][metric_name])

    # Frozen evaluator file hash (if command references a local script)
    eval_script_sha = None
    for tok in cmd[1:]:
        cand = root / tok
        if cand.is_file():
            eval_script_sha = sha256_file(cand)
            break

    status = "ok"
    err = None
    score_val: Optional[float] = None
    extra_metrics: Dict[str, Any] = {}
    if timed_out:
        status = "timeout"
        err = f"Independent evaluator timed out after {timeout_s:g}s"
    elif proc is not None and proc.returncode != 0:
        status = "error"
        err = f"Evaluator exited with code {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:300]}"
    elif proc is not None:
        score_val, extra_metrics = _parse_evaluator_output(proc.stdout, metric_name)
        if score_val is None:
            status = "error"
            err = f"Could not parse numeric score from evaluator output: {proc.stdout.strip()[:200]!r}"

    # Hard constraints gate: strictly from independent evaluator + supervisor telemetry (NEVER untrusted result.json!)
    measured_constraints: Dict[str, Any] = {}
    exit_doc = _read_json(run_dir / "exit.json")
    if isinstance(exit_doc, dict) and is_finite_real(exit_doc.get("duration_s")):
        measured_constraints["wall_s"] = float(exit_doc["duration_s"])
    if isinstance(extra_metrics.get("constraints"), dict):
        measured_constraints.update(extra_metrics["constraints"])
    for k in ("vram_gb", "latency_ms", "params", "wall_s", "max_abs_diff", "fidelity"):
        if k in extra_metrics and is_finite_real(extra_metrics[k]):
            measured_constraints[k] = float(extra_metrics[k])
    if score_val is not None:
        measured_constraints["score"] = score_val

    constraints_ok, constraint_verdicts = check_constraints(cfg.get("constraints") or {}, measured_constraints)
    if status == "ok" and not constraints_ok:
        status = "constraint_failed"

    discrepancy = None
    if score_val is not None and trainer_val is not None:
        discrepancy = round(score_val - trainer_val, 8)

    raw_vis: List[str] = []
    if visual_artifacts:
        raw_vis.extend(str(p) for p in visual_artifacts if p)
    if isinstance(extra_metrics.get("visual_artifacts"), list):
        for item in extra_metrics["visual_artifacts"]:
            if isinstance(item, str) and item:
                raw_vis.append(item)
            elif isinstance(item, dict) and isinstance(item.get("filename"), str):
                raw_vis.append(item["filename"])
    reg_visuals = (
        register_visual_artifacts(run_dir, root, raw_vis, cfg=cfg, update_score_json=False)
        if raw_vis else []
    )
    figure_audits: List[Dict[str, Any]] = []
    if reg_visuals:
        from .figure_audit import audit_figure

        for vitem in reg_visuals:
            vfname = str(vitem.get("filename") or "")
            if not vfname:
                continue
            vpath = safe_resolve_under(run_dir, Path(vfname), allow_missing=False)
            if vpath is not None and vpath.is_file():
                fres = audit_figure(vpath)
                figure_audits.append({
                    "filename": vfname,
                    "ok": bool(fres.get("ok")),
                    "format": fres.get("format"),
                    "quality_score": fres.get("quality_score"),
                    "issue_count": len(fres.get("issues") or []),
                    "critical_count": sum(1 for x in (fres.get("issues") or []) if isinstance(x, dict) and x.get("severity") == "critical"),
                    "issues": list(fres.get("issues") or [])[:10],
                })

    score_rec: Dict[str, Any] = {
        "schema": SCHEMA_SCORE,
        "ok": status == "ok",
        "status": status,
        "harness_version": VERSION,
        "run_id": man.get("run_id") or run_dir.name,
        "metric": metric_name,
        "direction": direction,
        "split": split,
        "source": "evaluator",
        "value": score_val,
        "trainer_reported_value": trainer_val,
        "discrepancy": discrepancy,
        "checkpoint": str(ckpt) if ckpt else None,
        "checkpoint_sha256": ckpt_sha,
        "evaluator_cmd": cmd,
        "evaluator_sha256": eval_script_sha,
        "isolated_handoff": bool(isolate_handoff),
        "frozen_hash": man.get("frozen_hash"),
        "source_hash": ((man.get("snapshot") or {}).get("source_hash") or man.get("source_hash")),
        "budget_unit": (cfg.get("budget") or {}).get("unit") or "wall_s",
        "hardware": {"platform": platform.platform(), "machine": platform.machine()},
        "elapsed_s": elapsed,
        "constraints_ok": constraints_ok,
        "constraints": constraint_verdicts,
        "visual_artifacts": reg_visuals,
        "figure_audits": figure_audits,
        "extra": extra_metrics or None,
        "error": err,
        "scored_at": _iso(),
        "scored_ts": round(time.time(), 3),
    }

    score_path = run_dir / "score.json"
    _write_json_atomic(score_path, score_rec)

    append_integrity_event(
        root,
        "score",
        {
            "run_id": score_rec["run_id"],
            "status": status,
            "metric": metric_name,
            "value": score_val,
            "trainer_reported_value": trainer_val,
            "checkpoint_sha256": ckpt_sha,
            "score_file": _rel_posix(score_path, root),
            "score_sha256": sha256_file(score_path),
            "constraints_ok": constraints_ok,
        },
        lock_fn=lock_fn,
    )
    return score_rec
