"""Complete execution closure & elastic/rollout determinism verification (`nn closure`, `nn determinism-check`).

Pure Python 3.8+ standard library ONLY (zero external packages, never imports PyTorch).

Provides:
1. `canonical_json_bytes(obj)` — strict cross-OS canonical UTF-8 JSON bytes (`sort_keys=True`,
   compact separators, `-0.0 -> 0.0`, NaN/Inf rejected, LF newlines) so Linux, Windows, and
   macOS yield bit-for-bit identical SHA-256 digests.
2. `compute_closure(root, cfg=None, *, tier="prod-verified", prompt_text=None, write_path=None)` —
   computes a single `closure_sha256` over git HEAD, normalized dirty diff, untracked `.py`/config
   files, lockfiles (`uv.lock`, `pylock.toml`, `pixi.lock`, `pyproject.toml`), runtime ABI,
   `experiments/data_manifest.json`, and optional eval prompt hash, with `<2s` `(path, size, mtime_ns)`
   caching in `tier="dev-fast"` vs full uncached hashing in `tier="prod-verified"`.
3. `check_elastic_determinism(...)` — verifies Zephon-style cross-world-size elastic determinism:
   effective global batch size invariant (`world_size * grad_accum * micro_bs`), step-by-step
   `batch_sha256` equality, exact first divergent step, and skipped/duplicate sample counts.
4. `check_rollout_invariance(...)` — verifies TitanRL / FlashInfer / Detent batch-invariant RLVR
   parity: exact TITO token-ID equality, rollout-vs-trainer logprob diff (`<= 0.0` under
   `strict_zero=True` or `<= tol`), and strict PyTorch determinism flag validation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ._common import (
    atomic_write_json,
    is_finite_num,
    iso_now,
    load_config,
    read_json_dict,
    safe_git,
    strip_rel_prefix,
    unescape_git_path,
)
from .version import VERSION

CLOSURE_SCHEMA = "nnharness.closure/v1"
DETERMINISM_SCHEMA = "nnharness.determinism/v1"

LOCKFILE_CANDIDATES: Tuple[str, ...] = (
    "uv.lock",
    "pylock.toml",
    "pixi.lock",
    "pyproject.toml",
)

_TEXT_SUFFIXES: Set[str] = {
    ".py", ".json", ".jsonl", ".toml", ".yaml", ".yml",
    ".cfg", ".ini", ".lock", ".txt", ".md", ".sh",
}
_UNTRACKED_TRACK_SUFFIXES: Set[str] = {
    ".py", ".json", ".toml", ".yaml", ".yml", ".cfg", ".ini", ".lock",
}
_EXCLUDED_DIR_NAMES: Set[str] = {
    ".git", "__pycache__", ".venv", "venv", "node_modules",
    ".pytest_cache", ".ruff_cache", ".mypy_cache", ".tox",
    "dist", "build", ".eggs",
}
_EXCLUDED_PREFIXES: Tuple[str, ...] = (
    ".git/",
    ".claude/state/",
    "experiments/loop/",
    "experiments/finalize/",
    "experiments/traces/",
)

# Thread-safe in-process `(abs_path, size, mtime_ns, lf_norm) -> sha256` cache for dev-fast tier.
_CACHE_LOCK = threading.Lock()
_FILE_HASH_CACHE: Dict[Tuple[str, int, int, bool], str] = {}
_MAX_CACHE_ENTRIES = 8192


# ------------------------------------------------------------------ Canonical Cross-OS JSON

def _normalize_canonical(obj: Any) -> Any:
    """Recursively normalize Python values for cross-OS canonical JSON serialization."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"canonical_json_bytes rejects non-finite float: {obj!r}")
        # Collapse IEEE-754 negative zero (-0.0) into positive 0.0
        if obj == 0.0:
            return 0.0
        return obj
    if isinstance(obj, str):
        return obj.replace("\r\n", "\n").replace("\r", "\n")
    if isinstance(obj, Path):
        return obj.as_posix()
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            if not isinstance(k, str):
                raise TypeError(f"canonical_json_bytes requires string dict keys, got {type(k).__name__}")
            nk = k.replace("\r\n", "\n").replace("\r", "\n")
            out[nk] = _normalize_canonical(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [_normalize_canonical(item) for item in obj]
    raise TypeError(f"canonical_json_bytes cannot serialize type {type(obj).__name__}")


def canonical_json_bytes(obj: Any) -> bytes:
    """Encode `obj` as cross-OS canonical UTF-8 JSON bytes (LF, sorted keys, `-0.0 -> 0.0`, no NaN/Inf)."""
    norm = _normalize_canonical(obj)
    text = json.dumps(
        norm,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")


def canonical_sha256(obj: Any) -> str:
    """Compute SHA-256 hex digest of `canonical_json_bytes(obj)`."""
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


# ------------------------------------------------------------------ Complete Execution Closure

def _hash_file_normalized(
    path: Path,
    *,
    use_cache: bool,
    cache_stats: Dict[str, int],
) -> str:
    """Hash file contents with LF normalization for text/config files; optional `(path, size, mtime_ns)` cache."""
    lf_norm = path.suffix.lower() in _TEXT_SUFFIXES
    key: Optional[Tuple[str, int, int, bool]] = None
    if use_cache:
        try:
            st = path.stat()
            key = (str(path.resolve()), int(st.st_size), int(st.st_mtime_ns), lf_norm)
        except OSError:
            key = None
        if key is not None:
            with _CACHE_LOCK:
                cached = _FILE_HASH_CACHE.get(key)
            if cached is not None:
                cache_stats["hits"] += 1
                return cached

    cache_stats["misses"] += 1
    h = hashlib.sha256()
    if lf_norm:
        data = path.read_bytes()
        # Normalize CRLF and lone CR to LF for cross-OS digest identity
        data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        h.update(data)
    else:
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
    digest = h.hexdigest()

    if use_cache and key is not None:
        with _CACHE_LOCK:
            if len(_FILE_HASH_CACHE) >= _MAX_CACHE_ENTRIES:
                _FILE_HASH_CACHE.clear()
            _FILE_HASH_CACHE[key] = digest
    return digest


_VOLATILE_MANIFEST_KEYS = frozenset({
    "generated_at",
    "created_at",
    "updated_at",
    "recorded_at",
    "timestamp",
    "elapsed_ms",
})


def _strip_volatile_manifest_fields(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: _strip_volatile_manifest_fields(v)
            for k, v in obj.items()
            if str(k) not in _VOLATILE_MANIFEST_KEYS
        }
    if isinstance(obj, list):
        return [_strip_volatile_manifest_fields(x) for x in obj]
    return obj


def _is_excluded_rel(rel: str, runs_prefix: str, skip_rel: Optional[str]) -> bool:
    norm = strip_rel_prefix(rel).lstrip("/")
    if not norm:
        return True
    # Already explicitly committed in closure_core via `data_manifest_root_merkle` & canonical digest (RT-P3-11)
    if norm == "experiments/data_manifest.json":
        return True
    if skip_rel and norm == skip_rel:
        return True
    if runs_prefix and (norm == runs_prefix.rstrip("/") or norm.startswith(runs_prefix)):
        return True
    for pref in _EXCLUDED_PREFIXES:
        if norm == pref.rstrip("/") or norm.startswith(pref):
            return True
    parts = norm.split("/")
    for seg in parts[:-1]:
        if seg in _EXCLUDED_DIR_NAMES:
            return True
    return False


def _collect_untracked_files(
    root: Path,
    *,
    in_git: bool,
    runs_prefix: str,
    skip_rel: Optional[str],
    use_cache: bool,
    cache_stats: Dict[str, int],
) -> Dict[str, str]:
    rel_paths: List[str] = []
    if in_git:
        rc, out, _ = safe_git(root, "ls-files", "--others", "--exclude-standard")
        if rc == 0:
            for line in out.splitlines():
                p = strip_rel_prefix(unescape_git_path(line)).lstrip("/")
                if not p or _is_excluded_rel(p, runs_prefix, skip_rel):
                    continue
                if Path(p).suffix.lower() in _UNTRACKED_TRACK_SUFFIXES:
                    rel_paths.append(p)
    else:
        runs_top = runs_prefix.rstrip("/").split("/")[0] if runs_prefix else "runs"
        for dirpath, dirnames, filenames in os.walk(root):
            rel_dir = Path(dirpath).relative_to(root).as_posix()
            rel_dir = "" if rel_dir == "." else rel_dir
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in _EXCLUDED_DIR_NAMES
                and d != runs_top
                and not _is_excluded_rel(f"{rel_dir}/{d}" if rel_dir else d, runs_prefix, skip_rel)
            )
            for fn in sorted(filenames):
                rel = f"{rel_dir}/{fn}" if rel_dir else fn
                if _is_excluded_rel(rel, runs_prefix, skip_rel):
                    continue
                if Path(fn).suffix.lower() in _UNTRACKED_TRACK_SUFFIXES:
                    rel_paths.append(rel)

    out_map: Dict[str, str] = {}
    for rel in sorted(set(rel_paths)):
        fp = root / rel
        if fp.is_file():
            try:
                out_map[rel] = _hash_file_normalized(fp, use_cache=use_cache, cache_stats=cache_stats)
            except OSError:
                continue
    return out_map


def _collect_runtime_abi(root: Path) -> Dict[str, Any]:
    abi: Dict[str, Any] = {
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "system": platform.system(),
        "machine": platform.machine(),
        "torch_version": None,
        "cuda_version": None,
        "driver_version": None,
        "gpu_name": None,
    }
    for cand in (
        root / ".claude" / "state" / "env.json",
        root / "experiments" / "env.json",
        root / "env.json",
    ):
        env_obj = read_json_dict(cand)
        if not env_obj:
            continue
        if env_obj.get("torch") is not None or env_obj.get("torch_version") is not None:
            abi["torch_version"] = str(env_obj.get("torch_version") or env_obj.get("torch"))
        if env_obj.get("cuda") is not None or env_obj.get("cuda_version") is not None:
            abi["cuda_version"] = str(env_obj.get("cuda_version") or env_obj.get("cuda"))
        if env_obj.get("driver") is not None or env_obj.get("driver_version") is not None:
            abi["driver_version"] = str(env_obj.get("driver_version") or env_obj.get("driver"))
        if env_obj.get("gpu_name") is not None or env_obj.get("gpu") is not None:
            abi["gpu_name"] = str(env_obj.get("gpu_name") or env_obj.get("gpu"))
        break
    return abi


def compute_closure(
    root: Path,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    tier: str = "prod-verified",
    prompt_text: Optional[str] = None,
    write_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Compute a complete cross-OS execution closure digest over code, lockfiles, ABI, data, and prompt.

    Args:
        root: Project root directory.
        cfg: Optional parsed `.claude/nn-training.json` config dict.
        tier: `"dev-fast"` (fast `(path, size, mtime_ns)` cached hashing) or
            `"prod-verified"` (full uncached closure).
        prompt_text: Optional rendered eval/agent prompt text to pin in the closure.
        write_path: Optional path to atomically persist the resulting closure JSON.
    """
    if tier not in ("dev-fast", "prod-verified"):
        raise ValueError(f"tier must be 'dev-fast' or 'prod-verified', got {tier!r}")

    t0 = time.perf_counter()
    root = Path(root).resolve()
    cfg_use = cfg if isinstance(cfg, dict) else load_config(root)
    use_cache = (tier == "dev-fast")
    cache_stats: Dict[str, int] = {"hits": 0, "misses": 0}

    runs_dir_cfg = strip_rel_prefix(str(cfg_use.get("runs_dir") or "runs")).strip("/")
    runs_prefix = (runs_dir_cfg + "/") if runs_dir_cfg else "runs/"

    skip_rel: Optional[str] = None
    if write_path is not None:
        try:
            skip_rel = Path(write_path).resolve().relative_to(root).as_posix()
        except ValueError:
            skip_rel = None

    # 1. Git HEAD + normalized LF dirty diff over tracked files
    rc_wt, _, _ = safe_git(root, "rev-parse", "--is-inside-work-tree")
    in_git = (rc_wt == 0)
    git_head: Optional[str] = None
    git_branch: Optional[str] = None
    dirty_diff_sha256: Optional[str] = None
    dirty_files: List[str] = []

    if in_git:
        rc_h, h_out, _ = safe_git(root, "rev-parse", "--verify", "HEAD")
        if rc_h == 0 and h_out.strip():
            git_head = h_out.strip()
        rc_b, b_out, _ = safe_git(root, "rev-parse", "--abbrev-ref", "HEAD")
        if rc_b == 0 and b_out.strip():
            git_branch = b_out.strip()

        # Check tracked dirty status
        rc_st, st_out, _ = safe_git(root, "status", "--porcelain", "--untracked-files=no")
        if rc_st == 0:
            for ln in st_out.splitlines():
                if len(ln) >= 4:
                    raw_p = ln[3:].strip()
                    if " -> " in raw_p:
                        raw_p = raw_p.split(" -> ", 1)[1]
                    dirty_files.append(strip_rel_prefix(unescape_git_path(raw_p)))
            dirty_files = sorted(set(dirty_files))

        if git_head:
            rc_d, d_out, _ = safe_git(root, "diff", "--no-ext-diff", "HEAD")
        else:
            rc_d, d_out, _ = safe_git(root, "diff", "--no-ext-diff")
        if rc_d == 0:
            norm_diff = d_out.replace("\r\n", "\n").replace("\r", "\n")
            dirty_diff_sha256 = hashlib.sha256(norm_diff.encode("utf-8")).hexdigest() if norm_diff else ""

    # 2. Untracked `.py`/config files
    untracked_files = _collect_untracked_files(
        root,
        in_git=in_git,
        runs_prefix=runs_prefix,
        skip_rel=skip_rel,
        use_cache=use_cache,
        cache_stats=cache_stats,
    )
    untracked_sha256 = canonical_sha256(untracked_files)

    # 3. Lockfiles & project dependency specs
    lockfiles: Dict[str, str] = {}
    for name in LOCKFILE_CANDIDATES:
        lp = root / name
        if lp.is_file():
            try:
                lockfiles[name] = _hash_file_normalized(lp, use_cache=use_cache, cache_stats=cache_stats)
            except OSError:
                continue
    lockfiles_sha256 = canonical_sha256(lockfiles)

    # 4. Runtime ABI
    runtime_abi = _collect_runtime_abi(root)

    # 5. Optional experiments/data_manifest.json commitment
    dm_path = root / "experiments" / "data_manifest.json"
    data_manifest_info: Dict[str, Any] = {
        "present": False,
        "path": "experiments/data_manifest.json",
        "root_merkle_sha256": None,
        "file_sha256": None,
    }
    if dm_path.is_file():
        dm_obj = read_json_dict(dm_path)
        data_manifest_info["present"] = True
        if isinstance(dm_obj, dict):
            data_manifest_info["root_merkle_sha256"] = dm_obj.get("root_merkle_sha256")
            # Hash canonically excluding wall-clock `generated_at` so repeated `nn data-manifest` keeps closure identical
            data_manifest_info["file_sha256"] = canonical_sha256(_strip_volatile_manifest_fields(dm_obj))
        else:
            try:
                data_manifest_info["file_sha256"] = _hash_file_normalized(
                    dm_path, use_cache=use_cache, cache_stats=cache_stats
                )
            except OSError:
                pass

    # 6. Optional prompt template digest
    prompt_template_sha256: Optional[str] = None
    if prompt_text is not None:
        norm_p = str(prompt_text).replace("\r\n", "\n").replace("\r", "\n")
        prompt_template_sha256 = hashlib.sha256(norm_p.encode("utf-8")).hexdigest()

    is_dirty = bool(dirty_files or dirty_diff_sha256 or untracked_files)

    git_section: Dict[str, Any] = {
        "in_git": in_git,
        "head": git_head,
        "branch": git_branch,
        "dirty_files": dirty_files,
        "dirty_diff_sha256": dirty_diff_sha256 or "",
    }

    # Deterministic closure core (excludes wall-clock metadata & cache counters)
    closure_core: Dict[str, Any] = {
        "schema": CLOSURE_SCHEMA,
        "git_head": git_head,
        "dirty_diff_sha256": dirty_diff_sha256 or "",
        "dirty_files": dirty_files,
        "untracked_files": untracked_files,
        "lockfiles": lockfiles,
        "runtime_abi": runtime_abi,
        "data_manifest_root_merkle": data_manifest_info["root_merkle_sha256"],
        "data_manifest_file_sha256": data_manifest_info["file_sha256"],
        "prompt_template_sha256": prompt_template_sha256,
    }
    closure_sha256 = canonical_sha256(closure_core)

    result: Dict[str, Any] = {
        "schema": CLOSURE_SCHEMA,
        "harness_version": VERSION,
        "ok": True,
        "verification_tier": tier,
        "closure_sha256": closure_sha256,
        "is_dirty": is_dirty,
        "git": git_section,
        "untracked_files": untracked_files,
        "untracked_sha256": untracked_sha256,
        "lockfiles": lockfiles,
        "lockfiles_sha256": lockfiles_sha256,
        "runtime_abi": runtime_abi,
        "data_manifest": data_manifest_info,
        "prompt_template_sha256": prompt_template_sha256,
        "cache_stats": cache_stats,
        "generated_at": iso_now(),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }

    if write_path is not None:
        atomic_write_json(Path(write_path), result)
    return result


# ------------------------------------------------------------------ Elastic Determinism (Zephon-style)

def _extract_batch_entry(idx: int, item: Any) -> Tuple[Any, str, Optional[List[Any]]]:
    """Normalize a batch sequence item into `(step_label, batch_sha256, optional_sample_ids)`."""
    if isinstance(item, str):
        return idx, item.strip(), None
    if isinstance(item, dict):
        step_lbl = item.get("step", idx)
        sids = item.get("sample_ids") if isinstance(item.get("sample_ids"), list) else None
        bhash = item.get("batch_sha256") or item.get("sha256")
        if isinstance(bhash, str) and bhash.strip():
            return step_lbl, bhash.strip(), sids
        if sids is not None:
            return step_lbl, canonical_sha256(sids), sids
        return step_lbl, canonical_sha256(item), None
    if isinstance(item, (list, tuple)):
        sids_list = list(item)
        return idx, canonical_sha256(sids_list), sids_list
    return idx, canonical_sha256(item), None


def _count_duplicates(items: Sequence[Any]) -> int:
    seen: Set[str] = set()
    dups = 0
    for x in items:
        key = canonical_sha256(x) if not isinstance(x, (str, int)) else f"{type(x).__name__}:{x}"
        if key in seen:
            dups += 1
        else:
            seen.add(key)
    return dups


def check_elastic_determinism(
    batches_a: Sequence[Any],
    batches_b: Sequence[Any],
    *,
    world_size_a: int = 1,
    world_size_b: int = 1,
    grad_accum_a: int = 1,
    grad_accum_b: int = 1,
    micro_bs_a: int = 1,
    micro_bs_b: int = 1,
) -> Dict[str, Any]:
    """Verify Zephon-style elastic determinism across world-size / GPU-count resizes."""
    for name, val in (
        ("world_size_a", world_size_a),
        ("world_size_b", world_size_b),
        ("grad_accum_a", grad_accum_a),
        ("grad_accum_b", grad_accum_b),
        ("micro_bs_a", micro_bs_a),
        ("micro_bs_b", micro_bs_b),
    ):
        if not isinstance(val, int) or isinstance(val, bool) or val < 1:
            raise ValueError(f"{name} must be a positive integer, got {val!r}")

    global_batch_a = int(world_size_a) * int(grad_accum_a) * int(micro_bs_a)
    global_batch_b = int(world_size_b) * int(grad_accum_b) * int(micro_bs_b)
    global_batch_match = (global_batch_a == global_batch_b)

    norm_a = [_extract_batch_entry(i, it) for i, it in enumerate(batches_a)]
    norm_b = [_extract_batch_entry(i, it) for i, it in enumerate(batches_b)]

    issues: List[str] = []
    if not global_batch_match:
        issues.append(
            f"effective global batch size drift: run A={global_batch_a} "
            f"({world_size_a}*{grad_accum_a}*{micro_bs_a}) vs run B={global_batch_b} "
            f"({world_size_b}*{grad_accum_b}*{micro_bs_b})"
        )
    if not norm_a or not norm_b:
        issues.append(f"empty batch sequence (len_a={len(norm_a)}, len_b={len(norm_b)})")

    n_common = min(len(norm_a), len(norm_b))
    first_divergent_step: Optional[Any] = None
    first_divergent_index: Optional[int] = None
    divergent_steps: List[Dict[str, Any]] = []

    step_mismatches: List[Dict[str, Any]] = []
    for i in range(n_common):
        step_a, hash_a, _ = norm_a[i]
        step_b, hash_b, _ = norm_b[i]
        step_diff = (step_a != step_b)
        hash_diff = (hash_a != hash_b)
        if hash_diff or step_diff:
            if first_divergent_step is None:
                first_divergent_step = step_a
                first_divergent_index = i
            if step_diff and len(step_mismatches) < 25:
                step_mismatches.append({"index": i, "step_a": step_a, "step_b": step_b})
            if len(divergent_steps) < 25:
                divergent_steps.append({
                    "index": i,
                    "step_a": step_a,
                    "step_b": step_b,
                    "hash_a": hash_a,
                    "hash_b": hash_b,
                    "reason": "step_label_mismatch" if (step_diff and not hash_diff) else "batch_hash_mismatch",
                })

    length_match = (len(norm_a) == len(norm_b))
    if not length_match:
        if first_divergent_step is None:
            first_divergent_index = n_common
            first_divergent_step = (
                norm_a[n_common][0] if len(norm_a) > n_common else norm_b[n_common][0]
            )
        issues.append(f"step count mismatch: run A has {len(norm_a)} steps vs run B {len(norm_b)} steps")

    if step_mismatches:
        issues.append(
            f"step label mismatch at index {step_mismatches[0]['index']} "
            f"(step_a={step_mismatches[0]['step_a']!r} vs step_b={step_mismatches[0]['step_b']!r}; "
            f"{len(step_mismatches)} mismatched step label(s))"
        )
    if any(d.get("reason") == "batch_hash_mismatch" for d in divergent_steps):
        issues.append(
            f"batch_sha256 diverged at step {first_divergent_step} (index {first_divergent_index}; "
            f"{len(divergent_steps)} divergent step(s) recorded)"
        )

    # Sample-level skipped & duplicate analysis (when sample_ids are present)
    samples_a: List[Any] = []
    samples_b: List[Any] = []
    has_samples = any(x[2] is not None for x in norm_a) and any(x[2] is not None for x in norm_b)
    if has_samples:
        for _, _, sids in norm_a:
            if sids is not None:
                samples_a.extend(sids)
        for _, _, sids in norm_b:
            if sids is not None:
                samples_b.extend(sids)
        set_a = {canonical_sha256(x) if not isinstance(x, (str, int)) else f"{type(x).__name__}:{x}" for x in samples_a}
        set_b = {canonical_sha256(x) if not isinstance(x, (str, int)) else f"{type(x).__name__}:{x}" for x in samples_b}
        skipped_samples = len(set_a - set_b)
        extra_samples = len(set_b - set_a)
        duplicate_samples_a = _count_duplicates(samples_a)
        duplicate_samples_b = _count_duplicates(samples_b)
    else:
        skipped_samples = max(0, len(norm_a) - len(norm_b))
        extra_samples = max(0, len(norm_b) - len(norm_a))
        duplicate_samples_a = _count_duplicates([h for _, h, _ in norm_a])
        duplicate_samples_b = _count_duplicates([h for _, h, _ in norm_b])

    if skipped_samples > 0:
        issues.append(f"detected {skipped_samples} skipped sample(s)/step(s) in run B relative to run A")
    if extra_samples > 0:
        issues.append(f"detected {extra_samples} unexpected extra sample(s)/step(s) in run B")
    if duplicate_samples_b > duplicate_samples_a:
        issues.append(
            f"duplicate count increased in run B ({duplicate_samples_b} vs baseline {duplicate_samples_a})"
        )

    ok = bool(
        global_batch_match
        and length_match
        and bool(norm_a)
        and first_divergent_step is None
        and skipped_samples == 0
        and extra_samples == 0
        and duplicate_samples_b <= duplicate_samples_a
    )
    return {
        "schema": DETERMINISM_SCHEMA,
        "harness_version": VERSION,
        "check": "elastic_determinism",
        "ok": ok,
        "determinism_tier": "bit_exact" if ok else "drifted",
        "global_batch_a": global_batch_a,
        "global_batch_b": global_batch_b,
        "global_batch_match": global_batch_match,
        "steps_a": len(norm_a),
        "steps_b": len(norm_b),
        "first_divergent_step": first_divergent_step,
        "first_divergent_index": first_divergent_index,
        "divergent_steps": divergent_steps,
        "skipped_samples": skipped_samples,
        "extra_samples": extra_samples,
        "duplicate_samples_a": duplicate_samples_a,
        "duplicate_samples_b": duplicate_samples_b,
        "issues": issues,
    }


# ------------------------------------------------------------------ Rollout / Batch Invariance (TitanRL / Detent)

def _extract_tokens_and_logprobs(rec: Any) -> Tuple[List[int], List[float], Optional[int], List[str]]:
    if not isinstance(rec, dict):
        raise TypeError(f"rollout/trainer record must be a dict, got {type(rec).__name__}")
    type_errors: List[str] = []
    raw_toks = rec.get("token_ids")
    if raw_toks is None:
        raw_toks = rec.get("tokens")
    if raw_toks is None:
        raw_toks = []
    toks: List[int] = []
    for pos, t in enumerate(raw_toks):
        if isinstance(t, bool) or not isinstance(t, int):
            type_errors.append(f"token_ids[{pos}] must be strict int (got {type(t).__name__}: {t!r})")
        else:
            toks.append(t)

    raw_lps = rec.get("logprobs")
    if raw_lps is None:
        raw_lps = rec.get("log_probs")
    if raw_lps is None:
        raw_lps = []
    lps: List[float] = []
    for pos, x in enumerate(raw_lps):
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            type_errors.append(f"logprobs[{pos}] must be real float (got {type(x).__name__}: {x!r})")
        else:
            lps.append(float(x))
    bs = rec.get("batch_size")
    bs_int = int(bs) if isinstance(bs, int) and not isinstance(bs, bool) else None
    return toks, lps, bs_int, type_errors


def _validate_torch_flags(torch_flags: Dict[str, Any]) -> List[str]:
    issues: List[str] = []
    use_det = torch_flags.get("use_deterministic_algorithms")
    if use_det is not True:
        issues.append(f"torch.use_deterministic_algorithms must be True (got {use_det!r})")
    warn_only = torch_flags.get("warn_only")
    if warn_only is not False:
        issues.append(f"torch determinism warn_only must be False (got {warn_only!r})")
    cublas = torch_flags.get("CUBLAS_WORKSPACE_CONFIG")
    if cublas is None:
        cublas = torch_flags.get("cublas_workspace_config")
    if str(cublas or "").strip() != ":4096:8":
        issues.append(f"CUBLAS_WORKSPACE_CONFIG must be ':4096:8' (got {cublas!r})")
    bench = torch_flags.get("cudnn_benchmark")
    if bench is None and "cudnn.benchmark" in torch_flags:
        bench = torch_flags.get("cudnn.benchmark")
    if bench is not False:
        issues.append(f"torch.backends.cudnn.benchmark must be False (got {bench!r})")
    return issues


def check_rollout_invariance(
    rollout_records: Sequence[Dict[str, Any]],
    trainer_records: Sequence[Dict[str, Any]],
    *,
    tol: float = 1e-4,
    strict_zero: bool = False,
    torch_flags: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Verify TitanRL / FlashInfer / Detent TITO token-ID and batch-invariant logprob parity."""
    if not is_finite_num(tol) or float(tol) < 0.0:
        raise ValueError(f"tol must be a finite non-negative float, got {tol!r}")

    effective_tol = 0.0 if strict_zero else float(tol)
    issues: List[str] = []

    n_r = len(rollout_records)
    n_t = len(trainer_records)
    if n_r == 0 or n_t == 0:
        issues.append(f"empty rollout/trainer records (rollout={n_r}, trainer={n_t})")
    if n_r != n_t:
        issues.append(f"record count mismatch: rollout={n_r} vs trainer={n_t}")

    tito_mismatches: List[Dict[str, Any]] = []
    logprob_mismatches: List[Dict[str, Any]] = []
    all_diffs: List[float] = []
    max_diff = 0.0
    non_finite_found = False
    batch_sizes_seen: Set[int] = set()

    for idx in range(min(n_r, n_t)):
        r_rec = rollout_records[idx]
        t_rec = trainer_records[idx]
        rec_id = (r_rec.get("id") if isinstance(r_rec, dict) else None) or idx
        r_toks, r_lps, r_bs, r_errs = _extract_tokens_and_logprobs(r_rec)
        t_toks, t_lps, t_bs, t_errs = _extract_tokens_and_logprobs(t_rec)
        if r_bs is not None:
            batch_sizes_seen.add(r_bs)
        if t_bs is not None:
            batch_sizes_seen.add(t_bs)

        if r_errs or t_errs:
            tito_mismatches.append({
                "index": idx,
                "id": rec_id,
                "reason": "; ".join((r_errs + t_errs)[:4]),
            })
            logprob_mismatches.append({
                "index": idx,
                "id": rec_id,
                "reason": "invalid token/logprob types",
            })
            continue

        if r_toks != t_toks:
            tito_mismatches.append({
                "index": idx,
                "id": rec_id,
                "rollout_len": len(r_toks),
                "trainer_len": len(t_toks),
            })

        if len(r_toks) == 0 or len(r_lps) != len(r_toks) or len(t_lps) != len(t_toks):
            logprob_mismatches.append({
                "index": idx,
                "id": rec_id,
                "reason": (
                    f"missing or length-mismatched logprobs/tokens "
                    f"(rollout tokens={len(r_toks)}/lps={len(r_lps)}, trainer tokens={len(t_toks)}/lps={len(t_lps)})"
                ),
            })
            continue

        if len(r_lps) != len(t_lps):
            logprob_mismatches.append({
                "index": idx,
                "id": rec_id,
                "reason": f"logprob length mismatch ({len(r_lps)} vs {len(t_lps)})",
            })
            continue

        item_max = 0.0
        for tok_i, (rl, tl) in enumerate(zip(r_lps, t_lps)):
            if not (math.isfinite(rl) and math.isfinite(tl)):
                non_finite_found = True
                logprob_mismatches.append({
                    "index": idx,
                    "id": rec_id,
                    "token_index": tok_i,
                    "reason": f"non-finite logprob ({rl!r}, {tl!r})",
                })
                continue
            d = abs(rl - tl)
            all_diffs.append(d)
            if d > item_max:
                item_max = d
            if d > max_diff:
                max_diff = d
        if item_max > effective_tol:
            logprob_mismatches.append({
                "index": idx,
                "id": rec_id,
                "max_abs_diff": round(item_max, 12),
                "tol": effective_tol,
            })

    if tito_mismatches:
        issues.append(f"TITO token-ID mismatch on {len(tito_mismatches)} record(s)")
    if non_finite_found:
        issues.append("non-finite (NaN/Inf) logprobs detected")
    if logprob_mismatches:
        issues.append(
            f"logprob drift exceeded tolerance ({max_diff:.6g} > {effective_tol:.6g}) "
            f"on {len(logprob_mismatches)} record(s)"
        )

    torch_flag_issues: List[str] = []
    torch_flags_ok: Optional[bool] = None
    if torch_flags is not None:
        torch_flag_issues = _validate_torch_flags(torch_flags)
        torch_flags_ok = (len(torch_flag_issues) == 0)
        issues.extend(torch_flag_issues)

    tito_exact = (len(tito_mismatches) == 0 and n_r == n_t and n_r > 0)
    logprob_ok = (len(logprob_mismatches) == 0 and not non_finite_found and len(all_diffs) > 0 and n_r == n_t and n_r > 0)
    ok = bool(tito_exact and logprob_ok and (torch_flags_ok is not False))

    if ok and max_diff == 0.0 and len(all_diffs) > 0:
        det_tier = "bit_exact"
    elif ok:
        det_tier = "within_tolerance"
    else:
        det_tier = "drifted"

    mean_diff = (sum(all_diffs) / float(len(all_diffs))) if all_diffs else 0.0
    return {
        "schema": DETERMINISM_SCHEMA,
        "harness_version": VERSION,
        "check": "rollout_invariance",
        "ok": ok,
        "determinism_tier": det_tier,
        "strict_zero": bool(strict_zero),
        "effective_tol": effective_tol,
        "n_records": min(n_r, n_t),
        "batch_sizes_observed": sorted(batch_sizes_seen),
        "tito_exact_match": tito_exact,
        "tito_mismatches": tito_mismatches[:25],
        "max_logprob_diff": round(max_diff, 12),
        "mean_logprob_diff": round(mean_diff, 12),
        "logprob_mismatches": logprob_mismatches[:25],
        "torch_flags_ok": torch_flags_ok,
        "torch_flag_issues": torch_flag_issues,
        "issues": issues,
    }


# ------------------------------------------------------------------ CLIs (`nn closure`, `nn determinism-check`)

def main_closure(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn closure",
        description="Compute canonical cross-OS execution closure digest (git+dirty+untracked+lockfiles+ABI+data).",
    )
    ap.add_argument("--root", default=".", help="Project root directory (default: current directory)")
    ap.add_argument("--tier", choices=("dev-fast", "prod-verified"), default="prod-verified")
    ap.add_argument("--prompt-file", default=None, help="Optional eval prompt file to pin in closure")
    ap.add_argument("--out", default=None, help="Optional output JSON path")
    ap.add_argument("--json", action="store_true", help="Emit JSON output (always JSON)")
    a = ap.parse_args(argv)

    prompt_text: Optional[str] = None
    if a.prompt_file:
        pf = Path(a.prompt_file)
        if not pf.is_file():
            sys.stderr.write(f"nn closure: prompt file not found: {pf}\n")
            return 2
        prompt_text = pf.read_text(encoding="utf-8")

    out_p = Path(a.out) if a.out else None
    res = compute_closure(Path(a.root), tier=a.tier, prompt_text=prompt_text, write_path=out_p)
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0 if res.get("ok") else 1


def _load_json_payload(path_str: str) -> Any:
    p = Path(path_str)
    if not p.is_file():
        raise FileNotFoundError(f"file not found: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def main_determinism(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn determinism-check",
        description="Verify elastic cross-world-size batch determinism or rollout-vs-trainer invariance.",
    )
    sub = ap.add_subparsers(dest="mode")

    p_el = sub.add_parser("elastic", help="Check Zephon-style cross-world-size batch hash determinism")
    p_el.add_argument("--batches-a", required=True, help="JSON file with batch sequence A")
    p_el.add_argument("--batches-b", required=True, help="JSON file with batch sequence B")
    p_el.add_argument("--world-size-a", type=int, default=1)
    p_el.add_argument("--world-size-b", type=int, default=1)
    p_el.add_argument("--grad-accum-a", type=int, default=1)
    p_el.add_argument("--grad-accum-b", type=int, default=1)
    p_el.add_argument("--micro-bs-a", type=int, default=1)
    p_el.add_argument("--micro-bs-b", type=int, default=1)
    p_el.add_argument("--json", action="store_true")

    p_rl = sub.add_parser("rollout", help="Check TitanRL/Detent TITO and batch-invariant logprob parity")
    p_rl.add_argument("--rollout-file", required=True, help="JSON file with rollout records")
    p_rl.add_argument("--trainer-file", required=True, help="JSON file with trainer records")
    p_rl.add_argument("--tol", type=float, default=1e-4)
    p_rl.add_argument("--strict-zero", action="store_true")
    p_rl.add_argument("--torch-flags-file", default=None, help="Optional JSON file with PyTorch determinism flags")
    p_rl.add_argument("--json", action="store_true")

    a = ap.parse_args(argv)
    if not a.mode:
        ap.print_help(sys.stderr)
        return 2

    try:
        if a.mode == "elastic":
            ba = _load_json_payload(a.batches_a)
            bb = _load_json_payload(a.batches_b)
            res = check_elastic_determinism(
                ba,
                bb,
                world_size_a=a.world_size_a,
                world_size_b=a.world_size_b,
                grad_accum_a=a.grad_accum_a,
                grad_accum_b=a.grad_accum_b,
                micro_bs_a=a.micro_bs_a,
                micro_bs_b=a.micro_bs_b,
            )
        else:
            rr = _load_json_payload(a.rollout_file)
            tr = _load_json_payload(a.trainer_file)
            tf = _load_json_payload(a.torch_flags_file) if a.torch_flags_file else None
            res = check_rollout_invariance(
                rr, tr, tol=a.tol, strict_zero=bool(a.strict_zero), torch_flags=tf
            )
    except (OSError, ValueError, TypeError) as exc:
        sys.stderr.write(f"nn determinism-check: {exc}\n")
        return 2

    print(json.dumps(res, indent=2, sort_keys=True))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main_closure())
