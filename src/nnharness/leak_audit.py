"""Advanced leak detection for `expctl audit-splits` (Codex Rank 6 + 2026 SOTA Paper Section 3.3).

Pure-stdlib implementations (never prints raw sealed rows, always reports examined/total counts):
1. Near-duplicate detection across splits via character 5-gram shingle Jaccard similarity
2. Single-column ROC-AUC leak audit (`max_col_auc >= 0.90` flags target leakage)
3. Temporal split monotonicity audit (`--time-col`: ensures max(train_time) <= min(val/test_time))
4. Held-out-label perturbation leak test (`--label-leak-cmd`: runs training-only featurizer twice
   with intact vs permuted held-out labels and asserts bitwise-identical training transform output!)
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import random
import shutil
import subprocess
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


def _norm_text(s: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", s).casefold().split())


def _read_rows(path: Path, key: Optional[str] = None, max_rows: int = 10000) -> Tuple[List[Dict[str, Any]], List[str], int]:
    """Read up to `max_rows` structured rows + text representations. Returns (dicts, texts, total_rows)."""
    ext = path.suffix.lower()
    dicts: List[Dict[str, Any]] = []
    texts: List[str] = []
    total = 0
    if ext in (".csv", ".tsv"):
        delim = "\t" if ext == ".tsv" else ","
        with open(path, encoding="utf-8", errors="replace", newline="") as f:
            for rec in csv.DictReader(f, delimiter=delim):
                total += 1
                if len(dicts) < max_rows:
                    dicts.append(dict(rec))
                    t = str(rec.get(key, "")) if key else " ".join(str(v) for v in rec.values())
                    texts.append(_norm_text(t))
    elif ext in (".jsonl", ".ndjson"):
        with open(path, encoding="utf-8", errors="replace") as f:
            for ln in f:
                if not ln.strip():
                    continue
                total += 1
                if len(dicts) < max_rows:
                    obj = json.loads(ln)
                    if isinstance(obj, dict):
                        dicts.append(obj)
                        t = str(obj.get(key, "")) if key else json.dumps(obj, sort_keys=True)
                        texts.append(_norm_text(t))
    elif ext == ".txt":
        with open(path, encoding="utf-8", errors="replace") as f:
            for ln in f:
                s = ln.strip()
                if not s:
                    continue
                total += 1
                if len(texts) < max_rows:
                    texts.append(_norm_text(s))
    return dicts, texts, total


def _shingles(text: str, k: int = 5) -> Set[str]:
    if len(text) < k:
        return {text} if text else set()
    return {text[i:i + k] for i in range(len(text) - k + 1)}


def near_duplicate_audit(
    split_paths: Dict[str, Path],
    *,
    key: Optional[str] = None,
    threshold: float = 0.85,
    max_rows_per_split: int = 2000,
) -> Dict[str, Any]:
    """Detect near-duplicate records across split pairs via 5-gram Jaccard similarity >= threshold."""
    data: Dict[str, Tuple[List[Set[str]], int, int]] = {}
    for name, p in split_paths.items():
        if not p.is_file():
            continue
        _, texts, total = _read_rows(p, key=key, max_rows=max_rows_per_split)
        shings = [_shingles(t) for t in texts if t]
        data[name] = (shings, len(shings), total)

    names = list(data.keys())
    pairs: List[Dict[str, Any]] = []
    any_found = False
    for i, a in enumerate(names):
        sa, ex_a, tot_a = data[a]
        # Exact PPJoin prefix filter: if |A & B| / |A | B| >= t, then |A & B| >= ceil(t * |A|),
        # so sorted(A)[:|A| - ceil(t * |A|) + 1] and sorted(B)[:|B| - ceil(t * |B|) + 1] MUST share >= 1 shingle.
        # Guarantees 100% recall (zero false negatives) for Jaccard >= threshold!
        inv: Dict[str, List[int]] = {}
        for idx, sh in enumerate(sa):
            if not sh:
                continue
            plen = max(1, len(sh) - math.ceil(threshold * len(sh)) + 1)
            for tok in sorted(sh)[:plen]:
                inv.setdefault(tok, []).append(idx)
        for b in names[i + 1:]:
            sb, ex_b, tot_b = data[b]
            near_hits = 0
            for sh_b in sb:
                if not sh_b:
                    continue
                plen_b = max(1, len(sh_b) - math.ceil(threshold * len(sh_b)) + 1)
                cands: Set[int] = set()
                for tok in sorted(sh_b)[:plen_b]:
                    cands.update(inv.get(tok, ()))
                for idx_a in cands:
                    sh_a = sa[idx_a]
                    inter = len(sh_a & sh_b)
                    union = len(sh_a | sh_b)
                    if union > 0 and (inter / float(union)) >= threshold:
                        near_hits += 1
                        break
            if near_hits > 0:
                any_found = True
            pairs.append({
                "splits": [a, b],
                "near_duplicates": near_hits,
                "examined": {a: f"{ex_a}/{tot_a}", b: f"{ex_b}/{tot_b}"},
                "threshold": threshold,
            })
    return {"ok": not any_found, "pairs": pairs}


def _binary_roc_auc(scores: Sequence[float], labels: Sequence[int]) -> Optional[float]:
    """Exact rank-based Mann-Whitney U ROC-AUC in pure stdlib."""
    pairs = sorted(zip(scores, labels), key=lambda x: x[0])
    n_pos = sum(1 for _, y in pairs if y == 1)
    n_neg = len(pairs) - n_pos
    if n_pos == 0 or n_neg == 0:
        return None
    rank_sum_pos = 0.0
    i = 0
    while i < len(pairs):
        j = i
        while j + 1 < len(pairs) and pairs[j + 1][0] == pairs[i][0]:
            j += 1
        avg_rank = (i + 1 + j + 1) / 2.0
        for k in range(i, j + 1):
            if pairs[k][1] == 1:
                rank_sum_pos += avg_rank
        i = j + 1
    auc = (rank_sum_pos - n_pos * (n_pos + 1) / 2.0) / float(n_pos * n_neg)
    return max(auc, 1.0 - auc)  # orientation-agnostic predictive power of a single feature


def single_column_leak_audit(
    path: Path,
    target_col: str,
    *,
    auc_threshold: float = 0.90,
    max_rows: int = 10000,
) -> Dict[str, Any]:
    """Check each numeric feature's single-column ROC-AUC against binary target_col (<0.90 rule)."""
    dicts, _, total = _read_rows(path, max_rows=max_rows)
    if not dicts or target_col not in dicts[0]:
        return {"ok": False, "error": f"target column {target_col!r} not found in {path.name}",
                "examined": f"{len(dicts)}/{total}"}

    raw_y = [d.get(target_col) for d in dicts]
    uniq_y = sorted({str(v) for v in raw_y if v not in (None, "")})
    if len(uniq_y) != 2:
        return {"ok": True, "skipped": f"target_col {target_col!r} has {len(uniq_y)} classes (binary audit requires 2)",
                "examined": f"{len(dicts)}/{total}"}
    pos_label = uniq_y[1]
    y_bin = [1 if str(v) == pos_label else 0 for v in raw_y]

    flagged: List[Dict[str, Any]] = []
    col_aucs: Dict[str, float] = {}
    for col in sorted(dicts[0].keys()):
        if col == target_col:
            continue
        xs: List[float] = []
        ys: List[int] = []
        for d, y in zip(dicts, y_bin):
            try:
                xs.append(float(d[col]))
                ys.append(y)
            except (TypeError, ValueError):
                pass
        if len(xs) < 10:
            continue
        auc = _binary_roc_auc(xs, ys)
        if auc is not None:
            col_aucs[col] = round(auc, 4)
            if auc >= auc_threshold:
                flagged.append({"column": col, "auc": round(auc, 4), "threshold": auc_threshold})

    max_auc = max(col_aucs.values()) if col_aucs else None
    return {
        "ok": len(flagged) == 0,
        "examined": f"{len(dicts)}/{total}",
        "target_col": target_col,
        "max_col_auc": max_auc,
        "threshold": auc_threshold,
        "flagged": flagged,
        "column_aucs": col_aucs,
    }


