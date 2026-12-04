"""Advanced leak detection for `expctl audit-splits` (pure Python 3.8+ stdlib only).

Never prints raw sealed rows; always reports examined/total counts:
1. Near-duplicate detection across splits via character 5-gram shingle Jaccard similarity
2. Entity/group overlap audit (`--group-col`: user/patient/scaffold/document ID leakage)
3. Single-column target leak audit: binary ROC-AUC, multiclass one-vs-rest ROC-AUC,
   categorical Cramér's V (`>= 0.85`), and regression Pearson R^2 / ANOVA eta^2 (`>= 0.85`)
4. Temporal split monotonicity + forward-horizon embargo gap audit (`--time-col`, `--embargo`)
5. Held-out-label perturbation test (`heldout_label_perturbation_test`)
6. Held-out-feature perturbation test (`heldout_feature_perturbation_test`, catching
   `StandardScaler` / TF-IDF / PCA fit on `X_train U X_test` leakage!)
"""
from __future__ import annotations

import argparse
import calendar
import csv
import datetime
import hashlib
import json
import math
import random
import shutil
import subprocess
import sys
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


def group_overlap_audit(
    split_paths: Dict[str, Path],
    group_col: str,
    *,
    max_rows_per_split: int = 50000,
) -> Dict[str, Any]:
    """Detect entity/user/patient/scaffold group-ID overlap across splits (prints counts only, never raw IDs)."""
    groups: Dict[str, Tuple[Set[str], int, int]] = {}
    for name, p in split_paths.items():
        if not p.is_file():
            continue
        dicts, _, total = _read_rows(p, max_rows=max_rows_per_split)
        gids = {
            _norm_text(str(d[group_col]))
            for d in dicts
            if d.get(group_col) not in (None, "")
        }
        groups[name] = (gids, len(dicts), total)

    names = list(groups.keys())
    pairs: List[Dict[str, Any]] = []
    any_overlap = False
    for i, a in enumerate(names):
        ga, ex_a, tot_a = groups[a]
        for b in names[i + 1:]:
            gb, ex_b, tot_b = groups[b]
            overlap_count = len(ga & gb)
            if overlap_count > 0:
                any_overlap = True
            pairs.append({
                "splits": [a, b],
                "overlapping_groups": overlap_count,
                "unique_groups": {a: len(ga), b: len(gb)},
                "examined": {a: f"{ex_a}/{tot_a}", b: f"{ex_b}/{tot_b}"},
            })
    return {"ok": not any_overlap, "group_col": group_col, "pairs": pairs}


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
    return max(auc, 1.0 - auc)


def _cramers_v(xs: Sequence[str], ys: Sequence[str]) -> Optional[float]:
    """Bias-corrected Cramer's V in [0, 1] for categorical-vs-categorical target leak detection."""
    n = len(xs)
    if n < 10:
        return None
    row_counts: Dict[str, int] = {}
    col_counts: Dict[str, int] = {}
    joint: Dict[Tuple[str, str], int] = {}
    for x, y in zip(xs, ys):
        row_counts[x] = row_counts.get(x, 0) + 1
        col_counts[y] = col_counts.get(y, 0) + 1
        joint[(x, y)] = joint.get((x, y), 0) + 1
    r, c = len(row_counts), len(col_counts)
    if r < 2 or c < 2:
        return None
    # Skip high-cardinality unique-ID columns (nearly 1 row per value)
    if r > 20 and r > 0.9 * n:
        return None
    # Exact Pearson chi-squared including all zero-observed off-diagonal cells:
    # chi2 = sum_{x,y} (O_xy - E_xy)^2 / E_xy = n * (sum_{O_xy > 0} O_xy^2 / (R_x * C_y) - 1)
    sum_ratio = 0.0
    for (xv, yv), obs in joint.items():
        denom_rc = float(row_counts[xv] * col_counts[yv])
        if denom_rc > 0.0:
            sum_ratio += (obs * obs) / denom_rc
    phi2 = max(0.0, sum_ratio - 1.0)
    phi2_corr = max(0.0, phi2 - ((r - 1) * (c - 1)) / float(max(1, n - 1)))
    r_corr = r - ((r - 1) ** 2) / float(max(1, n - 1))
    c_corr = c - ((c - 1) ** 2) / float(max(1, n - 1))
    denom = min(r_corr - 1.0, c_corr - 1.0)
    if denom <= 0.0:
        denom = float(min(r - 1, c - 1))
    return min(1.0, math.sqrt(max(0.0, phi2_corr / denom))) if denom > 0.0 else None