def temporal_split_audit(
    split_paths: Dict[str, Path],
    time_col: str,
    order: Sequence[str] = ("train", "val", "dev", "test"),
) -> Dict[str, Any]:
    """Verify monotonic temporal ordering across splits (no future timestamps leaking into train).

    Uses numeric comparison when all values parse as finite floats (avoiding `"9" > "10"` string
    misordering on epoch/day/Unix timestamps), and ISO/string comparison otherwise.
    """
    raw_vals: Dict[str, Tuple[List[str], int]] = {}
    all_numeric = True
    for name, p in split_paths.items():
        if not p.is_file():
            continue
        dicts, _, total = _read_rows(p, max_rows=50000)
        vals = [str(d[time_col]).strip() for d in dicts if d.get(time_col) not in (None, "")]
        if vals:
            raw_vals[name] = (vals, total)
            if all_numeric:
                for v in vals:
                    try:
                        fv = float(v)
                        if not math.isfinite(fv):
                            all_numeric = False
                            break
                    except ValueError:
                        all_numeric = False
                        break

    ranges: Dict[str, Tuple[Any, Any, int, int]] = {}
    for name, (vals, total) in raw_vals.items():
        if all_numeric:
            nums = [float(v) for v in vals]
            ranges[name] = (min(nums), max(nums), len(nums), total)
        else:
            ranges[name] = (min(vals), max(vals), len(vals), total)

    ordered = [s for s in order if s in ranges]
    violations: List[Dict[str, Any]] = []
    for i in range(len(ordered) - 1):
        earlier, later = ordered[i], ordered[i + 1]
        if ranges[earlier][1] > ranges[later][0]:
            violations.append({
                "earlier_split": earlier,
                "earlier_max": ranges[earlier][1],
                "later_split": later,
                "later_min": ranges[later][0],
            })
    return {
        "ok": len(violations) == 0,
        "time_col": time_col,
        "comparison_mode": "numeric" if all_numeric else "lexicographic",
        "ranges": {k: {"min": v[0], "max": v[1], "examined": f"{v[2]}/{v[3]}"} for k, v in ranges.items()},
        "violations": violations,
    }