def _pearson_r2(xs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    n = len(xs)
    if n < 10:
        return None
    mx = sum(xs) / float(n)
    my = sum(ys) / float(n)
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 1e-18 or syy <= 1e-18:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    r = sxy / math.sqrt(sxx * syy)
    return min(1.0, max(0.0, r * r))


def _anova_eta2(cats: Sequence[str], ys: Sequence[float]) -> Optional[float]:
    """Correlation ratio eta^2 in [0, 1] for categorical feature vs continuous regression target."""
    n = len(cats)
    if n < 10:
        return None
    groups: Dict[str, List[float]] = {}
    for c, y in zip(cats, ys):
        groups.setdefault(c, []).append(y)
    if len(groups) < 2 or (len(groups) > 20 and len(groups) > 0.9 * n):
        return None
    grand_mean = sum(ys) / float(n)
    ss_tot = sum((y - grand_mean) ** 2 for y in ys)
    if ss_tot <= 1e-18:
        return None
    ss_between = sum(len(vals) * ((sum(vals) / float(len(vals))) - grand_mean) ** 2 for vals in groups.values())
    return min(1.0, max(0.0, ss_between / ss_tot))


def single_column_leak_audit(
    path: Path,
    target_col: str,
    *,
    auc_threshold: float = 0.90,
    cramers_v_threshold: float = 0.85,
    r2_threshold: float = 0.85,
    max_rows: int = 10000,
) -> Dict[str, Any]:
    """Detect single-column target leaks across binary, multiclass, categorical, and regression tasks."""
    dicts, _, total = _read_rows(path, max_rows=max_rows)
    if not dicts or target_col not in dicts[0]:
        return {"ok": False, "error": f"target column {target_col!r} not found in {path.name}",
                "examined": f"{len(dicts)}/{total}"}

    raw_y = [d.get(target_col) for d in dicts]
    str_y = [str(v).strip() for v in raw_y if v not in (None, "")]
    uniq_y = sorted(set(str_y))
    if len(uniq_y) < 2:
        return {"ok": True, "skipped": f"target_col {target_col!r} has <2 unique values",
                "examined": f"{len(dicts)}/{total}"}

    # Determine target task type: binary / multiclass / regression
    y_floats: List[Optional[float]] = []
    numeric_y_count = 0
    for v in raw_y:
        try:
            fv = float(v)
            if math.isfinite(fv):
                y_floats.append(fv)
                numeric_y_count += 1
            else:
                y_floats.append(None)
        except (TypeError, ValueError):
            y_floats.append(None)
    y_is_numeric = numeric_y_count >= max(10, int(0.9 * len(dicts)))
    if len(uniq_y) == 2:
        task_type = "binary"
    elif y_is_numeric and len(uniq_y) > 15:
        task_type = "regression"
    elif len(uniq_y) <= 20:
        task_type = "multiclass"
    else:
        task_type = "regression" if y_is_numeric else "multiclass"

    pos_label = uniq_y[1] if task_type == "binary" else ""
    y_bin = [1 if str(v).strip() == pos_label else 0 for v in raw_y] if task_type == "binary" else []

    flagged: List[Dict[str, Any]] = []
    col_aucs: Dict[str, float] = {}
    column_scores: Dict[str, Dict[str, Any]] = {}

    for col in sorted(dicts[0].keys()):
        if col == target_col:
            continue
        xs_num: List[float] = []
        ys_idx: List[int] = []
        xs_str: List[str] = []
        ys_str_idx: List[int] = []
        for idx, d in enumerate(dicts):
            val = d.get(col)
            if val in (None, "") or raw_y[idx] in (None, ""):
                continue
            xs_str.append(str(val).strip())
            ys_str_idx.append(idx)
            try:
                fv = float(val)
                if math.isfinite(fv):
                    xs_num.append(fv)
                    ys_idx.append(idx)
            except (TypeError, ValueError):
                pass

        is_num_col = len(xs_num) >= max(10, int(0.8 * max(1, len(xs_str))))

        if task_type == "binary":
            if is_num_col:
                ys = [y_bin[i] for i in ys_idx]
                auc = _binary_roc_auc(xs_num, ys)
                if auc is not None:
                    r_auc = round(auc, 4)
                    col_aucs[col] = r_auc
                    column_scores[col] = {"metric": "roc_auc", "value": r_auc, "threshold": auc_threshold}
                    if auc >= auc_threshold:
                        flagged.append({"column": col, "metric": "roc_auc", "auc": r_auc, "value": r_auc, "threshold": auc_threshold})
            elif len(xs_str) >= 10:
                ys_c = [str(raw_y[i]).strip() for i in ys_str_idx]
                cv = _cramers_v(xs_str, ys_c)
                if cv is not None:
                    r_cv = round(cv, 4)
                    column_scores[col] = {"metric": "cramers_v", "value": r_cv, "threshold": cramers_v_threshold}
                    if cv >= cramers_v_threshold:
                        flagged.append({"column": col, "metric": "cramers_v", "value": r_cv, "threshold": cramers_v_threshold})
        elif task_type == "multiclass":
            if is_num_col:
                # One-vs-rest max ROC-AUC across classes
                best_ovr: Optional[float] = None
                for cls in uniq_y:
                    ys_ovr = [1 if str(raw_y[i]).strip() == cls else 0 for i in ys_idx]
                    auc = _binary_roc_auc(xs_num, ys_ovr)
                    if auc is not None and (best_ovr is None or auc > best_ovr):
                        best_ovr = auc
                if best_ovr is not None:
                    r_auc = round(best_ovr, 4)
                    col_aucs[col] = r_auc
                    column_scores[col] = {"metric": "ovr_roc_auc", "value": r_auc, "threshold": auc_threshold}
                    if best_ovr >= auc_threshold:
                        flagged.append({"column": col, "metric": "ovr_roc_auc", "auc": r_auc, "value": r_auc, "threshold": auc_threshold})
            elif len(xs_str) >= 10:
                ys_c = [str(raw_y[i]).strip() for i in ys_str_idx]
                cv = _cramers_v(xs_str, ys_c)
                if cv is not None:
                    r_cv = round(cv, 4)
                    column_scores[col] = {"metric": "cramers_v", "value": r_cv, "threshold": cramers_v_threshold}
                    if cv >= cramers_v_threshold:
                        flagged.append({"column": col, "metric": "cramers_v", "value": r_cv, "threshold": cramers_v_threshold})
        else:  # regression
            if is_num_col:
                pairs_xy = [(x, y_floats[i]) for x, i in zip(xs_num, ys_idx) if y_floats[i] is not None]
                if len(pairs_xy) >= 10:
                    r2 = _pearson_r2([p[0] for p in pairs_xy], [float(p[1]) for p in pairs_xy])
                    if r2 is not None:
                        r_r2 = round(r2, 4)
                        column_scores[col] = {"metric": "r2", "value": r_r2, "threshold": r2_threshold}
                        if r2 >= r2_threshold:
                            flagged.append({"column": col, "metric": "r2", "value": r_r2, "threshold": r2_threshold})
            elif len(xs_str) >= 10:
                pairs_cy = [(x, y_floats[i]) for x, i in zip(xs_str, ys_str_idx) if y_floats[i] is not None]
                if len(pairs_cy) >= 10:
                    eta2 = _anova_eta2([p[0] for p in pairs_cy], [float(p[1]) for p in pairs_cy])
                    if eta2 is not None:
                        r_e2 = round(eta2, 4)
                        column_scores[col] = {"metric": "eta2", "value": r_e2, "threshold": r2_threshold}
                        if eta2 >= r2_threshold:
                            flagged.append({"column": col, "metric": "eta2", "value": r_e2, "threshold": r2_threshold})

    max_auc = max(col_aucs.values()) if col_aucs else None
    return {
        "ok": len(flagged) == 0,
        "task_type": task_type,
        "examined": f"{len(dicts)}/{total}",
        "target_col": target_col,
        "max_col_auc": max_auc,
        "threshold": auc_threshold,
        "flagged": flagged,
        "column_aucs": col_aucs,
        "column_scores": column_scores,
    }


def _parse_temporal_value(raw: str) -> Optional[float]:
    """Parse numeric or ISO/common date-time string into a comparable float (epoch seconds for dates)."""
    s = raw.strip()
    if not s:
        return None
    try:
        fv = float(s)
        if math.isfinite(fv):
            return fv
    except ValueError:
        pass
    iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = datetime.datetime.fromisoformat(iso)
        if dt.tzinfo is not None:
            return dt.timestamp()
        return float(calendar.timegm(dt.timetuple())) + dt.microsecond / 1e6
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            dt = datetime.datetime.strptime(s, fmt)
            return float(calendar.timegm(dt.timetuple()))
        except ValueError:
            continue
    return None


def temporal_split_audit(
    split_paths: Dict[str, Path],
    time_col: str,
    order: Sequence[str] = ("train", "val", "dev", "test"),
    *,
    embargo: float = 0.0,
) -> Dict[str, Any]:
    """Verify monotonic temporal ordering + optional forward-horizon embargo gap across splits."""
    emb = float(embargo)
    if emb < 0.0 or not math.isfinite(emb):
        raise ValueError("embargo must be finite and >= 0")

    raw_vals: Dict[str, Tuple[List[str], int]] = {}
    all_numeric = True
    all_datetime = True
    for name, p in split_paths.items():
        if not p.is_file():
            continue
        dicts, _, total = _read_rows(p, max_rows=50000)
        vals = [str(d[time_col]).strip() for d in dicts if d.get(time_col) not in (None, "")]
        if vals:
            raw_vals[name] = (vals, total)
            for v in vals:
                try:
                    fv = float(v)
                    if not math.isfinite(fv):
                        all_numeric = False
                except ValueError:
                    all_numeric = False
                if _parse_temporal_value(v) is None:
                    all_datetime = False

    ranges: Dict[str, Tuple[Any, Any, int, int, Optional[float], Optional[float]]] = {}
    for name, (vals, total) in raw_vals.items():
        if all_numeric:
            nums = [float(v) for v in vals]
            lo, hi = min(nums), max(nums)
            ranges[name] = (lo, hi, len(nums), total, lo, hi)
        elif all_datetime:
            paired = [(float(_parse_temporal_value(v)), v) for v in vals]  # type: ignore[arg-type]
            lo_p = min(paired, key=lambda x: x[0])
            hi_p = max(paired, key=lambda x: x[0])
            ranges[name] = (lo_p[1], hi_p[1], len(vals), total, lo_p[0], hi_p[0])
        else:
            ranges[name] = (min(vals), max(vals), len(vals), total, None, None)

    ordered = [s for s in order if s in ranges]
    violations: List[Dict[str, Any]] = []
    for i in range(len(ordered) - 1):
        earlier, later = ordered[i], ordered[i + 1]
        e_hi_num = ranges[earlier][5]
        l_lo_num = ranges[later][4]
        if e_hi_num is not None and l_lo_num is not None:
            gap = l_lo_num - e_hi_num
            if gap < emb:
                violations.append({
                    "earlier_split": earlier,
                    "earlier_max": ranges[earlier][1],
                    "later_split": later,
                    "later_min": ranges[later][0],
                    "gap": round(gap, 6),
                    "required_embargo": emb,
                })
        else:
            if ranges[earlier][1] > ranges[later][0]:
                violations.append({
                    "earlier_split": earlier,
                    "earlier_max": ranges[earlier][1],
                    "later_split": later,
                    "later_min": ranges[later][0],
                })
    mode = "numeric" if all_numeric else ("datetime" if all_datetime else "lexicographic")
    return {
        "ok": len(violations) == 0,
        "time_col": time_col,
        "embargo": emb,
        "comparison_mode": mode,
        "ranges": {k: {"min": v[0], "max": v[1], "examined": f"{v[2]}/{v[3]}"} for k, v in ranges.items()},
        "violations": violations,
    }


def _permute_distinct(vals: List[Any]) -> Optional[List[Any]]:
    if len(vals) < 2 or len({repr(v) for v in vals}) < 2:
        return None
    rng = random.Random(20261204)
    shifted = vals[1:] + vals[:1]
    if shifted != vals:
        return shifted
    for _ in range(32):
        cand = list(vals)
        rng.shuffle(cand)
        if cand != vals:
            return cand
    return list(reversed(vals)) if list(reversed(vals)) != vals else None


def heldout_label_perturbation_test(
    root: Path,
    train_path: Path,
    heldout_path: Path,
    target_col: str,
    cmd_template: List[str],
    *,
    timeout_s: float = 60.0,
) -> Dict[str, Any]:
    """Run training-only transformation twice (intact vs permuted heldout[target_col]) and verify bitwise invariance."""
    tmp = Path(tempfile.mkdtemp(prefix="nn-label-leak-"))
    try:
        orig_ho = tmp / ("orig_" + heldout_path.name)
        perm_ho = tmp / ("perm_" + heldout_path.name)
        shutil.copy2(heldout_path, orig_ho)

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


def _perturb_feature_value(val: Any, row_idx: int) -> Any:
    if isinstance(val, bool):
        return not val
    if isinstance(val, (int, float)) and math.isfinite(float(val)):
        return float(val) * 3.5 + 1000.0 + float(row_idx)
    if isinstance(val, str):
        s = val.strip()
        try:
            fv = float(s)
            if math.isfinite(fv):
                return f"{fv * 3.5 + 1000.0 + float(row_idx):.6f}"
        except ValueError:
            pass
        return f"__nn_perturbed_x_{row_idx}_{s[::-1]}"
    return val


def heldout_feature_perturbation_test(
    root: Path,
    train_path: Path,
    heldout_path: Path,
    cmd_template: List[str],
    *,
    target_col: Optional[str] = None,
    timeout_s: float = 60.0,
) -> Dict[str, Any]:
    """Held-Out Feature (`X_test`) Perturbation Test — catches StandardScaler/TF-IDF/PCA fit on X_train U X_test.

    Runs the user's training-only featurizer twice:
      Run 1: intact (train, heldout)
      Run 2: intact train + PERTURBED heldout features `X_test` (all columns except `target_col`)
    The training-only featurizer output (`{out}`) MUST be bitwise identical across both runs!
    """
    tmp = Path(tempfile.mkdtemp(prefix="nn-feat-leak-"))
    try:
        orig_ho = tmp / ("orig_" + heldout_path.name)
        pert_ho = tmp / ("pert_" + heldout_path.name)
        shutil.copy2(heldout_path, orig_ho)

        ext = heldout_path.suffix.lower()
        perturbed_cols: List[str] = []
        if ext in (".csv", ".tsv"):
            delim = "\t" if ext == ".tsv" else ","
            with open(heldout_path, encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f, delimiter=delim)
                fields = list(reader.fieldnames or [])
                rows = list(reader)
            feat_cols = [c for c in fields if c != target_col]
            if not feat_cols or not rows:
                return {"ok": False, "error": f"no feature columns/rows to perturb in {heldout_path.name}"}
            perturbed_cols = feat_cols
            for idx, r in enumerate(rows):
                for c in feat_cols:
                    r[c] = _perturb_feature_value(r.get(c, ""), idx)
            with open(pert_ho, "w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fields, delimiter=delim)
                w.writeheader()
                w.writerows(rows)
        elif ext in (".jsonl", ".ndjson"):
            rows = [json.loads(ln) for ln in heldout_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if not rows or not isinstance(rows[0], dict):
                return {"ok": False, "error": f"no JSON object rows to perturb in {heldout_path.name}"}
            feat_cols = sorted({k for r in rows if isinstance(r, dict) for k in r.keys() if k != target_col})
            if not feat_cols:
                return {"ok": False, "error": f"no feature keys to perturb in {heldout_path.name}"}
            perturbed_cols = feat_cols
            for idx, r in enumerate(rows):
                if isinstance(r, dict):
                    for c in feat_cols:
                        if c in r:
                            r[c] = _perturb_feature_value(r[c], idx)
            pert_ho.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        else:
            return {"ok": False, "error": f"feature perturbation requires .csv/.tsv/.jsonl, got {ext}"}

        out1 = tmp / "out_orig.bin"
        out2 = tmp / "out_pert.bin"
        for ho_path, out_path in ((orig_ho, out1), (pert_ho, out2)):
            cmd = [
                str(tok)
                .replace("{train}", str(train_path))
                .replace("{heldout}", str(ho_path))
                .replace("{out}", str(out_path))
                for tok in cmd_template
            ]
            r = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=timeout_s)
            if r.returncode != 0:
                return {"ok": False, "error": f"feature-leak command exited {r.returncode}: {(r.stderr or r.stdout)[:300]}"}
            if not out_path.is_file():
                return {"ok": False, "error": f"feature-leak command did not write {{out}} ({out_path})"}

        h1 = hashlib.sha256(out1.read_bytes()).hexdigest()
        h2 = hashlib.sha256(out2.read_bytes()).hexdigest()
        return {
            "ok": h1 == h2,
            "invariant_to_heldout_features": h1 == h2,
            "perturbed_columns_count": len(perturbed_cols),
            "orig_sha256": h1[:16],
            "perturbed_sha256": h2[:16],
            "verdict": "PASS: training transform invariant to held-out feature perturbation" if h1 == h2
                       else "LEAK DETECTED: perturbing held-out features (X_test) altered training transform output (e.g. fit-on-full-data scaler/TF-IDF)!",
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nn leak-audit",
        description="Run group-overlap, temporal embargo, single-column (AUC/Cramer's V/R^2), and perturbation leak audits.",
    )
    ap.add_argument("--split", action="append", default=[], help="Named split as name=path (repeatable).")
    ap.add_argument("--group-col", default=None, help="Entity/group ID column to audit for cross-split overlap.")
    ap.add_argument("--time-col", default=None, help="Timestamp column for temporal monotonicity + embargo check.")
    ap.add_argument("--embargo", type=float, default=0.0, help="Required minimum forward-horizon gap between splits.")
    ap.add_argument("--target-col", default=None, help="Target column for single-column leak audit (on train split).")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    split_paths: Dict[str, Path] = {}
    for item in args.split:
        if "=" not in item:
            ap.error(f"invalid --split {item!r} (expected name=path)")
        k, v = item.split("=", 1)
        split_paths[k.strip()] = Path(v.strip())

    report: Dict[str, Any] = {"ok": True, "checks": {}}
    if args.group_col and split_paths:
        res = group_overlap_audit(split_paths, args.group_col)
        report["checks"]["group_overlap"] = res
        report["ok"] = report["ok"] and bool(res["ok"])
    if args.time_col and split_paths:
        res = temporal_split_audit(split_paths, args.time_col, embargo=args.embargo)
        report["checks"]["temporal"] = res
        report["ok"] = report["ok"] and bool(res["ok"])
    if args.target_col and split_paths:
        first_p = split_paths.get("train") or next(iter(split_paths.values()))
        res = single_column_leak_audit(first_p, args.target_col)
        report["checks"]["single_column"] = res
        report["ok"] = report["ok"] and bool(res["ok"])
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