def heldout_label_perturbation_test(
    root: Path,
    train_path: Path,
    heldout_path: Path,
    target_col: str,
    cmd_template: List[str],
    *,
    timeout_s: float = 60.0,
) -> Dict[str, Any]:
    """Codex Rank 6 Held-Out-Label Perturbation Test.

    Runs the user's training-only transformation twice:
      Run 1: intact (train, heldout)
      Run 2: intact train + PERMUTED heldout[target_col]
    The training-only transform output (`{out_file}`) MUST be bitwise identical across both runs!
    Any difference proves held-out labels leaked into the training preprocessing/featurization!
    """
    tmp = Path(tempfile.mkdtemp(prefix="nn-label-leak-"))
    try:
        # Copy heldout and permute target_col deterministically
        orig_ho = tmp / ("orig_" + heldout_path.name)
        perm_ho = tmp / ("perm_" + heldout_path.name)
        shutil.copy2(heldout_path, orig_ho)

        def _permute_distinct(vals: List[Any]) -> Optional[List[Any]]:
            if len(vals) < 2 or len({repr(v) for v in vals}) < 2:
                return None
            rng = random.Random(20261204)
            shifted = vals[1:] + vals[:1]
            if shifted != vals:
                return shifted
            # Periodic list (e.g. [0,1,0,1]): find a guaranteed distinct shuffle
            for _ in range(32):
                cand = list(vals)
                rng.shuffle(cand)
                if cand != vals:
                    return cand
            return list(reversed(vals)) if list(reversed(vals)) != vals else None

        ext = heldout_path.suffix.lower()
        if ext in (".csv", ".tsv"):
            delim = "\t" if ext == ".tsv" else ","
            with open(heldout_path, encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f, delimiter=delim)
                fields = list(reader.fieldnames or [])
                rows = list(reader)
            if target_col not in fields:
                return {"ok": False, "error": f"target_col {target_col!r} missing in {heldout_path.name}"}
            labels = [r[target_col] for r in rows]
            shifted = _permute_distinct(labels)
            if shifted is None:
                return {"ok": False, "error": f"heldout {target_col!r} has <2 unique values; cannot run non-trivial permutation"}
            for r, new_y in zip(rows, shifted):
                r[target_col] = new_y
            with open(perm_ho, "w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fields, delimiter=delim)
                w.writeheader()
                w.writerows(rows)
        elif ext in (".jsonl", ".ndjson"):
            rows = [json.loads(ln) for ln in heldout_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if not rows or not any(isinstance(r, dict) and target_col in r for r in rows):
                return {"ok": False, "error": f"target_col {target_col!r} missing in {heldout_path.name}"}
            labels = [r.get(target_col) for r in rows]
            shifted = _permute_distinct(labels)
            if shifted is None:
                return {"ok": False, "error": f"heldout {target_col!r} has <2 unique values; cannot run non-trivial permutation"}
            for r, new_y in zip(rows, shifted):
                r[target_col] = new_y
            perm_ho.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        else:
            return {"ok": False, "error": f"label perturbation requires .csv/.tsv/.jsonl, got {ext}"}

        out1 = tmp / "out_orig.bin"
        out2 = tmp / "out_perm.bin"
        for ho_path, out_path in ((orig_ho, out1), (perm_ho, out2)):
            cmd = [
                str(tok)
                .replace("{train}", str(train_path))
                .replace("{heldout}", str(ho_path))
                .replace("{out}", str(out_path))
                for tok in cmd_template
            ]
            r = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=timeout_s)
            if r.returncode != 0:
                return {"ok": False, "error": f"label-leak command exited {r.returncode}: {(r.stderr or r.stdout)[:300]}"}
            if not out_path.is_file():
                return {"ok": False, "error": f"label-leak command did not write {{out}} ({out_path})"}

        h1 = hashlib.sha256(out1.read_bytes()).hexdigest()
        h2 = hashlib.sha256(out2.read_bytes()).hexdigest()
        return {
            "ok": h1 == h2,
            "invariant_to_heldout_labels": h1 == h2,
            "orig_sha256": h1[:16],
            "permuted_sha256": h2[:16],
            "verdict": "PASS: training transform invariant to held-out label permutation" if h1 == h2
                       else "LEAK DETECTED: permuting held-out labels altered training transform output!",
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
